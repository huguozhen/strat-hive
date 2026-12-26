"""Pre-agreed evaluation. Missing evidence never earns a passing or failing score."""
from calendar import monthrange
from datetime import datetime, timedelta
from decimal import Decimal
from hashlib import sha256
import json

from strathive.core.rules import SHANGHAI, require, timestamp


def digest(data):
    return sha256(json.dumps(data, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()).hexdigest()


def local_day(instant):
    return datetime.fromisoformat(instant).astimezone(SHANGHAI).date().isoformat()


def close(day):
    return timestamp(day + "T15:00:00+08:00")


def applicable(rows, start, end):
    prior = [r for r in rows if r["effective_at"] <= start]
    return prior[-1:] + [r for r in rows if start < r["effective_at"] <= end]


def timeline(tx, sid, start, end):
    terms = applicable(tx.range("assessment", "effective_at", None, end, strategy_id=sid), start, end)
    tenures = tx.range("mandate", "effective_at", None, end, strategy_id=sid)
    roles = {role: applicable([r for r in tenures if r["role"] == role], start, end)
             for role in sorted({r["role"] for r in tenures})}
    return terms, roles


def subject_at(rows, at):
    return next((r["subject"] or None for r in reversed(rows) if r["effective_at"] <= at), None)


def benchmark(tx, sid, spec, opening, ending, rate):
    if not spec:
        return None
    result = dict(spec=spec, points=[], return_rate=None, excess_pp=None)
    if not (opening and ending and opening < ending):
        return dict(result, unavailable="unaligned_boundaries")
    for day in (opening, ending):
        rows = tx.find("benchmark_point", strategy_id=sid, benchmark=digest(spec), session=day)
        if rows:
            result["points"].append(rows[-1])
    if len(result["points"]) != 2:
        return dict(result, unavailable="missing_point")
    first, last = result["points"]
    growth = Decimal(last["point"]) / Decimal(first["point"]) - 1
    result["return_rate"] = format(growth, ".8f")
    if rate is not None:
        result["excess_pp"] = format((Decimal(rate) - growth) * 100, ".6f")
    return result


def services(tx, sid, start, end, tenures):
    rows = tx.range("service_observation", "due_at", start, end, strategy_id=sid)
    current = {(r["task"], r["due_at"]): r for r in rows}
    opportunities = list(current.values())
    conflicts = [r["id"] for r in opportunities if tenures and tenures[0]["effective_at"] <= r["due_at"]
                 and r["subject"] != subject_at(tenures, r["due_at"])]
    verified = [r for r in opportunities if r["id"] not in conflicts
                and r["state"] in {"delivered", "silent", "missed", "late"}]
    return dict(observations=opportunities, assignment_conflicts=conflicts, expected=len(opportunities), verified=len(verified),
                met=sum(r["state"] in {"delivered", "silent"} for r in verified),
                unknown=len(opportunities) - len(verified),
                coverage="registered_only" if opportunities else "unknown")


def matches_cycle(cycle, start, end, by_date):
    """Match complete calendar periods or the scheduler's (previous run, this run] window."""
    if cycle == "window":
        return True
    left, right = (datetime.fromisoformat(t).astimezone(SHANGHAI) for t in (start, end))
    if by_date:
        left = left.replace(hour=0, minute=0, second=0, microsecond=0)
        right = right.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    elif left.microsecond == 1:
        left -= timedelta(microseconds=1)
    elif right.microsecond == 999999:
        right += timedelta(microseconds=1)
    if cycle in ("weekly", "daily"):
        return right - left == timedelta(days=7 if cycle == "weekly" else 1)
    months = 3 if cycle == "quarterly" else 1
    if by_date and (left.day != 1 or (left.month - 1) % months):
        return False
    return (right.year - left.year) * 12 + right.month - left.month == months and (
        right.day == min(left.day, monthrange(right.year, right.month)[1]) and left.time() == right.time())


def evaluate(tx, sid, start, end, assets, research, execution, verified, *, by_date):
    facts = assets.get("period", {})
    first = assets.get("opening_at")
    last = assets.get("ending_at")
    terms, roles = timeline(tx, sid, min(start, first or start), end)
    # A mid-period change cannot reset the original hurdle.
    policy = terms[0] if len(terms) == 1 and terms[0]["effective_at"] <= (first or start) else None
    limits = policy["terms"] if policy else {}
    service = services(tx, sid, start, end, roles.get("service", []))
    rate = facts.get("return_rate")
    comparison = benchmark(tx, sid, limits.get("benchmark"),
                           local_day(first) if first and first == close(local_day(first)) else None,
                           local_day(last) if last and last == close(local_day(last)) else None, rate)
    marked = verified and assets.get("status") == "complete"
    checks = {}
    def check(name, actual, *, minimum=False, eligible=True):
        if name not in limits:
            return
        limit = Decimal(limits[name])
        outcome = "unknown"
        if actual is not None and marked and eligible:
            v = Decimal(actual)
            outcome = "met" if (v >= limit if minimum else v <= limit) else "missed"
        checks[name] = dict(limit=str(limit), observed=actual, status=outcome)

    # The requested assessment window must match the agreed calendar cycle.
    cycle = limits.get("cycle", "window")
    matches = matches_cycle(cycle, start, end, by_date)
    marked = marked and matches
    check("min_return", rate, minimum=True)
    check("min_excess_pp", comparison["excess_pp"] if comparison else None, minimum=True)
    dd = (facts.get("drawdown") or {}).get("maximum")
    check("max_drawdown", str(abs(Decimal(dd))) if dd is not None else None)
    check("max_position_weight", facts.get("max_position_weight"))
    check("max_deviations", len(execution["deviations"]), eligible=bool(execution["trade_count"])
          and not execution["unlinked_trade_count"])
    totals = research["totals"]
    check("max_decision_overruns", totals["decision_overruns"],
          eligible=any(e["window_filled_quantity"] and e.get("target_quantity") is not None
                       for e in research["executions"]))
    check("max_missing_evidence", totals["missing_evidence"], eligible=bool(totals["first_decisions"]))
    check("min_service_rate", format(Decimal(service["met"]) / service["verified"], ".8f")
          if service["verified"] else None, minimum=True, eligible=not service["unknown"])
    weights = limits.get("weights", {})
    score = None
    if weights and all(checks[name]["status"] != "unknown" for name in weights):
        score = sum(weight for name, weight in weights.items() if checks[name]["status"] == "met")
    manager = roles.get("manager", [])
    responsible = subject_at(manager, first or start) if len(manager) == 1 else None
    return dict(agreements=terms, roles=roles, service=service, benchmark=comparison,
                coverage="unassigned" if not terms else "changed" if not policy else
                "outside_cycle" if not matches else "eligible" if marked else "provisional",
                checks=checks, weighted_score=score, evaluated_manager=responsible if marked and policy else None)


def attribution(assets):
    """Security selection and signed contribution. Never sum overlapping research hypotheses."""
    facts = assets.get("period") or {}
    pnl = facts.get("profit")
    known = [row for row in assets.get("positions", []) if row.get("contribution") is not None]
    ordered = sorted(known, key=lambda r: (-Decimal(r["contribution"]), r["symbol"]))
    total = sum((Decimal(r["contribution"]) for r in known), Decimal(0))
    complete = pnl is not None and bool(assets.get("daily")) and len(known) == len(assets.get("positions", []))
    rates = [Decimal(p["return_rate"]) for p in assets.get("daily", []) if p.get("return_rate") is not None]
    dispersion = None
    if len(rates) > 1 and len(rates) == len(assets["daily"]) and facts.get("return_rate") is not None:
        mean = sum(rates) / len(rates)
        dispersion = format((sum((r - mean) ** 2 for r in rates) / (len(rates)-1)).sqrt(), ".8f")
    return dict(by_security=[dict(symbol=r["symbol"], contribution=r["contribution"]) for r in ordered],
                independent_cash=format(Decimal(pnl)-total, ".2f") if complete else None,
                daily_volatility=dispersion, observed_days=len(rates))


def segments(assets, events, key):
    """Attribute continuous ranges of complete close intervals, not whole-week P/L to the latest manager."""
    intervals = []
    left = assets.get("opening_at")
    # Regroup exact monetary endpoints, never multiply rounded daily percentages.
    for i, day in enumerate(assets.get("daily", [])):
        right = assets["ending_at"] if i + 1 == len(assets["daily"]) else close(day["date"])
        changed = any(left < r["effective_at"] < right for r in events)
        row = next((r for r in reversed(events) if r["effective_at"] <= left), None)
        selected = row.get(key) if row and not changed else None
        reason = "missing_change_valuation" if changed else None if selected else "unassigned"
        if not intervals or (selected, reason) != (intervals[-1][key], intervals[-1]["reason"]):
            intervals.append({key: selected, "reason": reason, "start": left,
                              "opening_value": day["opening_value"], "days": 0,
                              "profit": Decimal(0), "net_cash_flow": Decimal(0), "factor": Decimal(1)})
        part = intervals[-1]
        part.update(end=right, ending_value=day["ending_value"], days=part["days"]+1)
        for field in ("profit", "net_cash_flow"):
            part[field] = part[field] + Decimal(day[field]) if None not in (part[field], day[field]) else None
        if part["factor"] is not None and day.get("growth_factor") is not None:
            part["factor"] *= Decimal(day["growth_factor"])
        else:
            part["factor"] = None
        left = right
    for part in intervals:
        for field in ("profit", "net_cash_flow"):
            if part[field] is not None:
                part[field] = format(part[field], ".2f")
        factor = part.pop("factor")
        part["return_rate"] = format(factor - 1, ".8f") if factor is not None else None
    return intervals
