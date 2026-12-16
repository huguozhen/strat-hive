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
    warning = service.execute("duplicate", "trade_record", dict(args, finish_reason="剩下不做了"))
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
    args = dict(instruction_id=ident, quantity=1500, price="3.48", finish_reason="本人结束剩余")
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
