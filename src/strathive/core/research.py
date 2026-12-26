"""Append-only decisions and hypotheses.

Keep private inputs out of instruction revisions, generic activity payloads and
the execution feed. Only the trusted owner path can bind a user response.
"""
from decimal import Decimal, localcontext
import re

from . import advisory, ownership
from .instructions import decision_evidence
from .research_history import summary
from .replay import cycle_at, cycle_id
from .rules import money_text, require, timestamp, to_cents
from .strategies import method_digest, state_at, version_at


def security(symbol):
    return bool(re.fullmatch(r"(?:SH|SZ|BJ)\.[0-9]{6}", symbol))


def _version(tx, strategy, when):
    version = version_at(tx, strategy, when)
    return version["id"] if version else None


def _versions(tx, sid, kind, number):
    rows = tx.find(kind + "_revision", strategy_id=sid, **{kind + "_id": number})
    require(rows, "unknown research record in this strategy", "not_found")
    return rows


def version(tx, sid, kind, number, revision, *, latest=False):
    rows = _versions(tx, sid, kind, number)
    require(0 < revision <= len(rows) and (not latest or revision == len(rows)),
            "research revision changed", "revision_conflict")
    return rows[revision - 1]


def _inputs(values, now, at):
    if not values:
        return []
    decision_evidence({"data_v1": values}, now)
    result = []
    for item in values:
        visible = timestamp(item["available_at"])
        acquired = timestamp(item["acquired_at"]) if item.get("acquired_at") else now
        require(visible <= acquired <= now, "invalid acquisition time")
        if item.get("observed_at"):
            require(timestamp(item["observed_at"]) <= acquired, "observation after acquisition")
        # A user-supplied earlier acquisition timestamp cannot backdate a receipt.
        use = "retrospective" if acquired > at or visible > at or now > at else "declared"
        result.append(dict(item, available_at=visible, acquired_at=acquired, received_at=now, provenance=use))
    return result


_CREATE = {"thesis", "invalidation", "scope", "symbols", "condition", "evidence_source",
           "target_period", "event", "due_at", "previous_hypothesis_id"}
_UPDATE = {"hypothesis_id", "expected_revision"}
_FIELDS = {"create": _CREATE, "extract": (_CREATE - {"thesis"}) | {"decision_id", "decision_revision"},
           "evidence": _UPDATE, "observe": _UPDATE, "verify": _UPDATE | {"result"},
           "track": _UPDATE | {"tracking"}}


def hypothesis(app, tx, sid, source, operation, record, proof=None):
    """Substantive changes require a new claim. Re-evaluations preserve every previous result."""
    now = app.now()
    strategy = tx.get("strategy", sid)
    require(record.keys() <= _FIELDS[operation] | {"inputs", "reason"}, "unexpected fields for this operation")
    inputs = _inputs(record.get("inputs"), now, now)
    payload = dict(inputs=inputs, reason=record.get("reason", ""), version_id=_version(tx, strategy, now))
    if proof:
        payload.update(confirmation=proof, decided_by="user")
    if operation in {"create", "extract"}:
        require("due_at" in record, "provide a review deadline, also for event-triggered claims")
        due = timestamp(record["due_at"])
        if operation == "create":
            require(record.get("thesis", "").strip(), "thesis required")
        else:
            require("decision_id" in record and "decision_revision" in record, "decision revision required")
            original = version(tx, sid, "decision", record["decision_id"], record["decision_revision"])
            note = original["payload"]
            require(note.get("thesis", "").strip(), "no original thesis to extract")
            payload.update(thesis=note["thesis"], invalidation=note.get("invalidation", ""),
                           original_decision_id=original["decision_id"], original_revision=original["revision"],
                           original_received_at=original["received_at"], original_version_id=note["version_id"])
            require(not note.get("invalidation") or record.get("invalidation", note["invalidation"]) == note["invalidation"],
                    "use a new claim to change the original invalidation")
        if "previous_hypothesis_id" in record:
            _versions(tx, sid, "hypothesis", record["previous_hypothesis_id"])
        payload.update({k: record[k] for k in record.keys() & _CREATE if k != "due_at"})
        payload["criteria_recorded_at"] = now
        number = tx.add("research_subject", strategy_id=sid, kind="hypothesis")["id"]
        revision, tracking, result = 1, "tracking", "pending"
    else:
        require(_UPDATE <= record.keys(), "hypothesis_id and expected_revision required")
        number = record["hypothesis_id"]
        previous = version(tx, sid, "hypothesis", number, record["expected_revision"], latest=True)
        revision = previous["revision"] + 1
        due, tracking, result = previous["due_at"], previous["tracking"], previous["result"]
        if operation == "track":
            require(record.get("tracking") and payload["reason"].strip(), "tracking state and reason required")
            tracking = record["tracking"]
        elif operation == "verify":
            require(record.get("result") and payload["reason"].strip(), "verification result and reason required")
            result = record["result"]
            require(result == "insufficient" or inputs, "verified outcomes require evidence")
        else:
            require(inputs, "evidence required")
            if operation == "observe":
                original = version(tx, sid, "hypothesis", number, 1)
                require(original["payload"].get("event"), "no event specified")
                due = min(due, now)
    return tx.add("hypothesis_revision", strategy_id=sid, hypothesis_id=number, revision=revision,
                  recorded_at=now, source=source, operation=operation, tracking=tracking, result=result,
                  due_at=due, payload=payload)


def _hypotheses(tx, sid, references, symbol):
    seen = set()
    resolved = []
    for ref in references:
        number = ref["hypothesis_id"]
        require(number not in seen, "duplicate hypothesis")
        seen.add(number)
        history = _versions(tx, sid, "hypothesis", number)
        require(0 < ref["revision"] <= len(history), "unknown hypothesis revision", "revision_conflict")
        # Pin the requested state, including the evidence behind a result carried into a later tracking update.
        history = history[:ref["revision"]]
        selected = history[-1]
        claim = history[0]["payload"]
        require(not claim.get("symbols") or symbol in claim["symbols"], "hypothesis outside security scope")
        pinned = dict(stance=ref.get("stance", "adopt"), hypothesis_id=number,
                      revision=ref["revision"], thesis=claim["thesis"], condition=claim.get("condition"),
                      invalidation=claim.get("invalidation"), scope=claim.get("scope"),
                      original_due_at=history[0]["due_at"], due_at=selected["due_at"], known_at=selected["recorded_at"],
                      tracking=selected["tracking"], result=selected["result"])
        pinned.update({k: claim[k] for k in ("event", "symbols", "target_period", "evidence_source") if k in claim})
        verification = next((r for r in reversed(history) if r["operation"] == "verify"), None)
        if verification:
            pinned["verification"] = dict(revision=verification["revision"], recorded_at=verification["recorded_at"],
                                          reason=verification["payload"]["reason"], inputs=verification["payload"]["inputs"])
        if selected is not verification:
            pinned.update(reason=selected["payload"]["reason"], inputs=selected["payload"]["inputs"])
        resolved.append(pinned)
    return resolved


def approval_facts(tx, sid, action, data):
    """The signed and displayed proposal pins all research being adopted."""
    if action == "hypothesis":
        record = data["record"]
        if "hypothesis_id" in record:
            base = version(tx, sid, "hypothesis", record["hypothesis_id"],
                           record.get("expected_revision", 0), latest=True)
            original = version(tx, sid, "hypothesis", record["hypothesis_id"], 1)
            return dict(thesis=original["payload"]["thesis"], previous_result=base["result"],
                        tracking=base["tracking"])
        if "decision_id" in record:
            original = version(tx, sid, "decision", record["decision_id"], record.get("decision_revision", 0))
            return dict(thesis=original["payload"].get("thesis"), invalidation=original["payload"].get("invalidation"))
        return {}
    facts = {}
    if action == "decision":
        detail = data["decision"]
        require(detail["action"] not in {"buy", "sell"}, "use an intent for trading decisions")
        symbol = detail["symbol"]
    else:
        detail = data.get("adoption")
        if detail is None:
            return {}
        require(data.get("decision") != "exception", "exception is not adoption")
        intent = advisory._revision(tx, sid, data["intent_id"], data["revision"], latest=True)
        symbol = intent["symbol"]
        if detail.get("adopt_check"):
            require(intent["thesis"].strip(), "no checked thesis to adopt")
            facts.update(thesis=intent["thesis"], invalidation=intent["invalidation"])
    facts["hypotheses"] = _hypotheses(tx, sid, detail.get("hypotheses", []), symbol)
    return facts


def environment(app, tx, strategy, now, prices):
    """Snapshot observed prices and actual pre-decision weights, distinct from a trial fill."""
    assets, orders, _ = advisory._basis(tx, strategy)
    env = dict(ledger_as_of=now, open_instructions=advisory.open_orders(app, tx, orders, now),
               source="system", prices={}, positions={}, weights={}, cash=None, net_assets=None)
    if not assets:
        return env
    sid = strategy["id"]
    if any(e["effective_at"] > now for e in tx.range("ledger_event", "effective_at", now, None, strategy_id=sid)):
        return dict(env, unavailable="future_ledger_events")
    counts = {p["symbol"]: p["quantity"] for p in assets["positions"]}
    quotes = {k: v for k, v in app._current_prices(prices, now).items()
              if v.get("adjustment", "none") == "none"}
    missing = sorted(counts.keys() - quotes.keys())
    env.update(positions=counts, prices=quotes, missing_prices=missing, cash=assets["cash"])
    if not missing:
        with localcontext() as ctx:
            ctx.prec = 50
            values = {s: Decimal(quotes[s]["price"]) * count for s, count in counts.items()}
            total = sum(values.values(), Decimal(assets["cash"]))
            env.update(net_assets=money_text(to_cents(total)),
                       weights={s: format(v / total, ".8f") if total > 0 else None for s, v in values.items()})
    return env


def _decision(tx, strategy, source, detail, at, now, env, *, activity_id=None, item=None,
              proof=None, intent=None, fingerprint=None):
    sid, symbol, action = strategy["id"], detail["symbol"], detail["action"]
    require(0 < len(symbol.strip()) <= 128, "decision subject required")
    if action in {"buy", "sell", "hold"}:
        require(security(symbol), "use a market-qualified symbol")
    state = state_at(tx, strategy, at)
    require(state == "active" or (state == "paused" and action == "withdraw" and proof)
            or (state == "liquidating" and action in {"sell", "withdraw", "decline"})
            or (state == "draft" and action not in {"buy", "sell"}),
            "strategy cannot make this decision", "ledger_conflict")
    number = detail.get("decision_id")
    old = None
    if intent:
        rows = tx.find("research_subject", strategy_id=sid, kind="decision", intent_id=intent["intent_id"])
        if rows:
            number = rows[0]["id"]
            old = _versions(tx, sid, "decision", number)[-1]
    elif number is not None:
        old = version(tx, sid, "decision", number, detail.get("expected_revision", 0), latest=True)
        require(not old["payload"].get("intent_id"), "revise a trade intent through its own confirmation")
        require(old["symbol"] == symbol and old["occurred_at"] <= at, "revision cannot change subject or precede it")
        require(old["action"] not in {"withdraw", "decline"}, "start a new decision after completion")
        require(not ({old["payload"].get("side"), action} >= {"buy", "sell"}), "new direction needs a new decision")
    else:
        require("expected_revision" not in detail, "missing decision_id")
    if "previous_decision_id" in detail:
        require(not old, "use previous_decision_id only for new decisions")
        _versions(tx, sid, "decision", detail["previous_decision_id"])
    if "cycle_id" in detail or "cycle_revision" in detail:
        from .close_projection import cycle_ref
        require("cycle_id" in detail and "cycle_revision" in detail and
                cycle_ref(tx, sid, symbol, detail["cycle_id"], detail["cycle_revision"]),
                "cycle revision unavailable in this strategy")
    refs = _hypotheses(tx, sid, detail.get("hypotheses", []), symbol)
    if action in {"adopt", "question", "stop"}:
        require(refs and all(h["stance"] == action for h in refs), "explicit hypothesis stance required")
    adopted = [h for h in refs if h["stance"] == "adopt"]
    inputs = _inputs(detail.get("inputs"), at if proof else now, at)
    if proof:
        inputs = [dict(item, provenance="signed", confirmed_at=at, received_at=now) for item in inputs]
    payload = {k: v for k, v in detail.items() if k not in {"decision_id", "expected_revision", "symbol", "action"}}
    side = intent["side"] if intent else (action if action in {"buy", "sell"} else
                                        old["payload"].get("side") if old else None)
    if old and not proof and not detail.get("logic_changed") and (
            "thesis" not in detail or detail["thesis"] == old["payload"].get("thesis")):
        for name in ("target_quantity", "thesis", "invalidation", "rule"):
            if name in old["payload"]:
                payload.setdefault(name, old["payload"][name])
    payload.update(version_id=_version(tx, strategy, at), environment=env, side=side,
                   actor="user" if proof else source, owner=ownership.decision_owner(tx, sid),
                   inputs=inputs, hypotheses=refs, retrospective=at < now and not proof)
    if at < now:
        payload["environment"] = dict(env, source="at_receipt")
    if env["positions"].get(symbol) and not payload["retrospective"] and not detail.get("cycle_id") and (
            refs or action == "hold"):
        held = cycle_at(tx, strategy["account_id"], sid, symbol, at)
        if held:
            payload["held_cycle_id"] = cycle_id(sid, symbol, held)
    if fingerprint:
        payload["group_digest"] = fingerprint
    if proof:
        payload["confirmation"] = proof
    if intent:
        payload.update(intent_id=intent["intent_id"], intent_revision=intent["revision"],
                       checked_at=intent["recorded_at"], check_activity_id=intent["activity_id"],
                       scenario_price=intent["price"], checked_quantity=intent["quantity"],
                       checks=intent["checks"], checked_environment=intent.get("observed"))
    gaps = []
    if not payload.get("reason", "").strip() and not (payload.get("rule") and inputs):
        gaps.append("reason")
    entering = action == "buy" and not env["positions"].get(symbol)
    if entering or detail.get("logic_changed"):
        if not (payload.get("thesis", "").strip() or adopted):
            gaps.append("thesis")
        if not (payload.get("invalidation", "").strip() or any(h["invalidation"] for h in adopted)):
            gaps.append("invalidation")
    if payload["retrospective"] or any(i["provenance"] == "retrospective" for i in inputs):
        gaps.append("retrospective")
    if not inputs and not adopted and not payload.get("rule"):
        gaps.append("adopted_inputs")
    if action == "hold" and not env["positions"].get(symbol):
        gaps.append("unverified_position")
    if security(symbol) and symbol not in env["prices"]:
        gaps.append("observed_price")
    payload["gaps"] = gaps
    if number is None:
        number = tx.add("research_subject", strategy_id=sid, kind="decision",
                        intent_id=intent["intent_id"] if intent else None)["id"]
    return tx.add("decision_revision", strategy_id=sid, decision_id=number,
                  revision=old["revision"] + 1 if old else 1, occurred_at=at, received_at=now,
                  source=source, action=action, symbol=symbol, activity_id=activity_id, item=item, payload=payload)


def _reference(row):
    return dict(decision_id=row["decision_id"], revision=row["revision"], gaps=row["payload"]["gaps"])


def manager_activity(app, tx, args, decisions, prices):
    sid = args["strategy_id"]
    require(args["kind"] == "decision" and 1 <= len(decisions) <= 100, "one to 100 decisions required")
    strategy = tx.get("strategy", sid)
    duplicate = args["external_event_id"] and tx.find(
        "strategy_activity", strategy_id=sid, source=args["source"], external_event_id=args["external_event_id"])
    row = app.add_activity(**args)
    # The external source ID identifies this entire group, not one child.
    digest = method_digest(decisions)
    records = tx.find("decision_revision", strategy_id=sid, activity_id=row["id"])
    if records:
        require(records[0]["payload"]["group_digest"] == digest, "different decision group", "request_conflict")
    else:
        require(not duplicate, "event already recorded without decisions", "request_conflict")
        now = row["received_at"]
        env = environment(app, tx, strategy, now, prices)
        for index, decision in enumerate(decisions, 1):
            item = {"reason": args["summary"], **decision, "external_event_id": args["external_event_id"],
                    "execution_id": args["execution_id"]}
            records.append(_decision(tx, strategy, args["source"], item, row["occurred_at"], now, env,
                                     activity_id=row["id"], item=index, fingerprint=digest))
    return dict(row, decisions=[_reference(r) for r in records])


def manager_order(app, tx, method, args, sid, decision, number, revision, prices):
    strategy = tx.get("strategy", sid)
    now = app.now()
    env = environment(app, tx, strategy, now, prices)
    if decision is not None and "data_v1" in (args.get("evidence") or {}):
        evidence = dict(args["evidence"])
        decision_evidence(evidence, now)
        inputs = evidence.pop("data_v1")
        evidence.pop("data_v1_sha256", None)
        require("inputs" not in decision, "use either decision.inputs or evidence.data_v1")
        decision = dict(decision, inputs=inputs)
        args = dict(args, evidence=evidence)
    order = getattr(app, method)(**args)
    if decision is not None:
        require(number is None and revision is None, "choose an existing decision or provide a new one")
        row = _decision(tx, strategy, args["source"], {"reason": args["reason"], **decision}, now, now, env)
    else:
        require(number and revision, "both decision_id and decision_revision required")
        row = version(tx, sid, "decision", number, revision, latest=True)
    require((row["symbol"], row["action"]) == (order["symbol"], order["side"]),
            "decision must match instruction", "ledger_conflict")
    tx.add("decision_order", strategy_id=sid, decision_revision_id=row["id"],
           instruction_revision_id=order["revision_record"]["id"])
    return dict(order, decision=_reference(row))


def user_decision(app, tx, sid, agent, detail, proof, *, response=None, intent=None, env=None):
    now = app.now()
    strategy = tx.get("strategy", sid)
    if env is None:
        env = environment(app, tx, strategy, now, {})
    row = _decision(tx, strategy, agent, detail, proof["confirmed_at"], now, env, proof=proof, intent=intent,
                    activity_id=response["activity_id"] if response else None, item=1 if response else None)
    if response and response["instruction_revision_id"]:
        tx.add("decision_order", strategy_id=sid, decision_revision_id=row["id"],
               instruction_revision_id=response["instruction_revision_id"])
    return _reference(row)


def link(app, tx, source, *, strategy_id, trade_id, decision_id, decision_revision, reason, expected_link_id):
    require(reason.strip(), "reason required")
    fills = tx.find("trade", strategy_id=strategy_id, id=trade_id)
    require(fills, "unknown fill in strategy", "not_found")
    fill = fills[0]
    history = tx.find("decision_fill", strategy_id=strategy_id, trade_id=trade_id)
    require(expected_link_id == (history[-1]["id"] if history else None),
            "association changed", "revision_conflict")
    target = None
    if decision_id is None or decision_revision is None:
        require(decision_id is decision_revision is None and history and history[-1]["decision_revision_id"],
                "no explicit link to remove")
    else:
        row = version(tx, strategy_id, "decision", decision_id, decision_revision)
        require((row["symbol"], row["action"]) == (fill["symbol"], fill["side"]), "trade and decision differ")
        target = row["id"]
        if fill["instruction_revision_id"]:
            links = tx.find("decision_order", instruction_revision_id=fill["instruction_revision_id"])
            require(not links or links[0]["decision_revision_id"] == target,
                    "conflict with instruction decision", "ledger_conflict")
    return tx.add("decision_fill", strategy_id=strategy_id, trade_id=trade_id, source=source,
                  decision_revision_id=target, reason=reason, recorded_at=app.now())
