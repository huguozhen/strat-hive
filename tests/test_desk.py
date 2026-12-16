import json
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
    service = Desk(inbox, call, clock=lambda: clock.time.timestamp())

    def reply(text, message="one", parent="om1", invoke=call):
        return Desk(inbox, invoke, clock=service.clock).reply(
            chat="chat", sender="owner", message=message, parent=parent, text=text)

    def draft(action, fields, message="one", parent="om1", text="这笔先算了"):
        reply(text, message, parent)
        turn = service.propose("inspect", {})["turn"]
        return service.propose(action, fields, turn)["preview"]

    return reply, clock, plan, worker, call, sent, service, draft


def confirmation(text):
    return re.search(r"确认第[0-9]+笔", text)[0]


def fill(clock):
    return dict(security="159915", side="buy", price="3.40", quantity=100, effective_at=clock.advance(),
                external_source="broker", external_trade_id="No1")


def test_desk_recovers_committed_response_after_restart(desk, ledger):
    reply, clock, plan, worker, call, sent, service, draft = desk
    def timeout(tool, args):
        result = call(tool, args)
        if tool == "instruction_transition":
            raise TimeoutError
        return result

    code = confirmation(draft("停止", {"reason":"等待"}))
    with pytest.raises(TimeoutError):
        reply(code, "confirmed", None, invoke=timeout)
    assert ledger.instructions(plan["id"])["status"] == "rejected"
    assert "rejected" in reply(code, "confirmed", None)
    assert reply(code, "confirmed", None, invoke=None) == reply(code, "confirmed", None)
    worker.run_once()
    assert len(sent) == 1


def test_partial_fill_and_stop(desk, ledger):
    reply, clock, plan, worker, call, sent, service, draft = desk
    with pytest.raises(LedgerError):
        draft("成交", {})
    with pytest.raises(LedgerError):
        draft("停止", {}, "wrong", text="#9 不做")
    preview = desk[-1]("成交", fill(clock), "fill", text="回单")
    assert ledger.instructions(plan["id"])["filled_quantity"] == 0
    code = confirmation(preview)
    assert "剩余 1900" in reply(code, "two", None)
    with pytest.raises(LedgerError):
        reply(code, "again", None)
    assert "已成交 100" in reply(confirmation(draft("备注", {"reason":"暂停"}, "note")), "noted", None)
    assert "cancelled" in reply(confirmation(draft("停止", {"reason":"结束"}, "stop")), "stopped", None)
    worker.run_once()
    assert len(sent) == 1


def test_revise_before_confirmation(desk, ledger):
    reply, clock, plan, worker, *_ = desk
    code = confirmation(desk[-1]("成交", fill(clock), "fill", text="回单"))
    ledger.change_instruction(plan["id"], "revise", terms={**plan["revision_record"]["terms"], "price_max": "3"})
    worker.run_once()
    with pytest.raises(LedgerError, match="instruction changed"):
        reply(code, "confirm", None)
    with pytest.raises(LedgerError, match="条款已变"):
        desk[-1]("停止", {}, "old")
    assert "rejected" in reply(confirmation(desk[-1]("停止", {"reason":"不做"}, "updated", "om2")), "new", None)


def test_explicit_id_expires(desk):
    reply, clock, plan, *_ = desk
    code = confirmation(desk[-1]("停止", {"reason":"不做"}, text=f"#{plan['id']} 不做", parent=None))
    clock.advance(601)
    with pytest.raises(LedgerError, match="过期"):
        reply(code, "confirm", None)


def test_correct_void_and_pending_fill(desk, ledger):
    reply, clock, plan, *_ = desk
    confirm = confirmation(desk[-1]("成交", fill(clock), "fill", text="回单"))
    reply(confirm, "confirm", None)
    trade = ledger.instructions(plan["id"])["fills"][0]["trade_id"]
    preview = desk[-1]("更正", dict(trade_id=trade, reason="核对", changes={"quantity":110}), "edit", None)
    assert ledger.instructions(plan["id"])["filled_quantity"] == 100
    reply(confirmation(preview), "confirmed", None)
    assert ledger.instructions(plan["id"])["filled_quantity"] == 110
    preview = desk[-1]("作废", dict(trade_id=trade, reason="重复"), "void", None)
    reply(confirmation(preview), "voided", None)
    assert not ledger.instructions(plan["id"])["fills"]
    args = ('{"account_id":1,"source":"broker","reason":"未识别","external_trade_id":"other",'
            '"payload":{"security":"159915","side":"buy","count":100,"price":"3.40",'
            '"effective_at":"%s"}}' % clock.advance())
    reply(confirmation(desk[-1]("待归属", json.loads(args), "fact", None)), "received", None)
    fact = ledger.trade_facts(1)[0]
    claim = '{"fact_id":%d,"strategy_id":%d}' % (fact["id"], plan["strategy_id"])
    reply(confirmation(desk[-1]("认领", json.loads(claim), "assign", None)), "assigned", None)
    assert ledger.trade_facts(1)[0]["resolved_trade_id"]


def test_card_handoff_and_shared_confirmation(desk, ledger):
    reply, clock, plan, _, _, _, service, _ = desk
    card = dict(chat="chat", sender="owner")
    with pytest.raises(LedgerError):
        service.card_event(**dict(card, sender="other"), event="e", notification="om1", action="成交")
    service.card_event(**card, event="e", notification="om1", action="成交")
    context = service.propose("inspect", {})
    assert context["card_action"] == "成交"
    with pytest.raises(LedgerError, match="卡片"):
        service.propose("停止", {"reason": "取消"}, context["turn"])
    service.propose("clarify", {}, context["turn"])
    reply("100 份，成交价 3.40，见回单", parent=None)
    with pytest.raises(LedgerError, match="更新"):
        service.propose("成交", fill(clock), context["turn"])
    current = service.propose("inspect", {})
    assert current["continuation"] and current["instruction"]["id"] == plan["id"]
    draft = service.propose("成交", fill(clock), current["turn"])
    assert "买入 100" in draft["preview"]
    result = service.card_event(**card, event="ok", code=draft["code"])
    assert service.card_event(**card, event="ok", code=draft["code"]) == result
    with pytest.raises(LedgerError, match="已使用"):
        reply(confirmation(draft["preview"]), "chat-confirm", None)
    assert ledger.instructions(plan["id"])["filled_quantity"] == 100


def test_only_current_proposal_and_verified_target(desk, ledger):
    reply, clock, plan, _, _, _, service, draft = desk
    old = confirmation(draft("停止", {"reason": "不做"}))
    reply("先等等，可能已经成交了一部分", "change")
    with pytest.raises(LedgerError):
        reply(old, "stale", None)
    token = service.propose("inspect", {})["turn"]
    for action, fields in [("确认", {"code": old}), ("备注", dict(reason="1", instruction_id=2)),
                           ("成交", dict(fill(clock), price="三块左右"))]:
        with pytest.raises(LedgerError):
            service.propose(action, fields, token)
    service.propose("clarify", {}, token)
    ledger.change_instruction(plan["id"], "revise", terms={**plan["revision_record"]["terms"], "price_max": "3"})
    reply("刚才是三块二", "late", None)
    with pytest.raises(LedgerError, match="条款已变"):
        service.propose("inspect", {})
    reply("要不要一起放弃 #1 和 #2？", "multi", None)
    with pytest.raises(LedgerError, match="一次只"):
        service.propose("inspect", {})


def test_chat_and_card_race(desk, ledger):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    reply, _, plan, _, _, _, service, draft = desk
    preview = draft("备注", {"reason": "等待成交"})
    code = confirmation(preview)
    import sqlite3
    with sqlite3.connect(service.inbox.path) as db:
        token = db.execute("SELECT code FROM confirmation").fetchone()[0]
    barrier = Barrier(2)

    def confirm(channel):
        barrier.wait(timeout=10)
        try:
            if channel == "chat":
                return reply(code, "ok", None)
            return service.card_event(chat="chat", sender="owner", event="ok", code=token)
        except LedgerError as exc:
            assert "已使用" in str(exc)
            return None

    with ThreadPoolExecutor(2) as pool:
        assert len(list(filter(None, pool.map(confirm, ["chat", "card"])))) == 1


def test_manual_trade_confirm_once_without_instruction(desk, ledger):
    reply, clock, plan, _, call, _, service, draft = desk
    reply("人工成交 策略 #1", "ask", None)
    turn = service.propose("inspect", {})["turn"]
    service.propose("clarify", {"action": "人工成交"}, turn)
    fields = dict(strategy_id=plan["strategy_id"], security="159915", side="buy",
                  quantity=100, price="3.40", reason="计划内补仓")
    preview = draft("人工成交", fields, "fill", None, "补仓")
    assert clock.at in preview and "计划内补仓" in preview
    code = confirmation(preview)
    result = reply(code, "confirm", None)
    assert "人工成交已记录" in result and reply(code, "confirm", None, invoke=None) == result
    assert ledger.instructions(plan["id"])["filled_quantity"] == 0
    with pytest.raises(LedgerError):
        draft("人工成交", fields, "linked", "om1")
