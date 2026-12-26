"""Actual versus estimated fees, reporting lag and manager-declared decision prices."""
from collections import defaultdict
from datetime import datetime
from decimal import Decimal

from strathive.core.rules import LedgerError, decimal, money, money_text, timestamp


def _lag(at, received):
    if not received or received < at:
        return None
    delta = datetime.fromisoformat(received) - datetime.fromisoformat(at)
    return delta.total_seconds()


def _reference(decision):
    items = [i for i in decision["payload"]["inputs"] if i["key"] == "reference_price"]
    if len(items) != 1:
        return None
    item, at = items[0], decision["occurred_at"]
    if (item["provenance"] not in ("declared", "signed") or item.get("scope") != decision["symbol"]
            or item.get("unit") != "CNY" or not item.get("observed_at")):
        return None
    try:
        if not timestamp(item["observed_at"]) <= item["available_at"] <= item["acquired_at"] <= at:
            return None
        decimal(str(item["value"]), "reference price", positive=True)
    except LedgerError:
        return None
    return item


def _prices(report, evidence, trades):
    research = report["research"]
    decisions = {(d["decision_id"], d["revision"]): d
                 for d in research["decisions"] + research["earlier_decisions"]}
    buckets = defaultdict(list)
    missing = []
    for link in evidence["items"]:
        key = link["decision_id"], link["target_revision"]
        number = link["trade_id"]
        # A later target is not evidence of the price used for an earlier instruction.
        if not link["prior_decision"] or link["revision"] != key[1] or not _reference(decisions[key]):
            missing.append(number)
        else:
            buckets[key].append(trades[number])
    results = []
    for key, rows in buckets.items():
        decision = decisions[key]
        ref = _reference(decision)
        side = decision["action"]
        qty = sum(t["quantity"] for t in rows)
        average = sum(Decimal(t["price"]) * t["quantity"] for t in rows) / qty
        bps = (average / Decimal(str(ref["value"])) - 1) * (10000 if side == "buy" else -10000)
        results.append(dict(decision_id=key[0], revision=key[1], symbol=decision["symbol"], side=side,
                            trade_ids=[t["id"] for t in rows], window_quantity=qty, reference=ref,
                            vwap=format(average, ".8f"), adverse_bps=format(bps, ".4f")))
    return dict(items=results, unknown_trade_ids=missing)


def fees(tx, report, trades, evidence):
    sid = report["strategy_id"]
    by_id = {t["id"]: t for t in trades}
    first = {}
    for fact in tx.find("trade_fact", resolved_trade_id=list(by_id)):
        key = fact["resolved_trade_id"]
        first[key] = min(first.get(key, fact["received_at"]), fact["received_at"])
    audits = defaultdict(list)
    for audit in tx.find("trade_audit", strategy_id=sid, trade_id=list(by_id)):
        audits[audit["trade_id"]].append(dict(id=audit["id"], recorded_at=audit["recorded_at"]))
    totals = dict(actual=0, estimated=0)
    items = []
    for fill in report["execution"]["fills"]:
        key = fill["id"]
        trade = by_id[key]
        sources, details = set(), {}
        for name, value in trade["fees"].items():
            source = "actual" if name in trade["overrides"] else "estimated"
            sources.add(source)
            totals[source] += money(value, name)
            details[name] = dict(source=source, amount=value,
                                 calculated=trade["calculated"].get(name))
        received = first.get(key)
        items.append(dict(trade_id=key, symbol=trade["symbol"], instruction_id=trade.get("instruction_id"),
                          source=next(iter(sources)) if len(sources) == 1 else "mixed",
                          details=details, total=trade["total_fees"], effective_at=fill["effective_at"],
                          recorded_at=fill["recorded_at"], received_at=received, corrections=audits[key],
                          receipt_seconds=_lag(fill["effective_at"], received),
                          booking_seconds=_lag(fill["effective_at"], fill["recorded_at"])))
    total = sum(totals.values())
    return dict(items=items, total=money_text(total), actual=money_text(totals["actual"]),
                estimated=money_text(totals["estimated"]),
                estimated_share=format(Decimal(totals["estimated"]) / total, ".8f") if total else None,
                prices=_prices(report, evidence, by_id))
