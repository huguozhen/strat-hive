"""Pure, offline queries against published close files and the ledger's pending flags."""
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal, localcontext

from strathive.core.close_projection import cutoff, cycle_ref
from strathive.core.rules import SHANGHAI, require, timestamp
from strathive.core.strategies import method_digest
from .reports import time_weighted_return


def dates(start, end, limit=4000):
    try:
        first, last = date.fromisoformat(start), date.fromisoformat(end)
    except (TypeError, ValueError):
        require(False, "expected ISO dates")
    require(first.isoformat() == start and last.isoformat() == end and 0 <= (last-first).days < limit,
            f"give ordered ISO dates spanning at most {limit} days")


def day_of(at):
    return datetime.fromisoformat(at).astimezone(SHANGHAI).date().isoformat()


def window_dates(tx, strategy_id, start, end):
    """Choose *expected* closes from retained calendar evidence, including missing archive days."""
    strategy = tx.get("strategy", strategy_id)
    if not strategy["started_at"]:
        return [], None
    start = max(timestamp(start), strategy["started_at"])
    end = timestamp(end)
    # Even a pre-close review can cover the previous completed session.
    first = date.fromisoformat(day_of(start))
    last = date.fromisoformat(day_of(end))
    if cutoff(first.isoformat()) < start:
        first += timedelta(days=1)
    if cutoff(last.isoformat()) > end:
        last -= timedelta(days=1)
    if first > last:
        return [], None
    state = tx.find("close_generation", id=strategy["account_id"])
    sessions = state[0]["sessions"] if state else None
    if not sessions:
        return [], "calendar_unavailable"
    if strategy["closed_at"]:
        final = next((d for d in sessions if cutoff(d) >= strategy["closed_at"]), None)
        if final:
            last = min(last, date.fromisoformat(final))
    begin, stop = first.isoformat(), last.isoformat()
    if begin > stop:
        return [], None
    if begin < sessions[0] or stop > sessions[-1]:
        return [], "calendar_gap"
    return [d for d in sessions if begin <= d <= stop], None


def days(tx, strategy_id, start, end):
    return window_dates(tx, strategy_id, start, end)[0]


def revision_status(current_id, row_id, dirty):
    """Reading a fixed revision must not imply that it is valid for new calculations."""
    current = current_id == row_id
    return dict(stale=not current or bool(dirty), is_current=current,
                pending_recalculation=bool(dirty) and current,
                superseded=not current and current_id is not None, withdrawn=current_id is None)


def history(tx, sid, start, end, revision=None):
    dates(start, end)
    strategy = tx.get("strategy", sid)
    heads = tx.range("close_head", "date", start, end, account_id=strategy["account_id"])
    batches = tx.find("close_batch", id=[h["batch_id"] for h in heads])
    by_date = {b["date"]: b["strategy_rows"].get(str(sid)) for b in batches}
    dirty = {h["date"] for h in heads if h["dirty"]}
    if revision is not None:
        require(start == end, "specify one date for a historical revision")
        rows = tx.find("strategy_close", strategy_id=sid, date=start, revision=revision)
        require(rows, "close revision not found", "not_found")
    else:
        ids = [i for i in by_date.values() if i is not None]
        rows = tx.range("strategy_close", "date", start, end, id=ids, strategy_id=sid)
    return [_read(r, by_date.get(r["date"]), r["date"] in dirty) for r in rows]


def _read(row, current_id, dirty):
    result = dict(row["record"], revision=row["revision"], signature=row["signature"],
                  known_at=row["known_at"], origin=row["origin"], lineage=row["lineage"],
                  **revision_status(current_id, row["id"], dirty))
    for pos in result["positions"]:
        for cycle in pos["cycles"]:
            cycle["cycle_revision"] = row["id"]
    return result


def totals(opening, ending, flows):
    """Endpoints can yield money amounts even across a missing intermediate quote."""
    net = sum((Decimal(f["cash_delta"]) for f in flows), Decimal(0))
    profit = rate = reason = None
    spans = []
    if None not in (opening, ending):
        profit = format(Decimal(ending) - Decimal(opening) - net, ".2f")
        rate, spans, reason = time_weighted_return(opening, ending, flows)
    else:
        reason = "missing_endpoint"
    return dict(opening_value=opening, ending_value=ending, net_cash_flow=format(net, ".2f"),
                profit=profit, return_rate=rate, segments=spans, return_reason=reason)


def _drawdown(rows, gaps):
    high = factor = Decimal(1)
    maximum = Decimal(0)
    start = bottom = recovery = None
    high_day = day_of(rows[0]["opening_at"])
    weight = Decimal(0)
    daily = []
    reasons = list(gaps)
    for row in rows:
        visible = {k: row[k] for k in ("date", "opening_value", "ending_value", "net_cash_flow",
                                        "profit", "return_rate", "fees", "return_reason")}
        weight = max([weight, *(Decimal(p["weight"]) for p in row["positions"] if p["weight"] is not None)])
        if not row["return_rate"] or row["return_reason"]:
            reasons.append(row["return_reason"] or "missing_return")
        if not reasons:
            # Grow with unrounded segment factors. Display rates carry only eight decimals.
            step = Decimal(1)
            for segment in row["segments"]:
                step *= Decimal(segment["ending"]) / Decimal(segment["opening"])
            visible["growth_factor"] = str(step)
            factor *= step
            if factor >= high:
                if bottom and not recovery:
                    recovery = row["date"]
                high, high_day = factor, row["date"]
            drawdown = factor / high - 1
            if drawdown < maximum:
                maximum, start, bottom, recovery = drawdown, high_day, row["date"], None
            visible.update(net_value=format(factor, ".10f"), drawdown=format(drawdown, ".8f"))
        else:
            visible.update(net_value=None, drawdown=None)
        daily.append(visible)
    summary = dict(maximum=format(maximum, ".8f") if not reasons else None,
                   start=start, end=bottom, recovered=recovery, gaps=sorted(set(reasons)))
    return daily, summary, format(weight, ".8f") if not gaps else None


def _cycle_stats(parts, rows):
    """Calendar holding time spans the whole round. Trades and close extrema cover the selected sessions."""
    first, last = parts[0], parts[-1]
    end = last["ending_at"] or rows[-1]["ending_at"]
    started = first["started_at"]
    prior = started < rows[0]["opening_at"] or (
        started == rows[0]["opening_at"] and not rows[0]["starts_strategy"])
    elapsed = date.fromisoformat(day_of(end)) - date.fromisoformat(day_of(started))
    # Use the value of this round only. A new round may already own the same security at that close.
    missing = [p["date"] for p in parts if p["ending_value"] is None]
    exposure = None if missing else max(parts, key=lambda p: Decimal(p["ending_value"]))
    peak = giveback = None
    if all(p["cycle_profit"] is not None for p in parts):
        peak = max(parts, key=lambda p: Decimal(p["cycle_profit"]))
        giveback = format(Decimal(peak["cycle_profit"]) - Decimal(last["cycle_profit"]), ".2f")

    events = [e for p in parts for e in p["events"]]
    buys = [e for e in events if e["kind"] == "buy"]
    sales = [e for e in events if e["kind"] == "sell"]
    rights = [e for e in events if e["kind"] not in {"buy", "sell", "transfer_out"}]
    bought = sum((Decimal(e["gross"]) for e in buys), Decimal(0))
    sold = sum((Decimal(e["gross"]) for e in sales), Decimal(0))
    # Later dividends and taxes still affect cumulative profit, never the exit time or exit result.
    exit_profit = None
    if last["ended_by"] and last["cycle_profit"] is not None:
        for index, event in enumerate(events):
            if event["event_id"] == last["ended_by"]:
                after = sum(Decimal(e["net"]) for e in events[index+1:])
                exit_profit = format(Decimal(last["cycle_profit"]) - after, ".2f")
                break
    return dict(holding_days=elapsed.days, held_closes=sum(p["quantity"] > 0 for p in parts),
                truncated_start=prior, truncated_end=last["ending_at"] is None, missing_close_dates=missing,
                peak_exposure=exposure and exposure["ending_value"], peak_exposure_date=exposure and exposure["date"],
                peak_contribution=peak and peak["cycle_profit"], peak_contribution_date=peak and peak["date"],
                giveback=giveback, exit_profit=exit_profit, income=format(sum(Decimal(e["net"]) for e in rights), ".2f"),
                trade_ids=[e["event_id"] for e in events if e["kind"] in {"buy", "sell"}],
                additions=sum(first["origin"] != f"trade:{e['event_id']}" for e in buys),
                reductions=sum(e["event_id"] != last["ended_by"] for e in sales),
                buy_amount=format(bought, ".2f"), sell_amount=format(sold, ".2f"),
                turnover_amount=format(bought + sold, ".2f"),
                fees=format(sum(Decimal(e["fees"]) for e in buys + sales), ".2f"))


def cycles(rows, *, summary=False):
    """Collapse each cycle using interval endpoints, never summing across an unknown day."""
    grouped = defaultdict(list)
    for row in rows:
        for p in row["positions"]:
            for c in p["cycles"]:
                grouped[c["id"]].append(c if summary else dict(c, date=row["date"]))
    result = []
    for ident, parts in grouped.items():
        first, last = parts[0], parts[-1]
        observed = [first["opening_value"], last["ending_value"], *(p["net"] for p in parts)]
        profit = None if None in observed else format(Decimal(observed[1]) - Decimal(observed[0]) +
                                                       sum(Decimal(n) for n in observed[2:]), ".2f")
        item = dict(id=ident, symbol=first["symbol"], origin=first["origin"],
                    started_at=first["started_at"], ending_at=last["ending_at"], ended_by=last["ended_by"],
                    initial_quantity=first["initial_quantity"], opening_quantity=first["opening_quantity"],
                    quantity=last["quantity"], period_profit=profit, cycle_profit=last["cycle_profit"],
                    cycle_revision=last["cycle_revision"])
        if not summary:
            item.update(days=parts, **_cycle_stats(parts, rows))
        result.append(item)
    return result


def _positions(rows, *, summary=False):
    by_symbol = defaultdict(list)
    for entry in cycles(rows, summary=summary):
        entry.pop("days", None)
        by_symbol[entry["symbol"]].append(entry)
    items = []
    for symbol, groups in sorted(by_symbol.items()):
        profits = [g["period_profit"] for g in groups]
        net = format(sum(Decimal(v) for v in profits), ".2f") if None not in profits else None
        items.append(dict(symbol=symbol, quantity=sum(g["quantity"] for g in groups),
                          contribution=net, cycles=groups))
    return items


def coverage(tx, strategy_id, start_date, end_date, rows):
    """Share expected dates and missing-boundary semantics across period and cycle queries."""
    expected, problem = window_dates(tx, strategy_id, cutoff(start_date), cutoff(end_date))
    observed = [r["date"] for r in rows]
    found = set(observed)
    missing = [d for d in expected if d not in found]
    gaps = [problem] if problem else []
    if not problem and expected != observed:
        gaps.append("incomplete_session_coverage")
    if expected and expected[0] not in found:
        gaps.append("missing_start")
    if expected and expected[-1] not in found:
        gaps.append("missing_end")
    if any(b["previous_date"] != a["date"] for a, b in zip(rows, rows[1:])):
        gaps.append("missing_archive_day")
    if any(a["ending_value"] != b["opening_value"] for a, b in zip(rows, rows[1:])):
        gaps.append("inconsistent_boundary")
    return gaps, missing


def period(tx, strategy_id, start_date, end_date, *, summary=False):
    """Calculate an interval using one consistent set of published strategy revisions."""
    rows = history(tx, strategy_id, start_date, end_date)
    refs = [dict(date=r["date"], revision=r["revision"], signature=r["signature"], stale=r["stale"])
            for r in rows]
    result = dict(strategy_id=strategy_id, start_date=start_date, end_date=end_date, opening_at=None, ending_at=None,
                  status="unavailable", reasons=[], period={}, since_start={}, positions=[], daily=[], references=refs,
                  signature=method_digest([strategy_id, start_date, end_date, refs]))
    if not rows:
        return dict(result, reasons=["no_completed_close"])
    first, last = rows[0], rows[-1]
    gaps, _ = coverage(tx, strategy_id, start_date, end_date, rows)
    if any(r["stale"] for r in rows):
        return dict(result, status="stale", reasons=["pending_recalculation"])
    if gaps:
        # Never combine partial archives into apparently complete latest results.
        return dict(result, status="partial", reasons=gaps)
    with localcontext() as ctx:
        ctx.prec = 50
        metrics = totals(first["opening_value"], last["ending_value"], [f for r in rows for f in r["flows"]])
        missing = any(row["missing"] for row in rows)
        gaps = ["missing_price"] if missing else []
        if metrics["return_reason"] == "capital_restarted":
            gaps.append("capital_restarted")
        daily, drawdown, maximum = _drawdown(rows, gaps)
        metrics.update(fees=format(sum(Decimal(r["fees"]) for r in rows), ".2f"),
                       independent_cash=format(sum(Decimal(r["independent_cash"]) for r in rows), ".2f"),
                       drawdown=drawdown, max_position_weight=maximum)
        positions = _positions(rows, summary=summary)
        if metrics["profit"] is not None and all(p["contribution"] is not None for p in positions):
            require(Decimal(metrics["profit"]) == sum(Decimal(p["contribution"]) for p in positions)
                    + Decimal(metrics["independent_cash"]), "interval attribution differs", "ledger_conflict")
    reasons = sorted(set(reason for row in rows for reason in row["reasons"]))
    if metrics["return_reason"]:
        reasons = sorted(set(reasons + [metrics["return_reason"]]))
    provisional = any(row["provisional"] for row in rows)
    status = "provisional" if provisional else "partial" if reasons else "complete"
    return dict(result, status=status, reasons=reasons, opening_at=first["opening_at"], ending_at=last["ending_at"],
                period=metrics, since_start=last["since_start"], positions=positions, daily=daily)
