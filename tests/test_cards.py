"""Presentation, agent handoff and real ledger writes without native forms."""

import json

import pytest

from strathive.coordination.card_flow import CardFlow
from test_desk import desk, ledger, manual
from test_notify import submit


class Endpoint:
    fail = False

    def __init__(self, sent):
        self.sent = sent

    def request(self, method, path, **kwargs):
        assert method == "PATCH"
        if self.fail:
            raise TimeoutError()
        self.sent[int(path.split("om")[-1]) - 1] = json.loads(kwargs["json"]["content"])


@pytest.fixture
def flow(desk, ledger):
    clock, plan, worker, sent, service = desk.clock, desk.plan, desk.worker, desk.sent, desk.service
    cards = CardFlow(service, Endpoint(sent), buttons=True)
    order = submit(ledger=ledger, clock=clock, strategy=plan["strategy_id"], reason="触及下沿")
    worker.run_once()
    assert sent[-1]["schema"] == "2.0"
    assert "form" not in str(sent[-1])
    return cards, order["id"]


def intent(view, index):
    return view["body"]["elements"][-2]["columns"][index]["elements"][0]["behaviors"][0]["value"]["q"]


def test_quick_text_carries_reference_and_progress_updates(flow, desk, ledger):
    _, ident = flow
    sent, service = desk.sent, desk.service
    assert f"指令 #{ident}" in sent[-1]["header"]["title"]["content"]
    text = intent(sent[-1], 0)
    assert f"指令 #{ident}" in text and "数量和价格" in text and "[sh:" not in text
    assert not ledger.trades()
    args = dict(instruction_id=ident, quantity=800, price="3.48")
    service.execute("first", "trade_record", args)
    assert "1,200" in str(sent[-1]) and "继续成交" in str(sent[-1])
    warning = service.execute("duplicate", "trade_record", dict(args, finish_reason="剩下不做了", seen=ledger.instructions(ident)["execution_ref"]))
    assert warning["status"] == "warning" and len(ledger.trades()) == 1
    assert ledger.instructions(ident)["status"] == "executing" and len(sent) == 2
    result = service.execute("done", "trade_record", dict(instruction_id=ident, quantity=1200, price="3.49"))
    assert result["status"] == "recorded"
    assert "6,972.00" in str(sent[-1]) and "已完成" in str(sent[-1])
    assert "button" not in str(sent[-1]) and len(ledger.trades()) == 2


def test_stop_intent_names_instruction(flow, desk, ledger):
    _, ident = flow
    assert f"不再执行指令 #{ident}" in intent(desk.sent[-1], 1)
    result = desk.service.execute("stop", "instruction_feedback", dict(instruction_id=ident, action="stop"))
    assert result["status"] == "recorded" and ledger.instructions(ident)["status"] == "rejected"


def test_manual_receipt_correction_and_void(flow, desk, ledger):
    sent, service = desk.sent, desk.service
    trade = service.execute("one", "trade_record", manual())["trade_id"]
    assert f"成交 #{trade}" in sent[-1]["header"]["title"]["content"]
    assert "已记账" in str(sent[-1]) and "form" not in str(sent[-1])
    assert service.execute("repeat", "trade_record", manual())["status"] == "warning"
    assert len(sent) == 3
    service.execute("fix", "trade_correct", dict(trade_id=trade, changes={"price": "3.38"}))
    assert "已更正" in str(sent[-1]) and "3.38" in str(sent[-1])
    service.execute("void", "trade_void", {"trade_id": trade})
    assert "已作废" in str(sent[-1]) and not ledger.trades()


def test_deviation_records_actual_even_if_card_update_fails(flow, desk, ledger):
    cards, ident = flow
    service = desk.service
    cards.feishu.fail = True
    args = dict(instruction_id=ident, quantity=2500, price="3.520")
    result = service.execute("fill", "trade_record", args)
    assert result["status"] == "recorded"
    assert set(result["warnings"]) >= {"price_above_maximum", "quantity_above_maximum"}
    assert service.execute("fill", "trade_record", args) == result
    assert len(ledger.trades()) == 1


def test_text_fill_and_finish_are_atomic(flow, desk, ledger):
    _, ident = flow
    sent, service = desk.sent, desk.service
    args = dict(instruction_id=ident, quantity=1500, price="3.48", finish_reason="用户要求结束剩余")
    assert service.execute("combined", "trade_record", args)["status"] == "recorded"
    assert ledger.instructions(ident)["status"] == "completed"
    assert "已完成" in str(sent[-1])


def test_timed_report(desk, ledger):
    from strathive.adapters.files import catalog_file

    ledger.store.catalog.update([row for row in catalog_file() if row["symbol"] == "SZ.158041"])
    clock, service = desk.clock, desk.service
    clock.advance(3600)
    fields = manual(
        security="SZ.158041",
        quantity=3000,
        price="0.678",
        reason="看好科技，低开加仓",
        effective_at="2026-11-02T09:43:00+08:00",
    )
    assert service.execute("time", "trade_record", fields)["status"] == "recorded"
    current = ledger.accounts(1)["current"]
    assert current["positions"][0]["quantity"] == 3000
    assert current["cash"] == "7961.00"


@pytest.mark.parametrize("fail", [True, False])
def test_buzz_only_after_primary_delivery_and_never_replay(desk, ledger, fail):
    from test_notify import TERMS
    from strathive.remote import notify
    from strathive.core import events
    from test_notify import SECRET
    calls = []

    class Buzz:
        def request(self, method, path, **options):
            calls.append((method, path, options))
            if fail:
                raise TimeoutError()
            return {"invalid_user_id_list":[]}

    flow = CardFlow(desk.service, Buzz())
    sid = desk.plan["strategy_id"]
    terms = dict(TERMS, valid_from=desk.clock.at, urgent=True, trigger_condition="现价 < 3.50")
    reason = "风" * 99 + "险" + "后文"
    order = ledger.submit_instruction(sid, "159915", "buy", terms, reason=reason)
    desk.worker.run_once()
    assert calls == [("PATCH", "im/v1/messages/om2/urgent_app",
                      {"params":{"user_id_type":"open_id"}, "json":{"user_id_list":["owner"]}})]
    message = json.dumps(desk.sent[-1],ensure_ascii=False)
    event = ledger.events(after=0)["events"][-1]
    for body in (message, event["data"]["text"]):
        assert reason[:100] + "…" in body and "后文" not in body and "紧急" in body and "现价 < 3.50" in body
    assert order["revision_record"]["reason"] == reason
    assert ledger.instructions(order["id"])["notifications"][0]["status"] == "delivered"
    payload = events.envelope(event)
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    stamp = str(int(desk.clock.time.timestamp()))
    headers = {"webhook-id":payload["eventId"], "webhook-timestamp":stamp,
               "webhook-signature":notify.sign(SECRET, payload["eventId"], stamp, body)}
    assert flow.inbox.receive(body, headers) == 200
    assert len(calls) == 1 and len(desk.sent) == 2
    ledger.change_instruction(order["id"], "cancel", reason="撤销")
    desk.worker.run_once()
    flow.buzz(payload, "om2")
    assert len(calls) == 2 and calls[-1][1] == "im/v1/messages/om2"
    assert "紧急" not in calls[-1][2]["json"]["content"]


def test_exactly_one_hundred_characters_not_truncated():
    from strathive.core.events import brief_reason
    assert brief_reason("甲" * 100) == "甲" * 100


def test_rejected_card_buzzes_fallback_text(desk, ledger):
    from strathive.remote.instruction_inbox import NotSent
    from test_notify import TERMS
    from types import SimpleNamespace
    calls = []
    def request(method, path, **options):
        calls.append(path)
        return {}
    flow = CardFlow(desk.service, SimpleNamespace(request=request))
    original = flow.inbox.send
    def fallback(chat, content, key):
        if isinstance(content, dict):
            raise NotSent()
        return original(chat, content, key)
    flow.inbox.send = fallback
    ledger.submit_instruction(desk.plan["strategy_id"], "159915", "buy",
                              dict(TERMS, valid_from=desk.clock.at, urgent=True), reason="风险" * 50)
    desk.worker.run_once()
    assert "风险" * 50 in desk.sent[-1]
    assert calls == ["im/v1/messages/om2/urgent_app"]
