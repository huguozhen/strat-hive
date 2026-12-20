"""One continuous K-line series: the history library up to the last session, plus today from intraday data.

Today's prices are raw exchange prices. With an adjustment, today joins the history series on the same basis:
the exchange's pre_close on an ex-rights day is the ex-rights reference price, so prior close / pre_close is
today's adjustment step. hfq extends the factor to today; qfq re-anchors the history rows to today, so the
whole series is comparable with today's tradable price. Nothing is filled in: a security without a usable
pre_close on an ex-rights check gets no adjusted today bar and says why."""
from decimal import Decimal, localcontext

from strathive.core.rules import LedgerError, require
from strathive.data.history.bars import period_bounds
from strathive.data.indices import MAJOR, is_index
from strathive.data.minutes import WIDTHS as MINUTE
from strathive.data.intraday import session as clock

DAILY = ("1d", "1w", "1mo", "1q")
PRICES = ("open", "high", "low", "close")


def number(value):
    return None if value is None else Decimal(str(value))


def scaled(row, multiple):
    if multiple == 1:
        return dict(row)  # keep the source's own decimal text
    with localcontext() as context:
        context.prec = 50
        return {**row, **{k: (None if row.get(k) is None else format((number(row[k]) * multiple).normalize(), "f"))
                          for k in PRICES}}


def today_bar(symbol, snapshot, session, unit):
    """Today's daily bar from the latest book; None before the first trade."""
    if snapshot is None or snapshot.get("open") is None or snapshot.get("last") is None:
        return None
    index = is_index(symbol)
    return {"symbol": symbol, "session_date": session, "period": "1d", "interval_start": session,
            "interval_end": session, "open": snapshot["open"], "high": snapshot["high"], "low": snapshot["low"],
            "close": snapshot["last"],
            # Galaxy index volume is in each exchange's native lot; history index volume is not: leave it out.
            "volume": None if index else snapshot["volume"], "amount": snapshot["amount"],
            "volume_unit": unit, "adjustment": "none", "source": snapshot["source"], "as_of": snapshot["as_of"],
            "phase": snapshot["phase"], "layer": "intraday", "forming": snapshot["phase"] != "closed",
            "complete": False, "status": "pending" if snapshot["phase"] == "closed" else "forming"}


def fold(base, today, period):
    """Fold today's daily bar into the history bar of the same calendar period, or open a new period."""
    first, last = (d.isoformat() for d in period_bounds(today["session_date"], period))
    if base is not None and base["interval_start"] == first:
        volumes = (base.get("volume"), today.get("volume"))
        return {**base, "high": str(max(number(base["high"]), number(today["high"]))),
                "low": str(min(number(base["low"]), number(today["low"]))), "close": today["close"],
                "volume": None if None in volumes else volumes[0] + volumes[1],
                "amount": str(number(base["amount"]) + number(today["amount"])),
                "as_of": today["as_of"], "layer": "history+intraday", "forming": today["forming"],
                "complete": False, "status": today["status"], "base_count": base.get("base_count", 1) + 1}, True
    return {**today, "period": period, "interval_start": first, "interval_end": last, "complete": False,
            "base_count": 1}, False


def merged(market, symbols, period, start, adjustment):
    require(period in DAILY + MINUTE, "unsupported period")
    require(adjustment in ("none", "qfq", "hfq"), "adjustment is none, qfq or hfq")
    require(market.history is not None, "the history component is not installed on this service",
            "history_backend_unavailable")
    now = market.intraday.clock()
    sessions, verified = market.intraday.sessions(now)
    today = clock.local(now).date().isoformat()
    trading_today = today in sessions and clock.local(now).strftime("%H:%M") >= "09:25"
    prior = [d for d in sessions if d < today]
    require(bool(prior), "the calendar has no earlier session", "history_calendar_gap")
    previous = prior[-1]
    require(start <= previous or (trading_today and start <= today), "start must not be after today")
    history = market.history.bars(symbols, start, previous, period, adjustment) if start <= previous else \
        {"rows": [], "coverage": {}, "snapshot": None, "complete": True}
    raw_previous = market.history.bars(symbols, previous, previous, "1d", "none") if trading_today else {"rows": []}
    factors = {}
    if trading_today and adjustment == "hfq":
        factors = {r["symbol"]: r for r in market.history.bars(symbols, previous, previous, "1d", adjustment)["rows"]}
    closes = {r["symbol"]: r for r in raw_previous["rows"]}
    books, intraday = {}, {}
    live = [s for s in symbols if not is_index(s) or s in MAJOR]
    if trading_today and live:
        # The book carries today's OHLC and pre_close, the exchange's ex-rights reference price.
        result = market.intraday.snapshot(live, depth=1, max_age_seconds=60 if period in DAILY else 3600)
        books = {r["symbol"]: r for r in result["results"]}
        if period in MINUTE:
            result = market.intraday.bars(live, session_date=today, period=period, start="09:30",
                                          end="14:59", include_forming=False)
            intraday = {r["symbol"]: r for r in result["results"]}
    output = []
    for symbol in symbols:
        rows = [{**r, "layer": "history"} for r in history["rows"] if r["symbol"] == symbol]
        entry = {"symbol": symbol, "kind": "index" if is_index(symbol) else "security",
                 "history_coverage": history["coverage"].get(symbol), "today": None}
        book, missing = usable_book(books.get(symbol), today)
        if trading_today:
            step = adjustment_step(symbol, book, closes.get(symbol), factors.get(symbol), adjustment)
            if symbol not in live:
                step = {**step, "reason": "index_not_in_realtime_coverage"}
            elif missing is not None:
                step = {**step, **missing}
            if period in MINUTE and adjustment == "none" and symbol in intraday:
                step["usable"] = True
            entry["today"] = step
            if step["usable"]:
                if adjustment == "qfq" and step["ratio"] != 1:
                    rows = [scaled(r, 1 / step["ratio"]) | {"factor_anchor": "today"} for r in rows]
                unit = rows[-1]["volume_unit"] if rows else (book or {}).get("volume_unit")
                if period in DAILY:
                    bar = today_bar(symbol, book, today, unit)
                    if bar is not None:
                        bar = scaled(bar, step["multiple"]) | {"adjustment": "none" if is_index(symbol) else adjustment}
                        review = getattr(market.intraday, "close_book", None)
                        if review and not bar["forming"]:
                            status = review.status(symbol, today)
                            if (status and status["state"] == "verified" and number(book["last"]) == number(status["price"])
                                    and number(book["volume"]) == number(status["day_volume"])
                                    and abs(number(book["amount"])-number(status["day_amount"])) <= Decimal(".50")):
                                bar.update(status="verified", complete=True)
                        if period == "1d":
                            rows.append(bar)
                        else:
                            folded, joined = fold(rows[-1] if rows else None, bar, period)
                            rows = rows[:-1] + [folded] if joined else rows + [folded]
                else:
                    found = intraday.get(symbol)
                    for bar in (found or {}).get("bars", []):
                        rows.append(scaled({**bar, "layer": "intraday", "forming": not bar.get("is_closed", True),
                                            "volume_unit": unit or bar.get("volume_unit")}, step["multiple"]) | {"adjustment": "none" if is_index(symbol) else adjustment})
                    entry["today_coverage"] = (found or {}).get("coverage")
        entry["rows"] = rows
        output.append(entry)
    return {"period": period, "adjustment": adjustment, "start": start, "served_at": now.isoformat(),
            "session_date": today, "previous_session": previous, "trading_today": trading_today,
            "calendar_verified": verified, "history_snapshot": history.get("snapshot"),
            "history_complete": history.get("complete"), "securities": output}


def usable_book(result, today):
    """Today's book only when it is fresh enough and from today's session. A stale frame or yesterday's last
    observation never becomes today's bar, and its pre_close is not used for the ex-rights check."""
    if result is None:
        return None, {"reason": "no_intraday_book"}
    frame = result["snapshot"] or result["last_observation"]
    if result["snapshot"] is None or frame is None or frame.get("session_date") != today:
        return None, {"reason": "no_current_book", "availability": result.get("availability"),
                      "last_observation_at": None if frame is None else frame.get("as_of")}
    return frame, None


def adjustment_step(symbol, book, previous, factor, adjustment):
    """How today's raw prices join the history series; ratio is prior close / today's pre_close."""
    step = {"usable": True, "ratio": Decimal(1), "multiple": Decimal(1), "ex_rights": False, "reason": None,
            "pre_close": None if book is None else book.get("pre_close"),
            "previous_close": None if previous is None else previous["close"]}
    if book is None:
        return {**step, "usable": False, "reason": "no_intraday_book"}
    if is_index(symbol):
        return step  # points: no adjustment, no ex-rights
    if previous is None or book.get("pre_close") is None:
        if adjustment == "none":
            return {**step, "reason": "ex_rights_unchecked"}
        return {**step, "usable": False, "reason": "previous_close_unavailable" if previous is None else "pre_close_unavailable"}
    with localcontext() as context:
        context.prec = 50
        ratio = number(previous["close"]) / number(book["pre_close"])
    step.update(ratio=ratio, ex_rights=ratio != 1)
    if adjustment == "hfq":
        if factor is None or factor.get("factor") is None:
            return {**step, "usable": False, "reason": "factor_unavailable"}
        with localcontext() as context:
            context.prec = 50
            step["multiple"] = number(factor["factor"]) * ratio
    return step


def view(step):
    if step is None:
        return None
    return {k: (format(v.normalize(), "f") if isinstance(v, Decimal) else v) for k, v in step.items()}


def published(result):
    for entry in result["securities"]:
        entry["today"] = view(entry["today"])
    return result


def safe(market, symbols, period, start, adjustment):
    try:
        return published(merged(market, symbols, period, start, adjustment))
    except LedgerError:
        raise
    except (ArithmeticError, KeyError, TypeError) as exc:
        raise LedgerError("invalid_history_data", f"merged bars could not be built: {type(exc).__name__}") from exc

