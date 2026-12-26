"""Trade instructions and their relationship to actual fills."""

from datetime import datetime, timedelta
from decimal import Decimal

from . import events, trader_watch
from .execution import execution, check_execution
from .requests import recoverable_write
from .rules import SHANGHAI, decimal, quantity, require, timestamp
from .strategies import check_revision, method_digest, state_at, version_at

OPEN = {"pending", "executing"}
# Actions which end an instruction; a fill after one of them is outside its authority.
TERMINAL = {"reject", "cancel", "complete", "auto_complete"}
STATUS = {"reject": "rejected", "cancel": "cancelled", "complete": "completed", "auto_complete": "completed"}
TERM_KEYS = {"quantity_min", "quantity_max", "price_min", "price_max", "valid_from", "valid_until",
             "trigger_condition", "urgent", "watch_id"}


def decision_evidence(evidence, now):
    """Optional, versioned point-in-time inputs, stored atomically with the immutable revision."""
    require(evidence is None or isinstance(evidence, dict), "evidence must be an object")
    if not evidence or "data_v1" not in evidence:
        return evidence or {}
    inputs = evidence["data_v1"]
    require(isinstance(inputs, list) and 0 < len(inputs) <= 100, "data_v1 needs 1-100 inputs")
    for item in inputs:
        require(isinstance(item, dict) and all(isinstance(item.get(k), str) and item[k].strip()
                for k in ("source", "key", "version", "available_at")) and "value" in item,
                "expected source, key, version, available_at and value")
        require(timestamp(item["available_at"]) <= timestamp(now), "decision input not available yet")
    return {**evidence, "data_v1_sha256": method_digest(inputs)}


def instruction_terms(terms):
    require(isinstance(terms, dict) and terms.keys() <= TERM_KEYS and
            {"quantity_min", "quantity_max", "valid_from", "valid_until"} <= terms.keys(), "invalid instruction terms")
    result = {**terms, "quantity_min": quantity(terms["quantity_min"]), "quantity_max": quantity(terms["quantity_max"]),
              "valid_from": timestamp(terms["valid_from"]), "valid_until": timestamp(terms["valid_until"])}
    require(type(result.get("urgent", False)) is bool, "urgent must be boolean")
    if "watch_id" in result:
        require(type(result["watch_id"]) is int and result["watch_id"] > 0, "invalid watch ID")
    if "trigger_condition" in result:
        condition = result["trigger_condition"]
        require(isinstance(condition, str) and condition.strip() and len(condition) <= 100 and condition.isprintable(),
                "expected a single-line condition up to 100 characters")
    require(result["quantity_min"] <= result["quantity_max"], "invalid instruction quantity range")
    require(result["valid_from"] < result["valid_until"], "invalid instruction validity")
    for field in ("price_min", "price_max"):
        result[field] = str(decimal(terms[field], field, positive=True)) if terms.get(field) is not None else None
    require(result["price_min"] is None or result["price_max"] is None or
            Decimal(result["price_min"]) <= Decimal(result["price_max"]), "invalid instruction price range")
    return result


def trade_identity(tx, strategy, source, external_id):
    if external_id is None:
        return None
    require(isinstance(source, str) and source.strip() and isinstance(external_id, str) and external_id.strip(),
            "external trade ID requires a source")
    return next((row for row in tx.find("trade", external_source=source, external_trade_id=external_id)
                 if tx.get("strategy", row["strategy_id"])["account_id"] == strategy["account_id"]), None)


class InstructionUseCases:
    @staticmethod
    def _current_instruction_revision(tx, instruction):
        return tx.find("instruction_revision", instruction_id=instruction["id"])[-1]

    @staticmethod
    def _instruction_event(tx, instruction, revision, action, now, reason=""):
        tx.add("instruction_event", instruction_id=instruction["id"], instruction_revision_id=revision["id"],
               action=action, recorded_at=now, reason=reason)

    @staticmethod
    def _authorized_at(tx, instruction, revision, strategy, at, *, fill=False):
        """An instruction is in force from submission: inside its validity, while the strategy is active, and until it
        is rejected, cancelled or completed. The person executing it needs no separate approval."""
        terms = revision["terms"]
        state = state_at(tx, strategy, at)
        allowed = state == "active" or (state == "liquidating" and instruction["side"] == "sell")
        if at < revision["created_at"] or not terms["valid_from"] <= at < terms["valid_until"] or not allowed:
            return False
        if any(e["action"] == "exit_suspend" and e["recorded_at"] <= at
               for e in tx.find("instruction_event", instruction_revision_id=revision["id"])):
            return False
        # The fill which completes an instruction is recorded at the same moment as its auto_complete.
        return not any(e["action"] in TERMINAL and e["recorded_at"] <= at and
                       not (fill and e["action"] == "auto_complete" and e["recorded_at"] == at)
                       for e in tx.find("instruction_event", instruction_id=instruction["id"]))

    def _instruction_fills(self, tx, instruction, as_of):
        revision_ids = [r["id"] for r in tx.find("instruction_revision", instruction_id=instruction["id"])]
        fills = [(tx.get("ledger_event", row["id"]), row)
                 for row in tx.find("trade", instruction_revision_id=revision_ids)]
        return sorted((item for item in fills if item[0]["effective_at"] <= as_of),
                      key=lambda item: (item[0]["effective_at"], item[0]["id"]))

    def _instruction_view(self, tx, instruction, now):
        revisions = tx.find("instruction_revision", instruction_id=instruction["id"])
        revision = next((r for r in reversed(revisions) if r["created_at"] <= now), revisions[0])
        terms = revision["terms"]
        strategy = tx.get("strategy", instruction["strategy_id"])
        events = sorted((e for e in tx.find("instruction_event", instruction_id=instruction["id"])
                         if e["recorded_at"] <= now), key=lambda e: (e["recorded_at"], e["id"]))
        action = next((e["action"] for e in reversed(events) if e["action"] != "execution_note"), "submit")
        fills = self._instruction_fills(tx, instruction, now)
        total = 0
        evidence = []
        for event, fill in fills:
            at = event["effective_at"]
            used = next((r for r in reversed(revisions) if r["created_at"] <= at), revisions[0])
            used_terms = used["terms"]
            total += fill["quantity"]
            if used_terms["price_min"] is not None and Decimal(fill["price"]) < Decimal(used_terms["price_min"]):
                deviations = ["price_below_minimum"]
            elif used_terms["price_max"] is not None and Decimal(fill["price"]) > Decimal(used_terms["price_max"]):
                deviations = ["price_above_maximum"]
            else:
                deviations = []
            if total > used_terms["quantity_max"]:
                deviations.append("quantity_above_maximum")
            if not self._authorized_at(tx, instruction, used, strategy, at, fill=True):
                deviations.append("execution_outside_authorization")
            current = version_at(tx, strategy, at)
            evidence.append({"trade_id": fill["id"], "linked_revision_id": fill["instruction_revision_id"], "instruction_revision_id": used["id"],
                             "decision_version_id": used["decision_version_id"],
                             "execution_version_id": current["id"] if current else None,
                             "effective_at": at, "quantity": fill["quantity"], "deviations": deviations})
        status = STATUS.get(action) or ("executing" if total else "pending")
        if action == "exit_suspend":
            status = "suspended"
        if status in OPEN | {"suspended"} and now >= terms["valid_until"]:
            status = "expired"
        progress = ("overfilled" if total > terms["quantity_max"] else "within_target" if total >= terms["quantity_min"]
                    else "partial" if total else "none")
        completion_target = terms["quantity_max"] if action == "auto_complete" else terms["quantity_min"]
        authorized_quantity = sum(f["quantity"] for f in evidence
                                  if "execution_outside_authorization" not in f["deviations"])
        instrument = tx.get("instrument", instruction["symbol"])
        view = {**instruction, "authorized_quantity": authorized_quantity,
                "code": instrument["code"], "security_name": instrument["name"], "strategy_name": strategy["name"],
                "amount": str(sum(Decimal(f["price"]) * f["quantity"] for _, f in fills)),
                "can_complete_expired": status == "expired" and authorized_quantity >= terms["quantity_min"],
                "status": status, "revision_record": revision, "fills": evidence,
                "filled_quantity": total, "remaining_quantity": max(0, terms["quantity_max"] - total),
                "progress": progress, "completion_target": completion_target,
                "completion_needs_review": status == "completed" and total < completion_target,
                "authorized": status in OPEN and self._authorized_at(tx, instruction, revision, strategy, now),
                "events": events}
        return {**view, **execution(tx, view, revisions, now)}

    def _instruction_summary(self, tx, instruction, at):
        view = self._instruction_view(tx, instruction, at)
        strategy = tx.get("strategy", instruction["strategy_id"])
        instrument = tx.get("instrument", instruction["symbol"])
        revision = view["revision_record"]
        return {"instruction_id": instruction["id"], "strategy_id": strategy["id"], "strategy_name": strategy["name"],
                "symbol": instrument["symbol"],
                "code": instrument["code"], "security_name": instrument["name"], "side": instruction["side"],
                "status": view["status"], "terms": revision["terms"], "revision": revision["number"],
                "reason": revision["reason"], "filled_quantity": view["filled_quantity"],
                "remaining_quantity": view["remaining_quantity"], "decided_by": revision["source"]}

    def _emit_instruction(self, tx, instruction, name, at, source, reason="", extra=None):
        summary = self._instruction_summary(tx, instruction, at)
        data = {**summary, "text": events.card(name, summary, reason), **({"reason": reason} if reason else {}),
                **(extra or {})}
        return events.emit(tx, name, strategy_id=instruction["strategy_id"], instruction_id=instruction["id"], at=at,
                           source=source, data=data)

    def instructions(self, instruction_id=None, *, strategy_id=None):
        with self.store.transaction() as tx:
            if instruction_id is not None:
                instruction = tx.get("instruction", instruction_id)
                return {**self._instruction_view(tx, instruction, self.now()),
                        "revisions": tx.find("instruction_revision", instruction_id=instruction_id),
                        "notifications": events.deliveries(tx, instruction_id=instruction_id)}
            if strategy_id is not None:
                tx.get("strategy", strategy_id)
            rows = tx.find("instruction", **({"strategy_id": strategy_id} if strategy_id is not None else {}))
            return [self._instruction_view(tx, row, self.now()) for row in rows]

    def submit_instruction(self, strategy_id, security, side, terms, *, reason="", source="human", evidence=None, request_id=None):
        return recoverable_write(self.store, "instruction.submit", self._submit_instruction, request_id, strategy_id=strategy_id,
                                 security=security, side=side, terms=terms, reason=reason, source=source, evidence=evidence)

    def _check_exit_order(self, tx, strategy, symbol, side, quantity, at, exclude=None):
        if strategy["status"] != "liquidating":
            return
        require(side == "sell", "liquidation only allows reductions", "ledger_conflict")
        assets = tx.get("account", strategy["account_id"])["current"]["strategies"][str(strategy["id"])]
        held = sum(p["quantity"] for p in assets["positions"] if p["symbol"] == symbol)
        for row in tx.find("instruction", strategy_id=strategy["id"], symbol=symbol, side="sell", status=sorted(OPEN)):
            if row["id"] != exclude:
                view = self._instruction_view(tx, row, at)
                if view["status"] in OPEN:
                    held -= view["remaining_quantity"]
        require(quantity > 0, "no remaining quantity; complete or cancel the instruction", "ledger_conflict")
        require(quantity <= held, "exit quantity exceeds uncommitted holdings", "ledger_conflict")

    def _submit_instruction(self, tx, strategy_id, security, side, terms, reason, source, evidence):
        strategy = tx.get("strategy", strategy_id)
        now = self.now()
        require(strategy["status"] in {"active", "liquidating"} and strategy["started_at"] <= now, "instructions require an active strategy", "ledger_conflict")
        require(side in {"buy", "sell"}, "side must be buy or sell")
        terms = instruction_terms(terms)
        trader_watch.validate(tx, strategy_id, terms, now, reason)
        require(now < terms["valid_until"], "instruction has expired", "ledger_conflict")
        instrument = self._instrument(tx, security, capture=True)
        self._check_exit_order(tx, strategy, instrument["symbol"], side, terms["quantity_max"], now)
        instruction = tx.add("instruction", strategy_id=strategy_id, symbol=instrument["symbol"], side=side,
                             status="pending", revision=1, created_at=now)
        revision = self._new_instruction_revision(tx, strategy, instruction, 1, terms, now, reason, source, evidence)
        self._instruction_event(tx, instruction, revision, "submit", now)
        self._emit_instruction(tx, instruction, "instruction.submitted", now, source)
        midnight = datetime.fromisoformat(now).astimezone(SHANGHAI).replace(hour=0, minute=0, second=0, microsecond=0)
        count = tx.connection.exec_driver_sql(
            "SELECT count(*) FROM instruction WHERE strategy_id=? AND created_at>=? AND created_at<?",
            (strategy_id, timestamp(midnight.isoformat()), timestamp((midnight + timedelta(days=1)).isoformat()))
        ).scalar_one()
        return dict(self._instruction_view(tx, instruction, now), daily_count=count,
                    exceeds_suggested_count=count > 10)

    @staticmethod
    def _new_instruction_revision(tx, strategy, instruction, revision, terms, now, reason, source, evidence):
        require(isinstance(source, str) and source.strip() and isinstance(reason, str), "invalid instruction source or reason")
        evidence = decision_evidence(evidence, now)
        version = version_at(tx, strategy, now)
        return tx.add("instruction_revision", instruction_id=instruction["id"], number=revision, terms=terms,
                      decision_version_id=version["id"] if version else None, created_at=now, reason=reason,
                      source=source, evidence=evidence or {})

    def change_instruction(self, instruction_id, action, *, expected_revision=None, reason="", terms=None, source="human",
                           evidence=None, request_id=None):
        return recoverable_write(self.store, "instruction.change", self._change_instruction, request_id,
                                 instruction_id=instruction_id, action=action, expected_revision=expected_revision,
                                 reason=reason, terms=terms, source=source, evidence=evidence)

    def report_order(self, tx, instruction_id, expected_revision, seen, status, outstanding, reason):
        row = tx.get("instruction", instruction_id)
        check_revision(row, expected_revision)
        now = self.now()
        view = self._instruction_view(tx, row, now)
        check_execution(view, seen)
        require(status in ("working", "cancelling", "cleared"), "invalid order status")
        if status == "cleared":
            require(outstanding in (None, 0), "确认无在途委托时剩余量必须为零")
            outstanding = 0
        else:
            outstanding = quantity(outstanding)
        broker = dict(status=status, outstanding=outstanding, reported_at=now,
                      filled_quantity=view["filled_quantity"], version=view["revision_record"]["number"])
        self._instruction_event(tx, row, view["revision_record"], "execution_note", now, reason)
        updated = tx.update("instruction", instruction_id, revision=row["revision"] + 1)
        self._emit_instruction(tx, updated, "instruction.noted", now, self.actor, reason, {"broker": broker})
        return self._instruction_view(tx, updated, now)

    def _change_instruction(self, tx, instruction_id, action, expected_revision, reason, terms, source, evidence):
        instruction = tx.get("instruction", instruction_id)
        check_revision(instruction, expected_revision)
        revision = self._current_instruction_revision(tx, instruction)
        now = self.now()
        strategy = tx.get("strategy", instruction["strategy_id"])
        state = self._instruction_view(tx, instruction, now)
        status = state["status"]
        if action == "note":
            require(isinstance(reason, str) and reason.strip(), "execution note requires a reason")
            self._instruction_event(tx, instruction, revision, "execution_note", now, reason)
            updated = tx.update("instruction", instruction_id, revision=instruction["revision"] + 1)
            self._emit_instruction(tx, updated, "instruction.noted", now, source, reason)
            return self._instruction_view(tx, updated, now)
        repair = action == "complete" and state["can_complete_expired"]
        require(status in OPEN or status == "suspended" or repair, "instruction is terminal", "ledger_conflict")
        if repair:
            require(isinstance(reason, str) and reason.strip(), "expired completion requires a reason")
        if action == "revise":
            require(strategy["status"] in {"active", "paused", "liquidating"}, "instruction requires a started strategy", "ledger_conflict")
            terms = instruction_terms(terms)
            trader_watch.validate(tx, strategy["id"], terms, now, reason)
            if strategy["status"] == "paused":
                require(not terms.get("urgent") and all(terms.get(k) == revision["terms"].get(k)
                        for k in ("trigger_condition", "watch_id")), "paused instructions cannot change execution mode")
            require(now < terms["valid_until"], "instruction has expired", "ledger_conflict")
            require(terms["quantity_max"] >= state["filled_quantity"], "maximum is below already filled quantity")
            require(terms["quantity_max"] > state["filled_quantity"], "已达到新上限，请撤回剩余或由交易员确认完成 (complete or cancel)")
            self._check_exit_order(tx, strategy, instruction["symbol"], instruction["side"],
                                   terms["quantity_max"] - state["filled_quantity"], now, instruction_id)
            if strategy["status"] == "paused":
                prior = revision["terms"]
                require(terms["quantity_min"] >= prior["quantity_min"] and terms["quantity_max"] <= prior["quantity_max"] and
                        terms["valid_from"] >= prior["valid_from"] and terms["valid_until"] <= prior["valid_until"] and
                        (not prior["price_min"] or terms["price_min"] and Decimal(terms["price_min"]) >= Decimal(prior["price_min"])) and
                        (not prior["price_max"] or terms["price_max"] and Decimal(terms["price_max"]) <= Decimal(prior["price_max"])),
                        "paused strategies may only narrow instruction terms", "ledger_conflict")
            revision = self._new_instruction_revision(tx, strategy, instruction, revision["number"] + 1,
                                                      terms, now, reason, source, evidence)
            target = "executing" if state["filled_quantity"] else "pending"
        else:
            # Not doing it is a reply to an untouched instruction; once part is filled, stop with complete or cancel.
            allowed = {"reject": {"pending"}, "cancel": OPEN | {"suspended"}, "complete": OPEN | {"suspended"}}
            require(repair or status in allowed.get(action, ()), "invalid instruction action", "ledger_conflict")
            target = STATUS[action]
            if action == "complete":
                require(state["filled_quantity"] >= revision["terms"]["quantity_min"], "quantity target has not been met")
        self._instruction_event(tx, instruction, revision, action, now, reason)
        updated = tx.update("instruction", instruction_id, status=target, revision=instruction["revision"] + 1)
        name = {"revise": "instruction.revised", "reject": "instruction.rejected", "cancel": "instruction.cancelled",
                "complete": "instruction.completed"}[action]
        self._emit_instruction(tx, updated, name, now, source, "" if action == "revise" else reason)
        return self._instruction_view(tx, updated, now)

    def _instruction_link(self, tx, strategy, details, effective_at, instruction_id=None, instruction_revision_id=None):
        if instruction_id is None and instruction_revision_id is None:
            return None
        if instruction_revision_id is None:
            instruction = tx.get("instruction", instruction_id)
            revisions = tx.find("instruction_revision", instruction_id=instruction_id)
            revision = next((r for r in reversed(revisions) if r["created_at"] <= effective_at), revisions[0])
        else:
            revision = tx.get("instruction_revision", instruction_revision_id)
            instruction = tx.get("instruction", revision["instruction_id"])
            require(instruction_id is None or instruction_id == instruction["id"], "revision does not match instruction")
        require((instruction["strategy_id"], instruction["symbol"], instruction["side"]) ==
                (strategy["id"], details["symbol"], details["side"]), "trade does not match instruction strategy, security and side")
        return revision["id"]

    def _touch_instruction_progress(self, tx, revision_id, at, trade_id=None, *, changed=False, notify=True):
        """Bring an instruction's stored status up to date after its fills changed, and tell its readers."""
        if revision_id is None:
            return
        revision = tx.get("instruction_revision", revision_id)
        instruction = tx.get("instruction", revision["instruction_id"])
        view = self._instruction_view(tx, instruction, at)
        changes = {"revision": instruction["revision"] + 1}
        completed = False
        if view["status"] in OPEN or view["can_complete_expired"]:
            changes["status"] = view["status"]
            count = view["authorized_quantity"] if view["status"] == "expired" else view["filled_quantity"]
            if count >= view["revision_record"]["terms"]["quantity_max"]:
                changes["status"] = "completed"
                completed = True
                self._instruction_event(tx, instruction, view["revision_record"], "auto_complete", at)
        updated = tx.update("instruction", instruction["id"], **changes)
        if notify:
                self._emit_instruction(tx, updated, "instruction.fill_changed" if changed else "instruction.filled", at,
                                   self.actor, extra={"trade_id": trade_id})
        if completed:
            self._emit_instruction(tx, updated, "instruction.completed", at, self.actor)

    def _instruction_strategy_state(self, tx, strategy, status, at):
        """Pausing a strategy stops its open instructions and resuming restores them: the person must hear both."""
        name = {"paused": "instruction.suspended", "active": "instruction.resumed"}[status]
        for row in tx.find("instruction", strategy_id=strategy["id"], status=sorted(OPEN)):
            if self._instruction_view(tx, row, at)["status"] in OPEN:
                self._emit_instruction(tx, row, name, at, self.actor)

    def instruction_deadlines(self, *, lead_seconds=1800):
        """Write the reminder before an instruction expires and the notice when it has; each only once.
        Called by the service every minute. Returns the events written."""
        now = self.now()
        with self.store.transaction() as tx:
            due = self._due_deadlines(tx, now, lead_seconds)
        if not due:
            return []
        with self.store.transaction(write=True) as tx:
            written = []
            for instruction_id, name in self._due_deadlines(tx, now, lead_seconds):
                row = tx.get("instruction", instruction_id)
                if name == "instruction.expired":
                    # Stored status leaves the open set so later sweeps skip it; the view already reads expired.
                    row = tx.update("instruction", instruction_id, status="expired")
                written.append(self._emit_instruction(tx, row, name, now, "system")["id"])
            return written

    def _due_deadlines(self, tx, now, lead_seconds):
        cutoff = datetime.fromisoformat(now) + timedelta(seconds=lead_seconds)
        due = []
        for row in tx.find("instruction", status=sorted(OPEN | {"suspended"})):
            view = self._instruction_view(tx, row, now)
            terms = view["revision_record"]["terms"]
            told = {e["name"] for e in tx.find("event_log", instruction_id=row["id"],
                                               name=["instruction.expiring", "instruction.expired"])
                    if e["name"] == "instruction.expired" or
                    e["data"].get("terms", {}).get("valid_until") == terms["valid_until"]}
            if view["status"] == "expired":
                if "instruction.expired" not in told:
                    due.append((row["id"], "instruction.expired"))
            elif (view["status"] in OPEN and datetime.fromisoformat(terms["valid_until"]) <= cutoff
                  and view["filled_quantity"] < terms["quantity_min"] and "instruction.expiring" not in told):
                due.append((row["id"], "instruction.expiring"))
        return due

    def events(self, *, after=None, strategies=None, names=None, limit=100):
        with self.store.transaction() as tx:
            return events.read(tx, after=after, strategies=strategies, names=names, limit=limit)

    def _close_instructions(self, tx, strategy, at, cancel):
        pending = [fact for fact in tx.find("trade_fact", candidate_strategy_id=strategy["id"])
                   if fact["resolved_trade_id"] is None]
        require(not pending, "resolve pending trade facts before closing", "ledger_conflict")
        cancelled = []
        for row in tx.find("instruction", strategy_id=strategy["id"]):
            events = tx.find("instruction_event", instruction_id=row["id"])
            require(not any(event["recorded_at"] > at for event in events),
                    "close precedes an instruction event", "ledger_conflict")
            revision = self._current_instruction_revision(tx, row)
            if row["status"] not in OPEN | {"suspended"} or revision["terms"]["valid_until"] <= at:
                continue
            require(cancel, "close or explicitly cancel open instructions before closing", "ledger_conflict")
            self._instruction_event(tx, row, revision, "cancel", at, "strategy closed")
            updated = tx.update("instruction", row["id"], status="cancelled", revision=row["revision"] + 1)
            self._emit_instruction(tx, updated, "instruction.cancelled", at, self.actor, "策略结束")
            cancelled.append(row["id"])
        return cancelled
