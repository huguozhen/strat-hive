"""A decision is counted once per intent, independently of its number of fills."""
from collections import Counter, defaultdict

from .advisory import CHECK, KINDS, LINK, RESPONSE, entry, user_strategy
from .review_format import is_period
from .rules import money, money_text, require


def _key(row):
    return row["intent_id"], row["revision"]


def response_at(decisions, at):
    """Shared by the advisory and research views of an actual fill, including withdrawn intentions."""
    prior = [r for r in decisions if r["recorded_at"] <= at and r["decision"] != "exception"]
    last = prior[-1] if prior else None
    acceptance = next((r for r in reversed(prior) if r["decision"] == "accept"), None)
    accepted = bool(last and last["decision"] == "accept")
    return dict(prior_decision=accepted, prior_response=last["decision"] if last else None,
                prior_acceptance_id=acceptance["activity_id"] if acceptance else None,
                outside_validity=bool(accepted and last["valid_until"] and last["valid_until"] <= at),
                decision_after_trade=any(r["decision"] == "accept" and r["recorded_at"] > at for r in decisions))


def _trade_evidence(trade, checks, responses, links, orders):
    """Explicit links can be corrected. Never guess a link by symbol, date or amount."""
    link = links.get(trade["id"])
    explicit = _key(link) if link and link["intent_id"] is not None else None
    order = orders.get(trade["instruction_revision_id"])
    key = order or explicit
    check = checks.get(key)
    row = {k: trade[k] for k in ("id", "symbol", "side", "quantity", "price", "gross", "total_fees", "effective_at")}
    row.update(instruction_id=trade.get("instruction_id"), intent_id=None, revision=None,
               link_id=link["activity_id"] if link else None, prior_check=False, prior_decision=False)
    if key is None:
        return dict(row, association="unlinked")
    if (order and explicit and order != explicit) or not check or (
            trade["symbol"], trade["side"]) != (check["symbol"], check["side"]):
        return dict(row, association="needs_review")
    at = trade["effective_at"]
    return dict(row, association="instruction" if order else "explicit", intent_id=key[0], revision=key[1],
                linked_at=link["recorded_at"] if explicit else None, prior_check=check["recorded_at"] <= at,
                **response_at(responses.get(key, []), at))


def _execution(check, decisions, fills, end):
    status = next((r["decision"] for r in reversed(decisions) if r["decision"] != "exception"), "unanswered")
    quantity = sum(t["quantity"] for t in fills)
    expiry = check["valid_until"]
    return dict(intent_id=check["intent_id"], revision=check["revision"], decision=status,
                expired=bool(expiry and expiry <= end), checks=check["checks"], version_id=check["version_id"],
                exceptions=[r["activity_id"] for r in decisions if r["exception"]],
                instructions=[r["instruction_id"] for r in decisions if r["instruction_id"]],
                trade_ids=[t["id"] for t in fills], filled_quantity=quantity, scenario_quantity=check["quantity"],
                quantity_difference=quantity-check["quantity"] if fills else None,
                fees=money_text(sum(money(t["total_fees"], "fee") for t in fills)),
                gross=money_text(sum(money(t["gross"], "gross") for t in fills)))


def review(app, tx, strategy_id, start, end, intent_id=None, *, trades=None, include_signature=True):
    """Current corrected facts for the effective window, with the original recording times."""
    require((start is None or start <= end) and end <= app.now(), "invalid or future review period")
    rows = [entry(r) for r in tx.find("strategy_activity", strategy_id=strategy_id, kind=KINDS)]
    checks = {_key(r): r for r in rows if r["kind"] == CHECK}
    if intent_id is not None:
        require(any(key[0] == intent_id for key in checks), "unknown intent in this strategy", "not_found")

    def in_window(instant):
        return (start is None or start <= instant) and instant <= end

    links = {}
    orders = {}
    responses = defaultdict(list)
    for row in rows:
        if row["kind"] == LINK:
            links[row["trade_id"]] = row
        elif row["kind"] == RESPONSE:
            responses[_key(row)].append(row)
            if row["instruction_revision_id"]:
                orders[row["instruction_revision_id"]] = _key(row)

    def selected(row):
        return intent_id is None or row["intent_id"] == intent_id

    if trades is None:
        trades = app._trade_list(tx, strategy_id=strategy_id, start=start, end=end)
    fills = [_trade_evidence(t, checks, responses, links, orders) for t in trades]
    fills = [t for t in fills if selected(t)]
    by_intent = defaultdict(list)
    for trade in fills:
        if trade["intent_id"] is not None:
            by_intent[_key(trade)].append(trade)
    window = [r for r in rows if selected(r) and in_window(r["recorded_at"])]
    focus = {_key(r) for r in window if r["intent_id"] is not None} | set(by_intent)
    # Include a prior check for a later decision or fill. A retrospective explanation
    # retains its own timestamp and is never counted as a pre-trade check.
    executions = [_execution(checks[k], [r for r in responses[k] if r["recorded_at"] <= end], by_intent[k], end)
                  for k in sorted(focus) if k in checks]
    decisions = [r for r in window if r["kind"] == RESPONSE]
    counts = Counter(action for _, action in {(r["intent_id"], r["decision"]) for r in decisions})
    totals = dict(decisions=counts["accept"], deferred=counts["defer"], declined=counts["decline"],
                  withdrawn=counts["withdraw"], exceptions=sum(bool(r["exception"]) for r in decisions),
                  fills=len(fills), without_instruction=sum(not t["instruction_id"] for t in fills),
                  without_prior_check=sum(not t["prior_check"] for t in fills),
                  without_prior_decision=sum(not t["prior_decision"] for t in fills),
                  fees=money_text(sum(money(t["total_fees"], "fee") for t in fills)))
    assignments = [dict(at=r["received_at"], **r["evidence"]) for r in
                   tx.find("strategy_activity", strategy_id=strategy_id, kind="advisor_assignment")
                   if r["received_at"] <= end]
    signature = app._report_signature(tx, tx.get("strategy", strategy_id), end) if include_signature else None
    return dict(strategy_id=strategy_id, start=start, as_of=end, known_at=app.now(), totals=totals, signature=signature,
                activities=window, executions=executions, trades=fills, assignments=assignments)


def save(app, tx, strategy_id, start, as_of, period, content, offline, previous_id, performance,
         signature, expected_signature):
    user_strategy(tx, strategy_id)
    saved = [r for r in tx.find("strategy_review", strategy_id=strategy_id, as_of=as_of)
             if not is_period(r["snapshot"]) and "advisory" in r["snapshot"]
             and r["content"]["period"] == period and r["content"]["start"] == start]
    if saved and previous_id is None:
        return dict(saved[-1], already_saved=True)
    require(expected_signature is None or signature == expected_signature,
            "strategy facts changed; review again", "revision_conflict")
    require(previous_id == (saved[-1]["id"] if saved else None),
            "cite the latest review of this period", "revision_conflict")
    summary = review(app, tx, strategy_id, start, as_of)
    row = app._save_review(tx, strategy_id, "review", as_of, dict(content, start=start, period=period),
                           offline, previous_id, performance, signature)
    return tx.update("strategy_review", row["id"], snapshot=dict(row["snapshot"], advisory=summary))
