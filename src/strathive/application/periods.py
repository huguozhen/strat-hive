"""Reproducible review windows, including windows with no trades or no finished closes."""
from datetime import datetime, timedelta
from decimal import Decimal

from strathive.core import advisory_review, ownership, research_history
from strathive.core.instructions import STATUS
from strathive.core.liquidation import exit_mark
from strathive.core.replay import snapshot_at
from strathive.core.review_format import PERIOD_VERSION, is_period
from strathive.core.rules import require, timestamp

from . import archive, review_attribution, review_execution
from .assessment import (PerformanceStage, applicable, attribution, close, digest, evaluate, local_day,
                         period_benchmark, segments, subject_at)


def window(now, start=None, as_of=None, start_date=None, end_date=None, series="default", mode="close"):
    require(series.strip() and len(series) <= 128, "specify a short report series")
    if start_date or end_date:
        require(start_date and end_date and not (start or as_of) and mode == "close",
                "choose either first/last session or a time window")
        start, as_of = start_date + "T00:00:00+08:00", close(end_date)
    require(start and as_of, "both start and as_of are required")
    start, end = timestamp(start), timestamp(as_of)
    require(start <= end <= now and datetime.fromisoformat(end)-datetime.fromisoformat(start) <= timedelta(days=3660),
            "invalid, future or too long period")
    return dict(start=start, as_of=end, series=series, mode=mode, start_date=start_date, end_date=end_date)


def empty_assets(reason):
    return dict(period={}, since_start={}, positions=[], daily=[], references=[],
                status="unavailable", reasons=[reason])


def _point(tx, strategy, instant):
    """Exact current facts at a boundary. No network, extrapolation or forward price."""
    sid = strategy["id"]
    state = snapshot_at(tx, strategy["account_id"], instant, include_legacy_flows=True)["strategies"][str(sid)]
    if state.get("closing"):
        return state["closing"]["ending_value"], state, "return"
    if not state["positions"]:
        return state["cash"], state, "cash"
    day = local_day(instant)
    if instant == close(day):
        rows = archive.history(tx, sid, day, day)
        if rows and not rows[0]["stale"]:
            return rows[0]["ending_value"], state, "close"
    # A funding mark is exact only if no other asset event followed it at that instant.
    events = tx.find("ledger_event", account_id=strategy["account_id"], effective_at=instant)
    if events:
        flow = next((f for f in state.get("cash_flows", []) if f["event_id"] == events[-1]["id"]), None)
        if flow:
            return flow["value_after"], state, "funding"
        if instant == strategy["started_at"] and events[-1]["kind"] in {"start", "close"}:
            return state["initial_capital"], state, "start"
    return None, state, "no_mark"


def _exact(tx, strategy, start, end):
    left = max(start, strategy["started_at"])
    right = min(end, strategy.get("closed_at") or end)
    if left >= right:
        return empty_assets("outside_lifetime")
    from_start = left == strategy["started_at"]
    if from_start:
        state = snapshot_at(tx, strategy["account_id"], left, include_legacy_flows=True)["strategies"][str(strategy["id"])]
        first, a = state["initial_capital"], "start"
    else:
        first, _, a = _point(tx, strategy, left)
    last, state, b = _point(tx, strategy, right)
    if first is None or last is None:
        return empty_assets("exact_boundary_unavailable")
    flows = state.get("cash_flows", [])
    selected = [f for f in flows if from_start or left < f["effective_at"] <= right]
    return dict(empty_assets("intraday_without_daily_attribution"), status="partial",
                opening_at=left, ending_at=right, period=archive.totals(first, last, selected),
                since_start=archive.totals(state["initial_capital"], last, flows),
                references=[dict(at=left, source=a, value=first), dict(at=right, source=b, value=last)])


def _asset_window(tx, strategy, scope, *, summary=False):
    sid = strategy["id"]
    start, end = scope["start"], scope["as_of"]
    if not strategy["started_at"] or strategy["started_at"] > end:
        return empty_assets("strategy_not_started")
    if scope["start_date"]:
        dates = [scope["start_date"], scope["end_date"]]
    else:
        dates, reason = archive.window_dates(tx, sid, start, end)
        if reason and scope["mode"] != "exact":
            return empty_assets(reason)
    if scope["mode"] == "exact" and dates and close(dates[0]) == start:
        dates = dates[1:]
    if not dates:
        return _exact(tx, strategy, start, end) if scope["mode"] == "exact" else empty_assets("no_completed_valuation")
    result = archive.period(tx, sid, dates[0], dates[-1], summary=summary)
    if scope["mode"] == "exact" and (result.get("opening_at"), result.get("ending_at")) != (start, end):
        return dict(_exact(tx, strategy, start, end), covered_closes=dict(
            first=dates[0], last=dates[-1]))
    return result


def _matches(row, scope):
    return row["snapshot"].get("window") == scope


def earlier_items(tx, sid, scope):
    """A later result supersedes earlier item states without editing old reports."""
    states = {}
    for items in tx.prior_review_items(sid, scope["series"], scope["start"]):
        for item in items:
            states[item["id"]] = item
    return [v for v in states.values() if v["state"] == "open"]


def _items(content, current, previous):
    rows = {i["id"]: i for i in current}
    if previous:
        rows.update({i["id"]: i for i in previous["snapshot"]["items"]})
    additions = content.get("followups", [])
    require(isinstance(additions, list) and len(additions) <= 100, "too many follow-ups")
    for item in additions:
        require(isinstance(item, dict) and set(item) <= {"id", "question", "owner", "condition", "state", "result", "evidence"}
                and all(isinstance(v, str) and v.strip() for v in item.values()) and "id" in item,
                "each follow-up requires a stable text id")
        key = item["id"]
        before = rows.get(key, {})
        updated = {"state": "open", **before, **item}
        require(all(updated.get(k) for k in ("question", "owner", "condition")), "missing follow-up details")
        require(updated["state"] in {"open", "done"} and
                (updated["state"] != "done" or (updated.get("result") and updated.get("evidence"))),
                "closing an item requires result and evidence")
        require(before.get("state") != "done" or updated == before, "retain completed follow-ups")
        rows[key] = updated
    return list(rows.values())


def _history(tx, sid, start, end):
    result = {}
    for table, key in (("strategy_version_event", "methods"), ("strategy_state_event", "states")):
        rows = tx.range(table, "effective_at", None, end, strategy_id=sid)
        result[key] = [r for r in rows if r["effective_at"] < start][-1:] + [
            r for r in rows if r["effective_at"] >= start]
    return result


def _execution_context(app, tx, sid, execution, views, view):
    """Keep dates of receipt, instruction completion and effective fills on their own axes."""
    start, end = execution["start"], execution["end"]
    plans = tx.range("instruction", "created_at", None, end, strategy_id=sid)
    ids = [p["id"] for p in plans]
    events = tx.range("instruction_event", "recorded_at", None, end, instruction_id=ids)
    final = {e["instruction_id"]: e for e in events if e["action"] in STATUS}
    revisions = tx.range("instruction_revision", "created_at", None, end, instruction_id=ids)
    current = {r["instruction_id"]: r for r in revisions}
    terminal = []
    for plan in plans:
        key = plan["id"]
        event = final.get(key)
        if event:
            when, status = event["recorded_at"], STATUS[event["action"]]
        else:
            when, status = current[key]["terms"]["valid_until"], "expired"
        if start <= when <= end:
            if status == "completed" and key not in views:
                views[key] = app._instruction_view(tx, plan, end)
            terminal.append(dict(instruction_id=key, at=when, status=status, created_at=plan["created_at"],
                                 completion_needs_review=views.get(key, {}).get("completion_needs_review", False)))
    execution["entered_terminal"] = terminal
    # Historical terminal events survive correction. Only verified outcomes count in the rate.
    pending = [v for v in views.values() if v["completion_needs_review"]]
    execution["completion_needs_review"] = [
        dict(instruction_id=v["id"], filled_quantity=v["filled_quantity"],
             shortfall=v["completion_target"] - v["filled_quantity"]) for v in pending]
    uncertain = sum(v["created_at"] >= start for v in pending)
    execution["reported_completed_count"] = execution["completed_count"]
    execution["reported_completion_denominator"] = execution["completion_denominator"]
    execution["completed_count"] -= uncertain
    execution["completion_denominator"] -= uncertain
    n = execution["completion_denominator"]
    execution["completion_rate"] = format(Decimal(execution["completed_count"]) / n, ".8f") if n else None
    execution["created_count"] = sum(execution["instruction_counts"].values())

    if view not in {"full", "execution"}:
        return {}

    # The receiving week can refer back to an earlier transaction without counting its cash twice.
    receipts = tx.range("ledger_event", "effective_at", None, end, strategy_id=sid, kind=["trade", "adjustment"])
    execution["late_receipts"] = [
        dict(event_id=r["id"], kind=r["kind"], effective_at=r["effective_at"], recorded_at=r["details"]["recorded_at"])
        for r in receipts if r["effective_at"] < start and start <= r["details"].get("recorded_at", "") <= end]
    execution["corrections_received"] = [
        dict(audit_id=r["id"], trade_id=r["trade_id"], action=r["action"], recorded_at=r["recorded_at"],
             previous_at=r["previous"]["effective_at"], corrected_at=(r["result"] or {}).get("effective_at"))
        for r in tx.range("trade_audit", "recorded_at", start, end, strategy_id=sid)]
    if view == "execution":
        execution["orders"] = review_execution.orders(app, tx, sid, execution, views, plans, revisions, final)
    return {r["id"]: r["details"].get("recorded_at") for r in receipts}


def _facts(app, tx, strategy, scope, view):
    """Shared financial and execution checks, independent of report generation."""
    sid = strategy["id"]
    start, end = scope["start"], scope["as_of"]
    known = app.now()
    assets = _asset_window(tx, strategy, scope, summary=view != "full")
    trades = app._trade_list(tx, strategy_id=sid, start=start, end=end)
    views = {}
    execution = app._execution_summary(tx, sid, end, start, trades=trades, plan_views=views,
                                       activities=view in {"full", "materials"})
    recorded = _execution_context(app, tx, sid, execution, views, view)
    # Ledger trust is assessed independently of the last valuation worker run.
    cutoff = assets.get("ending_at") or end
    flags = {}
    if strategy["account_id"]:
        account = tx.get("account", strategy["account_id"])
        read_trust = app._trust_reader(tx, account, max(cutoff, end), known)
        for instant in dict.fromkeys((cutoff, end)):
            trust, _ = read_trust(instant, strategy_id=sid)
            flags[instant] = [k for k in ("pending_issues", "pending_facts", "different") if trust.get(k)]
    trust_flags = sorted(set(flags.get(cutoff, []) + flags.get(end, [])))
    if execution["completion_needs_review"]:
        trust_flags.append("completion_needs_review")
    if "invalidated_carried_close" in assets["reasons"]:
        trust_flags.append("invalidated_carried_close")
    facts = dict(strategy_id=sid, window=scope, known_at=known, assets=assets, execution=execution,
                 trust_flags=trust_flags, blocked=bool(trust_flags or assets["status"] in {"stale", "provisional"}),
                 trust_by_cutoff=dict(assets=flags.get(cutoff, []), behavior=flags.get(end, [])))
    return facts, trades, recorded


def _research(tx, sid, scope, trades):
    research_view = research_history.summary(tx, sid, scope["start"], scope["as_of"])
    coverage = research_view["target_coverage"]
    fill_ids = {trade["id"] for trade in trades}
    coverage["unlinked"] = sorted(fill_ids.difference(*coverage.values()))
    return research_view


def _evaluate(app, tx, strategy, facts, trades, formal=None):
    scope, assets = facts["window"], facts["assets"]
    sid, start, end = strategy["id"], scope["start"], scope["as_of"]
    research_view = _research(tx, sid, scope, trades)
    if formal is None:
        formal = app.performance_stage == PerformanceStage.ASSESSMENT
    assessment = evaluate(tx, strategy, start, end, assets, research_view,
                          dict(facts["execution"], fills=trades), not facts["trust_flags"],
                          by_date=bool(scope["start_date"]), formal=formal)
    timeline = _history(tx, sid, min(start, assets.get("opening_at") or start), end)
    facts.update(research=research_view, assessment=assessment, history=timeline)
    facts["attribution"] = dict(attribution(assets),
        managers=segments(assets, assessment["roles"].get("manager", []), "subject"),
        methods=segments(assets, timeline["methods"], "version_id"))


def _benchmark(tx, facts):
    scope, assets, sid = facts["window"], facts["assets"], facts["strategy_id"]
    first = assets.get("opening_at") or scope["start"]
    rows = tx.range("assessment", "effective_at", None, scope["as_of"], strategy_id=sid)
    terms = applicable(rows, min(scope["start"], first), scope["as_of"])
    policy = terms[0] if len(terms) == 1 and terms[0]["effective_at"] <= first else None
    return period_benchmark(tx, sid, policy, assets)


def comparison(app, tx, strategy, scope, private, summary):
    """A comparison never needs a signed draft, previous follow-ups or advisory narratives."""
    facts, trades, _ = _facts(app, tx, strategy, scope, "compare")
    if private and not summary:
        _evaluate(app, tx, strategy, facts, trades)
    else:
        facts["attribution"] = attribution(facts["assets"])
        if private:
            facts["benchmark"] = _benchmark(tx, facts)
    return facts


def _summary(tx, facts, private):
    sid, scope, assets = facts["strategy_id"], facts["window"], facts["assets"]
    start, end = scope["start"], scope["as_of"]
    result = dict(assets={k: assets.get(k) for k in ("status", "reasons", "period", "since_start",
                                                     "opening_at", "ending_at")})
    split = attribution(assets)
    ranked = split["by_security"]
    top = [p for p in ranked if Decimal(p["contribution"]) > 0][:3]
    bottom = [p for p in reversed(ranked) if Decimal(p["contribution"]) < 0][:3]
    others = [p for p in ranked if p not in top and p not in bottom]
    known = sum((Decimal(p["contribution"]) for p in others), Decimal(0))
    missing = [p["symbol"] for p in assets["positions"] if p["contribution"] is None]
    result["attribution"] = dict(split, by_security=top + bottom, other_count=len(others),
                                 other_contribution=None if missing or not assets["daily"] else format(known, ".2f"),
                                 missing_symbols=missing)
    if private:
        execution = facts["execution"]
        decisions = tx.range("decision_revision", "occurred_at", start, end, strategy_id=sid)
        first = sum(d["revision"] == 1 for d in decisions)
        latest = {h["hypothesis_id"]: h for h in tx.range(
            "hypothesis_revision", "recorded_at", None, end, strategy_id=sid)}
        due = [key for key, row in latest.items() if row["due_at"] <= end and row["result"] == "pending"
               and row["tracking"] == "tracking"]
        result["research"] = dict(first_decisions=first, revisions=len(decisions)-first, due=due,
                                  gap_counts=review_execution.gap_counts(decisions))
        result["execution"] = {k: execution[k] for k in ("created_count", "trade_count", "unlinked_trade_count",
                                                         "completion_needs_review")}
        result["execution"]["deviation_trade_ids"] = [r["trade_id"] for r in execution["deviations"]]
        result.update(outstanding=earlier_items(tx, sid, scope), benchmark=_benchmark(tx, facts))
    return result


def read_view(app, tx, strategy, scope, view, private, materials_until):
    """Read one unsaved view. Only the full v2 draft may issue a save signature."""
    facts, trades, recorded = _facts(app, tx, strategy, scope, view)
    sid, assets = strategy["id"], facts["assets"]
    result = {k: facts[k] for k in ("strategy_id", "window", "known_at", "blocked", "trust_flags")}
    result.update(view=view, assets=dict(status=assets["status"], reasons=assets["reasons"]))
    if view == "summary":
        result.update(_summary(tx, facts, private))
    elif view == "execution":
        facts["research"] = _research(tx, sid, scope, trades)
        result.update(review_execution.execution_facts(tx, facts, trades, recorded))
    elif view == "materials":
        result["materials"] = review_execution.materials(tx, facts, materials_until)
    elif view == "methods":
        start = min(scope["start"], assets.get("opening_at") or scope["start"])
        facts["history"] = _history(tx, sid, start, scope["as_of"])
        rows = archive.history(tx, sid, assets["start_date"], assets["end_date"]) if assets["daily"] else []
        result["methods"] = review_attribution.methods(tx, facts, rows)
    return result


def analysis(app, tx, strategy, scope, *, formal=None):
    """Generate the original v2 material without binding its signature to the read time."""
    facts, trades, recorded = _facts(app, tx, strategy, scope, "full")
    _evaluate(app, tx, strategy, facts, trades, formal)
    sid, start, end = strategy["id"], scope["start"], scope["as_of"]
    assets, execution, research_view = facts["assets"], facts["execution"], facts["research"]
    roles = facts["assessment"]["roles"]
    cutoff = assets.get("ending_at") or end
    decisions = research_view["decisions"] + research_view["earlier_decisions"]
    # An order filled this week can predate more than one change of manager.
    if decisions:
        managers = tx.range("mandate", "effective_at", None, end, strategy_id=sid, role="manager")
        for decision in decisions:
            decision["manager_at_decision"] = subject_at(managers, decision["occurred_at"])
    execution["fills"] = [
        {**{k: r.get(k) for k in ("id", "effective_at", "symbol", "side", "price", "quantity", "total_fees",
                                    "instruction_id", "instruction_revision_id", "execution_version_id", "decision_version_id")},
         "recorded_at": recorded.get(r["id"]),
         "received_after_window": recorded[r["id"]] > end if recorded.get(r["id"]) else None,
         "manager_at_fill": subject_at(roles.get("manager", []), r["effective_at"]),
         "executor_mandate": subject_at(roles.get("execution", []), r["effective_at"])}
        for r in trades]
    material = {k: facts[k] for k in ("assets", "execution", "research", "assessment", "history",
                                       "trust_flags", "trust_by_cutoff", "attribution")}
    material["outstanding"] = earlier_items(tx, sid, scope)
    if ownership.decision_owner(tx, sid, as_of=end) == "user":
        advisory = advisory_review.review(app, tx, sid, start, end, trades=trades, include_signature=False)
        material["advisory"] = {k: v for k, v in advisory.items() if k not in {"signature", "known_at"}}
    since = assets.get("since_start", {})
    performance = dict(since, as_of=assets.get("ending_at"), status=assets["status"])
    mark = exit_mark(tx, sid, cutoff)
    if mark:
        phase = dict(exploration=None, liquidation=None, lifetime=since.get("profit"), boundary=mark["effective_at"])
        values = [mark["value"], since.get("opening_value"), since.get("net_cash_flow"), since.get("ending_value")]
        if all(x is not None for x in values):
            value, opening, flows, ending = map(Decimal, values)
            phase.update(exploration=format(value-opening-flows, ".2f"), liquidation=format(ending-value, ".2f"))
        performance["phase_profit"] = phase
    material["performance"] = performance
    signatures = {k: digest(v) for k, v in material.items()}
    return dict(format_version=PERIOD_VERSION, strategy_id=sid, window=scope, known_at=facts["known_at"], **material,
                signature=digest([PERIOD_VERSION, sid, scope, signatures]), sections=signatures,
                blocked=facts["blocked"])


def save(app, tx, sid, scope, expected, previous_id, content, *, advisory=False, kind="review"):
    strategy = tx.get("strategy", sid)
    if advisory:
        require(ownership.decision_owner(tx, sid) == "user", "requires a user-led strategy", "forbidden")
    rows = [r for r in tx.find("strategy_review", strategy_id=sid, as_of=scope["as_of"]) if _matches(r, scope)]
    previous = rows[-1] if rows else None
    require(previous_id == (previous["id"] if previous else None), "cite the latest review in this series",
            "revision_conflict")
    require(not previous or str(content.get("correction_reason") or "").strip(), "state the reason for a revision")
    result = analysis(app, tx, strategy, scope)
    require(expected == result["signature"], "review inputs changed; read the period again", "revision_conflict")
    result["items"] = _items(content, result["outstanding"], previous)
    if previous:
        result["changed_sections"] = changes(previous["snapshot"], result)
    if advisory:
        require("advisory" in result, "review predates user ownership", "forbidden")
    if advisory and "delivery" in content:
        require(not result["blocked"], "resolve pending issues before scheduled save", "revision_conflict")
        facts = result["advisory"]
        totals = result["research"]["totals"]
        changed = bool(content.get("needs_attention") or facts["activities"] or facts["trades"]
                       or totals["first_decisions"] or totals["revisions"])
        result["notify"] = content["delivery"] == "notify" or (content["delivery"] == "changes" and changed)
    return tx.add("strategy_review", strategy_id=sid, kind=kind, created_at=app.now(), as_of=scope["as_of"],
                  signature=expected, previous_id=previous_id, content=content, snapshot=result)


def changes(old, new):
    return sorted(k for k, value in new["sections"].items() if old["sections"].get(k) != value)


def status(app, tx, row, *, cache=None):
    snap = row["snapshot"]
    strategy = tx.get("strategy", row["strategy_id"])
    superseded = tx.has_revision(row["strategy_id"], row["id"])
    if not is_period(snap):
        return dict(row, stale=superseded or row["signature"] != app._report_signature(tx, strategy, row["as_of"]))
    # A later rollout change alone never promotes an old descriptive report to a formal one.
    formal = snap["assessment"].get("formal", True)
    key = (row["strategy_id"], digest(snap["window"]), formal)
    updated = cache.get(key) if cache is not None else None
    if updated is None:
        updated = analysis(app, tx, strategy, snap["window"], formal=formal)
        if cache is not None:
            cache[key] = {k: updated[k] for k in ("signature", "sections", "blocked")}
    changed = changes(snap, updated)
    return dict(row, changed_sections=changed, superseded=superseded, blocked=updated["blocked"],
                stale=bool(superseded or updated["blocked"] or row["signature"] != updated["signature"]))
