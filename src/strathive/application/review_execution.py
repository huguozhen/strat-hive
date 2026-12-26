"""Private, read-only execution cohorts. The signed review keeps its original definitions."""
from collections import Counter, defaultdict
from decimal import Decimal

from strathive.core.instructions import OPEN, STATUS
from strathive.core.ownership import decision_owner


def coverage(count, total):
    return dict(count=count, total=total, rate=format(Decimal(count) / total, ".8f") if total else None)


def orders(app, tx, report, views):
    """Select overlapping cohorts by ID, including dormant carry-ins and voided fills."""
    sid = report["strategy_id"]
    start, end = (report["window"][key] for key in ("start", "as_of"))
    execution = report["execution"]
    plans = tx.range("instruction", "created_at", None, end, strategy_id=sid)
    ids = [p["id"] for p in plans]
    revisions = tx.range("instruction_revision", "created_at", None, end, instruction_id=ids)
    owner = {r["id"]: r["instruction_id"] for r in revisions}
    first = {r["instruction_id"]: r for r in revisions if r["number"] == 1}
    current = {r["instruction_id"]: r for r in revisions}
    final = {e["instruction_id"]: e for e in tx.range("instruction_event", "recorded_at", None, end,
                                                       instruction_id=ids) if e["action"] in STATUS}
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


def evidence(report):
    research = report["research"]
    assignments = {trade_id: status for status, ids in research["target_coverage"].items() for trade_id in ids}
    links = {t["trade_id"]: (group["decision_id"], t)
             for group in research["executions"] for t in group["fills"]}
    items = []
    for trade in report["execution"]["fills"]:
        key = trade["id"]
        number, link = links.get(key, (None, {}))
        at = link.get("linked_at")
        status = assignments[key]
        items.append(dict(trade_id=key, instruction_id=trade["instruction_id"],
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
                gaps=[dict(decision_id=d["decision_id"], revision=d["revision"],
                           received_at=d["received_at"], occurred_at=d["occurred_at"],
                           gaps=d["payload"]["gaps"]) for d in decisions if d["payload"]["gaps"]],
                due_hypotheses=research["due"])
