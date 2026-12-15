"""End-to-end management scenarios over actual SQLite transactions."""

from datetime import datetime, timedelta

import pytest

from strathive.core.rules import LedgerError
from test_ledger import ledger, CUTOFF


class Clock:
    def __init__(self):
        self.time = datetime.fromisoformat("2026-11-02T09:30:00+08:00")

    def __call__(self):
        return self.time

    def advance(self, seconds=1):
        self.time += timedelta(seconds=seconds)
        return self.at

    @property
    def at(self):
        return self.time.isoformat()


def setup_strategy(ledger):
    clock = Clock()
    ledger.clock = clock
    account = ledger.open_account("券商", "10000", "0.0003", CUTOFF)
    strategy = ledger.create_strategy("混合策略")
    ledger.edit_strategy(strategy["id"], reason="首次", definition={"body": "Agent 提议，由我复核执行",
        "parameters": {"signal": {"model": "example"}, "pre_trade_review": {"model": "other"}},
        "resources": [{"purpose": "复核规则", "uri": "file:review.md", "revision": "r1"}]})
    ledger.start_strategy(strategy["id"], account["id"], "10000", clock.at)
    return clock, account["id"], strategy["id"]


def test_fork_and_restore_keep_independent_histories(ledger):
    clock, account, ident = setup_strategy(ledger)
    before = ledger.accounts(account)["current"]
    child = ledger.fork_strategy(ident, "独立", from_version=1)
    assert child["account_id"] is None and child["status"] == "draft"
    assert child["version"]["number"] == 1
    clock.advance()
    v2 = ledger.edit_strategy(ident, definition={"body": "新版"}, reason="调整")
    assert v2["version"]["number"] == 2
    assert ledger.versions(ident, 1)["definition"]["resources"][0]["revision"] == "r1"
    paused = ledger.transition(ident, "paused")
    with pytest.raises(LedgerError, match="current revision"):
        ledger.edit_strategy(ident, restore_version=1, reason="回退", expected_revision=paused["revision"] - 1)
    clock.advance()
    restored = ledger.edit_strategy(ident, restore_version=1, reason="回退")
    assert restored["status"] == "paused" and restored["definition"] == child["definition"]
    assert [e["version"]["number"] for e in ledger.strategy_versions(ident)] == [1, 2, 3]
    assert len(ledger.versions(child["id"])) == 1
    assert ledger.accounts(account)["current"] == before
    ledger.close_strategy(ident, clock.advance())
    with pytest.raises(LedgerError, match="frozen"):
        ledger.edit_strategy(ident, restore_version=2, reason="回退")


def test_instruction_lifecycle_and_facts(ledger):
    clock, account, strategy = setup_strategy(ledger)
    v1 = ledger.versions(strategy, 1)
    terms = {"valid_from": clock.at, "valid_until": "2026-11-02T15:00:00+08:00",
             "quantity_min": 10, "quantity_max": 20, "price_max": "4.00"}
    assets = ledger.accounts(account)["current"]
    clock.advance()
    instruction = ledger.submit_instruction(strategy, "159915", "buy", terms, source="agent")
    ident = instruction["id"]
    # In force on submission: the person executing it needs no separate approval.
    assert instruction["status"] == "pending" and instruction["authorized"]
    assert ledger.accounts(account)["current"] == assets

    clock.advance()
    v2 = ledger.edit_strategy(strategy, definition={"body":"v2"}, reason="新版")["version"]
    clock.advance()
    first = ledger.record_trade(strategy, "159915", "buy", 10, "4.50", clock.at, instruction_id=ident,
                                external_source="broker", external_trade_id="t-1")
    assert first["decision_version_id"] == v1["id"] and first["execution_version_id"] == v2["id"]
    view = ledger.instructions(ident)
    assert view["status"] == "executing" and view["authorized"] and view["remaining_quantity"] == 10
    assert view["fills"][0]["deviations"] == ["price_above_maximum"]

    clock.advance()
    ledger.transition(strategy, "paused")
    assert not ledger.instructions(ident)["authorized"]
    with pytest.raises(LedgerError, match="active strategy"):
        ledger.submit_instruction(strategy, "159915", "buy", terms)
    clock.advance()
    second = ledger.record_trade(strategy, "159915", "buy", 12, "4.00", clock.at, instruction_id=ident)
    assert second["executed_while_paused"]
    view = ledger.instructions(ident)
    assert view["progress"] == "overfilled"
    assert "execution_outside_authorization" in view["fills"][1]["deviations"]
    ledger.delete_trade(second["id"], reason="券商回单更正")
    assert ledger.trade_audit(second["id"])[0]["previous"]["quantity"] == 12
    assert ledger.instructions(ident)["completion_needs_review"]

    newer = ledger.create_strategy("后续运行")
    clock.advance()
    ledger.start_strategy(newer["id"], account, "0", clock.at)
    clock.advance()
    after = ledger.accounts(account)["current"]
    payload = {"security": "159915", "side": "buy", "count": 1, "price": "4", "effective_at": clock.at}
    fact = ledger.receive_trade_fact(account, payload, source="broker", reason="归属待确定", external_trade_id="t-2")
    assert ledger.accounts(account)["current"] == after
    resolved = ledger.resolve_trade_fact(fact["id"], strategy, request_id="fact")
    assert resolved["resolved_trade_id"] is not None
    assert ledger.resolve_trade_fact(fact["id"], strategy, request_id="fact") == resolved
    with pytest.raises(LedgerError, match="different content"):
        ledger.receive_trade_fact(account, {**payload, "count": 2}, source="broker", reason="冲突",
                                  external_trade_id="t-2")
    with pytest.raises(LedgerError, match="does not match"):
        ledger.receive_trade_fact(account, {**payload, "effective_at": first["effective_at"], "count": 11},
                                  source="broker", reason="冲突", external_trade_id="t-1")


def test_pause_suspends_resume_restores_and_rollback_closing(ledger):
    clock, account, strategy = setup_strategy(ledger)
    terms = {"valid_from": clock.at, "valid_until": "2026-11-02T15:00:00+08:00",
             "quantity_min": 1, "quantity_max": 10}
    ident = ledger.submit_instruction(strategy, "159915", "buy", terms)["id"]
    clock.advance()
    ledger.transition(strategy, "paused")
    assert not ledger.instructions(ident)["authorized"]
    clock.advance()
    ledger.transition(strategy, "active")
    assert ledger.instructions(ident)["authorized"]
    names = [e["name"] for e in ledger.events(after=0)["events"]]
    assert names == ["instruction.submitted", "instruction.suspended", "instruction.resumed"]
    clock.advance()
    ledger.record_trade(strategy, "159915", "buy", 1, "4", clock.at, instruction_id=ident)
    clock.advance()
    with pytest.raises(LedgerError, match="open instructions"):
        ledger.close_strategy(strategy, clock.at)
    with pytest.raises(LedgerError, match="sell or hand off"):
        ledger.close_strategy(strategy, clock.at, cancel_open_instructions=True)
    assert ledger.instructions(ident)["status"] == "executing"
    assert ledger.accounts(account)["current"]["positions"][0]["quantity"] == 1


def test_historical_reconciliation_and_supervision(ledger):
    clock, account, strategy = setup_strategy(ledger)
    assert ledger.assess_strategy(strategy)["execution_health"]["status"] == "not_configured"
    ledger.configure_monitoring(strategy, {"mode": "external", "interval_seconds": 60,
                                       "timeout_seconds": 10, "reconciliation_seconds": 3600})
    at = clock.at
    clock.advance(1)
    ledger.add_activity(strategy, "started", source="agent", execution_id="batch")
    clock.advance(20)
    assert "execution_timeout" in {e["code"] for e in ledger.assess_strategy(strategy)["issues"]}
    ledger.add_activity(strategy, "failed", source="agent", execution_id="batch")
    clock.advance(1)
    ledger.add_activity(strategy, "heartbeat", source="agent")
    assert ledger.assess_strategy(strategy)["execution_health"]["status"] == "failed"
    clock.advance(1)
    info = ledger.add_activity(strategy, "finished", source="agent", execution_id="batch", external_event_id="evt")
    assert ledger.add_activity(strategy, "finished", source="agent", execution_id="batch", external_event_id="evt") == info
    ledger.add_activity(strategy, "pre_trade_review", summary="不成交")
    assert ledger.assess_strategy(strategy)["execution_health"]["status"] == "healthy"

    clock.advance(1)
    trade = ledger.record_trade(strategy, "159915", "buy", 10, "4.00", clock.at, reason="测试")
    broker = ledger.record_reconciliation(account, "10000", [], snapshot_at=at, source="broker")
    assert broker["result"]["status"] == "matched"
    assert ledger.accounts(account)["current"]["positions"][0]["quantity"] == 10
    ledger.edit_trade(trade["id"], {"quantity": 11}, correction_reason="数量更正")
    assert ledger.assess_strategy(strategy)["ledger_trust"]["stale"]
    daily = ledger.daily_report("2026-11-02", offline=True)
    assert daily["strategies"][0]["valuation"]["missing_prices"] == ["SZ.159915"]
    assert daily["strategies"][0]["activities"][-1]["kind"] == "pre_trade_review"


def test_performance_timeline_and_saved_review(ledger):
    clock, _, strategy = setup_strategy(ledger)
    v1 = ledger.versions(strategy, 1)
    clock.advance()
    buy = ledger.record_trade(strategy, "159915", "buy", 10, "4", clock.at, reason="测试")
    clock.advance()
    v2 = ledger.edit_strategy(strategy, definition={"body":"v2"}, reason="新版")["version"]
    assert ledger.strategy_performance(strategy, offline=True)["profit"] is None
    clock.advance()
    sale = ledger.record_trade(strategy, "159915", "sell", 10, "6", clock.at, reason="测试")
    clock.advance()
    ledger.close_strategy(strategy, clock.at)
    saved = ledger.save_review(strategy, kind="performance", offline=True, request_id="report")
    perf = saved["snapshot"]["performance"]
    assert perf["ending_value"] == "10010.00" and perf["profit"] == "10.00"
    assert perf["return_rate"] == "0.00100000"
    assert [e["version_id"] for e in perf["version_timeline"]] == [v1["id"], v2["id"]]
    assert not ledger.reviews(review_id=saved["id"])["stale"]
    ledger.edit_trade(sale["id"], {"price": "7"}, correction_reason="以券商回单为准")
    assert ledger.reviews(review_id=saved["id"])["stale"]
    assert ledger.save_review(strategy, kind="performance", offline=True, request_id="report") == saved
    assert ledger.trade(buy["id"])["execution_version_id"] == v1["id"]


@pytest.mark.parametrize("fields", [{"title": 3}, {"description": {}}])
def test_invalid_profile_edit_does_not_change_draft(ledger, fields):
    draft = ledger.create_strategy("S")
    with pytest.raises(LedgerError):
        ledger.edit_strategy(draft["id"], **fields)
    assert ledger.strategies(draft["id"])["revision"] == draft["revision"]
