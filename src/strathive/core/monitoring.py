"""Recorded activity and broker snapshots, with on-demand assessments."""

from datetime import datetime, timedelta, time, date

from . import events
from .adjustments import issue_history
from .replay import snapshot_at
from .requests import recoverable_write
from .rules import SHANGHAI, LedgerError, decimal, quantity, require, timestamp
from .strategies import state_at, version_at

KINDS = {"confirmation", "no_signal", "decision", "pre_trade_review", "started", "finished", "failed", "execution_resolved", "heartbeat"}
EXECUTION_KINDS = {"started", "finished", "failed", "execution_resolved"}
KEYS = {"mode", "interval_seconds", "grace_seconds", "timeout_seconds", "reconciliation_seconds", "next_expected_at", "max_position_weight"}


def offset(at, seconds):
    return timestamp((datetime.fromisoformat(at) + timedelta(seconds=seconds)).isoformat())


def issue(code, **details):
    return {"code": code, **details}


def policy_at(tx, strategy_id, as_of):
    rows = tx.find("strategy_monitoring_policy", strategy_id=strategy_id)
    return next((row for row in reversed(rows) if row["configured_at"] <= as_of), None)


class MonitoringUseCases:
    def configure_monitoring(self, strategy_id, configuration, *, expected_revision=None, request_id=None):
        return recoverable_write(self.store, "strategy.monitoring.configure", self._configure_monitoring, request_id,
                                 strategy_id=strategy_id, configuration=configuration, expected_revision=expected_revision)

    def _configure_monitoring(self, tx, strategy_id, configuration, expected_revision):
        strategy = tx.get("strategy", strategy_id)
        require(strategy["status"] != "closed", "closed strategy cannot change monitoring", "ledger_conflict")
        require(isinstance(configuration, dict) and configuration.keys() <= KEYS, "invalid monitoring policy")
        config = dict(configuration)
        mode = config.setdefault("mode", "off")
        require(mode in {"off", "manual", "external"}, "monitoring mode must be off, manual or external")
        for key in ("interval_seconds", "grace_seconds", "timeout_seconds", "reconciliation_seconds"):
            if key in config:
                config[key] = quantity(config[key], positive=key != "grace_seconds")
                require(config[key] < 10**9, f"{key} out of range")
        if "max_position_weight" in config:
            limit = decimal(config["max_position_weight"], "max_position_weight", positive=True)
            require(limit <= 1, "max_position_weight must be at most 1")
            config["max_position_weight"] = str(limit)
        if "next_expected_at" in config:
            config["next_expected_at"] = timestamp(config["next_expected_at"])
        now = self.now()
        previous = policy_at(tx, strategy_id, now)
        revision = previous["revision"] if previous else 0
        if expected_revision is not None:
            require(expected_revision == revision, f"policy changed (current revision {revision})", "revision_conflict")
        return tx.add("strategy_monitoring_policy", strategy_id=strategy_id, configuration=config, configured_at=now, revision=revision + 1)

    def add_activity(self, strategy_id, kind, *, source="human", occurred_at=None, summary="", evidence=None,
                     execution_id=None, external_event_id=None, request_id=None):
        return recoverable_write(self.store, "strategy.activity.add", self._add_activity, request_id, strategy_id=strategy_id, kind=kind,
                                 source=source, occurred_at=occurred_at, summary=summary, evidence=evidence,
                                 execution_id=execution_id, external_event_id=external_event_id)

    def _add_activity(self, tx, strategy_id, kind, source, occurred_at, summary, evidence, execution_id, external_event_id):
        strategy = tx.get("strategy", strategy_id)
        require(kind in KINDS and isinstance(source, str) and source.strip(), "invalid activity kind or source")
        require(isinstance(summary, str) and (evidence is None or isinstance(evidence, dict)), "invalid activity summary or evidence")
        for value in (execution_id, external_event_id):
            require(value is None or (isinstance(value, str) and bool(value.strip())), "external IDs must be nonempty text")
        require(kind not in EXECUTION_KINDS or execution_id, "execution activity requires execution ID")
        now = self.now()
        values = dict(strategy_id=strategy_id, kind=kind, source=source, summary=summary, evidence=evidence or {},
                      execution_id=execution_id, external_event_id=external_event_id)
        if external_event_id is not None:
            rows = tx.find("strategy_activity", strategy_id=strategy_id, source=source, external_event_id=external_event_id)
            if rows:
                require(all(rows[0][k] == v for k, v in values.items()) and
                        (occurred_at is None or timestamp(occurred_at) == rows[0]["occurred_at"]),
                        "external event ID has different content", "request_conflict")
                return rows[0]
        at = timestamp(occurred_at) if occurred_at is not None else now
        require(at <= now, "activity cannot be in the future")
        if kind in {"decision", "pre_trade_review"}:
            require(state_at(tx, strategy, at) not in {"paused", "closed"},
                    "no new decisions or plans while inactive", "ledger_conflict")
        require(strategy["closed_at"] is None or at < strategy["closed_at"], "activity occurred after closing", "ledger_conflict")
        require(strategy["started_at"] is None or at >= strategy["started_at"], "activity precedes strategy start", "ledger_conflict")
        version = version_at(tx, strategy, at)
        return tx.add("strategy_activity", **values, occurred_at=at, received_at=now, version_id=version["id"] if version else None)

    def activities(self, strategy_id):
        with self.store.transaction() as tx:
            tx.get("strategy", strategy_id)
            return sorted(tx.find("strategy_activity", strategy_id=strategy_id), key=lambda row: (row["occurred_at"], row["id"]))

    def record_reconciliation(self, account_id, cash, positions, *, snapshot_at, source, cost_basis=None, request_id=None):
        return recoverable_write(self.store, "reconciliation.record", self._record_reconciliation, request_id,
                                 account_id=account_id, cash=cash, positions=positions, at=snapshot_at, source=source,
                                 cost_basis=cost_basis)

    def _record_reconciliation(self, tx, account_id, cash, positions, at, source, cost_basis):
        account = tx.get("account", account_id)
        at, now = timestamp(at), self.now()
        require(at <= now, "broker snapshot cannot be in the future")
        require(isinstance(source, str) and source.strip(), "broker snapshot source is required")
        current = snapshot_at(tx, account_id, at)
        require(isinstance(positions, (list, tuple)), "positions must be an array")
        normalized = [{**p, "security": self._instrument(tx, p["security"])["symbol"]} for p in positions]
        comparison = self._compare_reconciliation(tx, account_id, current, cash, normalized, cost_basis, normalized=True)
        return tx.add("reconciliation", account_id=account_id, snapshot_at=at, recorded_at=now,
                      source=source, ledger_revision=account["ledger_revision"],
                      snapshot={"cash": cash, "positions": positions, "cost_basis": cost_basis, "normalized": normalized},
                      result={**comparison, "comparison_version": 1})

    def reconciliations(self, account_id=None, *, reconciliation_id=None):
        with self.store.transaction() as tx:
            if reconciliation_id is not None:
                return tx.get("reconciliation", reconciliation_id)
            return tx.find("reconciliation", **({"account_id": account_id} if account_id is not None else {}))

    def _health(self, tx, strategy, as_of, config, policy):
        mode = config.get("mode", "off")
        business = state_at(tx, strategy, as_of)
        if not config or mode == "off":
            return {"status": "not_configured"}, []
        states = [e for e in tx.find("strategy_state_event", strategy_id=strategy["id"]) if e["effective_at"] <= as_of]
        resumed = max((e["effective_at"] for e in states if e["status"] == "active"), default=strategy["started_at"])
        rows = sorted((a for a in tx.find("strategy_activity", strategy_id=strategy["id"]) if a["occurred_at"] <= as_of),
                      key=lambda row: (row["occurred_at"], row["id"]))
        problems = []
        executions = {}
        for row in rows:
            if row["kind"] in EXECUTION_KINDS:
                executions[(row["source"], row["execution_id"])] = row
        for row in executions.values():
            if row["kind"] == "failed":
                problems.append(issue("execution_failed", activity_id=row["id"]))
            elif row["kind"] == "started" and business == "active" and config.get("timeout_seconds") and (
                    resumed is None or resumed <= row["occurred_at"]):
                deadline = offset(row["occurred_at"], config["timeout_seconds"])
                if as_of >= deadline:
                    problems.append(issue("execution_timeout", activity_id=row["id"], deadline=deadline))
        if business != "active":
            return {"status": "suspended", "policy": policy}, problems
        since = max(resumed or policy["configured_at"], policy["configured_at"])
        kinds = {"confirmation"} if mode == "manual" else {"decision", "no_signal", "finished", "heartbeat"}
        last = next((row for row in reversed(rows) if row["occurred_at"] >= since and row["kind"] in kinds), None)
        deadline = config.get("next_expected_at")
        if last is not None and deadline is not None and last["occurred_at"] >= deadline:
            deadline = None
        if deadline is None and config.get("interval_seconds"):
            deadline = offset(last["occurred_at"] if last else since, config["interval_seconds"])
        if deadline is not None:
            deadline = offset(deadline, config.get("grace_seconds", 0))
        if deadline is not None and as_of >= deadline:
            problems.append(issue("activity_overdue", deadline=deadline))
        codes = {item["code"] for item in problems}
        health = ("failed" if "execution_failed" in codes else
                  "overdue" if codes & {"execution_timeout", "activity_overdue"} else
                  "healthy" if last is not None else "unknown")
        return {"status": health, "last_activity": last, "deadline": deadline, "policy": policy}, problems

    def _trust(self, tx, account, as_of, max_age=None, *, known_at=None, strategy_id=None):
        """Keep legacy one-clock reports stable. Recheck the original broker cutoff for archive queries."""
        return self._trust_reader(tx, account, as_of, known_at)(as_of, max_age, strategy_id=strategy_id)

    def _trust_reader(self, tx, account, through, known_at):
        """Read one account's evidence once per transaction, then evaluate multiple strategy cutoffs."""
        aid = account["id"]
        known = known_at or through
        rows = [r for r in tx.range("reconciliation", "snapshot_at", None, through, account_id=aid)
                if r["recorded_at"] <= known]
        rechecked = {}
        links = {}
        if known_at is not None:
            for link in tx.find("trade_fact_link", account_id=aid):
                # A first unlink without a prior link denotes a pre-migration assignment.
                links.setdefault(link["fact_id"], link["trade_id"] is None)
                if link["recorded_at"] <= known:
                    links[link["fact_id"]] = link["trade_id"] is not None
        unresolved = [f for f in tx.range("trade_fact", "occurred_at", None, through, account_id=aid)
                      if f["received_at"] <= known and not links.get(f["id"], f["resolved_trade_id"] is not None)]
        open_issues = [item for item in issue_history(tx, aid, known) if not item["is_lead"] and not item["resolution"]]

        def at(as_of, max_age=None, *, strategy_id=None):
            require(as_of <= through, "trust cutoff outside the selected history")
            latest = next((r for r in reversed(rows) if r["snapshot_at"] <= as_of), None)
            revised = bool(latest and latest["ledger_revision"] != account["ledger_revision"])
            if revised and known_at is not None:
                if latest["id"] not in rechecked:
                    rechecked[latest["id"]] = self._recheck(tx, aid, latest, known)
                latest = rechecked[latest["id"]]
                revised = bool(latest.get("recheck_unavailable"))
            facts = [f["id"] for f in unresolved if f["occurred_at"] <= as_of]
            pending = [item["id"] for item in open_issues if item["occurred_at"] <= as_of
                       and (strategy_id is None or item["strategy_id"] in (None, strategy_id))]
            return self._trust_result(latest, revised, facts, pending, as_of, max_age)
        return at

    def _recheck(self, tx, aid, latest, known):
        broker = latest["snapshot"]
        current = snapshot_at(tx, aid, latest["snapshot_at"], known_at=known)
        try:
            compared = self._compare_reconciliation(tx, aid, current, broker["cash"],
                broker.get("normalized", broker["positions"]), broker["cost_basis"],
                normalized="normalized" in broker)
            return {**latest, "result": {**compared, "comparison_version": 1}}
        except LedgerError:
            # Older snapshots can contain an ambiguous or removed security name.
            return {**latest, "recheck_unavailable": True}

    @staticmethod
    def _trust_result(latest, revised, facts, pending, as_of, max_age):
        issues = []
        stale = bool(latest and (revised or
                     (max_age is not None and as_of >= offset(latest["snapshot_at"], max_age))))
        different = bool(latest and (latest["result"]["differences"] or latest.get("recheck_unavailable")))
        if stale:
            issues.append(issue("reconciliation_stale", reconciliation_id=latest["id"]))
        if different:
            issues.append(issue("reconciliation_difference", reconciliation_id=latest["id"]))
        for fact in facts:
            issues.append(issue("pending_trade_fact", fact_id=fact))
        if pending:
            issues.append(issue("pending_ledger_issue"))
        status = ("pending_facts" if facts else "pending_issues" if pending else "different" if different else
                  "stale" if stale else "current" if latest and max_age is not None else "unknown")
        return {"status": status, "latest": latest, "stale": stale, "different": different,
                "pending_facts": facts, "pending_issues": pending, "scope": "account"}, issues

    def _assess(self, tx, strategy, at):
        if strategy["account_id"] is None:
            return {"strategy_id": strategy["id"], "account_id": None, "as_of": at, "business_status": "draft",
                    "monitoring_policy": policy_at(tx, strategy["id"], at), "execution_health": None,
                    "ledger_trust": None, "issues": []}
        account = tx.get("account", strategy["account_id"])
        policy = policy_at(tx, strategy["id"], at)
        config = policy["configuration"] if policy else {}
        health, activity_issues = self._health(tx, strategy, at, config, policy)
        trust, ledger_issues = self._trust(tx, account, at, config.get("reconciliation_seconds"),
                                           strategy_id=strategy["id"])
        instruction_issues = []
        sent = events.deliveries(tx, strategy_id=strategy["id"])
        for row in tx.find("instruction", strategy_id=strategy["id"]):
            if row["created_at"] > at:
                continue
            view = self._instruction_view(tx, row, at)
            if view["status"] == "pending":
                told = [d["status"] for d in sent if d["instruction_id"] == row["id"]
                        and d["name"] == "instruction.submitted"]
                instruction_issues.append(issue("instruction_pending", instruction_id=row["id"],
                                                delivery=told[-1] if told else "none"))
            elif view["status"] == "suspended":
                instruction_issues.append(issue("instruction_suspended", instruction_id=row["id"]))
            elif view["status"] == "expired" and view["progress"] in {"none", "partial"}:
                instruction_issues.append(issue("instruction_expired_unfilled", instruction_id=row["id"]))
            if view["completion_needs_review"]:
                instruction_issues.append(issue("instruction_completion_needs_review", instruction_id=row["id"]))
            for fill in view["fills"]:
                for deviation in fill["deviations"]:
                    instruction_issues.append(issue(deviation, instruction_id=row["id"], trade_id=fill["trade_id"]))
        for item in sent:
            if item["status"] == "failed" and item["first_attempt_at"] <= at:
                instruction_issues.append(issue("notification_failed", instruction_id=item["instruction_id"],
                                                event_id=item["event_id"], event=item["name"],
                                                subscriber=item["subscriber"], error=item["last_error"]))
        issues = activity_issues + ledger_issues + instruction_issues
        return {"strategy_id": strategy["id"], "account_id": account["id"], "as_of": at, "monitoring_policy": policy,
                "business_status": state_at(tx, strategy, at) or (strategy["status"] if at >= self.now() else "unknown"),
                "execution_health": health, "ledger_trust": trust, "issues": self._format_issues(issues, strategy, account, at)}

    @staticmethod
    def _format_issues(issues, strategy, account, at):
        urgent = {"pending_trade_fact", "reconciliation_difference", "execution_failed", "notification_failed"}
        keys = ("activity_id", "reconciliation_id", "fact_id", "instruction_id", "trade_id", "event_id", "symbol")
        return [{**item, "key": ":".join([str(strategy["id"]), item["code"]] +
                                        [str(item[k]) for k in keys if k in item]),
                 "severity": "high" if item["code"] in urgent else "attention",
                 "as_of": at, "strategy_id": strategy["id"], "account_id": account["id"]} for item in issues]

    def assess_strategy(self, strategy_id, as_of=None):
        at = timestamp(as_of) if as_of is not None else self.now()
        with self.store.transaction() as tx:
            return self._assess(tx, tx.get("strategy", strategy_id), at)

    def daily_report(self, day):
        day = date.fromisoformat(day)
        start = timestamp(datetime.combine(day, time.min, SHANGHAI).isoformat())
        bound = timestamp(datetime.combine(day, time.max, SHANGHAI).isoformat())
        now = self.now()
        require(start <= now, "report date is in the future")
        at = min(bound, now)
        with self.store.transaction() as tx:
            strategies = [strategy for strategy in tx.find("strategy") if strategy["started_at"] and strategy["started_at"] <= at]
            accounts = [account for account in tx.find("account") if account["opened_at"] <= at]
            current = {a["id"]: snapshot_at(tx, a["id"], at) for a in accounts}
            return {"date": day.isoformat(), "as_of": at,
                    "accounts": [{"account_id": a["id"], "cash": current[a["id"]]["cash"],
                                  "positions": current[a["id"]]["positions"]} for a in accounts],
                    "strategies": [{**self._assess(tx, strategy, at), "assets": current[strategy["account_id"]]["strategies"][str(strategy["id"])],
                              "valuation": "see strategy performance",
                              "activities": [a for a in tx.find("strategy_activity", strategy_id=strategy["id"])
                                             if start <= a["occurred_at"] <= at]}
                             for strategy in strategies]}
