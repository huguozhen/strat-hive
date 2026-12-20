"""Human desk availability. Only these operations can append the two reserved activity kinds."""
from datetime import datetime, timedelta

from .rules import require, timestamp
from .strategies import version_at


def _record(tx, sid, now, source, kind, summary, evidence):
    strategy = tx.get("strategy", sid)
    require(strategy["status"] in {"active", "liquidating"}, "strategy is not running", "ledger_conflict")
    version = version_at(tx, strategy, now)
    return tx.add("strategy_activity", strategy_id=sid, kind=kind, source=source, summary=summary,
                  occurred_at=now, received_at=now, evidence=evidence, version_id=version["id"] if version else None)


def query(tx, sid, watch_id, now):
    request = tx.find("strategy_activity", strategy_id=sid, id=watch_id, kind="watch_request")
    require(request, "unknown watch request", "not_found")
    window = request[0]["evidence"]
    decision = next((row for row in tx.find("strategy_activity", strategy_id=sid, kind="watch_decision")
                     if row["evidence"]["watch_id"] == watch_id), None)
    status = decision["evidence"]["status"] if decision else "pending"
    if now >= window["end"] or (status == "pending" and now >= window["start"]):
        status = "expired"
    return dict(strategy_id=sid, watch_id=watch_id, reason=request[0]["summary"], status=status,
                requested_at=request[0]["received_at"], decided_at=decision["received_at"] if decision else None, **window)


def request(tx, sid, now, source, start, end, reason):
    start, end = timestamp(start), timestamp(end)
    require(start < end and reason.strip(), "watch requires a time window and a reason")
    require(datetime.fromisoformat(start) - datetime.fromisoformat(now) >= timedelta(hours=1),
            "request watch at least one hour in advance")
    long = datetime.fromisoformat(end) - datetime.fromisoformat(start) > timedelta(minutes=20)
    row = _record(tx, sid, now, source, "watch_request", reason,
                  dict(start=start, end=end, exceeds_suggested_duration=long))
    return query(tx, sid, row["id"], now)


def decide(tx, sid, now, source, watch_id, decision):
    window = query(tx, sid, watch_id, now)
    require(window["status"] == "pending", "watch is no longer pending", "ledger_conflict")
    require(decision in ("confirm", "decline"), "invalid watch decision")
    status = "confirmed" if decision == "confirm" else "declined"
    _record(tx, sid, now, source, "watch_decision", f"#{watch_id} {status}", dict(watch_id=watch_id, status=status))
    return query(tx, sid, watch_id, now)


def validate(tx, sid, terms, now, reason):
    if terms.get("urgent"):
        require(isinstance(reason, str) and reason.strip(), "urgent instruction needs a reason")
    if "watch_id" in terms:
        watch = query(tx, sid, terms["watch_id"], now)
        require(watch["status"] == "confirmed" and watch["start"] <= terms["valid_from"]
                and terms["valid_until"] <= watch["end"], "confirmed watch must cover instruction", "ledger_conflict")
