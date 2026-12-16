from decimal import Decimal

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

    inbox = InstructionInbox(
        tmp_path / "inbox",
        source="one",
        secret=SECRET,
        chat="chat",
        owner="owner",
        send=send,
        clock=lambda: clock.time.timestamp(),
    )
    settings = config()
    worker = notifier(ledger, clock, settings, lambda url, body, headers: inbox.receive(body, headers))
    worker.run_once()
    plan = submit(ledger, clock, sid)
    worker.run_once()
    call = Business(ledger, agent(*access.ROLES["instruction"], all_objects=True, name="hermes"), KEY).call
    service = Desk(inbox, call, clock=lambda: clock.time.timestamp())

    def reply(text, message="one", parent="om1", invoke=call):
        return Desk(inbox, invoke, clock=service.clock).reply(
            chat="chat", sender="owner", message=message, parent=parent, text=text
        )

    return reply, clock, plan, worker, call, sent, service, send


def manual(**kw):
    return dict(dict(strategy_id=1, security="159915", side="buy", price="3.40", quantity=100), **kw)


def test_owner_message_and_expiry(desk):
    reply, clock, plan, _, _, _, d, _ = desk
    with pytest.raises(LedgerError):
        d.reply(chat="chat", sender="other", message="bad", parent=None, text="x")
    reply("成交", "old")
    reply("另一笔", "new", None)
    assert d.execute("old", "desk_context", {})["instruction"]["id"] == plan["id"]
    assert d.execute("new", "desk_context", {})["text"] == "另一笔"
    with pytest.raises(LedgerError):
        reply("篡改", "new", None)
    clock.advance(1801)
    with pytest.raises(LedgerError, match="过期"):
        d.execute("old", "trade_record", manual())


def test_lost_receipt_restart_and_race(desk, ledger):
    from concurrent.futures import ThreadPoolExecutor

    reply, clock, _, _, call, _, d, _ = desk
    reply("记账", "m", None)

    def timeout(name, args):
        result = call(name, args)
        if name == "trade_record":
            raise TimeoutError
        return result

    d.call = timeout
    assert d.execute("m", "trade_record", manual())["status"] == "unknown"
    restart = Desk(d.inbox, call, clock=d.clock)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: restart.execute("m", "trade_record", manual()), range(2)))
    assert results[0] == results[1] and results[0]["status"] == "recorded"
    assert reply("记账", "m", None)["operations"] == [results[0]]
    assert len(ledger.trades()) == 1


def test_duplicate_and_correct_void(desk, ledger):
    reply, clock, _, _, _, _, d, _ = desk
    reply("记账", "m", None)
    t = d.execute("m", "trade_record", manual())["trade_id"]
    assert ledger.trade(t)["reason"] == ""
    reply("同样的成交", "n", None)
    assert d.execute("n", "trade_record", manual())["status"] == "possible_duplicate"
    reply("又一笔", "o", None)
    d.execute("o", "trade_record", manual(another=True))
    assert len(ledger.trades()) == 2
    reply("修改", "p", None)
    changed = d.execute("p", "trade_correct", dict(trade_id=t, changes=dict(price="3.35", reason="补仓")))
    assert changed["status"] == "corrected"
    assert ledger.trade(t)["reason"] == "补仓" and Decimal(ledger.trade(t)["price"]) == Decimal("3.35")
    reply("作废", "q", None)
    assert d.execute("q", "trade_void", dict(trade_id=t))["status"] == "needs_confirmation"
    assert d.execute("q", "trade_void", dict(trade_id=t, confirm=True))["status"] == "rejected"
    assert len(ledger.trades()) == 2
    reply("确认", "r", None)
    assert d.execute("r", "trade_void", dict(trade_id=t, confirm=True))["status"] == "voided"
    assert len(ledger.trades()) == 1


def test_stale_instruction_and_invalid_fields(desk, ledger):
    reply, clock, plan, _, _, _, d, _ = desk
    reply("成交")
    assert d.execute("one", "trade_record", manual())["status"] == "rejected"
    ledger.change_instruction(
        plan["id"], "revise", terms={**plan["revision_record"]["terms"], "price_max": "3"}
    )
    with pytest.raises(LedgerError, match="条款已变"):
        d.execute("one", "desk_context", {})
    reply("人工", "a", None)
    assert d.execute("a", "trade_record", manual(price="xx"))["status"] == "rejected"
    assert d.execute("a", "trade_record", manual(request_id="forged"))["status"] == "rejected"
    assert not ledger.trades()


def test_partial_failure_keeps_other_fills(desk, ledger):
    reply, _, plan, _, _, _, d, _ = desk
    reply("三笔", "m", None)
    result = d.execute(
        "m",
        "trade_record",
        dict(
            trades=[
                manual(),
                dict(instruction_id=plan["id"], quantity=100),
                dict(instruction_id=plan["id"], quantity=150, price="3.41"),
            ]
        ),
    )
    assert [r["status"] for r in result["results"]] == ["recorded", "needs_input", "recorded"]
    assert result["results"][1]["missing"] == ["price"]
    assert len(ledger.trades()) == 2
    reply("第二笔价格3.42", "n", None)
    d.execute("n", "trade_record", dict(instruction_id=plan["id"], quantity=100, price="3.42"))
    assert len(ledger.trades()) == 3


def test_pending_fact_can_still_be_resolved(desk, ledger):
    reply, clock, plan, _, _, _, d, _ = desk
    reply("待归属", "m", None)
    payload = dict(security="159915", side="buy", count=100, price="3.4", effective_at=clock.advance())
    result = d.execute(
        "m", "pending_fill_receive", dict(account_id=1, source="broker", reason="待核实", payload=payload)
    )
    assert result["status"] == "recorded"
    fact = d.execute("m", "pending_fill_query", dict(account_id=1))[0]
    reply("认领", "n", None)
    assert (
        d.execute("n", "pending_fill_resolve", dict(fact_id=fact["id"], strategy_id=plan["strategy_id"]))[
            "status"
        ]
        == "recorded"
    )
    assert len(ledger.trades()) == 1
