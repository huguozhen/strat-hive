"""Booked fees by source and the independent receipt and booking clocks."""
from collections import defaultdict
from datetime import datetime
from decimal import Decimal

from strathive.core.rules import money, money_text


def _lag(at, received):
    if not received or received < at:
        return None
    delta = datetime.fromisoformat(received) - datetime.fromisoformat(at)
    return delta.total_seconds()


def fees(tx, sid, trades, recorded):
    ids = [t["id"] for t in trades]
    first = {}
    for fact in tx.find("trade_fact", resolved_trade_id=ids):
        key = fact["resolved_trade_id"]
        first[key] = min(first.get(key, fact["received_at"]), fact["received_at"])
    audits = defaultdict(list)
    for audit in tx.find("trade_audit", strategy_id=sid, trade_id=ids):
        audits[audit["trade_id"]].append(dict(id=audit["id"], recorded_at=audit["recorded_at"]))
    totals = dict(actual=0, estimated=0)
    groups = {"symbol": {}, "instruction_id": {}}
    items = []
    for trade in trades:
        key = trade["id"]
        sources, details = set(), {}
        buckets = [group.setdefault(trade.get(k), dict(actual=0, estimated=0)) for k, group in groups.items()]
        for name, value in trade["fees"].items():
            source = "actual" if name in trade["overrides"] else "estimated"
            sources.add(source)
            cents = money(value, name)
            for bucket in [totals, *buckets]:
                bucket[source] += cents
            details[name] = dict(source=source, amount=value,
                                 calculated=trade["calculated"].get(name))
        received = first.get(key)
        items.append(dict(trade_id=key, symbol=trade["symbol"], instruction_id=trade.get("instruction_id"),
                          source=next(iter(sources)) if len(sources) == 1 else "mixed",
                          details=details, total=trade["total_fees"], effective_at=trade["effective_at"],
                          recorded_at=recorded.get(key), received_at=received, corrections=audits[key],
                          receipt_seconds=_lag(trade["effective_at"], received),
                          booking_seconds=_lag(trade["effective_at"], recorded.get(key))))
    total = sum(totals.values())

    def grouped(field):
        return [{field: k, "total": money_text(sum(v.values())), "actual": money_text(v["actual"]),
                 "estimated": money_text(v["estimated"])} for k, v in groups[field].items()]

    return dict(items=items, by_security=grouped("symbol"), by_instruction=grouped("instruction_id"),
                total=money_text(total), actual=money_text(totals["actual"]),
                estimated=money_text(totals["estimated"]),
                estimated_share=format(Decimal(totals["estimated"]) / total, ".8f") if total else None)
