"""The real instruction ledger, a simulated Feishu endpoint and owner callbacks."""

from contextlib import closing
import json
import time

import pytest

from strathive.coordination.card_flow import CardFlow
from strathive.core.rules import LedgerError
from test_desk import desk, ledger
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
    cards = CardFlow(service, Endpoint(sent), ledger.strategies)
    cards.until = time.monotonic() + 60
    order = submit(ledger, clock, plan["strategy_id"], reason="触及下沿")
    worker.run_once()
    assert sent[-1]["schema"] == "2.0"

    def button(op, fields=None, mid="om2", run=True):
        with closing(cards.db()) as db:
            version = db.execute("SELECT version FROM card_view WHERE message=?", (mid,)).fetchone()[0]
        payload = dict(message=mid, version=version, action=op, fields=fields or {})
        cards.enqueue(payload)
        cards.enqueue(payload)
        if run:
            assert cards.process()
        return payload

    return cards, button, order["id"]


def test_excess_fill_edit_confirm_and_replay(flow, desk, ledger):
    cards, button, ident = flow
    sent = desk[5]
    button("fill")
    bad = dict(quantity="2500", price="3.520")
    button("submit", bad)
    warning = json.dumps(sent[-1], ensure_ascii=False)
    assert "超出 500" in warning and "超过上限" in warning
    assert ledger.instructions(ident)["filled_quantity"] == 0
    button("edit")
    assert "3.520" in json.dumps(sent[-1])
    button("submit", bad)
    old = button("accept")
    with pytest.raises(LedgerError):
        cards.enqueue(old)
    item = ledger.instructions(ident)
    assert item["filled_quantity"] == 2500
    assert set(item["fills"][0]["deviations"]) >= {"price_above_maximum", "quantity_above_maximum"}
    assert "已完成" in str(sent[-1])


def test_manual_cards_retry_correction_and_duplicate(flow, desk, ledger):
    cards, button, ident = flow
    reply, _, _, _, _, sent, service, _ = desk
    cards.manual({"security": "159915"})
    fields = dict(strategy_id="1", security="159915", side="buy", quantity="100", price="3.40", reason="低开补仓")
    button("submit", dict(fields, price="0"), "om3")
    assert "低开补仓" in str(sent[-1]) and not ledger.trades()
    cards.feishu.fail = True
    button("submit", fields, "om3", False)
    assert not cards.process()
    assert len(ledger.trades()) == 1
    with closing(cards.db()) as db:
        db.execute("UPDATE card_job SET retry=0")
    cards.feishu.fail = False
    assert cards.process()
    assert len(ledger.trades()) == 1 and "已记账" in str(sent[-1])
    reply("刚才价格写错了，改为 3.38", "fix", "om3")
    current = service.propose("inspect", {})
    trade = current["trade"]["id"]
    result = service.propose(
        "更正", dict(trade_id=trade, reason="价格错误", changes={"price": "3.38"}), current["turn"]
    )
    assert "3.38" in result["preview"]
    reply("确认吧", "confirmed", None)
    assert ledger.trade(trade)["price"] == "3.38"
    button("again", mid="om3")
    button("submit", dict(fields, price="3.38"), "om4")
    assert "疑似重复" in str(sent[-1]) and len(ledger.trades()) == 1


def test_partial_card_then_text(flow, desk, ledger):
    cards, button, ident = flow
    reply, _, _, _, _, sent, service, _ = desk
    button("fill")
    button("submit", dict(quantity="800", price="3.48"))
    assert "1,200" in str(sent[-1])
    reply("成交1200份，价格3.49", "done", "om2")
    turn = service.propose("inspect", {})["turn"]
    result = service.propose("成交", dict(quantity=1200, price="3.49"), turn)
    assert "已成交 2000" in result["receipt"]
    assert "6,972.00" in str(sent[-1]) and "已完成" in str(sent[-1])
    assert len(ledger.trades()) == 2


def test_manual_text_and_natural_confirmation(desk, ledger):
    reply, _, _, _, _, _, service, _ = desk
    fields = dict(strategy_id=1, security="159915", side="buy", quantity=100, price="3.40", reason="低开补仓")
    text = "策略1，买入159915，100份，成交价3.40，理由低开补仓"

    def send(message, body):
        reply(body, message, None)
        return service.propose("人工成交", fields, service.propose("inspect", {})["turn"])

    assert "preview" in send("plan", "如果" + text + "呢？")
    assert not ledger.trades()
    reply("取消确认", "cancel", None)
    assert "receipt" in send("one", text)
    assert "已记录" in reply(text, "one", None)
    assert "疑似重复" in send("two", text)["preview"]
    reply("今天几笔了？", "other", None)
    reply("确认人工提交的预览，录入吧", "yes", None)
    assert len(ledger.trades()) == 2


def test_text_fill_and_finish_are_atomic(flow, desk, ledger):
    _, _, ident = flow
    reply, _, _, _, _, sent, service, _ = desk
    reply("成了1500份，3.48，剩下的不做了。", "combined", "om2")
    turn = service.propose("inspect", {})["turn"]
    result = service.propose("成交", dict(quantity=1500, price="3.48"), turn)
    assert "receipt" in result
    assert ledger.instructions(ident)["status"] == "completed"
    assert "已完成" in str(sent[-1])


def test_multi_preview_and_unrelated_chat(desk, ledger):
    reply, _, _, _, _, _, service, _ = desk
    fields = dict(strategy_id=1, security="159915", side="buy", quantity=100, price="3.40", reason="补仓")
    for i in (1, 2):
        reply(f"如果买入{i}笔呢？", str(i), None)
        turn = service.propose("inspect", {})["turn"]
        service.propose("人工成交", dict(fields, quantity=i * 100), turn)
    assert "请选择" in reply("确认", "which", None)
    assert not ledger.trades()
    reply("确认第2笔", "second", None)
    assert [t["quantity"] for t in ledger.trades()] == [200]
    assert "请选择" in reply("确认", "which", None)
    assert len(ledger.trades()) == 1
    reply("取消确认", "cancel", None)


def test_missing_reason_then_continue_after_query(desk, ledger):
    reply, _, _, _, _, _, service, _ = desk
    reply("策略1买了159915，100份，3.40", "manual", None)
    service.propose("clarify", {"action": "人工成交"}, service.propose("inspect", {})["turn"])
    reply("今天成交了几笔？", "query", None)
    assert service.propose("查询成交", {"strategy_id": 1}, service.propose("inspect", {})["turn"]) == {"trades": []}
    reply("理由是低开补仓", "reason", None)
    context = service.propose("inspect", {})
    assert context["continuation"]
    result = service.propose(
        "人工成交",
        dict(strategy_id=1, security="159915", side="buy", quantity=100, price="3.40", reason="低开补仓"),
        context["turn"],
    )
    assert "receipt" in result and len(ledger.trades()) == 1


def test_timed_report(desk, ledger):
    from strathive.adapters.files import catalog_file
    ledger.store.catalog.update([row for row in catalog_file() if row["symbol"] == "SZ.158041"])
    reply, clock, _, _, _, _, service, _ = desk
    clock.advance(3600)
    text = "策略1，SZ.158041，买入3000份，成交价0.678，今天上午9:43成交，理由看好科技，低开加仓。"
    fields = dict(strategy_id=1, security="SZ.158041", side="buy", quantity=3000, price="0.678",
                  reason="看好科技，低开加仓", effective_at="2026-11-02T09:43:00+08:00")
    reply(text, "time", None)
    result = service.propose("人工成交", fields, service.propose("inspect", {})["turn"])
    assert "receipt" in result, result
    current = ledger.accounts(1)["current"]
    assert current["positions"][0]["quantity"] == 3000
    assert current["cash"] == "7961.00"


def test_no_direct_post_for_conflicting_evidence(desk, ledger):
    reply, clock, _, _, _, _, service, _ = desk
    clock.advance(3600)
    fields = dict(strategy_id=1, security="SZ.159915", side="buy", quantity=3000, price="0.678",
                  reason="低开加仓", effective_at="2026-11-02T09:43:00+08:00")
    for i, when in enumerate(["", "9:44", "昨天9:43", "下午9：43", "9:43或9:44", "如果9:43", "9:43未"]):
        reply(f"策略1，SZ.159915，买入3000份，成交价0.678，{when}成交，理由低开加仓", str(i), None)
        assert "preview" in service.propose("人工成交", fields, service.propose("inspect", {})["turn"])
    assert not ledger.trades()


def test_timed_instruction_reply(desk, ledger):
    reply, clock, plan, _, _, _, service, _ = desk
    clock.advance(1200)
    reply("9：43 成交100份，成交价3.40")
    turn = service.propose("inspect", {})["turn"]
    result = service.propose("成交", dict(quantity=100, price="3.40", effective_at="2026-11-02T09:43:00+08:00"), turn)
    assert "receipt" in result
    assert ledger.instructions(plan["id"])["filled_quantity"] == 100
