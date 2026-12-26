"""Append-only strategy research, hypothetical fills and trusted user responses.

These activity kinds are private to these use cases. Generic strategy notes cannot
create a decision or link a trade even if their free text claims otherwise.
"""
from decimal import Decimal, localcontext

from .instructions import OPEN
from .ownership import decision_owner, record
from .rules import LedgerError, decimal, money_text, quantity, require, timestamp, to_cents
from .strategies import method_digest


RESEARCH = "advisory_research"
CHECK = "advisory_check"
RESPONSE = "advisory_response"
LINK = "advisory_link"
KINDS = [RESEARCH, CHECK, RESPONSE, LINK]


def user_strategy(tx, strategy_id):
    strategy = tx.get("strategy", strategy_id)
    require(decision_owner(tx, strategy_id) == "user", "requires a user-led strategy", "forbidden")
    require(strategy["status"] != "closed", "strategy closed", "ledger_conflict")
    return strategy


def _record(tx, strategy_id, source, at, kind, summary, **facts):
    return entry(record(tx, strategy_id, at, source, kind, summary, **facts))


def entry(row):
    return dict(activity_id=row["id"], strategy_id=row["strategy_id"], source=row["source"],
                kind=row["kind"], summary=row["summary"], recorded_at=row["received_at"],
                version_id=row["version_id"], **row["evidence"])


def _history(tx, strategy_id, kind):
    return [entry(row) for row in tx.find("strategy_activity", strategy_id=strategy_id, kind=kind)]


def _revision(tx, strategy_id, intent_id, revision, *, latest=False):
    require(type(intent_id) is int and intent_id > 0 and type(revision) is int and revision > 0,
            "positive intent_id and revision required")
    rows = [r for r in _history(tx, strategy_id, CHECK) if r["intent_id"] == intent_id]
    require(rows, "unknown intent in this strategy", "not_found")
    require(revision <= len(rows) and (not latest or revision == len(rows)),
            f"check changed (current revision {len(rows)})", "revision_conflict")
    return rows[revision - 1]


def note(app, tx, strategy_id, source, summary, *, user_view, evidence, counterargument,
         next_check, check_at, intent_id, revision):
    user_strategy(tx, strategy_id)
    require(summary.strip(), "research summary required")
    if intent_id is not None or revision is not None:
        _revision(tx, strategy_id, intent_id, revision)
    now = app.now()
    if check_at is not None:
        check_at = timestamp(check_at)
        require(check_at > now and next_check.strip(), "future check requires a question and time")
    return _record(tx, strategy_id, source, now, RESEARCH, summary, user_view=user_view,
                   evidence=evidence, counterargument=counterargument, next_check=next_check,
                   check_at=check_at, intent_id=intent_id, revision=revision)


def validate_rules(definition):
    """Advisory policy lives in the immutable strategy method, separate from monitoring."""
    params = definition.get("parameters", {})
    require(isinstance(params, dict), "parameters must be an object")
    rules = params.get("advisory", {})
    require(isinstance(rules, dict) and rules.keys() <= {
        "max_position_weight", "require_invalidation", "check_cash", "review_items"},
        "invalid advisory rules")
    if "max_position_weight" in rules:
        require(decimal(rules["max_position_weight"], "max_position_weight", positive=True) <= 1,
                "max_position_weight must be at most 1")
    for key in ("check_cash", "require_invalidation"):
        require(key not in rules or type(rules[key]) is bool, f"{key} must be boolean")
    questions = rules.get("review_items", [])
    require(isinstance(questions, list) and all(isinstance(q, str) and q.strip() for q in questions),
            "review_items must be a list of questions")
    return rules


def _basis(tx, strategy):
    """Bind approvals to the same strategy facts. Do not expose an account-wide revision."""
    sid = strategy["id"]
    account = tx.get("account", strategy["account_id"]) if strategy["account_id"] else None
    assets = account["current"]["strategies"][str(sid)] if account else None
    # A terminal instruction can still have a live broker order. The trader's
    # subsequent clearing report bumps its revision and invalidates this basis.
    orders = tx.find("instruction", strategy_id=sid)
    rates = [account["commission_rate"], account["etf_commission_rate"]] if account else []
    digest = method_digest([strategy["revision"], strategy["status"], assets, rates, orders])
    return assets, orders, digest


def open_orders(app, tx, orders, now):
    result = []
    for order in orders:
        view = app._instruction_view(tx, order, now)
        live = (view["broker"] or {}).get("status") in ("working", "cancelling")
        if view["status"] not in OPEN | {"suspended"} and not live:
            continue
        result.append({k: view[k] for k in ("id", "symbol", "side", "status", "remaining_quantity",
                                          "broker", "check_orders", "execution_ref")})
    return result


def estimate(app, tx, strategy, now, symbol, side, count, price, invalidation, prices):
    """One hypothetical fill. Quote and scenario prices are kept separate."""
    sid = strategy["id"]
    # An older strategy may have opaque parameters. Flag the gap without inventing a pass.
    try:
        rules = validate_rules(strategy["definition"])
        checks = {}
    except LedgerError:
        rules = {}
        checks = {"method": "invalid_configuration"}
    assets, orders, digest = _basis(tx, strategy)
    result = dict(checks=checks, rules=rules, basis=digest, ledger_as_of=now,
                  open_instructions=open_orders(app, tx, orders, now), broker_capacity="unverified")
    if not assets:
        checks["assets"] = "not_applicable"
        return result
    require(all(e["effective_at"] <= now for e in tx.find("ledger_event", strategy_id=sid)),
            "future ledger events prevent current checks", "state_not_current")
    fees = app.strategy_fees(sid, security=symbol, side=side, count=count, price=price, effective_at=now)["estimate"]
    positions = {p["symbol"]: p["quantity"] for p in assets["positions"]}
    before = positions.get(symbol, 0)
    after = before + (count if side == "buy" else -count)
    cash = Decimal(assets["cash"]) + Decimal(fees["cash_delta"])
    needed = set(positions) - {symbol}
    prices = {k: v for k, v in app._current_prices(prices, now).items()
              if k in needed and v.get("adjustment", "none") == "none"}
    missing = sorted(needed - prices.keys())
    # An open order can consume cash or shares. Do not imply a broker-side check.
    pending = any(o["check_orders"] or o["remaining_quantity"] for o in result["open_instructions"])
    checks["cash"] = ("conflict" if cash < 0 else "unknown" if pending else "pass")
    checks["quantity"] = ("conflict" if after < 0 else "unknown" if pending else "pass")
    if side == "buy" and rules.get("require_invalidation"):
        checks["invalidation"] = "provided" if invalidation.strip() else "unknown"
    if rules.get("review_items"):
        # Text-only questions need the user's judgement even when arithmetic checks pass.
        checks["review_items"] = "unknown"
    with localcontext() as ctx:
        ctx.prec = 60
        value = Decimal(price) * after
        other = sum(Decimal(mark["price"]) * positions[key] for key, mark in prices.items())
        total = cash + value + other if not missing and after >= 0 else None
        weight = value / total if total is not None and total > 0 else None
        if weight is None:
            checks["valuation"] = "unknown"
        if "max_position_weight" in rules:
            limit = Decimal(rules["max_position_weight"])
            checks["max_position_weight"] = (
                "not_applicable" if side == "sell" else
                "unknown" if weight is None else
                "conflict" if value > limit * total else "unknown" if pending else "pass")
        result.update(cash_before=assets["cash"], cash_after=str(cash), quantity_before=before,
                      quantity_after=after, positions=positions, estimate=fees, prices=prices,
                      missing_prices=missing, net_assets_after=money_text(to_cents(total)) if total is not None else None,
                      weight_after=format(weight, ".8f") if weight is not None else None)
    return result


def check(app, tx, strategy_id, source, *, security, side, count, price, intent_id, expected_revision,
          thesis, invalidation, counterargument, evidence, valid_until, prices):
    strategy = user_strategy(tx, strategy_id)
    now = app.now()
    require(strategy["status"] in {"draft", "active"} or
            (strategy["status"] == "liquidating" and side == "sell"),
            "strategy cannot start this trade plan", "ledger_conflict")
    require(side in ("buy", "sell"), "invalid side")
    count = quantity(count)
    price = str(decimal(price, "price", positive=True))
    if valid_until is not None:
        valid_until = timestamp(valid_until)
        require(now < valid_until, "intent has expired")
    instrument = app._instrument(tx, security)
    symbol = instrument["symbol"]
    if intent_id is None:
        require(expected_revision is None, "omit expected_revision for a new intent")
        intent_id = 1 + max((r["intent_id"] for r in _history(tx, strategy_id, CHECK)), default=0)
        revision = 1
    else:
        prior = _revision(tx, strategy_id, intent_id, expected_revision, latest=True)
        require((prior["symbol"], prior["side"]) == (symbol, side), "new symbol or side requires a new intent")
        revision = prior["revision"] + 1
    from .research import environment
    scenario = estimate(app, tx, strategy, now, symbol, side, count, price, invalidation, prices)
    scenario["observed"] = environment(app, tx, strategy, now, prices)
    return _record(tx, strategy_id, source, now, CHECK, f"D{intent_id} v{revision} {symbol} {side} {count} × {price}",
                   intent_id=intent_id, revision=revision, symbol=symbol, side=side, quantity=count, price=price,
                   thesis=thesis, invalidation=invalidation, counterargument=counterargument, evidence=evidence,
                   valid_until=valid_until, **scenario)


def checked(tx, strategy_id, intent_id, revision, now):
    """Recheck in the same write transaction, before touching any instruction."""
    strategy = user_strategy(tx, strategy_id)
    review = _revision(tx, strategy_id, intent_id, revision, latest=True)
    require(review["basis"] == _basis(tx, strategy)[2], "strategy facts changed, check again", "revision_conflict")
    require(not review["valid_until"] or now < review["valid_until"], "intent has expired", "ledger_conflict")
    return review


def respond(app, tx, strategy_id, source, confirmation, *, intent_id, revision, decision,
            reason="", exception="", valid_until=None, instruction_id=None, adoption=None, environment=None):
    """Only called by the authenticated user command handler, never a generic activity."""
    user_strategy(tx, strategy_id)
    now = app.now()
    require(isinstance(confirmation, dict) and confirmation, "user confirmation required")
    require(decision in ("accept", "defer", "decline", "withdraw", "exception"), "unknown response")
    require(isinstance(reason, str) and isinstance(exception, str), "reason and exception must be text")
    require(decision != "exception" or exception.strip(), "exception scope required")
    require(not exception or decision in ("accept", "exception"), "unexpected exception")
    # When delegating an instruction, checked() ran just before the order changed.
    if instruction_id is None and decision in ("accept", "exception"):
        review = checked(tx, strategy_id, intent_id, revision, now)
    else:
        review = _revision(tx, strategy_id, intent_id, revision, latest=True)
    end = timestamp(valid_until) if valid_until else review["valid_until"]
    if decision in ("accept", "exception"):
        require(end is None or now < end, "response expired")
        require(not review["valid_until"] or end <= review["valid_until"], "response exceeds intent validity")
    order_revision = None
    if instruction_id is not None:
        require(decision == "accept", "only an accepted intent can be submitted")
        orders = tx.find("instruction", strategy_id=strategy_id, id=instruction_id,
                         symbol=review["symbol"], side=review["side"])
        require(orders, "instruction does not match intent")
        order_revision = app._current_instruction_revision(tx, orders[0])["id"]
    event = _record(tx, strategy_id, source, now, RESPONSE, f"D{intent_id} v{revision} {decision}",
                    intent_id=intent_id, revision=revision, decision=decision, reason=reason, exception=exception,
                    valid_until=end, confirmation=confirmation, instruction_id=instruction_id,
                    instruction_revision_id=order_revision)
    if decision != "exception":
        from .research import user_decision
        detail = dict(symbol=review["symbol"], action=review["side"] if decision == "accept" else decision,
                      reason=reason, **{k: v for k, v in (adoption or {}).items() if k != "adopt_check"})
        if (adoption or {}).get("adopt_check"):
            detail.update(thesis=review["thesis"], invalidation=review["invalidation"])
        if instruction_id:
            detail["target_quantity"] = tx.get("instruction_revision", order_revision)["terms"]["quantity_max"]
        event["decision_ref"] = user_decision(app, tx, strategy_id, source, detail, confirmation,
                                              response=event, intent=review, env=environment)
    return event


def link(app, tx, strategy_id, source, confirmation, *, trade_id, intent_id, revision, expected_link_id=None):
    """Associate real fills. The append-only association never touches quantity or execution progress."""
    user_strategy(tx, strategy_id)
    require(isinstance(confirmation, dict) and confirmation, "link evidence required")
    fills = tx.find("trade", strategy_id=strategy_id, id=trade_id)
    require(fills, "unknown fill in this strategy", "not_found")
    fill = fills[0]
    previous = next((r for r in reversed(_history(tx, strategy_id, LINK)) if r["trade_id"] == trade_id), None)
    if intent_id is not None or revision is not None:
        review = _revision(tx, strategy_id, intent_id, revision)
        require((review["symbol"], review["side"]) == (fill["symbol"], fill["side"]),
                "trade and intent differ", "ledger_conflict")
        if fill["instruction_revision_id"]:
            linked = [r for r in _history(tx, strategy_id, RESPONSE)
                      if r["instruction_revision_id"] == fill["instruction_revision_id"]]
            require(all((r["intent_id"], r["revision"]) == (intent_id, revision) for r in linked),
                    "trade already assigned through its instruction", "ledger_conflict")
    else:
        require(previous and previous["intent_id"], "no explicit link to remove")
    if previous and (previous["intent_id"], previous["revision"]) == (intent_id, revision):
        return previous
    require(expected_link_id == (previous["activity_id"] if previous else None),
            "association changed, verify latest link first", "revision_conflict")
    return _record(tx, strategy_id, source, app.now(), LINK, f"Trade #{trade_id}", trade_id=trade_id,
                   intent_id=intent_id, revision=revision, confirmation=confirmation, previous_id=expected_link_id)


def associate_receipt(app, tx, receipt, source, request_id, intent_id, revision):
    """An ambiguous reference must not lose a valid, already-received broker fill."""
    try:
        event = link(app, tx, receipt["strategy_id"], source, {"request_id": request_id},
                     trade_id=receipt["id"], intent_id=intent_id, revision=revision)
    except LedgerError as exc:
        if exc.code not in {"invalid_input", "not_found", "ledger_conflict", "revision_conflict", "forbidden"}:
            raise
        receipt["warning"] = receipt.get("warning", "") + "已记账，复核关联待核。请核对原成交，不要重新录入。"
        receipt["intent_link_error"] = exc.code
    else:
        receipt["intent_link"] = {k: event[k] for k in ("intent_id", "revision", "activity_id")}
