"""Private execution facts and same-day materials for a single strategy."""
from collections import Counter, defaultdict
from decimal import Decimal

from strathive.core.instructions import OPEN
from strathive.core.ownership import decision_owner
from strathive.core.rules import require, timestamp
from .assessment import local_day
from .review_costs import fees


def coverage(count, total):
    return dict(count=count, total=total, rate=format(Decimal(count) / total, ".8f") if total else None)


def orders(app, tx, sid, execution, views, plans, revisions, final):
    """Select overlapping cohorts by ID, including dormant carry-ins and voided fills."""
    start, end = execution["start"], execution["end"]
    owner = {r["id"]: r["instruction_id"] for r in revisions}
    first = {r["instruction_id"]: r for r in revisions if r["number"] == 1}
    current = {r["instruction_id"]: r for r in revisions}
    links = {r["instruction_revision_id"]: r["decision_revision_id"]
             for r in tx.find("decision_order", strategy_id=sid)}
    changes = defaultdict(set)
    for audit in tx.range("trade_audit", "recorded_at", start, end, strategy_id=sid):
        for fact in (audit["previous"], audit["result"] or {}):
            key = owner.get(fact.get("instruction_revision_id"))
            if key:
                changes[key].add(audit["id"])
    late = defaultdict(list)
    receipts = [r["event_id"] for r in execution["late_receipts"] if r["kind"] == "trade"]
    for trade in tx.find("trade", strategy_id=sid, id=receipts):
        late[owner.get(trade["instruction_revision_id"])].append(trade["id"])
    rows = []
    for plan in plans:
        key = plan["id"]
        event = final.get(key)
        expiry = current[key]["terms"]["valid_until"]
        when = event["recorded_at"] if event else expiry
        created = plan["created_at"] >= start
        carry = not created and min(when, expiry) >= start
        terminal = start <= when <= end
        if not (created or carry or terminal or key in views or key in changes or key in late):
            continue
        view = views.get(key) or app._instruction_view(tx, plan, end)
        rev = view["revision_record"]
        terms = rev["terms"]
        lo, hi = terms["quantity_min"], terms["quantity_max"]
        qty = view["filled_quantity"]
        fills = [f for f in view["fills"] if f["effective_at"] >= start]
        rows.append(dict(instruction_id=key, symbol=plan["symbol"], side=plan["side"],
                         created_at=plan["created_at"], created=created, carry_in=carry,
                         entered_terminal=terminal, terminal_at=when if when <= end else None,
                         reason=event["reason"] if event else None, status=view["status"],
                         open_at_end=view["status"] in OPEN | {"suspended"},
                         first_decision_revision_id=links.get(first[key]["id"]),
                         instruction_revision_id=rev["id"], decision_revision_id=links.get(rev["id"]),
                         broker=view["broker"], check_orders=view["check_orders"],
                         progress=view["progress"], quantity_min=lo, quantity_max=hi,
                         minimum_shortfall=max(0, lo - qty), headroom=max(0, hi - qty),
                         filled_quantity=qty, authorized_quantity=view["authorized_quantity"],
                         window_quantity=sum(f["quantity"] for f in fills), fills=fills,
                         completion_needs_review=view["completion_needs_review"],
                         late_trade_ids=late[key], correction_ids=sorted(changes[key])))
    # The first submission is the only opportunity for initial coverage. A later revision
    # cannot promote an unattached order. User-led intents have a separate proof workflow.
    eligible = [r for r in rows if r["created"] and decision_owner(tx, sid, as_of=r["created_at"]) != "user"]
    missing = [r["instruction_id"] for r in eligible if not r["first_decision_revision_id"]]
    return dict(items=rows, cohorts={k: sum(bool(r[k]) for r in rows)
                                    for k in ("created", "carry_in", "fills", "entered_terminal", "open_at_end")},
                status=dict(Counter(r["status"] for r in rows)),
                progress=dict(Counter(r["progress"] for r in rows)),
                first_decision=coverage(len(eligible) - len(missing), len(eligible)),
                missing_first_decision=missing)


def gap_counts(decisions):
    """Count affected revisions by gap key. A revision can have several different gaps."""
    counts = Counter(reason=0, thesis=0, invalidation=0, adopted_inputs=0, retrospective=0,
                     observed_price=0, unverified_position=0)
    for decision in decisions:
        counts.update(set(decision["payload"]["gaps"]))
    return dict(counts)


def evidence(research, trades):
    assignments = {trade_id: status for status, ids in research["target_coverage"].items() for trade_id in ids}
    links = {t["trade_id"]: (group["decision_id"], t)
             for group in research["executions"] for t in group["fills"]}
    items = []
    for trade in trades:
        key = trade["id"]
        number, link = links.get(key, (None, {}))
        at = link.get("linked_at")
        status = assignments[key]
        items.append(dict(trade_id=key, instruction_id=trade.get("instruction_id"),
                          decision_id=number, revision=link.get("revision"), cycle_id=link.get("cycle_id"),
                          target_status=status, target_revision=link.get("target_revision"),
                          prior_decision=status in {"assessed", "missing_target"},
                          linked_at=at, linked_after_fill=at > trade["effective_at"] if at else None))
    total = len(items)
    decisions = research["decisions"] + research["earlier_decisions"]
    return dict(items=items, instruction=coverage(sum(bool(r["instruction_id"]) for r in items), total),
                linked=coverage(sum(bool(r["decision_id"]) for r in items), total),
                prior=coverage(sum(r["prior_decision"] for r in items), total),
                measurable=coverage(sum(r["target_status"] == "assessed" for r in items), total),
                distinct_decisions=len({r["decision_id"] for r in items if r["decision_id"]}),
                direct_trade_ids=[r["trade_id"] for r in items if not r["instruction_id"]],
                gap_counts=gap_counts(research["decisions"]),
                gaps=[dict(decision_id=d["decision_id"], revision=d["revision"],
                           received_at=d["received_at"], occurred_at=d["occurred_at"],
                           gaps=d["payload"]["gaps"]) for d in decisions if d["payload"]["gaps"]],
                due_hypotheses=research["due"])


def execution_facts(tx, report, trades, recorded):
    # Direct fills and cash adjustments may have no order to carry their receipt.
    execution = report["execution"]
    return dict(orders=execution["orders"], evidence=evidence(report["research"], trades),
                costs=fees(tx, report["strategy_id"], trades, recorded),
                late_receipts=execution["late_receipts"], corrections_received=execution["corrections_received"])


def materials(tx, report, until=None):
    """Select activities by occurrence. A late receipt for an earlier activity stays in its original window."""
    scope = report["window"]
    sid = report["strategy_id"]
    known = report["known_at"]
    end = scope["as_of"]
    limit = min(timestamp(local_day(end) + "T23:59:59.999999+08:00"), known)
    if until is None:
        until = limit if scope["end_date"] else end
    else:
        until = timestamp(until)
    require(end <= until <= limit, "materials must end on the same day, within known time")
    base = report["execution"]["activities"]
    extra = [a for a in tx.range("strategy_activity", "occurred_at", end, until, strategy_id=sid)
             if a["occurred_at"] > end and a["received_at"] <= known]
    plans = [dict(instruction_id=p["id"], symbol=p["symbol"], side=p["side"], created_at=p["created_at"])
             for p in tx.range("instruction", "created_at", end, until, strategy_id=sid) if p["created_at"] > end]
    decisions = tx.range("decision_revision", "occurred_at", end, until, strategy_id=sid)
    references = [dict(decision_id=d["decision_id"], revision=d["revision"], action=d["action"],
                       activity_id=d["activity_id"], occurred_at=d["occurred_at"], received_at=d["received_at"])
                  for d in decisions if d["occurred_at"] > end and d["received_at"] <= known]
    return dict(asset_cutoff=report["assets"].get("ending_at"), behavior_cutoff=end,
                materials_until=until, known_at=known, activities=extra, decisions=references, plans=plans,
                late_activity_ids=[a["id"] for a in base if end < a["received_at"] <= known],
                received_after_cutoff=[a["id"] for a in extra if a["received_at"] > until])
