"""Instructions in force on submission, optional reasons for unplanned trades, and the ordered event feed."""

import pytest

from strathive.core.rules import LedgerError
from test_ledger import ledger  # noqa: F401  (fixture)
from test_strategy_management import setup_strategy

TERMS = {"valid_until": "2026-11-02T15:00:00+08:00", "quantity_min": 1000, "quantity_max": 2000, "price_max": "3.50"}


def names(ledger, after=0, **kwargs):
    return [e["name"] for e in ledger.events(after=after, **kwargs)["events"]]


def test_manual_trade_reason_can_be_added_later(ledger):
    clock, account, strategy = setup_strategy(ledger)
    trade = ledger.record_trade(strategy, "159915", "buy", 100, "4", clock.advance())
    assert trade["reason"] == ""
    ledger.edit_trade(trade["id"], {"reason": "低开加仓"}, correction_reason="补充理由")
    assert ledger.trade(trade["id"])["reason"] == "低开加仓"
    ledger.edit_trade(trade["id"], {"note": "只改备注"})
    plan = ledger.submit_instruction(strategy, "159915", "buy", {**TERMS, "valid_from": clock.at})
    linked = ledger.record_trade(strategy, "159915", "buy", 1000, "3.4", clock.advance(), instruction_id=plan["id"])
    assert linked["reason"] == ""  # the instruction carries the reason
    fact = ledger.receive_trade_fact(account, {"security": "159915", "side": "sell", "count": 100, "price": "4",
                                               "effective_at": clock.advance()}, source="broker", reason="券商回单待归属")
    resolved = ledger.resolve_trade_fact(fact["id"], strategy)
    assert ledger.trade(resolved["resolved_trade_id"])["reason"] == "券商回单待归属"


def test_fills_drive_status_and_events_until_completion(ledger):
    clock, account, strategy = setup_strategy(ledger)
    start = ledger.events()["next_after"]
    plan = ledger.submit_instruction(strategy, "159915", "buy", {**TERMS, "valid_from": clock.at},
                                     reason="跌破网格下沿 3.52", source="grid")
    ident = plan["id"]
    first = ledger.record_trade(strategy, "159915", "buy", 1000, "3.49", clock.advance(), instruction_id=ident)
    assert ledger.instructions(ident)["status"] == "executing"
    with pytest.raises(LedgerError, match="invalid instruction action"):
        ledger.change_instruction(ident, "reject", reason="已经部分成交，不能再拒绝")
    ledger.record_trade(strategy, "159915", "buy", 1000, "3.48", clock.advance(), instruction_id=ident)
    assert ledger.instructions(ident)["status"] == "completed"
    ledger.delete_trade(first["id"], reason="回单录重")
    feed = ledger.events(after=start)
    assert [e["name"] for e in feed["events"]] == ["instruction.submitted", "instruction.filled", "instruction.filled",
                                                   "instruction.completed", "instruction.fill_changed"]
    submitted, partial = feed["events"][:2]
    assert submitted["source"] == "grid" and submitted["data"]["reason"] == "跌破网格下沿 3.52"
    text = submitted["data"]["text"]
    assert "【新指令 #%d】" % ident in text and "买入 159915" in text and "1000–2000" in text and "≤ 3.50" in text
    assert "11-02 15:00" in text and "不做 %d" % ident in text
    assert partial["data"]["filled_quantity"] == 1000 and partial["data"]["remaining_quantity"] == 1000
    assert partial["data"]["trade_id"] == first["id"] and partial["source"] == "user"
    assert feed["next_after"] == feed["events"][-1]["id"]


def test_a_rolled_back_change_leaves_no_event(ledger):
    clock, account, strategy = setup_strategy(ledger)
    plan = ledger.submit_instruction(strategy, "159915", "buy", {**TERMS, "valid_from": clock.at})
    before = ledger.events()["next_after"]
    with pytest.raises(LedgerError):
        ledger.change_instruction(plan["id"], "complete", reason="未达最少数量")
    with pytest.raises(LedgerError):
        ledger.record_trade(strategy, "159915", "sell", 1000, "3.4", clock.advance(), instruction_id=plan["id"])
    assert ledger.events()["next_after"] == before


def test_deadline_reminder_and_expiry_are_written_once(ledger):
    clock, account, strategy = setup_strategy(ledger)
    plan = ledger.submit_instruction(strategy, "159915", "buy", {**TERMS, "valid_from": clock.at})
    done = ledger.submit_instruction(strategy, "159915", "buy", {**TERMS, "valid_from": clock.at, "quantity_min": 100})
    ledger.record_trade(strategy, "159915", "buy", 100, "3.4", clock.advance(), instruction_id=done["id"])
    clock.time = clock.time.replace(hour=14, minute=20)
    assert ledger.instruction_deadlines() == []
    clock.time = clock.time.replace(hour=14, minute=31)
    assert len(ledger.instruction_deadlines()) == 1  # the other already met its minimum
    assert ledger.instruction_deadlines() == []
    clock.time = clock.time.replace(hour=15, minute=0)
    assert len(ledger.instruction_deadlines()) == 2  # both run out with quantity left
    assert ledger.instruction_deadlines() == []
    assert ledger.instructions(plan["id"])["status"] == "expired"
    events = ledger.events(after=0, names=["instruction.expiring", "instruction.expired"])["events"]
    assert [(e["name"], e["instruction_id"], e["source"]) for e in events] == [
        ("instruction.expiring", plan["id"], "system"), ("instruction.expired", plan["id"], "system"),
        ("instruction.expired", done["id"], "system")]
    assert "请勿再按此指令下单" in events[1]["data"]["text"]


def test_closing_a_run_cancels_and_announces_open_instructions(ledger):
    clock, account, strategy = setup_strategy(ledger)
    plan = ledger.submit_instruction(strategy, "159915", "buy", {**TERMS, "valid_from": clock.at})
    clock.advance()
    ledger.close_strategy(strategy, clock.at, cancel_open_instructions=True)
    last = ledger.events(after=0)["events"][-1]
    assert (last["name"], last["instruction_id"]) == ("instruction.cancelled", plan["id"])
    assert "策略结束" in last["data"]["text"]


def test_the_feed_pages_filters_and_starts_at_the_present(ledger):
    clock, account, strategy = setup_strategy(ledger)
    other = ledger.create_strategy("另一套")["id"]
    ledger.start_strategy(other, account, "0", clock.advance())
    assert ledger.events() == {"events": [], "next_after": 0}
    for n in range(3):
        ledger.submit_instruction(strategy, "159915", "buy", {**TERMS, "valid_from": clock.at})
    ledger.submit_instruction(other, "159915", "buy", {**TERMS, "valid_from": clock.at})
    page = ledger.events(after=0, limit=2)
    assert len(page["events"]) == 2 and page["more"]
    rest = ledger.events(after=page["next_after"], limit=2)
    assert len(rest["events"]) == 2 and not rest["more"]
    mine = ledger.events(after=0, strategies={strategy})
    assert [e["strategy_id"] for e in mine["events"]] == [strategy] * 3
    assert mine["next_after"] == 4  # a reader passes over events it cannot see
    assert ledger.events(after=0, strategies=set())["events"] == []
    assert names(ledger, names=["instruction.filled"]) == []
    with pytest.raises(LedgerError, match="unknown event"):
        ledger.events(after=0, names=["instruction.accepted"])
    with pytest.raises(LedgerError, match="limit"):
        ledger.events(after=0, limit=0)


def test_notification_keeps_full_reason_in_ledger(ledger):
    clock, _, sid = setup_strategy(ledger)
    reason = "价格进入区间。\n" + "详细分析" * 30
    ledger.submit_instruction(sid, "159915", "buy", dict(TERMS, valid_from=clock.at), reason=reason)
    data = ledger.events(after=0)["events"][-1]["data"]
    assert data["reason"] == reason
    assert "\n\n买入 159915" in data["text"] and "…\n\n" in data["text"]
    assert reason not in data["text"]


@pytest.mark.parametrize("sweep,count", [(False, 400), (True, 1600)])
def test_expired_backfill_completes_once(ledger, sweep, count):
    clock, account, strategy = setup_strategy(ledger)
    ledger.record_trade(strategy, "159915", "buy", count, "3", clock.advance())
    terms = dict(TERMS, valid_from=clock.at, quantity_min=count, quantity_max=count)
    ident = ledger.submit_instruction(strategy, "159915", "sell", terms)["id"]
    when = clock.advance()
    clock.time = clock.time.replace(hour=15)
    if sweep:
        ledger.instruction_deadlines()
    for _ in range(2):
        trade = ledger.record_trade(strategy, "159915", "sell", count, "3", when,
                                    instruction_id=ident, request_id="late-fill")
    view = ledger.instructions(ident)
    assert view["status"] == "completed" and not view["authorized"]
    assert view["events"][-1]["action"] == "auto_complete"
    assert names(ledger).count("instruction.completed") == 1
    assert ledger.instruction_deadlines() == []
    ledger.delete_trade(trade["id"], reason="回单误录")
    assert ledger.instructions(ident)["completion_needs_review"]


def test_manual_expiry_repair_and_runaway_fill(ledger):
    clock, account, strategy = setup_strategy(ledger)
    ident = ledger.submit_instruction(strategy, "159915", "buy", dict(TERMS, valid_from=clock.at))["id"]
    when = clock.advance()
    clock.time = clock.time.replace(hour=15)
    ledger.record_trade(strategy, "159915", "buy", 1000, "3", TERMS["valid_until"], instruction_id=ident)
    assert not ledger.instructions(ident)["can_complete_expired"]
    with pytest.raises(LedgerError):
        ledger.change_instruction(ident, "complete", reason="越界")
    ledger.record_trade(strategy, "159915", "buy", 1000, "3", when, instruction_id=ident)
    view = ledger.instructions(ident)
    assert view["status"] == "expired" and view["can_complete_expired"]
    before = ledger.accounts(account)["current"]
    for _ in range(2):
        result = ledger.change_instruction(ident, "complete", reason="核对回单", request_id="repair")
        assert result["status"] == "completed"
    assert before == ledger.accounts(account)["current"]
    assert names(ledger).count("instruction.completed") == 1
