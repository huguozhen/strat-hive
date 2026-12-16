"""Presentation, agent handoff and real ledger writes without native forms."""

import json

import pytest

from strathive.coordination.card_flow import CardFlow
from strathive.core.rules import LedgerError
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
    _, clock, plan, worker, _, sent, service, _ = desk
    cards = CardFlow(service, Endpoint(sent), buttons=True)
    order = submit(ledger=ledger, clock=clock, strategy=plan["strategy_id"], reason="触及下沿")
    worker.run_once()
    assert sent[-1]["schema"] == "2.0"
    assert "form" not in str(sent[-1])
    return cards, order["id"]


def intent(view, index):
    return view["body"]["elements"][-2]["columns"][index]["elements"][0]["behaviors"][0]["value"]["q"]


def test_click_starts_dialogue_and_text_fills(flow, desk, ledger):
    cards, ident = flow
    reply, _, _, _, _, sent, service, _ = desk
    text = intent(sent[-1], 0)
    with pytest.raises(LedgerError):
        cards.intent(text, "om1")
    with pytest.raises(LedgerError):
        cards.intent(text.replace(":fill:", ":stop:"), "om2")
    context = cards.intent(text, "om2")
    with pytest.raises(LedgerError):
        service.reply(chat="chat", sender="other", message="card-action-bad", **context)
    service.reply(chat="chat", sender="owner", message="card-action-ok", **context)
    assert service.execute("card-action-ok", "desk_context", {})["instruction"]["id"] == ident
    with pytest.raises(LedgerError):
        service.execute(
            "card-action-ok", "trade_record", dict(instruction_id=ident, quantity=800, price="3.48")
        )
    assert not ledger.trades()
    reply("800份，3.48", "partial", None)
    service.execute("partial", "trade_record", dict(instruction_id=ident, quantity=800, price="3.48"))
    assert "1,200" in str(sent[-1]) and "继续成交" in str(sent[-1])
    with pytest.raises(LedgerError):
        cards.intent(text, "om2")
    reply("成交1200份，价格3.49", "done", "om2")
    result = service.execute("done", "trade_record", dict(instruction_id=ident, quantity=1200, price="3.49"))
    assert result["status"] == "recorded"
    assert "6,972.00" in str(sent[-1]) and "已完成" in str(sent[-1])
    assert "button" not in str(sent[-1])
    assert len(ledger.trades()) == 2


def test_stop_is_limited_to_bound_instruction(flow, desk, ledger):
    cards, ident = flow
    _, _, plan, _, _, sent, d, _ = desk
    context = cards.intent(intent(sent[-1], 1), None)
    d.reply(chat="chat", sender="owner", message="card-action-stop", **context)
    with pytest.raises(LedgerError):
        d.execute("card-action-stop", "instruction_feedback", dict(instruction_id=plan["id"], action="stop"))
    assert (
        d.execute("card-action-stop", "instruction_feedback", dict(instruction_id=ident, action="stop"))[
            "status"
        ]
        == "recorded"
    )
    assert ledger.instructions(ident)["status"] == "rejected"


def test_manual_receipt_quote_and_duplicate(flow, desk, ledger):
    reply, _, _, _, _, sent, service, _ = desk
    reply("买入159915，100份，成交价3.40", "a", None)
    trade = service.execute("a", "trade_record", manual())["trade_id"]
    assert "已记账" in str(sent[-1]) and "form" not in str(sent[-1])
    reply("价格写错了，改为 3.38", "fix", "om3")
    assert service.execute("fix", "desk_context", {})["trade"]["id"] == trade
    service.execute("fix", "trade_correct", dict(trade_id=trade, changes={"price": "3.38"}))
    assert ledger.trade(trade)["price"] == "3.38"
    assert "已更正" in str(sent[-1]) and "3.38" in str(sent[-1])
    reply("再看下", "next", None)
    assert service.execute("next", "trade_record", manual(price="3.38"))["status"] == "possible_duplicate"
    assert len(ledger.trades()) == 1
    reply("撤销", "void", "om3")
    assert service.execute("void", "trade_void", {"trade_id": trade})["status"] == "needs_confirmation"
    reply("确认", "confirm", None)
    pending = service.execute("confirm", "desk_context", {})["pending_reviews"]
    assert pending[0]["trade_id"] == trade and "preview_id" not in pending[0]
    service.execute("confirm", "trade_void", {"trade_id": trade, "confirm": True})
    assert "已作废" in str(sent[-1]) and not ledger.trades()
    assert not service.execute("confirm", "desk_context", {})["pending_reviews"]


def test_deviation_records_actual_even_if_card_update_fails(flow, desk, ledger):
    cards, ident = flow
    reply, _, _, _, _, _, service, _ = desk
    cards.feishu.fail = True
    reply("2500份，3.520", "fill", "om2")
    args = dict(instruction_id=ident, quantity=2500, price="3.520")
    result = service.execute("fill", "trade_record", args)
    assert result["status"] == "recorded"
    assert set(result["warnings"]) >= {"price_above_maximum", "quantity_above_maximum"}
    assert service.execute("fill", "trade_record", args) == result
    assert len(ledger.trades()) == 1


def test_text_fill_and_finish_are_atomic(flow, desk, ledger):
    _, ident = flow
    reply, _, _, _, _, sent, service, _ = desk
    reply("成了1500份，3.48，剩下不做了。", "combined", "om2")
    args = dict(instruction_id=ident, quantity=1500, price="3.48", finish_reason="本人结束剩余")
    assert service.execute("combined", "trade_record", args)["status"] == "recorded"
    assert ledger.instructions(ident)["status"] == "completed"
    assert "已完成" in str(sent[-1])


def test_timed_report(desk, ledger):
    from strathive.adapters.files import catalog_file

    ledger.store.catalog.update([row for row in catalog_file() if row["symbol"] == "SZ.158041"])
    reply, clock, _, _, _, _, service, _ = desk
    clock.advance(3600)
    text = "策略1，SZ.158041，买入3000份，成交价0.678，今天上午9:43成交，理由看好科技，低开加仓。"
    fields = manual(
        security="SZ.158041",
        quantity=3000,
        price="0.678",
        reason="看好科技，低开加仓",
        effective_at="2026-11-02T09:43:00+08:00",
    )
    reply(text, "time", None)
    assert service.execute("time", "trade_record", fields)["status"] == "recorded"
    current = ledger.accounts(1)["current"]
    assert current["positions"][0]["quantity"] == 3000
    assert current["cash"] == "7961.00"
