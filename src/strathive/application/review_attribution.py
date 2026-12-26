"""Method boundaries and static holdings scenarios from published, reconciled closes."""
from decimal import Decimal

from strathive.core.rules import decimal, money_text, require, timestamp, to_cents
from .assessment import close, local_day, segments


def _cash_boundary(row, changes, blocked):
    # The opening lots and all intervening movements come from the same close replay.
    # An empty position at the switch alone does not prove an unchanged cash interval.
    left = row["opening_at"]
    day = local_day(left)
    if blocked:
        return "unverified"
    if left != close(day) or row["starts_strategy"] or any(local_day(t) != day for t in changes):
        return "not_after_close"
    if len(set(changes)) != len(changes):
        return "ambiguous_order"
    if row["opening_cash"] != row["opening_value"] or any(p["opening"]["quantity"] for p in row["positions"]):
        return "opening_positions"
    last = changes[-1]
    if (any(f["effective_at"] <= last for f in row["flows"]) or
            any(e["at"] <= last for e in row["independent_events"]) or
            any(e["at"] <= last for p in row["positions"] for c in p["cycles"] for e in c["events"])):
        return "asset_changed"
    return None


def methods(tx, report, rows):
    events = report["history"]["methods"]
    versions = {v["id"]: v for v in tx.find("strategy_version", strategy_id=report["strategy_id"],
                                               id=[e["version_id"] for e in events])}
    names = []
    for v in versions.values():
        label = v["definition"].get("parameters", {}).get("method_label")
        names.append(dict(version_id=v["id"], number=v["number"],
                          method_label=label if isinstance(label, str) else None))
    brokers = [r for r in tx.find("event_log", strategy_id=report["strategy_id"], name="instruction.noted")
               if r["data"].get("broker")]
    proof, aligned = [], {}
    for row in rows:
        left, right = row["opening_at"], row["ending_at"]
        cuts = [e for e in events if left < e["effective_at"] < right]
        if not cuts:
            continue
        times = [e["effective_at"] for e in cuts]
        reason = _cash_boundary(row, times, report["blocked"])
        if not reason:
            for at in times:
                known = {r["instruction_id"]: r["data"]["broker"] for r in brokers if r["occurred_at"] <= at}
                if any(b["status"] in {"working", "cancelling"} for b in known.values()):
                    reason = "outstanding_order"
                    break
        prior = next((e["version_id"] for e in reversed(events) if e["effective_at"] <= left), None)
        if prior not in versions or any(e["version_id"] not in versions for e in cuts):
            reason = "unknown_version"
        previous = left
        for event in cuts:
            at = event["effective_at"]
            proof.append(dict(date=row["date"], start=previous, end=at, from_version_id=prior,
                              to_version_id=event["version_id"], reason=reason,
                              cash=row["opening_cash"] if not reason else None,
                              profit="0.00" if not reason else None, revision=row["revision"]))
            if not reason:
                # Only for assigning the daily factor. Keep the real instants in the proof.
                aligned[event["id"]] = left
            previous, prior = at, event["version_id"]
    adjusted = [dict(e, effective_at=aligned.get(e["id"], e["effective_at"])) for e in events]
    parts = segments(report["assets"], adjusted, "version_id")
    for part in parts:
        boundary = next((e for e in reversed(events) if aligned.get(e["id"]) == part["start"]), None)
        if boundary:
            part["start"] = boundary["effective_at"]
    return dict(versions=names, boundaries=proof, segments=parts)


def _marks(options, report):
    marks = {}
    for m in options.get("exit_prices", []):
        day = m["session_date"]
        require(close(day) == report["assets"].get("ending_at") and m["symbol"] not in marks and
                m["provider"].strip() and close(day) <= timestamp(m["retrieved_at"]) <= report["known_at"],
                "provide a single sourced close at the actual ending boundary")
        decimal(m["price"], "exit close", positive=True)
        marks[m["symbol"]] = m
    return marks


def static_positions(report, rows, options):
    """Hold original units to the same close. No invented tax lots or replayed orders."""
    marks = _marks(options, report)
    if not rows or report["blocked"] or report["assets"]["status"] != "complete":
        return dict(unavailable="unverified_period", items=[])
    opening = {p["symbol"]: p["opening"] for p in rows[0]["positions"]}
    ending = {p["symbol"]: p for p in rows[-1]["positions"]}
    by_symbol = {}
    for row in rows:
        for p in row["positions"]:
            by_symbol.setdefault(p["symbol"], []).extend(e for c in p["cycles"] for e in c["events"])
    items = []
    for p in report["assets"]["positions"]:
        symbol = p["symbol"]
        before = opening.get(symbol, {"quantity": 0, "value": "0.00"})
        quantity = before["quantity"]
        after = ending.get(symbol, {})
        mark = after.get("ending", {}).get("mark") or marks.pop(symbol, None)
        actions = by_symbol[symbol]
        trades = [e for e in actions if e["kind"] in {"buy", "sell"}]
        other = [e for e in actions if e["kind"] not in {"buy", "sell"}]
        reason = None
        if rows[-1]["ends_strategy"] or any(e["kind"] == "transfer_out" for e in other):
            reason = "handoff_or_close"
        elif any(r["flows"] for r in rows):
            reason = "capital_changed"
        elif other and (trades or any(e["quantity_delta"] for e in other)):
            reason = "ambiguous_entitlement"
        elif quantity and not mark:
            reason = "missing_exit_close"
        elif p["contribution"] is None or before["value"] is None:
            reason = "missing_value"
        item = dict(symbol=symbol, opening_quantity=quantity, opening_value=before["value"],
                    actual=p["contribution"], floating_profit=after.get("floating_profit"),
                    ending_mark=mark, unavailable=reason, static=None, trading_effect=None,
                    buy_effect=None, sell_effect=None, rounding_residual=None)
        items.append(item)
        if reason:
            continue
        price = Decimal(mark["price"]) if mark else None
        # Reuse the allocated close value if the units are unchanged, down to the cent.
        if quantity and p["quantity"] == quantity:
            held = Decimal(after["ending"]["value"])
        else:
            held = Decimal(money_text(to_cents(price * quantity))) if quantity else Decimal(0)
        baseline = held - Decimal(before["value"]) + sum(Decimal(e["net"]) for e in other)
        effect = Decimal(item["actual"]) - baseline
        item.update(static=format(baseline, ".2f"), trading_effect=format(effect, ".2f"))
        if price is not None:
            residual = effect
            for side in ("buy", "sell"):
                amount = sum((Decimal(e["net"]) + price * e["quantity_delta"]
                              for e in trades if e["kind"] == side), Decimal(0))
                value = money_text(to_cents(amount))
                item[side + "_effect"] = value
                residual -= Decimal(value)
            item["rounding_residual"] = format(residual, ".2f")
    require(not marks, "unused or conflicting exit close")
    result = dict(items=items, independent_cash=report["attribution"]["independent_cash"],
                  unavailable=None, static=None, trading_effect=None)
    if any(r["unavailable"] for r in items):
        result.update(unavailable="incomplete_scenario")
    else:
        for field in ("static", "trading_effect"):
            result[field] = format(sum((Decimal(r[field]) for r in items), Decimal(0)), ".2f")
    return result
