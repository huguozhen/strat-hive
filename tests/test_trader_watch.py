from datetime import datetime, timedelta

import pytest

from strathive.core.rules import LedgerError
from strathive.remote import access
from strathive.remote.business import Business
from test_ledger import ledger
from test_notify import TERMS
from test_remote import KEY, agent, code
from test_strategy_management import setup_strategy


def test_human_watch_permissions_timing_idempotency_and_revisions(ledger):
    clock, _, sid = setup_strategy(ledger)
    manager = Business(ledger, agent(*access.ROLES["strategy"], strategies=[sid]), KEY)
    assistant = Business(ledger, agent(*access.ROLES["assistant"], all_objects=True, name="assistant"), KEY)
    start = clock.time + timedelta(hours=1)
    end = start + timedelta(minutes=20)
    args = dict(strategy_id=sid, start=start.isoformat(), end=end.isoformat(), reason="开盘后调整", request_id="req")
    immediate = dict(args, start=clock.at, request_id="now")
    current = manager.call("trader_watch_request", immediate)
    assert current["status"] == "pending"
    assert assistant.call("trader_watch_decide", dict(strategy_id=sid, watch_id=current["watch_id"],
                          decision="confirm", request_id="accept-now"))["status"] == "confirmed"
    assert code(lambda: manager.call("trader_watch_request", dict(args, end=clock.at))) == "invalid_input"
    pending = manager.call("trader_watch_request", args)
    assert pending == manager.call("trader_watch_request", args)
    assert not pending["exceeds_suggested_duration"] and pending["status"] == "pending"
    watch_id = pending["watch_id"]
    query = dict(strategy_id=sid, watch_id=watch_id)
    decision = dict(query, decision="confirm", request_id="confirm")
    assert code(lambda: manager.call("trader_watch_decide", decision)) == "forbidden"
    assert code(lambda: manager.call("strategy_activity_add", dict(strategy_id=sid, kind="watch_decision",
                request_id="fake", evidence={"watch_id":watch_id, "status":"confirmed"}))) == "invalid_input"
    terms = dict(TERMS, valid_from=start.isoformat(), valid_until=end.isoformat(), watch_id=watch_id)
    order = dict(strategy_id=sid, terms=terms, security="159915", side="buy", request_id="trade", reason="计划调仓")
    assert code(lambda: manager.call("instruction_submit", order)) == "ledger_conflict"
    assert assistant.call("trader_watch_decide", decision)["status"] == "confirmed"
    assert manager.call("trader_watch_query", query)["status"] == "confirmed"
    assert code(lambda: assistant.call("trader_watch_decide", dict(decision, request_id="change"))) == "ledger_conflict"
    placed = manager.call("instruction_submit", order)
    outside = dict(terms, valid_until=(end + timedelta(seconds=1)).isoformat())
    with pytest.raises(LedgerError, match="confirmed watch"):
        ledger.change_instruction(placed["id"], "revise", terms=outside, reason="extend")
    assert ledger.instructions(placed["id"])["revision"] == 1
    assert not ledger.trades()
    clock.time = end
    assert manager.call("trader_watch_query", query)["status"] == "expired"


def test_count_is_a_guideline_by_beijing_day(ledger):
    clock, _, sid = setup_strategy(ledger)
    clock.time = datetime.fromisoformat("2026-11-02T23:59:59+08:00")
    terms = dict(TERMS, valid_from=clock.at, valid_until="2026-11-03T10:30:00+08:00")
    for i in range(11):
        plan = ledger.submit_instruction(sid, "159915", "buy", terms, request_id=f"trade-{i}")
        assert plan["daily_count"] == i+1 and plan["exceeds_suggested_count"] == (i == 10)
    assert ledger.submit_instruction(sid, "159915", "buy", terms, request_id="trade-10") == plan
    clock.advance()
    assert ledger.submit_instruction(sid, "159915", "buy", terms)["daily_count"] == 1
