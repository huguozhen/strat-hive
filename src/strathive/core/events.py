"""Ordered business events: what changed in an instruction's life, readable by cursor and pushed to the instruction desk.

Each event is written in the transaction of the change it describes, so a rolled-back change leaves no event and
the ledger's single writer makes id order the commit order."""

from datetime import datetime

from .rules import SHANGHAI, require

# Events the instruction desk is told about by default: the ones which need the person to act or to stop acting.
PUSHED = frozenset({"instruction.submitted", "instruction.revised", "instruction.cancelled", "instruction.expiring",
                    "instruction.expired", "instruction.suspended", "instruction.resumed"})
NAMES = PUSHED | {"strategy.cash_flow", "instruction.rejected", "instruction.filled", "instruction.fill_changed", "instruction.completed",
                  "instruction.noted"}
TITLES = {"instruction.submitted": "新指令", "instruction.revised": "指令已修改", "instruction.cancelled": "指令已撤回",
          "instruction.expiring": "指令即将到期", "instruction.expired": "指令已到期",
          "instruction.suspended": "指令暂停执行", "instruction.resumed": "策略恢复，指令恢复有效",
          "instruction.rejected": "指令不执行", "instruction.filled": "指令有新成交",
          "instruction.fill_changed": "指令成交已更正", "instruction.completed": "指令已完结",
          "instruction.noted": "指令备注"}
ACT = "请引用回复回单或“不做 {id} + 原因”。"
STOP = "请勿再按此指令下单；已挂出的委托请自行撤单。"
FOOTERS = {"instruction.submitted": ACT, "instruction.revised": ACT, "instruction.resumed": ACT,
           "instruction.expiring": ACT, "instruction.cancelled": STOP, "instruction.suspended": STOP,
           "instruction.expired": STOP}
LIMIT = 500


def local(at):
    return datetime.fromisoformat(at).astimezone(SHANGHAI).strftime("%m-%d %H:%M")


def brief_reason(reason):
    """One Unicode character per position, independent of encoded byte length."""
    text = " ".join(reason.split())
    return text[:100] + ("…" if len(text) > 100 else "")


def card(name, summary, reason=""):
    """The fixed-format message the instruction desk shows as is: numbers come from the ledger, not from a paraphrase."""
    terms = summary["terms"]
    low, high = terms["quantity_min"], terms["quantity_max"]
    amount = str(high) if low == high else f"{low}–{high}"
    if terms["price_min"] and terms["price_max"]:
        price = f"价格 {terms['price_min']}–{terms['price_max']}"
    elif terms["price_max"]:
        price = f"价格 ≤ {terms['price_max']}"
    elif terms["price_min"]:
        price = f"价格 ≥ {terms['price_min']}"
    else:
        price = "不限价"
    side = "买入" if summary["side"] == "buy" else "卖出"
    urgent = "紧急 · " if terms.get("urgent") and name in ("instruction.submitted", "instruction.revised") else ""
    lines = [f"【{urgent}{TITLES[name]} #{summary['instruction_id']}】策略 {summary['strategy_id']} · {summary['strategy_name']}",
             "",
             f"{side} {summary['code']} · {summary['security_name']}",
             f"数量 {amount}  ｜  {price}",
             f"有效期 {local(terms['valid_from'])} 至 {local(terms['valid_until'])}"]
    if terms.get("trigger_condition"):
        lines.append("条件单（请在券商端手动设置）  " + terms["trigger_condition"])
    if terms.get("watch_id"):
        lines.append(f"盯盘预约 #{terms['watch_id']}")
    if summary["filled_quantity"] or name not in {"instruction.submitted", "instruction.revised"}:
        lines.append(f"已成交 {summary['filled_quantity']}，剩余 {summary['remaining_quantity']}")
    why = reason or summary["reason"]
    if why:
        brief = brief_reason(why)
        lines.append(f"{'原因' if reason else '依据'}  {brief}")
    if name in FOOTERS:
        lines.append("")
        lines.append(FOOTERS[name].format(id=summary["instruction_id"]))
    return "\n".join(lines)


def emit(tx, name, *, strategy_id, at, source, instruction_id=None, data=None):
    require(name in NAMES, f"unknown event {name}")
    return tx.add("event_log", name=name, strategy_id=strategy_id, instruction_id=instruction_id, occurred_at=at,
                  recorded_at=at, source=source, data=data or {})


def present(row):
    return {"id": row["id"], "name": row["name"], "strategy_id": row["strategy_id"], "instruction_id": row["instruction_id"],
            "occurred_at": row["occurred_at"], "source": row["source"], "data": row["data"]}


def envelope(event):
    """The webhook body: one event, its id stable across retries."""
    return {"schema_version": 2, "eventId": f"strathive-{event['id']}", "name": event["name"], "timestamp": event["occurred_at"],
            "cursor": event["id"], "data": {**event["data"], "source": event["source"], "strategy_id": event["strategy_id"],
                                            "instruction_id": event["instruction_id"]}}


def deliveries(tx, *, strategy_id=None, instruction_id=None, status=None):
    """Delivery records of events, newest last, with the event's name and instruction."""
    sql = ("SELECT d.subscriber, d.event_id, e.name, e.instruction_id, d.status, d.attempts, d.last_status, "
           "d.last_error, d.first_attempt_at, d.delivered_at FROM notification_delivery d "
           "JOIN event_log e ON e.id = d.event_id WHERE 1=1")
    params = []
    for column, value in (("e.strategy_id", strategy_id), ("e.instruction_id", instruction_id), ("d.status", status)):
        if value is not None:
            sql += f" AND {column} = ?"
            params.append(value)
    keys = ("subscriber", "event_id", "name", "instruction_id", "status", "attempts", "last_status", "last_error",
            "first_attempt_at", "delivered_at")
    return [dict(zip(keys, row)) for row in tx.connection.exec_driver_sql(sql + " ORDER BY d.id", tuple(params))]


def latest(tx):
    rows = tx.connection.exec_driver_sql("SELECT max(id) FROM event_log").scalar()
    return rows or 0


def read(tx, *, after=None, strategies=None, names=None, limit=100):
    """Events after a cursor. strategies: the strategy ids the reader may see, None for all. With no cursor the reader starts
    at the newest event, so a fresh reader is not handed history it never asked for."""
    require(isinstance(limit, int) and 0 < limit <= LIMIT, f"limit must be 1-{LIMIT}")
    require(names is None or (isinstance(names, list) and set(names) <= NAMES), "unknown event names")
    if after is None:
        return {"events": [], "next_after": latest(tx)}
    require(isinstance(after, int) and after >= 0, "after must be an event cursor")
    sql = "SELECT id FROM event_log WHERE id > ?"
    params = [after]
    if strategies is not None:
        if not strategies:
            return {"events": [], "next_after": latest(tx)}
        sql += f" AND strategy_id IN ({','.join('?' * len(strategies))})"
        params += sorted(strategies)
    if names:
        sql += f" AND name IN ({','.join('?' * len(names))})"
        params += names
    ids = [row[0] for row in tx.connection.exec_driver_sql(sql + " ORDER BY id LIMIT ?", (*params, limit + 1))]
    more = len(ids) > limit
    ids = ids[:limit]
    rows = tx.find("event_log", id=ids) if ids else []
    # A reader filtering by strategy or name still advances past events it cannot see.
    top = ids[-1] if more else max(ids[-1] if ids else after, latest(tx))
    return {"events": [present(row) for row in rows], "next_after": top, "more": more}
