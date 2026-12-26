"""Project research against effective ledger events without creating accounting facts."""
from collections import Counter, defaultdict
from decimal import Decimal

from . import advisory, advisory_review
from .replay import cycle_id, snapshot_at
from .rules import money_text, require, timestamp


def _fill_target(linked, group, responses, at):
    """Keep the linked version, but judge cumulative fills against the target known at execution."""
    detail = linked["payload"]
    if detail.get("intent_id"):
        key = detail["intent_id"], detail["intent_revision"]
        facts = advisory_review.response_at(responses[key], at)
        current = next((r for r in group if r["activity_id"] == facts["prior_acceptance_id"]), None)
    else:
        # At equal timestamps the linked revision is the only evidence of ordering.
        current = next((r for r in reversed(group) if r["received_at"] < at or
                        (r["id"] == linked["id"] and r["received_at"] == at)), None)
        prior = bool(current and current["action"] == linked["action"] and not current["payload"]["retrospective"]
                     and linked["received_at"] <= at and not detail["retrospective"])
        facts = dict(prior_decision=prior, outside_validity=False)
    valid = current and facts["prior_decision"] and not facts["outside_validity"]
    goal = current["payload"].get("target_quantity") if valid else None
    status = "invalid_decision" if not valid else "missing_target" if goal is None else "assessed"
    return current, dict(**facts, target_revision=current["revision"] if valid else None,
                         target_quantity=goal, target_status=status)


def _executions(tx, sid, decisions, start, end):
    """Join explicit, same-strategy links. Observe cycle identities in the canonical replay."""
    grouped = defaultdict(list)
    by_revision = {}
    by_intent = {}
    for row in decisions:
        grouped[row["decision_id"]].append(row)
        by_revision[row["id"]] = row
        detail = row["payload"]
        if detail.get("intent_id") and row["action"] in {"buy", "sell"}:
            by_intent[detail["intent_id"], detail["intent_revision"]] = row

    plans = defaultdict(list)
    orders = {}
    assignments = {}
    links = tx.find("decision_order", strategy_id=sid)
    revisions = {r["id"]: r for r in tx.find("instruction_revision", id=[
        ref["instruction_revision_id"] for ref in links if ref["decision_revision_id"] in by_revision])}
    for ref in links:
        assignments[ref["instruction_revision_id"]] = ref["decision_revision_id"]
        row = by_revision.get(ref["decision_revision_id"])
        if row is None:
            continue
        rev = revisions[ref["instruction_revision_id"]]
        if rev["created_at"] <= end:
            orders[rev["id"]] = row
            plans[row["decision_id"]].append(dict(instruction_id=rev["instruction_id"],
                                                    instruction_revision_id=rev["id"], terms=rev["terms"],
                                                    created_at=rev["created_at"], revision=row["revision"]))
    explicit = {}
    history = defaultdict(list)
    last = {}
    direct_links = tx.find("decision_fill", strategy_id=sid)
    future = {e["id"] for e in tx.find("ledger_event", strategy_id=sid,
                                      id=[r["trade_id"] for r in direct_links]) if e["effective_at"] > end}
    for ref in direct_links:
        if ref["trade_id"] in future:
            continue
        row = by_revision.get(ref["decision_revision_id"])
        previous = last.get(ref["trade_id"])
        numbers = {r["decision_id"] for r in (row, previous) if r}
        for number in numbers:
            history[number].append(ref)
        last[ref["trade_id"]] = row
        explicit[ref["trade_id"]] = (row, ref)
    responses = defaultdict(list)
    if by_intent:
        for ref in tx.find("strategy_activity", strategy_id=sid, kind=[advisory.LINK, advisory.RESPONSE]):
            note = ref["evidence"]
            key = note["intent_id"], note["revision"]
            if ref["kind"] == advisory.RESPONSE:
                responses[key].append(advisory.entry(ref))
            else:
                explicit[note["trade_id"]] = (by_intent.get(key), ref)

    fills = defaultdict(list)
    conflicts = defaultdict(list)
    window_conflicts = set()
    active = {}
    cycle_ids = set()
    strategy = tx.get("strategy", sid)
    if strategy["started_at"] and strategy["started_at"] <= end:
        def see(event, trade, account, unallocated, strategies):
            state = strategies[sid]
            if trade and trade["strategy_id"] == sid:
                symbol = trade["symbol"]
                order = orders.get(trade["instruction_revision_id"])
                direct, link = explicit.get(trade["id"], (None, None))
                primary = order or direct
                if primary:
                    number = primary["decision_id"]
                    from_instruction = assignments.get(trade["instruction_revision_id"])
                    from_link = (link or {}).get("decision_revision_id")
                    if (order and direct and (order["decision_id"] != direct["decision_id"] or
                            order["payload"].get("intent_revision") != direct["payload"].get("intent_revision"))) or (
                            from_instruction and from_link and from_instruction != from_link) or (
                            primary["symbol"], primary["action"]) != (symbol, trade["side"]):
                        for ident in {r["decision_id"] for r in (order, direct) if r}:
                            conflicts[ident].append(trade["id"])
                        if event["effective_at"] >= start:
                            window_conflicts.add(trade["id"])
                    else:
                        cycle = state.cycles.get(symbol) or active.get(symbol)
                        current, target = _fill_target(primary, grouped[number], responses, event["effective_at"])
                        if direct and not order and current and target.get("prior_acceptance_id"):
                            # An explicit intent link addresses a check, not its most recent re-acceptance.
                            primary = current
                        fills[number].append(dict(
                            trade_id=trade["id"], effective_at=event["effective_at"], revision=primary["revision"],
                            quantity=trade["quantity"], price=trade["price"], fees=money_text(sum(trade["fees"].values())),
                            instruction_revision_id=trade["instruction_revision_id"],
                            linked_at=(link.get("recorded_at") or link.get("received_at")) if link else None,
                            link_id=link["id"] if link else None, cycle_id=cycle_id(sid, symbol, cycle), **target))
            if not event or sid in {event["strategy_id"], event["successor_strategy_id"]}:
                active.clear()
                active.update(state.cycles)
                cycle_ids.update(cycle_id(sid, symbol, origin) for symbol, origin in state.cycles.items())

        snapshot_at(tx, strategy["account_id"], end, observer=see)

    results = {}
    for number, group in grouped.items():
        trades = fills[number]
        quantity = 0
        for trade in trades:
            quantity += trade["quantity"]
            target = trade["target_quantity"]
            trade["cumulative_quantity"] = quantity
            trade["quantity_over_target"] = max(0, quantity - target) if target is not None else None
        known = (t["quantity_over_target"] for t in trades if t["quantity_over_target"] is not None)
        latest = group[-1]
        goal = latest["payload"].get("target_quantity") if latest["action"] in {"buy", "sell"} else None
        weighted = sum(Decimal(t["price"]) * t["quantity"] for t in trades)
        stale = {d["payload"][k] for d in group for k in ("cycle_id", "held_cycle_id")
                 if k in d["payload"] and d["payload"][k] not in cycle_ids}
        results[number] = dict(decision_id=number, instructions=plans[number], fills=trades,
                               cycle_refs_to_review=sorted(stale), link_history=history[number],
                               needs_review=conflicts[number], filled_quantity=quantity, target_quantity=goal,
                               remaining_quantity=max(0, goal - quantity) if goal is not None else None,
                               window_conflicts=[i for i in conflicts[number] if i in window_conflicts],
                               window_filled_quantity=sum(t["quantity"] for t in trades if t["effective_at"] >= start),
                               average_price=format(weighted / quantity, ".8f") if quantity else None,
                               quantity_over_target=max(known, default=None))
    return results, {symbol: cycle_id(sid, symbol, opening) for symbol, opening in active.items()}


def _target_coverage(executions, start):
    """Only unambiguous, auditable targets contribute to coverage. The caller knows all fills."""
    coverage = dict(assessed=set(), missing_target=set(), invalid_decision=set(), needs_review=set())
    for execution in executions:
        coverage["needs_review"].update(execution["window_conflicts"])
        for fill in execution["fills"]:
            if fill["effective_at"] >= start:
                # A disputed earlier attribution also makes this cumulative quantity uncertain.
                status = "needs_review" if execution["needs_review"] else fill["target_status"]
                coverage[status].add(fill["trade_id"])
    return {key: sorted(ids) for key, ids in coverage.items()}


def decision_overruns(executions, start, end):
    """Count an affected decision once, only in windows where an actual excess fill occurred."""
    return sum(any(start <= t["effective_at"] <= end and t["quantity_over_target"] for t in e["fills"])
               for e in executions if not e["needs_review"])


def _applications(decisions, executions, active):
    applied = defaultdict(list)
    current = defaultdict(dict)
    for row in decisions:
        detail, symbol = row["payload"], row["symbol"]
        for ref in detail["hypotheses"]:
            key, stance = ref["hypothesis_id"], ref["stance"]
            cycles = {t["cycle_id"] for t in executions[row["decision_id"]]["fills"]
                      if t["revision"] == row["revision"]}
            if detail.get("cycle_id"):
                cycles.add(detail["cycle_id"])
            if detail.get("held_cycle_id"):
                cycles.add(detail["held_cycle_id"])
            applied[key].append(dict(decision_id=row["decision_id"], revision=row["revision"],
                                     hypothesis_revision=ref["revision"], symbol=symbol, stance=stance,
                                     at=row["occurred_at"], cycles=sorted(cycles)))
            if stance == "stop":
                current[key].pop(symbol, None)
            elif stance == "adopt" and active.get(symbol) in cycles:
                current[key][symbol] = active[symbol]
    return applied, current


def _criteria_status(history):
    """A deadline or a publication trigger alone says nothing about what would count as success."""
    claim = history[0]["payload"]
    if not any(claim.get(k, "").strip() for k in ("condition", "invalidation")):
        return "missing"
    registered = claim["criteria_recorded_at"]
    if registered >= history[-1]["due_at"]:
        return "retrospective"
    for row in history:
        proof = row["payload"]["inputs"]
        if row["operation"] in {"observe", "verify"} and proof and all(
                item["available_at"] <= registered for item in proof):
            return "retrospective"
    return "prior"


def _claims(tx, sid, decisions, executions, active, end, hypothesis_id=None):
    histories = defaultdict(list)
    filters = dict(strategy_id=sid)
    if hypothesis_id is not None:
        filters["hypothesis_id"] = hypothesis_id
    for row in tx.range("hypothesis_revision", "recorded_at", None, end, **filters):
        histories[row["hypothesis_id"]].append(row)
    applied, current = _applications(decisions, executions, active)
    for key, history in histories.items():
        entry = history[-1]
        claim = history[0]["payload"]
        needs_check = entry["due_at"] <= end and entry["result"] == "pending"
        waiting = bool(claim.get("event") and not any(h["operation"] == "observe" for h in history))
        yield dict(hypothesis_id=key, revision=entry["revision"], tracking=entry["tracking"],
                   result=entry["result"], due_at=entry["due_at"], due=needs_check and entry["tracking"] == "tracking",
                   waiting_for_publication=needs_check and waiting, recorded_at=entry["recorded_at"],
                   claim=claim, history=history, applications=applied[key], current_positions=current[key],
                   criteria_status=_criteria_status(history))


def summary(tx, strategy_id, start, end):
    """Period membership follows business time. Unrelated later activity leaves this view unchanged."""
    rows = tx.range("decision_revision", "occurred_at", None, end, strategy_id=strategy_id)
    selected = [d for d in rows if d["occurred_at"] >= start]
    counts = Counter(d["action"] for d in selected)
    executions, active = _executions(tx, strategy_id, rows, start, end) if rows else ({}, {})
    focus = {r["decision_id"] for r in selected}
    focus.update(k for k, e in executions.items() if e["window_filled_quantity"] or e["needs_review"]
                 or e["cycle_refs_to_review"] or any(p["created_at"] >= start for p in e["instructions"]))
    executions_in_window = [v for k, v in executions.items() if k in focus]
    claims = [h for h in _claims(tx, strategy_id, rows, executions, active, end)
              if h["due"] or start <= h["due_at"] <= end or h["recorded_at"] >= start
              or any(a["decision_id"] in focus for a in h["applications"])]
    due = [h["hypothesis_id"] for h in claims if h["due"]]
    # Keep paused and stopped cases in the pre-registered cohort.
    scheduled = [h for h in claims if start <= h["due_at"] <= end]
    cohort = Counter(h["result"] for h in scheduled if h["criteria_status"] == "prior")
    first = [d for d in selected if d["revision"] == 1]
    groups = {(d["activity_id"], None if d["activity_id"] else d["decision_id"]) for d in first}
    return dict(decisions=selected, earlier_decisions=[d for d in rows if d["decision_id"] in focus
                                                     and d["occurred_at"] < start],
                executions=executions_in_window, target_coverage=_target_coverage(executions_in_window, start),
                hypotheses=claims, due=due,
                totals=dict(first_decisions=len(first), revisions=len(selected)-len(first), groups=len(groups),
                            holds=counts["hold"], deferred=counts["defer"], declined=counts["decline"],
                            missing_evidence=sum(bool(d["payload"]["gaps"]) for d in first),
                            decision_overruns=decision_overruns(executions_in_window, start, end),
                            unscored_hypotheses=len(scheduled) - sum(cohort.values()),
                            due=len(due), met=cohort["met"], missed=cohort["missed"],
                            insufficient=cohort["insufficient"], pending=cohort["pending"]))


def query(tx, sid, now, kind, number, symbol, start, as_of, due_only=False, tracking=None):
    begin = timestamp(start) if start else ""
    end = timestamp(as_of) if as_of else now
    require(begin <= end <= now, "invalid period")
    require(tracking in {None, "tracking", "paused", "stopped"}, "invalid tracking state")
    filters = dict(strategy_id=sid)
    if kind == "decision":
        if number is not None:
            filters["decision_id"] = number
        if symbol:
            filters["symbol"] = symbol
    rows = tx.range("decision_revision", "occurred_at", None, end, **filters)
    executions, active = _executions(tx, sid, rows, begin, end) if rows else ({}, {})
    if kind == "decision":
        items = [d for d in rows if d["occurred_at"] >= begin]
    else:
        items = [h for h in _claims(tx, sid, rows, executions, active, end, number)
                 if h["recorded_at"] >= begin and (not due_only or h["due"])
                 and (not tracking or h["tracking"] == tracking)
                 and (not symbol or symbol in h["claim"].get("symbols", [])
                      or any(a["symbol"] == symbol for a in h["applications"]))]
        items.sort(key=lambda h: (h["recorded_at"], h["hypothesis_id"]))
        executions = {}
    return items, executions
