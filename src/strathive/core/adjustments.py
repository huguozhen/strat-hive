"""Receipted non-trade events and evidence awaiting steward review."""

from datetime import date

from .replay import holding_at, rebuild
from .requests import recoverable_write
from .rules import LedgerError, money, money_text, quantity, require, timestamp
from .strategies import check_revision


QUANTITY_KINDS = {"split", "bonus", "consolidation"}
CASH_KINDS = {"dividend", "tax", "fee", "income"}


def _text(value, name):
    require(isinstance(value, str) and value.strip() and len(value) <= 2048, f"invalid {name}")
    return value.strip()


def _date(day):
    try:
        return date.fromisoformat(day).isoformat()
    except (TypeError, ValueError) as exc:
        raise LedgerError("invalid_input", "expected YYYY-MM-DD") from exc


def _entitlement(tx, strategy, details, at, symbol, record_date, entitled_quantity, ex_date):
    """Bind a receipt to the opening event of the position held at the record-date close."""
    day = _date(record_date)
    record_at = timestamp(day + "T15:00:00")
    sid = strategy["id"]
    require(strategy["started_at"] <= record_at < at, "record date must precede posting within the strategy")
    if ex_date is not None:
        ex_date = _date(ex_date)
        require(ex_date >= day, "ex date precedes record date")
    count = quantity(entitled_quantity)

    details["cycle_start"], details["entitled_quantity"] = holding_at(tx, strategy["account_id"], sid, symbol, record_at)
    require(details["entitled_quantity"] == count and details["cycle_start"],
            "entitled quantity does not match record-date holdings", "ledger_conflict")
    details.update(symbol=symbol, record_at=record_at, record_date=day, ex_date=ex_date)


def present(event):
    return dict(event_id=event["id"], account_id=event["account_id"], strategy_id=event["strategy_id"],
                effective_at=event["effective_at"], cash_delta=money_text(event["amount"]), **event["details"])


def issue_history(tx, account_id, known_at, strategy_id=None):
    """A resolution is visible only once the steward has recorded it."""
    resolutions = {r["issue_id"]: r for r in tx.range("ledger_issue_resolution", "recorded_at", None,
                                                      known_at, account_id=account_id)}
    return [{**row, "resolution": resolutions.get(row["id"])} for row in
            tx.range("ledger_issue", "recorded_at", None, known_at, account_id=account_id)
            if strategy_id is None or row["strategy_id"] in (None, strategy_id)]


class Adjustments:
    def record_adjustment(self, strategy_id, kind, effective_at, source, reference, expected_revision, *,
                          amount=None, security=None, record_date=None, ex_date=None, entitled_quantity=None,
                          changed_quantity=None, dividend_id=None, request_id=None):
        inputs = dict(strategy_id=strategy_id, kind=kind, effective_at=effective_at, source=source,
                      reference=reference, expected_revision=expected_revision, amount=amount, security=security,
                      record_date=record_date, ex_date=ex_date, entitled_quantity=entitled_quantity,
                      changed_quantity=changed_quantity, dividend_id=dividend_id)
        return recoverable_write(self.store, "adjustment.record", self._record_adjustment, request_id, **inputs)

    def _record_adjustment(self, tx, strategy_id, kind, effective_at, source, reference, expected_revision,
                           amount, security, record_date, ex_date, entitled_quantity, changed_quantity, dividend_id):
        strategy = tx.get("strategy", strategy_id)
        require(strategy["account_id"] is not None, "strategy has no assets", "ledger_conflict")
        account = tx.get("account", strategy["account_id"])
        at = self._trade_time(account, strategy, effective_at)
        require(at <= self.now(), "future receipt")
        require(kind in CASH_KINDS | QUANTITY_KINDS, "unsupported adjustment")
        details = dict(kind=kind, source=_text(source, "source"), reference=_text(reference, "reference"),
                       symbol=None, record_date=None, ex_date=None, record_at=None, entitled_quantity=None,
                       quantity_delta=0, cycle_start=None, dividend_id=None)
        cash = 0
        if kind in QUANTITY_KINDS:
            require(amount is None, "quantity changes are not cash flows")
            count = quantity(changed_quantity)
            details["quantity_delta"] = -count if kind == "consolidation" else count
        else:
            require(changed_quantity is None, "cash adjustments do not change holdings")
            cash = money(amount, "amount", positive=True)
            if kind in {"tax", "fee"}:
                cash = -cash

        if kind in QUANTITY_KINDS | {"dividend"}:
            symbol = self._instrument(tx, security)["symbol"]
            _entitlement(tx, strategy, details, at, symbol, record_date, entitled_quantity, ex_date)
        else:
            require(all(v is None for v in (security, record_date, ex_date, entitled_quantity)),
                    "omit entitlement fields for tax or independent cash")
        if kind == "tax":
            require(type(dividend_id) is int, "the original dividend event is required")
            matches = tx.find("ledger_event", id=dividend_id, strategy_id=strategy_id, kind="adjustment")
            require(matches and matches[0]["details"]["kind"] == "dividend" and matches[0]["effective_at"] <= at,
                    "expected a prior dividend on this strategy", "ledger_conflict")
            details.update({k: matches[0]["details"][k] for k in
                            ("symbol", "record_at", "record_date", "ex_date", "entitled_quantity", "cycle_start")})
            details["dividend_id"] = dividend_id
        else:
            require(dividend_id is None, "dividend_id applies to tax only")

        # The same statement line may not post twice, even across different request IDs or strategies.
        def same_receipt(row):
            return all(row["details"][k] == details[k] for k in ("source", "reference"))
        for row in tx.find("ledger_event", account_id=account["id"], kind="adjustment"):
            if same_receipt(row):
                require(row["strategy_id"] == strategy_id and row["effective_at"] == at and row["amount"] == cash
                        and all(row["details"][k] == v for k, v in details.items()),
                        "receipt has different content", "request_conflict")
                return present(row)
        require(not any(same_receipt(r["previous"]) for r in tx.find("adjustment_void", account_id=account["id"])),
                "voided reference; use the new receipt line", "request_conflict")
        check_revision(strategy, expected_revision)
        event = self._event(tx, account["id"], "adjustment", at, cash, strategy_id, details)
        self._apply_adjustment(tx, strategy)
        return present(event)

    def _apply_adjustment(self, tx, strategy):
        aid = strategy["account_id"]
        tx.update("strategy", strategy["id"], revision=strategy["revision"] + 1)
        self._touch_account(tx, aid)
        rebuild(tx, aid)
        self._after_fill_change(tx, aid, strategy["id"])

    def void_adjustment(self, strategy_id, event_id, expected_revision, reason, *, request_id=None):
        return recoverable_write(self.store, "adjustment.void", self._void_adjustment, request_id,
                                 strategy_id=strategy_id, event_id=event_id,
                                 expected_revision=expected_revision, reason=reason)

    def _void_adjustment(self, tx, strategy_id, event_id, expected_revision, reason):
        strategy = tx.get("strategy", strategy_id)
        check_revision(strategy, expected_revision)
        reason = _text(reason, "reason")
        rows = tx.find("ledger_event", kind="adjustment", strategy_id=strategy_id)
        previous = next((r for r in rows if r["id"] == event_id), None)
        require(previous, "no such adjustment on this strategy", "not_found")
        require(not any(r["details"]["dividend_id"] == event_id for r in rows),
                "review linked tax charges first", "ledger_conflict")
        tx.add("adjustment_void", event_id=event_id, account_id=strategy["account_id"], strategy_id=strategy_id,
               actor=self.actor, recorded_at=self.now(), reason=reason, previous=previous)
        tx.remove("ledger_event", event_id)
        self._apply_adjustment(tx, strategy)
        return {"strategy_id": strategy_id, "event_id": event_id, "voided": True}

    def _record_issue(self, tx, account_id, strategy_id, kind, source, reference, occurred_at, reason,
                      evidence, symbol=None, is_lead=False, supersedes_id=None):
        account = tx.get("account", account_id)
        if strategy_id is not None:
            require(tx.get("strategy", strategy_id)["account_id"] == account_id, "strategy/account mismatch")
        at, now = timestamp(occurred_at), self.now()
        require(account["opened_at"] <= at <= now, "invalid issue time")
        require(kind in {"correction", "entitlement", "reconciliation", "unassigned", "other"}, "invalid issue kind")
        if symbol:
            symbol = self._instrument(tx, symbol)["symbol"]
        args = dict(account_id=account_id, actor=self.actor, source=_text(source, "source"),
                    reference=_text(reference, "reference"))
        previous = tx.find("ledger_issue", **args)
        args.update(strategy_id=strategy_id, kind=kind, occurred_at=at, symbol=symbol, is_lead=int(is_lead),
                    reason=_text(reason, "reason"), evidence=_text(evidence, "evidence"), supersedes_id=supersedes_id)
        if previous:
            require(all(previous[0][k] == v for k, v in args.items()), "reference conflict", "request_conflict")
            return previous[0]
        if supersedes_id is not None:
            self._resolve_issue(tx, account_id, supersedes_id, "superseded", evidence)
        return tx.add("ledger_issue", **args, recorded_at=now)

    def _resolve_issue(self, tx, account_id, issue_id, outcome, evidence):
        require(tx.find("ledger_issue", id=issue_id, account_id=account_id), "no such issue", "not_found")
        require(not tx.find("ledger_issue_resolution", issue_id=issue_id),
                "already resolved", "revision_conflict")
        require(outcome in {"verified", "withdrawn", "superseded"}, "invalid outcome")
        return tx.add("ledger_issue_resolution", account_id=account_id, issue_id=issue_id, outcome=outcome,
                      actor=self.actor, recorded_at=self.now(), evidence=_text(evidence, "evidence"))
