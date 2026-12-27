"""Offline user-led strategy checks, direct fills and immutable review windows."""

from decimal import Decimal
from types import SimpleNamespace

import pytest

from strathive.coordination import cards
from strathive.core import ownership
from strathive.core.rules import LedgerError
from strathive.remote.access import ROLES
from strathive.remote.business import Business
from test_ledger import CUTOFF, ledger
from test_remote import KEY, agent, code
from test_strategy_management import Clock


@pytest.fixture
def workspace(ledger):
    clock = Clock()
    ledger.clock = clock
    opened = ledger.open_account("A", "100005.08", "0.0003", CUTOFF)
    sid = ledger.create_strategy("long term")["id"]
    ledger.edit_strategy(sid, reason="criteria", definition={"parameters": {"advisory": {
        "max_position_weight": "0.10", "require_invalidation": True, "check_cash": True,
        "review_items": ["next earnings"]}}})
    ledger.start_strategy(sid, opened["id"], "100005.08", clock.at)
    ledger.record_trade(sid, "SH.600000", "buy", 800, "10", clock.advance())
    advisor = f"sh-0123456789ab-{sid}"
    with ledger.store.transaction(write=True) as tx:
        ownership.record(tx, sid, ledger.now(), "main", "decision_owner", "user", owner="user")
        ownership.assign(tx, sid, ledger.now(), "main", advisor, True)

    def client(name, *grants):
        return Business(ledger, agent(*grants, strategies=[sid], name=name), KEY).call

    assistant = client(advisor, *ROLES["advisor"])
    recorder = client("desk", *ROLES["instruction"])
    owner = Business(ledger, agent("owner_bridge", all_objects=True), KEY).call
    count = 0

    def confirm(action, **fields):
        nonlocal count
        proposal = owner("owner_preview", dict(strategy_id=sid, agent=advisor, action=action,
                                                data=fields, reference="sample"))
        count += 1
        return owner("owner_confirm", dict(**proposal, message_ref=f"{count:064x}",
                                            confirmed_at=clock.advance()))["result"]

    def check(key="A", **fields):
        inputs = dict(strategy_id=sid, security="SH.600000", side="buy", quantity=100,
                      price="10", request_id=key, offline=True)
        return assistant("advisory_check", {**inputs, **fields})

    def record(key, **fields):
        data = dict(strategy_id=sid, security="SH.600000", side="buy", quantity=100, price="10",
                    request_id=key, effective_at=clock.at)
        return recorder("trade_record", {**data, **fields})

    def query(**fields):
        return assistant("advisory_query", dict(strategy_id=sid, **fields))

    return SimpleNamespace(clock=clock, sid=sid, name=advisor, assistant=assistant, recorder=recorder,
                           confirm=confirm, check=check, record=record, query=query, start=clock.advance())


def test_research_pretrade_revision_policy_and_expiry(workspace, ledger):
    w = workspace
    note = w.assistant("advisory_note", dict(strategy_id=w.sid, summary="demand still unproven",
                                             user_view="possible recovery", evidence=["Q1"],
                                             counterargument="inventory build-up", request_id="note"))
    assert note["user_view"] != note["summary"]
    first = w.check(quantity=400)
    assert w.check(quantity=400) == first
    assert first["quantity_before"] == 800 and first["cash_before"] == "92000.00"
    assert first["quantity_after"] == 1200 and first["cash_after"] == "87994.96"
    assert first["checks"]["max_position_weight"] == "conflict"
    assert first["checks"]["invalidation"] == "unknown"
    assert first["checks"]["review_items"] == "unknown"
    assert first["checks"]["cash"] == "pass" and first["broker_capacity"] == "unverified"
    assert not ledger.instructions(strategy_id=w.sid)
    assert code(lambda: w.check("bad", intent_id=1, expected_revision=1, side="sell")) == "invalid_input"
    draft = w.check("B", intent_id=1, expected_revision=1, invalidation="next cash collection",
                    valid_until="2026-11-02T10:30:00+08:00")
    assert draft["revision"] == 2 and draft["checks"]["invalidation"] == "provided"
    assert draft["checks"]["max_position_weight"] == "pass" and Decimal(draft["weight_after"]) > Decimal("0.09")
    assert draft["estimate"]["total_fees"] == "5.01" and draft["net_assets_after"] == "99994.99"
    assert code(lambda: w.check("stale", intent_id=1, expected_revision=1)) == "revision_conflict"
    assert code(lambda: w.confirm("respond", decision="accept", intent_id=1, revision=1)) == "revision_conflict"
    result = w.query()
    assert result["totals"]["decisions"] == 0 and len(result["executions"]) == 2
    assert ledger.strategies(w.sid)["current"]["cash"] == "92000.00"
    w.clock.advance(3600)
    assert w.query(intent_id=1)["executions"][-1]["expired"]
    assert code(lambda: w.confirm("respond", decision="accept", intent_id=1, revision=2)) == "ledger_conflict"


def test_reject_stale_balance_method_and_old_role(workspace, ledger):
    w = workspace
    w.check()
    w.record("sale", side="sell", effective_at=w.clock.advance())
    assert code(lambda: w.confirm("respond", intent_id=1, revision=1, decision="accept")) == "revision_conflict"
    w.check("B")
    assert code(lambda: w.confirm("publish", definition={"parameters": {"advisory": {
        "max_position_weight": "10"}}}, reason="oops")) == "invalid_input"
    w.confirm("publish", definition={"body": "changed"}, reason="new thesis")
    assert code(lambda: w.confirm("respond", intent_id=2, revision=1, decision="accept")) == "revision_conflict"
    assert w.check("C")["rules"] == {}
    assert w.query(intent_id=1)["activities"][0]["rules"]["max_position_weight"] == "0.10"
    for tool in ("trade_record", "instruction_submit", "owner_confirm", "strategy_activity_add", "review_save"):
        assert code(lambda: w.assistant(tool, {})) == "forbidden"
    assert code(lambda: w.assistant("advisory_query", {"strategy_id": 999})) == "forbidden"
    with ledger.store.transaction(write=True) as tx:
        ownership.assign(tx, w.sid, ledger.now(), "main", w.name, False)
    assert code(w.query) == "forbidden"
    assert code(lambda: w.check("D")) == "forbidden"


def test_quotation_gaps_do_not_pass_and_cash_shortfall_is_retained(workspace, ledger, monkeypatch):
    w = workspace
    ledger.record_trade(w.sid, "159915", "buy", 100, "4", w.clock.advance())

    def unavailable(*args, **kwargs):
        raise LedgerError("source_unavailable", "offline")

    monkeypatch.setattr(ledger.data, "quotes", unavailable)
    missing = w.check(quantity=15000)
    assert missing["cash_after"].startswith("-") and missing["checks"]["cash"] == "conflict"
    assert missing["missing_prices"] == ["SZ.159915"]
    assert missing["checks"]["valuation"] == "unknown"
    assert missing["weight_after"] is None and missing["checks"]["max_position_weight"] == "unknown"
    tick = {"price": "4", "as_of": w.clock.at, "freshness": "stale"}
    monkeypatch.setattr(ledger.data, "quotes", lambda *a, **kw: {"prices": {"SZ.159915": tick}})
    assert w.check("stale")["weight_after"] is None
    tick["freshness"] = "current"
    complete = w.check("live")
    assert complete["weight_after"] and complete["missing_prices"] == []
    assert complete["prices"]["SZ.159915"]["as_of"] == w.clock.at
    ledger.transition(w.sid, "paused")
    assert code(lambda: w.check("paused")) == "ledger_conflict"


def test_direct_fills_recap_review_correction(workspace, ledger):
    w = workspace
    w.check(quantity=400)
    w.confirm("respond", decision="exception", exception="only today", intent_id=1, revision=1)
    assert w.query()["totals"]["decisions"] == 0
    w.check("B", intent_id=1, expected_revision=1, invalidation="worse cash collection")
    w.confirm("respond", decision="accept", intent_id=1, revision=2, reason="approved smaller plan")
    a = w.record("a", quantity=60, price="9.98", effective_at=w.clock.advance(), intent_id=1, intent_revision=2)
    b = w.record("b", quantity=40, price="9.99", effective_at=w.clock.advance())
    assert "关联复核 D1" in str(cards.receipt(a))
    ref = w.confirm("link", trade_id=b["id"], intent_id=1, revision=2)
    assert code(lambda: w.confirm("link", trade_id=b["id"], intent_id=1, revision=1)) == "revision_conflict"
    w.check("other", side="sell")
    w.confirm("respond", decision="decline", intent_id=2, revision=1)
    params = dict(strategy_id=w.sid, start=w.start, as_of=w.clock.advance(), request_id="report", offline=True)
    stats = w.query(start=w.start)
    assert stats["totals"] == dict(decisions=1, declined=1, deferred=0, withdrawn=0, exceptions=1,
                                    fills=2, without_instruction=2, without_prior_check=0, without_prior_decision=0,
                                    fees="10.01")
    execution = stats["executions"][1]
    assert execution["gross"] == "998.40" and execution["filled_quantity"] == 100
    assert execution["trade_ids"] == [a["id"], b["id"]]
    first = w.assistant("advisory_review_save", params)
    assert first["snapshot"]["advisory"]["totals"] == stats["totals"]
    assert "ledger_trust" not in first["snapshot"]["performance"]
    assert w.assistant("advisory_review_save", params) == first
    retry = w.assistant("advisory_review_save", dict(params, request_id="duplicate"))
    assert retry["already_saved"] and retry["id"] == first["id"]
    assert len(ledger.reviews(w.sid)) == 1
    ledger.edit_trade(b["id"], {"price": "9.97"}, correction_reason="receipt")
    assert w.assistant("review_query", dict(strategy_id=w.sid, review_id=first["id"]))["stale"]
    second = w.assistant("advisory_review_save", dict(params, request_id="fixed", previous_id=first["id"]))
    assert second["snapshot"]["advisory"]["executions"][1]["gross"] == "997.60"
    assert second["previous_id"] == first["id"] and len(ledger.reviews(w.sid)) == 2
    w.confirm("link", trade_id=b["id"], intent_id=None, revision=None, expected_link_id=ref["activity_id"])
    assert w.query(start=w.start)["totals"]["without_prior_check"] == 1
    ledger.delete_trade(b["id"], reason="void")
    assert w.query(start=w.start)["totals"]["fills"] == 1


def test_direct_unlinked_fill_warns_without_deducting_or_rebooking(workspace, ledger):
    w = workspace
    w.check(invalidation="margin decline")
    order = w.confirm("submit", intent_id=1, revision=1, reason="test",
                      terms=dict(quantity_min=100, quantity_max=100, price_max="10", valid_from=w.clock.at,
                                 valid_until="2026-11-02T15:00:00+08:00"))
    w.clock.advance()
    fill = w.record("a")
    assert fill["unlinked_instruction_ids"] == [order["id"]]
    assert "避免重复执行" in str(cards.receipt(fill))
    assert w.record("a") == fill
    assert w.record("duplicate")["warning"] == "possible_duplicate"
    assert ledger.instructions(order["id"])["filled_quantity"] == 0
    ledger.edit_trade(fill["id"], {"instruction_id": order["id"]}, correction_reason="confirmed execution")
    assert ledger.instructions(order["id"])["filled_quantity"] == 100
    stats = w.query(start=w.start)
    assert stats["trades"][0]["association"] == "instruction" and stats["executions"][0]["filled_quantity"] == 100
    assert stats["totals"]["fills"] == stats["totals"]["decisions"] == 1
    actual = w.record("distinct", warn_on_duplicate=False, intent_id=999, intent_revision=1)
    assert "复核关联待核" in actual["warning"] and actual["id"] != fill["id"]
    assert ledger.strategies(w.sid)["current"]["positions"][0]["quantity"] == 1000
    assert w.query(start=w.start)["totals"]["without_prior_check"] == 1


def test_retroactive_explanation_is_not_prior_evidence(workspace):
    w = workspace
    trade = w.record("trade")
    w.clock.advance()
    opposite = w.check(side="sell")
    assert code(lambda: w.confirm("link", trade_id=trade["id"], intent_id=opposite["intent_id"],
                                  revision=1)) == "ledger_conflict"
    w.check("retrospective")
    w.confirm("link", trade_id=trade["id"], intent_id=2, revision=1)
    w.confirm("respond", intent_id=2, revision=1, decision="accept", reason="remembered after trade")
    fill = w.query(start=w.start)["trades"][0]
    assert fill["decision_after_trade"] and not fill["prior_check"] and not fill["prior_decision"]


@pytest.mark.parametrize("assigned", [True, False])
def test_user_can_use_butler_to_prepare_a_check(workspace, ledger, assigned):
    w = workspace
    manager = Business(ledger, agent(*ROLES["assistant"], all_objects=True, name="main"), KEY)
    args = dict(strategy_id=w.sid, price="10", side="buy", security="SH.600000",
                quantity=100, request_id="d", offline=True)
    if not assigned:
        with ledger.store.transaction(write=True) as tx:
            ownership.assign(tx, w.sid, ledger.now(), "main", w.name, False)
    proposal = manager.call("advisory_check", args)
    assert proposal["revision"] == 1 and proposal["source"] == "main"
    assert not ledger.instructions()
    assert code(lambda: manager.call("advisory_review_save", {})) == "forbidden"
