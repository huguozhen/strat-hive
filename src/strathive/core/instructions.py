"""Trade instructions and their relationship to actual fills."""

from decimal import Decimal

from .requests import recoverable_write
from .rules import decimal, quantity, require, timestamp
from .strategies import check_revision, state_at, version_at

OPEN = {"pending", "accepted"}
TERM_KEYS = {"quantity_min", "quantity_max", "price_min", "price_max", "valid_from", "valid_until"}


def instruction_terms(terms):
    require(isinstance(terms, dict) and terms.keys() <= TERM_KEYS and
            {"quantity_min", "quantity_max", "valid_from", "valid_until"} <= terms.keys(), "invalid instruction terms")
    result = {**terms, "quantity_min": quantity(terms["quantity_min"]), "quantity_max": quantity(terms["quantity_max"]),
              "valid_from": timestamp(terms["valid_from"]), "valid_until": timestamp(terms["valid_until"])}
    require(result["quantity_min"] <= result["quantity_max"], "invalid instruction quantity range")
    require(result["valid_from"] < result["valid_until"], "invalid instruction validity")
    for field in ("price_min", "price_max"):
        result[field] = str(decimal(terms[field], field, positive=True)) if terms.get(field) is not None else None
    require(result["price_min"] is None or result["price_max"] is None or
            Decimal(result["price_min"]) <= Decimal(result["price_max"]), "invalid instruction price range")
    return result


def trade_identity(tx, run, source, external_id):
    if external_id is None:
        return None
    require(isinstance(source, str) and source.strip() and isinstance(external_id, str) and external_id.strip(),
            "external trade ID requires a source")
    return next((row for row in tx.find("trade", external_source=source, external_trade_id=external_id)
                 if tx.get("run", row["run_id"])["account_id"] == run["account_id"]), None)


class InstructionUseCases:
    @staticmethod
    def _current_instruction_revision(tx, instruction):
        return tx.find("instruction_revision", instruction_id=instruction["id"])[-1]

    @staticmethod
    def _instruction_event(tx, instruction, revision, action, now, reason=""):
        history = tx.find("run_state_event", run_id=instruction["run_id"])
        tx.add("instruction_event", instruction_id=instruction["id"], instruction_revision_id=revision["id"],
               action=action, recorded_at=now, reason=reason, run_state_event_id=history[-1]["id"] if history else None)

    @staticmethod
    def _authorized_at(tx, instruction, revision, run, at, *, fill=False):
        terms = revision["terms"]
        if not terms["valid_from"] <= at < terms["valid_until"] or state_at(tx, run, at) != "active":
            return False
        events = [e for e in tx.find("instruction_event", instruction_id=instruction["id"])
                  if e["recorded_at"] <= at and e["action"] != "execution_note" and not (fill and e["action"] == "auto_complete" and e["recorded_at"] == at)]
        event = max(events, key=lambda e: (e["recorded_at"], e["id"]), default=None)
        if not event or event["instruction_revision_id"] != revision["id"] or event["action"] not in {"accept", "reconfirm"}:
            return False
        pauses = tx.find("run_state_event", run_id=run["id"], status="paused")
        return not any(event["recorded_at"] <= p["effective_at"] <= at and
                       (event["run_state_event_id"] is None or p["id"] > event["run_state_event_id"]) for p in pauses)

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
        run = tx.get("run", instruction["run_id"])
        events = sorted((e for e in tx.find("instruction_event", instruction_id=instruction["id"])
                         if e["recorded_at"] <= now), key=lambda e: (e["recorded_at"], e["id"]))
        action = next((e["action"] for e in reversed(events) if e["action"] != "execution_note"), "submit")
        status = {"accept": "accepted", "reconfirm": "accepted", "reject": "rejected", "cancel": "cancelled",
                  "complete": "completed", "auto_complete": "completed"}.get(action, "pending")
        fills = self._instruction_fills(tx, instruction, now)
        total = 0
        evidence = []
        for event, fill in fills:
            used = tx.get("instruction_revision", fill["instruction_revision_id"])
            at = event["effective_at"]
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
            if not self._authorized_at(tx, instruction, used, run, at, fill=True):
                deviations.append("execution_outside_authorization")
            current = version_at(tx, run, at)
            evidence.append({"trade_id": fill["id"], "instruction_revision_id": used["id"],
                             "decision_version_id": used["decision_version_id"],
                             "execution_version_id": current["id"] if current else None,
                             "effective_at": at, "quantity": fill["quantity"], "deviations": deviations})
        if status in OPEN and now >= terms["valid_until"]:
            status = "expired"
        progress = ("overfilled" if total > terms["quantity_max"] else "within_target" if total >= terms["quantity_min"]
                    else "partial" if total else "none")
        completion_target = terms["quantity_max"] if action == "auto_complete" else terms["quantity_min"]
        return {**instruction, "status": status, "revision_record": revision, "fills": evidence,
                "filled_quantity": total, "remaining_quantity": max(0, terms["quantity_max"] - total),
                "progress": progress, "completion_needs_review": status == "completed" and total < completion_target,
                "authorized": status == "accepted" and self._authorized_at(tx, instruction, revision, run, now),
                "events": events}

    def instructions(self, instruction_id=None, *, run_id=None):
        with self.store.transaction() as tx:
            if instruction_id is not None:
                instruction = tx.get("instruction", instruction_id)
                return {**self._instruction_view(tx, instruction, self.now()),
                        "revisions": tx.find("instruction_revision", instruction_id=instruction_id)}
            if run_id is not None:
                tx.get("run", run_id)
            rows = tx.find("instruction", **({"run_id": run_id} if run_id is not None else {}))
            return [self._instruction_view(tx, row, self.now()) for row in rows]

    def submit_instruction(self, run_id, security, side, terms, *, reason="", source="human", evidence=None, request_id=None):
        return recoverable_write(self.store, "instruction.submit", self._submit_instruction, request_id, run_id=run_id,
                                 security=security, side=side, terms=terms, reason=reason, source=source, evidence=evidence)

    def _submit_instruction(self, tx, run_id, security, side, terms, reason, source, evidence):
        run = tx.get("run", run_id)
        now = self.now()
        require(run["status"] == "active" and run["started_at"] <= now, "instructions require an active run", "ledger_conflict")
        require(side in {"buy", "sell"}, "side must be buy or sell")
        terms = instruction_terms(terms)
        require(now < terms["valid_until"], "instruction has expired", "ledger_conflict")
        instrument = self._instrument(tx, security, capture=True)
        instruction = tx.add("instruction", run_id=run_id, symbol=instrument["symbol"], side=side,
                             status="pending", revision=1, created_at=now)
        revision = self._new_instruction_revision(tx, run, instruction, 1, terms, now, reason, source, evidence)
        self._instruction_event(tx, instruction, revision, "submit", now)
        return self._instruction_view(tx, instruction, now)

    @staticmethod
    def _new_instruction_revision(tx, run, instruction, revision, terms, now, reason, source, evidence):
        require(isinstance(source, str) and source.strip() and isinstance(reason, str), "invalid instruction source or reason")
        require(evidence is None or isinstance(evidence, dict), "evidence must be an object")
        version = version_at(tx, run, now)
        return tx.add("instruction_revision", instruction_id=instruction["id"], number=revision, terms=terms,
                      decision_version_id=version["id"] if version else None, created_at=now, reason=reason,
                      source=source, evidence=evidence or {})

    def change_instruction(self, instruction_id, action, *, expected_revision=None, reason="", terms=None, source="human",
                           evidence=None, request_id=None):
        return recoverable_write(self.store, "instruction.change", self._change_instruction, request_id,
                                 instruction_id=instruction_id, action=action, expected_revision=expected_revision,
                                 reason=reason, terms=terms, source=source, evidence=evidence)

    def _change_instruction(self, tx, instruction_id, action, expected_revision, reason, terms, source, evidence):
        instruction = tx.get("instruction", instruction_id)
        check_revision(instruction, expected_revision)
        revision = self._current_instruction_revision(tx, instruction)
        now = self.now()
        run = tx.get("run", instruction["run_id"])
        state = self._instruction_view(tx, instruction, now)
        status = state["status"]
        if action == "note":
            require(isinstance(reason, str) and reason.strip(), "execution note requires a reason")
            self._instruction_event(tx, instruction, revision, "execution_note", now, reason)
            updated = tx.update("instruction", instruction_id, revision=instruction["revision"] + 1)
            return self._instruction_view(tx, updated, now)
        require(status in OPEN, "instruction is terminal", "ledger_conflict")
        if action in {"accept", "reconfirm"}:
            require(run["status"] == "active", "authorization requires an active run", "ledger_conflict")
        if action == "revise":
            require(run["status"] in {"active", "paused"}, "instruction requires a started run", "ledger_conflict")
        if action == "revise":
            terms = instruction_terms(terms)
            require(now < terms["valid_until"], "instruction has expired", "ledger_conflict")
            require(terms["quantity_max"] >= state["filled_quantity"], "maximum is below already filled quantity")
            if run["status"] == "paused":
                prior = revision["terms"]
                require(terms["quantity_min"] >= prior["quantity_min"] and terms["quantity_max"] <= prior["quantity_max"] and
                        terms["valid_from"] >= prior["valid_from"] and terms["valid_until"] <= prior["valid_until"] and
                        (not prior["price_min"] or terms["price_min"] and Decimal(terms["price_min"]) >= Decimal(prior["price_min"])) and
                        (not prior["price_max"] or terms["price_max"] and Decimal(terms["price_max"]) <= Decimal(prior["price_max"])),
                        "paused runs may only narrow instruction terms", "ledger_conflict")
            revision = self._new_instruction_revision(tx, run, instruction, revision["number"] + 1,
                                                      terms, now, reason, source, evidence)
            target = "pending"
        else:
            transitions = {("pending", "accept"): "accepted", ("pending", "reject"): "rejected",
                           ("pending", "cancel"): "cancelled", ("accepted", "cancel"): "cancelled",
                           ("accepted", "reconfirm"): "accepted", ("accepted", "complete"): "completed"}
            target = transitions.get((status, action))
            require(target is not None, "invalid instruction action", "ledger_conflict")
            if action == "complete":
                require(state["filled_quantity"] >= revision["terms"]["quantity_min"], "quantity target has not been met")
        self._instruction_event(tx, instruction, revision, action, now, reason)
        updated = tx.update("instruction", instruction_id, status=target, revision=instruction["revision"] + 1)
        return self._instruction_view(tx, updated, now)

    def _instruction_link(self, tx, run, details, effective_at, instruction_id=None, instruction_revision_id=None):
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
        require((instruction["run_id"], instruction["symbol"], instruction["side"]) ==
                (run["id"], details["symbol"], details["side"]), "trade does not match instruction run, security and side")
        return revision["id"]

    def _touch_instruction_progress(self, tx, revision_id, at):
        if revision_id is None:
            return
        revision = tx.get("instruction_revision", revision_id)
        instruction = tx.get("instruction", revision["instruction_id"])
        view = self._instruction_view(tx, instruction, at)
        changes = {"revision": instruction["revision"] + 1}
        if (view["status"] == "accepted" and view["filled_quantity"] >= view["revision_record"]["terms"]["quantity_max"]):
            changes["status"] = "completed"
            self._instruction_event(tx, instruction, view["revision_record"], "auto_complete", at)
        tx.update("instruction", instruction["id"], **changes)

    def _close_instructions(self, tx, run, at, cancel):
        pending = [fact for fact in tx.find("trade_fact", candidate_run_id=run["id"])
                   if fact["resolved_trade_id"] is None]
        require(not pending, "resolve pending trade facts before closing", "ledger_conflict")
        cancelled = []
        for row in tx.find("instruction", run_id=run["id"]):
            events = tx.find("instruction_event", instruction_id=row["id"])
            require(not any(event["recorded_at"] > at for event in events),
                    "close precedes an instruction event", "ledger_conflict")
            revision = self._current_instruction_revision(tx, row)
            if row["status"] not in OPEN or revision["terms"]["valid_until"] <= at:
                continue
            require(cancel, "close or explicitly cancel open instructions before closing", "ledger_conflict")
            self._instruction_event(tx, row, revision, "cancel", at, "run closed")
            tx.update("instruction", row["id"], status="cancelled", revision=row["revision"] + 1)
            cancelled.append(row["id"])
        return cancelled
