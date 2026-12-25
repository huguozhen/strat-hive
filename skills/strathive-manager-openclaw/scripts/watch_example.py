"""One scheduled check for an illustrative strategy. Without --live the sample is offline."""
import argparse
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import fcntl
import json
import os
from pathlib import Path
import re
import tempfile

import watch

SHANGHAI = timezone(timedelta(hours=8))
FIVE = timedelta(minutes=5)


def local(value):
    at = datetime.fromisoformat(value)
    if at.tzinfo is None:
        raise ValueError("time zone required")
    return at.astimezone(SHANGHAI)


def session(state, now, *, final_bar=False):
    hour = now.strftime("%H:%M")
    morning, afternoon = ("11:31", "15:01") if final_bar else ("11:30", "15:00")
    if not ("09:30" <= hour < morning or "13:00" <= hour < afternoon):
        return "out_of_session"
    day = now.date().isoformat()
    if day != state.get("trading_day"):
        if day not in watch.read("market_calendar", start=day, end=day):
            return "closed"
        state["trading_day"] = day
    return "open"


def signal(key, at, text, *, direct, analyze, purpose="opportunity"):
    item = dict(event_id=key, observed_at=at.isoformat(), expires_at=(at + FIVE).isoformat(),
                fact=text, purpose=purpose)
    if direct:
        item["notify"] = text
    if analyze:
        item["wake"] = "核实来源和原判断是否受影响，先只记录分析。"
    return item


def price(state, row, now, symbol, limit, *, crossing=False, analyze=False):
    frame = row.get("snapshot") or {}
    valid = (row.get("availability") == "current" and frame.get("symbol") == symbol
             and frame.get("last") is not None and frame.get("as_of"))
    if not valid or not 0 <= (now - local(frame["as_of"])).total_seconds() <= 10:
        state.pop("previous", None)
        state["price_status"] = "unavailable"
        return []
    at = local(frame["as_of"])
    value = Decimal(frame["last"])
    state["price_status"] = "current"
    if state.get("observed_at") and local(state["observed_at"]) >= at:
        return []
    day = at.date().isoformat()
    previous = state.get("previous")
    if (not state.get("observed_at") or at - local(state["observed_at"]) > timedelta(seconds=60)
            or local(state["observed_at"]).date() != at.date()):
        previous = None
    state.update(observed_at=at.isoformat(), previous=str(value))
    if crossing:
        if value >= limit + Decimal("0.05"):
            state["armed"] = True
        if previous is None or not (Decimal(previous) > limit >= value) or not state.get("armed", True):
            return []
        state["armed"] = False
        if state.get("trigger") and at - local(state["trigger"]) < timedelta(minutes=15):
            return []
        state["trigger"] = at.isoformat()
        key = f"{symbol}-cross-{at.isoformat()}"
        text = f"{symbol} 从上方跌至 {value}，阈值 {limit}。"
    else:
        if value > limit or state.get("trigger_day") == day:
            return []
        state["trigger_day"] = day
        key = f"{symbol}-price-{day}"
        text = f"{symbol} 今天首次观察到价格不高于 {limit}，现价 {value}。"
    return [signal(key, at, text, direct=True, analyze=analyze)]


def volume(state, bars, now, symbol):
    """Latest four complete contiguous 5m bars, including corrections to this window."""
    state["volume_status"] = "incomplete"
    bars = bars[-4:]
    if len(bars) != 4 or not all(b.get("is_closed") and b.get("complete") and b.get("symbol") == symbol
                                 and b.get("volume") is not None for b in bars):
        return []
    ends = [local(b["interval_end"]) for b in bars]
    if (any(end - local(b["interval_start"]) != FIVE for b, end in zip(bars, ends))
            or any(b - a != FIVE for a, b in zip(ends, ends[1:])) or not timedelta() <= now - ends[-1] < FIVE):
        return []
    values = [int(b["volume"]) for b in bars]
    if min(values) < 0 or not sum(values[:3]):
        return []
    end = ends[-1]
    state["volume_status"] = "current"
    prior = state.get("volume", {})
    if prior and local(prior["end"]) > end:
        return []
    hit = values[3] * 3 >= sum(values[:3]) * 2
    revised = prior.get("end") == end.isoformat()
    if revised and prior["values"] == values:
        return []
    change = prior["change"] + 1 if revised else 0
    state["volume"] = dict(end=end.isoformat(), values=values, hit=hit, change=change)
    if (not revised and not hit) or (revised and hit == prior["hit"]):
        return []
    prefix = "更正 · " if revised else ""
    ratio = Decimal(values[3]) * 3 / sum(values[:3])
    text = f"{prefix}{symbol} {end:%H:%M} 收线量 {values[3]}，为前三段均量的 {ratio:.2f} 倍。"
    return [signal(f"{symbol}-vol-{end.isoformat()}-r{change}", now if revised else end, text,
                   direct=False, analyze=True)]


def save(path, state):
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as out:
        json.dump(state, out, ensure_ascii=False)
        out.flush()
        os.fsync(out.fileno())
    os.replace(out.name, path)


def flush(state, path):
    pending = state.setdefault("pending", [])
    while pending:
        item = pending[0]
        result = watch.event(**item)
        state["latest"] = result["event"]["event_id"]
        pending.pop(0)
        save(path, state)


def check(state, path, symbol, limit, crossing, analyze):
    now = datetime.now(SHANGHAI)
    state["checked_at"] = now.isoformat()
    state["status"] = session(state, now, final_bar=True)
    if state["status"] != "open":
        state.pop("previous", None)
        save(path, state)
        return
    detail = watch.read("strategy_query", strategy_id=int(os.environ["STRATHIVE_STRATEGY_ID"]))
    if detail["identity"]["status"] != "active":
        state["status"] = "inactive"
        state.pop("previous", None)
        state["pending"] = []
        save(path, state)
        return
    flush(state, path)
    # Persist price work before requesting bars. Missing coverage on one feed
    # should not erase an alert observed on the other.
    errors = []
    try:
        row = watch.read("market_snapshot", securities=[symbol])["results"][0]
        state["pending"] += price(state, row, datetime.now(SHANGHAI), symbol, limit,
                                  crossing=crossing, analyze=analyze)
    except (RuntimeError, OSError, ValueError, KeyError, IndexError) as exc:
        errors.append(type(exc).__name__)
        state.pop("previous", None)
        state["price_status"] = "error"
    save(path, state)
    flush(state, path)
    try:
        row = watch.read("intraday_bars", securities=[symbol], period="5m", last=4)["results"][0]
        state["pending"] += volume(state, row["bars"], datetime.now(SHANGHAI), symbol)
    except (RuntimeError, OSError, ValueError, KeyError, IndexError) as exc:
        errors.append(type(exc).__name__)
        state["volume_status"] = "error"
    state["status"] = "checked" if not errors else "partial"
    save(path, state)
    flush(state, path)
    if errors:
        raise RuntimeError("watch inputs: " + ", ".join(errors))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbol", default="SH.600000")
    parser.add_argument("--limit", type=Decimal, default=Decimal("10"))
    parser.add_argument("--crossing", action="store_true")
    parser.add_argument("--analyze-price", action="store_true")
    parser.add_argument("--live", action="store_true", help="explicitly query and dispatch via the bound strategy")
    args = parser.parse_args()
    if not re.fullmatch(r"(SH|SZ)\.[0-9]{6}", args.symbol) or not args.limit.is_finite() or args.limit <= 0:
        parser.error("check symbol and price")
    if not args.live:
        now = datetime(2026, 11, 2, 10, 12, tzinfo=SHANGHAI)
        state = {}
        for delta, change in ((-5, "0.10"), (0, "0")):
            at = now + timedelta(seconds=delta)
            row = dict(availability="current", snapshot=dict(symbol=args.symbol, as_of=at.isoformat(),
                                                            last=str(args.limit + Decimal(change))))
            print(json.dumps(price(state, row, at, args.symbol, args.limit, crossing=args.crossing,
                                   analyze=args.analyze_price), ensure_ascii=False))
        return
    path = Path("strategy") / f"watch-{args.symbol}.json"
    path.parent.mkdir(mode=0o700, exist_ok=True)
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state = json.loads(path.read_text()) if path.exists() else {}
        check(state, path, args.symbol, args.limit, args.crossing, args.analyze_price)
        print(json.dumps(state, ensure_ascii=False))


if __name__ == "__main__":
    main()
