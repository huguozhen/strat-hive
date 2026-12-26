"""Method boundaries proven by published closes and the intervening ledger events."""
from .assessment import close, segments


def _cash_boundary(row, changes, blocked):
    # The opening lots and all intervening movements come from the same close replay.
    # An empty position at the switch alone does not prove an unchanged cash interval.
    left = row["opening_at"]
    if blocked or row["stale"] or row["provisional"]:
        return "unverified"
    # A single close interval can cross midnight, a weekend or a holiday.
    if row["starts_strategy"] or not row["previous_date"] or left != close(row["previous_date"]):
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
    assets = report["assets"]
    blocked = report["blocked"] or assets["status"] != "complete"
    versions = {v["id"]: v for v in tx.find("strategy_version", strategy_id=report["strategy_id"],
                                             id=[e["version_id"] for e in events])}
    names = []
    for v in versions.values():
        label = v["definition"].get("parameters", {}).get("method_label")
        names.append(dict(version_id=v["id"], number=v["number"],
                          method_label=label if isinstance(label, str) else None))
    brokers = [r for r in tx.range("event_log", "occurred_at", None, assets.get("ending_at"),
                                   strategy_id=report["strategy_id"], name="instruction.noted")
               if r["data"].get("broker")] if rows else []
    proof, aligned = [], {}
    for row in rows:
        left, right = row["opening_at"], row["ending_at"]
        cuts = [e for e in events if left < e["effective_at"] < right]
        if not cuts:
            continue
        times = [e["effective_at"] for e in cuts]
        reason = _cash_boundary(row, times, blocked)
        if not reason:
            for at in times:
                if any(r["occurred_at"] == at for r in brokers):
                    reason = "ambiguous_order"
                    break
                known = {r["instruction_id"]: r["data"]["broker"] for r in brokers if r["occurred_at"] < at}
                if any(b["status"] != "cleared" for b in known.values()):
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
    parts = segments(assets, adjusted, "version_id")
    for part in parts:
        boundary = next((e for e in reversed(events) if aligned.get(e["id"]) == part["start"]), None)
        if boundary:
            part["start"] = boundary["effective_at"]
    return dict(versions=names, boundaries=proof, segments=parts)
