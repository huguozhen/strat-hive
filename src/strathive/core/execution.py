"""Execution information shared by query, cards and the in-transaction stale action check."""

from datetime import datetime, timedelta
from .rules import SHANGHAI, timestamp, require
from .strategies import method_digest

ORDER_FIELDS = ("quantity_min", "quantity_max", "price_min", "price_max",
                "trigger_condition", "watch_id", "valid_from", "valid_until")


def execution(tx, view, revisions, now):
    rev = view["revision_record"]
    terms = rev["terms"]
    log = tx.find("event_log", instruction_id=view["id"],
                  name=["instruction.suspended", "instruction.resumed", "instruction.noted",
                        "instruction.expiring", "instruction.fill_changed", "instruction.filled"])
    reports = [e for e in log if e["occurred_at"] <= now]
    last = next((e for e in reversed(reports) if e["data"].get("broker")), None)
    broker = last["data"]["broker"] if last else None
    pending = broker and broker["status"] in ("working", "cancelling")
    boundary = last["id"] if last else 0
    changed = {k for r in revisions[1:] if r["number"] <= rev["number"] and
               (not last or r["number"] > last["data"]["revision"])
               for k in ORDER_FIELDS if revisions[r["number"] - 2]["terms"].get(k) != r["terms"].get(k)}
    paused = any(e["name"] == "instruction.suspended" and e["id"] > boundary for e in reports)
    moved = any(e["name"] in ("instruction.filled", "instruction.fill_changed")
                and e["id"] > boundary for e in reports)
    needs_check = bool(changed or paused or (pending and
                       (moved or not view["authorized"] or broker["outstanding"] > view["remaining_quantity"]
                        or broker["status"] == "cancelling")))
    rest = view["remaining_quantity"]
    if not view["authorized"] or not rest:
        capacity = 0
    elif needs_check or not broker:
        capacity = None
    else:
        capacity = rest - broker["outstanding"]
    # Notes and reminders don't invalidate a decision. A pause/resume or fill correction does.
    last_change = max((e["id"] for e in reports if e["name"] in (
        "instruction.suspended", "instruction.resumed", "instruction.filled", "instruction.fill_changed")), default=0)
    ref = method_digest([view["id"], rev["id"], view["status"], view["authorized"], view["filled_quantity"],
                         boundary, last_change])[:12]
    return dict(broker=broker, check_orders=needs_check, new_quantity_max=capacity, execution_ref=ref,
                changed_fields=sorted(changed),
                expiring=any(e["name"] == "instruction.expiring" and
                             e["data"].get("terms", {}).get("valid_until") == terms["valid_until"] for e in reports))


def check_execution(item, seen):
    require(seen == item["execution_ref"], "指令条款、成交或委托状态已变，请核对当前卡片。", "revision_conflict")


def today_open(app, tx, visible):
    now = app.now()
    start = datetime.fromisoformat(now).astimezone(SHANGHAI).replace(hour=0, minute=0, second=0, microsecond=0)
    end = timestamp((start + timedelta(days=1)).isoformat())
    rows = []
    for row in tx.find("instruction"):
        if visible is not None and row["strategy_id"] not in visible:
            continue
        if row["status"] not in ("pending", "executing", "suspended"):
            continue
        item = app._instruction_view(tx, row, now)
        rev = item["revision_record"]
        if item["status"] == "expired" or rev["terms"]["valid_from"] >= end:
            continue
        rows.append(dict({k: item[k] for k in ("id", "strategy_id", "strategy_name", "symbol", "security_name",
                                                "side", "status", "authorized", "filled_quantity", "remaining_quantity",
                                                "progress", "check_orders", "broker", "new_quantity_max", "execution_ref")},
                         terms=rev["terms"], version=rev["number"]))
    rows.sort(key=lambda i: (not i["terms"].get("urgent", False), i["terms"]["valid_until"], i["id"]))
    return dict(date=start.date().isoformat(), as_of=now, count=len(rows), instructions=rows)
