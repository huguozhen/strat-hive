import re

import pytest

from strathive.coordination.desk import Desk
from strathive.core.rules import LedgerError
from strathive.remote import access
from strathive.remote.business import Business
from strathive.remote.instruction_inbox import InstructionInbox
from test_ledger import ledger
from test_notify import SECRET, config, notifier, submit
from test_remote import KEY, agent
from test_strategy_management import setup_strategy


@pytest.fixture
def desk(ledger, tmp_path):
    clock, _, sid = setup_strategy(ledger)
    sent = []

    def send(chat, text, key):
        sent.append(text)
        return f"om{len(sent)}"

    inbox = InstructionInbox(tmp_path/"inbox", source="one", secret=SECRET, chat="chat", owner="owner",
                             send=send, clock=lambda: clock.time.timestamp())
    settings = config()
    worker = notifier(ledger, clock, settings, lambda url, body, headers: inbox.receive(body, headers))
    worker.run_once()
    plan = submit(ledger, clock, sid)
    worker.run_once()
    call = Business(ledger, agent(*access.ROLES["instruction"], all_objects=True, name="hermes"), KEY).call
    def reply(text, message="one", parent="om1", invoke=call):
        return Desk(inbox, invoke, clock=lambda: clock.time.timestamp()).reply(
            chat="chat", sender="owner", message=message, parent=parent, text=text)
    return reply, clock, plan, worker, call, sent


def confirmation(text):
    return re.search(r"确认 [0-9a-f]{12}", text)[0]


def fill(clock):
    return ('成交 {"security":"159915","side":"buy","price":"3.40","quantity":100,'
            '"effective_at":"' + clock.advance() + '","external_source":"broker","external_trade_id":"No1"}')


def test_desk_recovers_committed_response_after_restart(desk, ledger):
    reply, clock, plan, worker, call, sent = desk
    def timeout(tool, args):
        result = call(tool, args)
        if tool == "instruction_transition":
            raise TimeoutError
        return result

    with pytest.raises(TimeoutError):
        reply("不做 等待", invoke=timeout)
    assert ledger.instructions(plan["id"])["status"] == "rejected"
    assert "rejected" in reply("不做 等待")
    assert reply("不做 等待", invoke=None) == reply("不做 等待")
    worker.run_once()
    assert len(sent) == 1


def test_partial_fill_and_stop(desk, ledger):
    reply, clock, plan, worker, call, sent = desk
    with pytest.raises(LedgerError):
        reply("已成交")
    with pytest.raises(LedgerError):
        reply("#9 不做")
    preview = reply(fill(clock))
    assert ledger.instructions(plan["id"])["filled_quantity"] == 0
    code = confirmation(preview)
    assert "剩余 1900" in reply(code, "two", None)
    with pytest.raises(LedgerError):
        reply(code, "again", None)
    assert "已成交 100" in reply("备注 暂停", "note")
    assert "cancelled" in reply("停止", "stop")
    worker.run_once()
    assert len(sent) == 1


def test_revise_before_confirmation(desk, ledger):
    reply, clock, plan, worker, *_ = desk
    code = confirmation(reply(fill(clock)))
    ledger.change_instruction(plan["id"], "revise", terms={**plan["revision_record"]["terms"], "price_max": "3"})
    worker.run_once()
    with pytest.raises(LedgerError, match="instruction changed"):
        reply(code, "confirm", None)
    with pytest.raises(LedgerError, match="条款已变"):
        reply("不做", "old")
    assert "rejected" in reply("不做", "updated", "om2")


def test_explicit_id_expires(desk):
    reply, clock, plan, *_ = desk
    code = confirmation(reply(f"#{plan['id']} 不做", parent=None))
    clock.advance(601)
    with pytest.raises(LedgerError, match="过期"):
        reply(code, "confirm", None)


def test_correct_void_and_pending_fill(desk, ledger):
    reply, clock, plan, *_ = desk
    confirm = confirmation(reply(fill(clock)))
    reply(confirm, "confirm", None)
    trade = ledger.instructions(plan["id"])["fills"][0]["trade_id"]
    preview = reply('更正 {"trade_id":%d,"reason":"核对","changes":{"quantity":110}}' % trade, "edit", None)
    assert ledger.instructions(plan["id"])["filled_quantity"] == 100
    reply(confirmation(preview), "confirmed", None)
    assert ledger.instructions(plan["id"])["filled_quantity"] == 110
    preview = reply('作废 {"trade_id":%d,"reason":"重复"}' % trade, "void", None)
    reply(confirmation(preview), "voided", None)
    assert not ledger.instructions(plan["id"])["fills"]
    args = ('待归属 {"account_id":1,"source":"broker","reason":"未识别","external_trade_id":"other",'
            '"payload":{"security":"159915","side":"buy","count":100,"price":"3.40",'
            '"effective_at":"%s"}}' % clock.advance())
    reply(confirmation(reply(args, "fact", None)), "received", None)
    fact = ledger.trade_facts(1)[0]
    claim = '认领 {"fact_id":%d,"strategy_id":%d}' % (fact["id"], plan["strategy_id"])
    reply(confirmation(reply(claim, "assign", None)), "assigned", None)
    assert ledger.trade_facts(1)[0]["resolved_trade_id"]
