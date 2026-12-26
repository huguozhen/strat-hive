"""Optional private projections. Read in the base report transaction, never saved or sent."""
from collections import defaultdict

from strathive.core.rules import require, timestamp
from . import archive, review_attribution, review_benchmark, review_costs
from .assessment import local_day
from .review_execution import evidence, orders


def materials(tx, report, options):
    scope = report["window"]
    sid = report["strategy_id"]
    known = report["known_at"]
    end = scope["as_of"]
    day = local_day(end)
    last = timestamp(day + "T23:59:59.999999+08:00")
    limit = min(last, known) if scope["end_date"] else end
    until = timestamp(options["materials_until"]) if "materials_until" in options else limit
    require(end <= until <= min(last, known), "materials must end on the same day, within known time")
    base = report["execution"]["activities"]
    # References only. A later receipt for an earlier event belongs to the original
    # business window. Never promote the appendix into the signed decision cohort.
    extra = [a for a in tx.range("strategy_activity", "occurred_at", end, until, strategy_id=sid)
             if a["occurred_at"] > end and a["received_at"] <= known]
    plans = [dict(instruction_id=p["id"], symbol=p["symbol"], side=p["side"], created_at=p["created_at"])
             for p in tx.range("instruction", "created_at", end, until, strategy_id=sid) if p["created_at"] > end]
    decisions = tx.range("decision_revision", "occurred_at", end, until, strategy_id=sid)
    references = [dict(decision_id=d["decision_id"], revision=d["revision"], action=d["action"],
                       activity_id=d["activity_id"], occurred_at=d["occurred_at"], received_at=d["received_at"])
                  for d in decisions if d["occurred_at"] > end and d["received_at"] <= known]
    patrols = defaultdict(list)
    sections = defaultdict(list)
    for a in base + extra:
        detail = a.get("evidence") or {}
        if a["kind"] == "no_signal":
            topic = detail.get("topic")
            patrols[(a["source"], topic if isinstance(topic, str) else "")].append(a["id"])
        if a["occurred_at"] > end:
            section = detail.get("review_section")
            if section not in ("summary", "followup", "next_plan"):
                section = "other"
            sections[section].append(a["id"])
    return dict(asset_cutoff=report["assets"].get("ending_at"), behavior_cutoff=end,
                materials_until=until, known_at=known, activities=extra, decisions=references,
                plans=plans, sections=dict(sections), late_activity_ids=[a["id"] for a in base if a["received_at"] > end],
                received_after_cutoff=[a["id"] for a in extra if a["received_at"] > until],
                patrols=[dict(source=s, topic=t, count=len(ids), activity_ids=ids)
                         for (s, t), ids in patrols.items()])


def build(app, tx, report, views, trades, options):
    assets = report["assets"]
    rows = (archive.history(tx, report["strategy_id"], assets["start_date"], assets["end_date"])
            if assets["daily"] else [])
    proof = evidence(report)
    reference = (review_benchmark.describe(options["reference"], assets, report["known_at"])
                 if "reference" in options else None)
    return dict(version=1, reference=reference, saved=False, base_signature=report["signature"],
                blocked=report["blocked"], orders=orders(app, tx, report, views),
                evidence=proof, costs=review_costs.fees(tx, report, trades, proof),
                methods=review_attribution.methods(tx, report, rows),
                holdings=review_attribution.static_positions(report, rows, options),
                materials=materials(tx, report, options))
