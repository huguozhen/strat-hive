"""Strategy-owned concentration and quote outage example. Requires an explicit --live switch."""
import argparse
from datetime import datetime, timedelta
from decimal import Decimal
import fcntl
import json
import os
from pathlib import Path

import watch
from watch_example import SHANGHAI, flush, local, save, session, signal


def evaluate(state, assets, rows, now, limit):
    held = {p["symbol"]: p["quantity"] for p in assets["positions"] if p["quantity"] > 0}
    state["checked_at"] = now.isoformat()
    state["holdings"] = sorted(held)
    values = {}
    for row in rows:
        book = row.get("snapshot") or {}
        symbol = book.get("symbol")
        if (row.get("availability") == "current" and symbol in held and book.get("last") is not None
                and book.get("as_of") and 0 <= (now - local(book["as_of"])).total_seconds() <= 10):
            values[symbol] = Decimal(book["last"]) * held[symbol]
    events = []
    state["missing"] = sorted(held.keys() - values.keys())
    state["over"] = sorted(set(state.get("over", [])) & held.keys())
    if state["missing"]:
        state["status"] = "unknown"
        since = state.setdefault("missing_since", now.isoformat())
        if not state.get("reported") and now - local(since) >= timedelta(minutes=1):
            text = (f"行情不完整，暂时无法核实集中度。缺口从 {since} 开始，"
                    f"请核对以下标的的行情。\n{', '.join(state['missing'][:10])}")
            events.append(signal("coverage-" + since, now, text, direct=True, analyze=False, purpose="risk"))
            state["reported"] = True
        return events
    if state.pop("reported", False):
        text = f"持仓估值已无行情缺口。自 {state['missing_since']} 至本次检查区间内的集中度无法确认。"
        events.append(signal("restored-" + state["missing_since"], now, text, direct=True, analyze=False,
                             purpose="risk"))
    state.pop("missing_since", None)
    total = sum(values.values(), Decimal(assets["cash"]))
    if total <= 0:
        state["status"] = "unknown" if held else "empty"
        return events
    over = {s for s in values if values[s] > total * limit}
    for symbol in sorted(over - set(state["over"])):
        text = (f"单一持仓占比超过约定上限 {limit:.2%}，请复核集中度风险。"
                "占比按策略账面现金和最新持仓市值估算。\n"
                f"{symbol} 占比约 {values[symbol]/total:.2%}。")
        events.append(signal(f"weight-{symbol}-{now.isoformat()}", now, text, direct=True, analyze=True,
                             purpose="risk"))
    state.update(status="current", over=sorted(over), last_good_at=now.isoformat())
    return events


def scan(path, limit):
    now = datetime.now(SHANGHAI)
    state = json.loads(path.read_text()) if path.exists() else {}
    state["status"] = session(state, now)
    if state["status"] != "open":
        save(path, state)
        return state
    detail = watch.read("strategy_query", strategy_id=int(os.environ["STRATHIVE_STRATEGY_ID"]))
    if detail["identity"]["status"] not in ("active", "paused", "liquidating"):
        state["status"] = "inactive"
        save(path, state)
        return state
    flush(state, path)
    symbols = [p["symbol"] for p in detail["assets"]["positions"]]
    try:
        rows = watch.read("market_snapshot", securities=symbols)["results"] if symbols else []
    except (RuntimeError, OSError):
        rows = []
    state["pending"] += evaluate(state, detail["assets"], rows, datetime.now(SHANGHAI), limit)
    save(path, state)
    flush(state, path)
    return state


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=Decimal, required=True)
    parser.add_argument("--live", action="store_true", required=True)
    args = parser.parse_args()
    if not args.limit.is_finite() or not 0 < args.limit <= 1:
        parser.error("supply a ratio in (0,1]")
    path = Path("strategy/watch-risk.json")
    path.parent.mkdir(mode=0o700, exist_ok=True)
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        print(json.dumps(scan(path, args.limit), ensure_ascii=False))
