"""End to end checks of the single identity, permissions, and irreversible wind-down."""
from datetime import timedelta

import pytest

from strathive.core.rules import LedgerError
from strathive.remote.access import ROLES
from strathive.remote.business import Business
from test_ledger import CUTOFF, FIRST, ledger
from test_market import make_ledger, NOW
from test_remote import KEY, agent, code
from test_strategy_management import setup_strategy


def test_steward_funds_same_draft_and_agent_commits_once(ledger):
    steward = Business(ledger, agent(*ROLES["assistant"], all_objects=True), KEY)
    account = ledger.open_account("券商", "1200", "0.0003", CUTOFF)
    draft = steward.call("strategy_create", {"title": "自由探索", "request_id": "create"})
    ident = draft["id"]
    author = Business(ledger, agent(*ROLES["strategy"], strategies=[ident], name="author"), KEY)
    assert author.call("strategy_query", dict(strategy_id=ident))["assets"] is None
    assert author.call("strategy_performance", dict(strategy_id=ident))["reason_codes"] == ["strategy_not_started"]
    assert code(lambda: steward.call("strategy_create", dict(title="bad", cash="100", request_id="x"))) == "invalid_input"
    assert code(lambda: author.call("strategy_liquidate", {})) == "forbidden"
    started = steward.call("strategy_start", dict(strategy_id=ident, cash="1000", account_id=account["id"],
                          effective_at=FIRST, expected_revision=1, request_id="start"))
    assert started["definition"] == {} and started["current"]["cash"] == "1000.00"
    update = dict(strategy_id=ident, definition={"body": "A"}, reason="首次", expected_revision=2, request_id="u")
    saved = author.call("strategy_update", update)
    assert author.call("strategy_update", update) == saved
    assert author.call("strategy_query", dict(strategy_id=ident))["method"]["version"] == 1
    assert author.call("strategy_update", dict(update, request_id="u2", expected_revision=3))["revision"] == 3
    child = steward.call("strategy_fork", dict(title="B", source_strategy_id=ident, from_revision=3, request_id="f"))
    assert child["account_id"] is None and child["definition"] == update["definition"]
    assert code(lambda: author.call("strategy_query", dict(strategy_id=child["id"]))) == "forbidden"
    assert ledger.accounts(account["id"])["current"]["unallocated_cash"] == "200.00"


@pytest.mark.parametrize("paused", [False, True])
def test_exit_is_irreversible_and_limits_total_open_sales(ledger, paused, monkeypatch):
    clock, account, ident = setup_strategy(ledger)
    ledger.record_trade(ident, "159915", "buy", 100, "4", clock.advance(), reason="entry")
    terms = dict(valid_from=clock.at, valid_until=(clock.time + timedelta(days=1)).isoformat(),
                 quantity_min=1, quantity_max=60)
    buy = ledger.submit_instruction(ident, "159915", "buy", terms)
    if paused:
        ledger.transition(ident, "paused")
    clock.advance()
    service = Business(ledger, agent(*ROLES["assistant"], all_objects=True), KEY)
    args = dict(strategy_id=ident, expected_revision=ledger.strategies(ident)["revision"],
                reason="结束探索", request_id="exit")
    decision = service.call("strategy_liquidate", args)
    assert decision["status"] == "liquidating"
    assert decision["cancelled_instruction_ids"] == [buy["id"]]
    monkeypatch.setattr(ledger, "liquidation_plan", lambda *_: pytest.fail("retry must reuse the receipt"))
    assert decision == service.call("strategy_liquidate", args)
    assert decision["exit"]["missing"] == ["SZ.159915"]
    for state in ("active", "paused"):
        assert code(lambda: ledger.transition(ident, state)) == "ledger_conflict"
    assert code(lambda: ledger.edit_strategy(ident, restore_version=1, reason="rollback")) == "ledger_conflict"
    assert code(lambda: ledger.close_strategy(ident, clock.at, ledger.create_strategy("other")["id"])) == "ledger_conflict"
    assert code(lambda: ledger.submit_instruction(ident, "159915", "buy", terms)) == "ledger_conflict"
    sell = ledger.submit_instruction(ident, "159915", "sell", terms)
    assert sell["authorized"]
    assert code(lambda: ledger.submit_instruction(ident, "159915", "sell", terms)) == "ledger_conflict"
    assert code(lambda: ledger.change_instruction(sell["id"], "revise", terms=dict(terms,quantity_max=101))) == "ledger_conflict"
    extra = ledger.record_trade(ident, "159915", "buy", 10, "4", clock.advance(), reason="late fill")
    assert extra["warning"]
    ledger.record_trade(ident, "159915", "sell", 110, "5", clock.advance(), reason="exit")
    suspended = ledger.instructions(sell["id"])
    assert suspended["status"] == "suspended" and not suspended["authorized"]
    ledger.change_instruction(sell["id"], "cancel", reason="已核清")
    assert ledger.strategies(ident)["status"] == "liquidating"
    ledger.close_strategy(ident, clock.advance())
    perf = ledger.strategy_performance(ident)
    assert perf["phase_profit"] == {"exploration": None, "liquidation": None, "lifetime": perf["profit"]}
    assert perf["profit"] is not None
    assert ledger.accounts(account)["current"]["unallocated_cash"] == perf["ending_value"]


def test_exit_phase_accounting_and_replay(tmp_path):
    app, _ = make_ledger(tmp_path)
    app.clock = lambda: NOW
    account = app.open_account("券商", "10000", "0.0003", CUTOFF)
    ident = app.create_strategy("A")["id"]
    app.start_strategy(ident, account["id"], "10000", FIRST)
    buy = app.record_trade(ident, "600000", "buy", 100, "10", "2026-11-02T12:00:00", reason="entry")
    mark = app.liquidate_strategy(ident, 2, "stop")["exit"]
    assert mark["value"] == "10194.99"
    app.edit_trade(buy["id"], {"price":"9"}, correction_reason="correct price")
    updated = app.strategies(ident)["exit"]
    assert updated["revision"] == 2
    app.clock = lambda: NOW + timedelta(minutes=2)
    app.record_trade(ident, "600000", "sell", 100, "11", app.now(), reason="exit")
    app.close_strategy(ident, app.now())
    perf = app.strategy_performance(ident)
    from decimal import Decimal
    phases = perf["phase_profit"]
    assert Decimal(phases["exploration"]) + Decimal(phases["liquidation"]) == Decimal(perf["profit"])
    assert app.strategies(ident)["exit"] == updated


def test_exit_backfill_never_uses_a_later_tick(tmp_path, monkeypatch):
    from strathive.data.models import Price
    app, _ = make_ledger(tmp_path)
    app.clock = lambda: NOW
    account = app.open_account("券商", "10000", "0.0003", CUTOFF)
    ident = app.create_strategy("A")["id"]
    app.start_strategy(ident, account["id"], "10000", FIRST)
    app.record_trade(ident, "600000", "buy", 100, "10", "2026-11-02T12:00:00", reason="entry")
    monkeypatch.setattr(app.data, "quotes", lambda symbols: {"prices": {}})
    first = app.liquidate_strategy(ident, 2, "stop")["exit"]
    assert first["value"] is None
    assert app.pending_valuations() == [ident]
    app.clock = lambda: NOW + timedelta(minutes=31)
    assert app.pending_valuations() == []
    later = (NOW + timedelta(minutes=1)).isoformat()
    app.data.cache.put(Price("SH.600000", "14", "last", "future", later, "2026-11-19", later))
    assert app.complete_valuation(ident)["exit"] == first
    app.data.cache.put(Price("SH.600000", "12", "last", "prior", NOW.isoformat(), "2026-11-19", later))
    updated = app.complete_valuation(ident)["exit"]
    assert updated["revision"] == 2 and updated["value"] == "10194.99"
    assert app.pending_valuations() == []


def test_preview_checks_all_affected_strategies(ledger):
    clock, account, strategy = setup_strategy(ledger)
    trade = ledger.record_trade(strategy, "159915", "buy", 100, "4", clock.advance(), reason="entry")
    successor = ledger.create_strategy("B")["id"]
    ledger.close_strategy(strategy, clock.advance(), successor)
    request = dict(trade_id=trade["id"], changes={"price": "3"}, reason="correct")
    limited = Business(ledger, agent("strategy_read", "trade_change", strategies=[strategy]), KEY)
    assert "successor_strategy_id" not in limited.call("strategy_query", dict(strategy_id=strategy))["assets"]["closing"]
    assert code(lambda: limited.call("trade_correct_preview", request)) == "forbidden"
    admin = Business(ledger, agent("trade_change", accounts=[account]), KEY)
    result = admin.call("trade_correct_preview", request)
    assert set(result["after"]["affected_strategies"]) == {str(strategy), str(successor)}


def test_liquidation_cutoff_follows_fetch(ledger, monkeypatch):
    clock, _, strategy = setup_strategy(ledger)
    ledger.record_trade(strategy, "159915", "buy", 100, "4", clock.advance(), reason="entry")

    def quotes(symbols):
        tick = clock.advance()
        return {"prices": {symbols[0]: {"freshness": "current", "as_of": tick, "price": "5"}}}

    monkeypatch.setattr(ledger.data, "quotes", quotes)
    mark = ledger.liquidate_strategy(strategy, ledger.strategies(strategy)["revision"], "exit")["exit"]
    assert mark["effective_at"] == ledger.now() and mark["value"] is not None


def test_exit_correction_previews_suspension_and_rejects_changed_order(ledger, monkeypatch):
    clock, account, strategy = setup_strategy(ledger)
    trade = ledger.record_trade(strategy, "159915", "buy", 100, "4", clock.advance(), reason="entry")
    clock.advance()
    monkeypatch.setattr(ledger.data, "quotes", lambda symbols: {"prices": {}})
    ledger.liquidate_strategy(strategy, ledger.strategies(strategy)["revision"], "exit")
    terms = dict(valid_from=clock.at, valid_until=(clock.time + timedelta(days=1)).isoformat(),
                 quantity_min=1, quantity_max=80)
    sell = ledger.submit_instruction(strategy, "159915", "sell", terms)
    admin = Business(ledger, agent("trade_change", accounts=[account]), KEY)
    request = dict(trade_id=trade["id"], changes={"quantity": 50}, reason="correct")
    preview = admin.call("trade_correct_preview", request)
    assert preview["before"]["exit_marks"][str(strategy)]["revision"] == 1
    assert preview["after"]["exit_marks"][str(strategy)]["revision"] == 2
    assert preview["after"]["instructions"][0]["status"] == "suspended"
    assert ledger.instructions(sell["id"])["authorized"]
    ledger.change_instruction(sell["id"], "revise", terms=dict(terms, quantity_max=40))
    assert code(lambda: admin.call("trade_correct", dict(request, request_id="correct",
                                                        preview_id=preview["preview_id"]))) == "revision_conflict"
    ledger.record_trade(strategy, "159915", "sell", 10, "5", clock.advance(), instruction_id=sell["id"])
    with pytest.raises(LedgerError, match="complete or cancel"):
        ledger.change_instruction(sell["id"], "revise", terms=dict(terms, quantity_max=10))


def test_after_hours_exit_can_still_recover_the_same_close_next_day(tmp_path, monkeypatch):
    app, _ = make_ledger(tmp_path)
    app.clock = lambda: NOW + timedelta(hours=6)
    account = app.open_account("券商", "10000", "0.0003", CUTOFF)
    ident = app.create_strategy("A")["id"]
    app.start_strategy(ident, account["id"], "10000", FIRST)
    app.record_trade(ident, "600000", "buy", 100, "10", FIRST, reason="entry")
    monkeypatch.setattr(app.data, "quotes", lambda symbols: {"prices": {}})
    assert app.liquidate_strategy(ident, 2, "stop")["exit"]["missing"]
    app.clock = lambda: NOW + timedelta(days=1)
    assert app.pending_valuations() == [ident]
    assert app.complete_valuation(ident)["exit"]["prices"]["SH.600000"]["session_date"] == "2026-11-19"
