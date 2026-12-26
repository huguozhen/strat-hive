"""Pre-agreed evaluation. Missing evidence never earns a passing or failing score."""
from calendar import monthrange
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from hashlib import sha256
import json

from strathive.core.research_history import decision_overruns
from strathive.core.rules import SHANGHAI, require, timestamp


class PerformanceStage(StrEnum):
    ARCHIVE = "archive"
    REVIEW = "review"
    DELIVERY = "delivery"
    ASSESSMENT = "assessment"

    @property
    def delivery_enabled(self):
        return self in (self.DELIVERY, self.ASSESSMENT)

    def can_deliver(self, snapshot):
        formal = snapshot.get("assessment", {}).get("formal", False)
        return self.delivery_enabled and (not formal or self == self.ASSESSMENT)

    def require_reviews(self):
        require(self != self.ARCHIVE, "period reviews disabled", "unavailable")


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
    return relative_return(result, rate)


def relative_return(result, rate):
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
    if cycle == "weekly" and by_date:
        # Whole Monday–Friday trading week or Monday–Sunday calendar week.
        return left.weekday() == 0 and (right - left).days in (5, 7)
    if cycle in ("weekly", "daily"):
        return right - left == timedelta(days=7 if cycle == "weekly" else 1)
    months = 3 if cycle == "quarterly" else 1
    if by_date and (left.day != 1 or (left.month - 1) % months):
        return False
    return (right.year - left.year) * 12 + right.month - left.month == months and (
        right.day == min(left.day, monthrange(right.year, right.month)[1]) and left.time() == right.time())


def _samples(research, execution, start, end):
    """Slice the already resolved fills. Targets still use the full pre-window history."""
    fills = [t for t in execution["fills"] if start <= t["effective_at"] <= end]
    ids = {t["id"] for t in fills}
    decisions = [d for d in research["decisions"] if d["revision"] == 1 and start <= d["occurred_at"] <= end]
    coverage = {k: len(ids.intersection(v)) for k, v in research["target_coverage"].items()}
    overruns = decision_overruns(research["executions"], start, end)
    return dict(trades=len(ids), targets=coverage, overruns=overruns,
                without_instruction=sum(t["instruction_revision_id"] is None for t in fills),
                deviations=sum(d["trade_id"] in ids for d in execution["deviations"]),
                first_decisions=len(decisions), missing_evidence=sum(bool(d["payload"]["gaps"]) for d in decisions))


def _evaluate_terms(tx, sid, policy, assets, samples, service, coverage):
    limits = policy["terms"] if policy else {}
    facts = assets.get("period", {})
    first, last = assets.get("opening_at"), assets.get("ending_at")
    rate = facts.get("return_rate")
    comparison = benchmark(tx, sid, limits.get("benchmark"),
                           local_day(first) if first and first == close(local_day(first)) else None,
                           local_day(last) if last and last == close(local_day(last)) else None, rate)
    checks = {}

    def check(name, actual, *, minimum=False, eligible=True):
        if name not in limits:
            return
        limit = Decimal(limits[name])
        outcome = "unknown"
        if actual is not None and coverage == "eligible" and eligible:
            v = Decimal(actual)
            outcome = "met" if (v >= limit if minimum else v <= limit) else "missed"
        checks[name] = dict(limit=str(limit), observed=actual, status=outcome)

    check("min_return", rate, minimum=True)
    check("min_net_profit", facts.get("profit"), minimum=True)
    check("min_excess_pp", comparison["excess_pp"] if comparison else None, minimum=True)
    dd = (facts.get("drawdown") or {}).get("maximum")
    check("max_drawdown", str(abs(Decimal(dd))) if dd is not None else None)
    check("max_position_weight", facts.get("max_position_weight"))
    check("max_deviations", samples["deviations"], eligible=bool(samples["trades"]) and not samples["without_instruction"])
    check("max_decision_overruns", samples["overruns"],
          eligible=0 < samples["trades"] == samples["targets"]["assessed"])
    check("max_missing_evidence", samples["missing_evidence"], eligible=bool(samples["first_decisions"]))
    check("min_service_rate", format(Decimal(service["met"]) / service["verified"], ".8f")
          if service["verified"] else None, minimum=True, eligible=not service["unknown"])
    return dict(service=service, benchmark=comparison, coverage=coverage, checks=checks, samples=samples)


def _coverage(policy, strategy, start, end, by_date, assets, verified, formal):
    if not policy:
        return "unassigned"
    cycle = policy["terms"].get("cycle", "window")
    if cycle == "fixed":
        # A split agreement cannot stand for the whole pre-registered interval.
        return "partial_cycle"
    if not matches_cycle(cycle, start, end, by_date):
        return "outside_cycle"
    # A complete archive since launch does not mean a full agreed week/month.
    if cycle != "window" and ((strategy["started_at"] or end) > start or
                              (strategy["closed_at"] or end) < end or policy["effective_at"] > start):
        return "partial_cycle"
    if not verified or assets.get("status") != "complete":
        return "provisional"
    return "eligible" if formal else "descriptive"


def _agreement_segments(tx, strategy, terms, roles, start, end, assets, research, execution, verified, formal, by_date):
    """An agreement switches at its registered instant. Never interpolate a mid-session valuation."""
    from . import archive

    sid = strategy["id"]
    first, last = assets.get("opening_at") or start, assets.get("ending_at") or end
    days = assets["daily"]
    openings = {first if not i else close(days[i-1]["date"]): d["date"] for i, d in enumerate(days)}
    endings = {last if i == len(days)-1 else close(d["date"]): d["date"] for i, d in enumerate(days)}
    results = []
    # Concurrent edits at the same instant leave only the last revision in force.
    terms = list({p["effective_at"]: p for p in terms}.values())
    for i, policy in enumerate(terms):
        next_at = terms[i+1]["effective_at"] if i+1 < len(terms) else None
        left, right = max(first, policy["effective_at"]), min(last, next_at or last)
        begin = max(start, policy["effective_at"])
        stop = end
        if next_at:
            stop = (datetime.fromisoformat(next_at) - timedelta(microseconds=1)).isoformat(timespec="microseconds")
        part = {}
        if left < right and left in openings and right in endings:
            part = archive.period(tx, sid, openings[left], endings[right])
            if by_date:
                period_start = timestamp(openings[left] + "T00:00:00+08:00")
                coverage = _coverage(policy, strategy, period_start, right, True, part, verified, formal)
            else:
                coverage = _coverage(policy, strategy, begin, stop, False, part, verified, formal)
        else:
            coverage = "missing_change_valuation"
        samples = _samples(research, execution, begin, stop)
        service = services(tx, sid, begin, stop, roles.get("service", []))
        result = _evaluate_terms(tx, sid, policy, part, samples, service, coverage)
        # A policy can cover the opening close only, before the behavior window begins.
        results.append(dict(revision=policy["revision"], start=begin if begin <= stop else None,
                            end=stop if begin <= stop else None,
                            opening_at=part.get("opening_at"), ending_at=part.get("ending_at"),
                            profit=part.get("period", {}).get("profit"), **result))
    return results


def _fixed_coverage(tx, strategy, policy, roles, assets, start, end, verified, formal, by_date):
    """Verify both asset and behavior boundaries from the retained calendar, never from a live feed."""
    terms = policy["terms"]["fixed"]
    begin, stop = terms["start_date"], terms["end_exclusive"]
    state = tx.find("close_generation", id=strategy["account_id"]) if strategy["account_id"] else []
    sessions = (state[0]["sessions"] or []) if state else []
    prior = [d for d in sessions if d < begin]
    days = [d for d in sessions if begin <= d < stop]
    details = dict(start_date=begin, end_exclusive=stop, required_roles=terms["required_roles"])
    last = (datetime.fromisoformat(stop) - timedelta(days=1)).date().isoformat()
    if not prior or sessions[-1] < last or not days:
        return "calendar_gap", details
    opening, ending = close(prior[-1]), close(days[-1])
    missing = [role for role in terms["required_roles"] if len(roles.get(role, [])) != 1
               or not subject_at(roles[role], opening)]
    details.update(opening_at=opening, ending_at=ending, first_session=days[0],
                   last_session=days[-1], missing_or_changed_roles=missing)
    if not by_date or local_day(start) != days[0] or end != ending:
        return "outside_cycle", details
    if (policy["effective_at"] > opening or assets.get("opening_at") != opening
            or assets.get("ending_at") != ending or [r["date"] for r in assets["daily"]] != days):
        return "partial_cycle", details
    if missing:
        return "incomplete_tenure", details
    if not verified or assets["status"] != "complete":
        return "provisional", details
    if terms["fees"] == "actual":
        events = tx.range("ledger_event", "effective_at", opening, ending, strategy_id=strategy["id"], kind="trade")
        trades = tx.find("trade", strategy_id=strategy["id"], id=[e["id"] for e in events if e["effective_at"] > opening])
        details["unverified_fees"] = [t["id"] for t in trades if t["fees"].keys() - t["overrides"].keys()]
        if details["unverified_fees"]:
            return "missing_actual_fees", details
    return ("eligible" if formal else "descriptive"), details


def evaluate(tx, strategy, start, end, assets, research, execution, verified, *, by_date, formal):
    sid = strategy["id"]
    first = assets.get("opening_at") or start
    terms, roles = timeline(tx, sid, min(start, first), end)
    policy = terms[0] if len(terms) == 1 and terms[0]["effective_at"] <= first else None
    service = services(tx, sid, start, end, roles.get("service", []))
    samples = _samples(research, execution, start, end)
    fixed = None
    if policy and policy["terms"].get("cycle") == "fixed":
        coverage, fixed = _fixed_coverage(tx, strategy, policy, roles, assets, start, end, verified, formal, by_date)
    else:
        coverage = _coverage(policy, strategy, start, end, by_date, assets, verified, formal)
    parts = []
    if terms and not policy:
        coverage = "changed"
        parts = _agreement_segments(tx, strategy, terms, roles, start, end, assets, research, execution,
                                    verified, formal, by_date)
    result = _evaluate_terms(tx, sid, policy, assets, samples, service, coverage)
    if fixed is not None:
        result["fixed"] = fixed
    manager = roles.get("manager", [])
    responsible = subject_at(manager, first) if len(manager) == 1 else None
    return dict(agreements=terms, roles=roles, formal=formal, segments=parts, **result,
                evaluated_manager=responsible if coverage == "eligible" else None)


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
