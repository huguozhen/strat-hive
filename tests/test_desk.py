from decimal import Decimal
from types import SimpleNamespace

import pytest

from strathive.coordination.desk import Desk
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

    return SimpleNamespace(clock=clock, plan=plan, worker=worker, sent=sent, service=service, call=call)


def manual(**kw):
    return dict(dict(strategy_id=1, security="159915", side="buy", price="3.40", quantity=100), **kw)


def test_lost_receipt_restart_and_race(desk, ledger):
    from concurrent.futures import ThreadPoolExecutor

    call, d = desk.call, desk.service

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
    assert restart.execute("m", "trade_record", manual(price="3.43"))["error"] == "request_conflict"
    assert len(ledger.trades()) == 1


def test_independent_tools_change_and_void_without_conversation(desk, ledger):
    d = desk.service
    t = d.execute("first", "trade_record", manual())["trade_id"]
    assert ledger.trade(t)["reason"] == ""
    desk.clock.advance(2000)
    changed = d.execute(
        "edit",
        "trade_correct",
        dict(trade_id=t, changes=dict(price="3.35", reason="补仓", instruction_id=desk.plan["id"])),
    )
    assert changed["status"] == "corrected"
    assert ledger.trade(t)["instruction_id"] == desk.plan["id"]
    assert ledger.trade(t)["reason"] == "补仓" and Decimal(ledger.trade(t)["price"]) == Decimal("3.35")
    assert (
        d.execute("detach", "trade_correct", dict(trade_id=t, changes={"instruction_id": None}))["status"]
        == "corrected"
    )
    assert ledger.instructions(desk.plan["id"])["filled_quantity"] == 0
    result = d.execute("void", "trade_void", dict(trade_id=t))
    assert result["status"] == "voided" and not ledger.trades()
    assert d.execute("void", "trade_void", dict(trade_id=t)) == result


def test_exact_match_warns_without_writing_and_agent_can_proceed(desk, ledger):
    d = desk.service
    at = desk.clock.advance(1200)
    first = d.execute("first", "trade_record", manual(effective_at=at))
    fields = manual(
        price="3.400", security="SZ.159915", effective_at=ledger.trade(first["trade_id"])["effective_at"]
    )
    warning = d.execute("second", "trade_record", fields)
    assert warning["status"] == "warning" and warning["warning"] == "possible_duplicate"
    assert warning["trade_ids"] == [first["trade_id"]] and not warning["recorded"]
    assert len(ledger.trades()) == 1
    assert d.execute("retry", "trade_record", dict(fields, distinct_fill=True))["status"] == "recorded"
    assert len(ledger.trades()) == 2
    # One second later, the same quantity and price should post without any further prompt.
    assert (
        d.execute("later", "trade_record", manual(effective_at=desk.clock.advance(1)))["status"] == "recorded"
    )
    assert len(ledger.trades()) == 3


def test_distinct_broker_ids_and_transport_retries(desk, ledger):
    d = desk.service
    fields = manual(external_source="broker", external_trade_id="a")
    first = d.execute("one", "trade_record", fields)
    second = d.execute("two", "trade_record", dict(fields, external_trade_id="b"))
    assert first["trade_id"] != second["trade_id"]
    assert d.execute("three", "trade_record", fields)["trade_id"] == first["trade_id"]
    assert len(ledger.trades()) == 2


def test_friendly_errors_and_instruction_integrity(desk, ledger):
    d = desk.service
    assert d.execute("bad", "trade_record", manual(price="xx"))["status"] == "rejected"
    assert d.execute("forged", "trade_record", manual(request_id="forged"))["status"] == "rejected"
    assert (
        d.execute("wrong", "trade_record", manual(instruction_id=desk.plan["id"], side="sell"))["status"]
        == "rejected"
    )
    assert not ledger.trades()


def test_partial_failure_keeps_other_fills(desk, ledger):
    plan, d = desk.plan, desk.service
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
    d.execute("n", "trade_record", dict(instruction_id=plan["id"], quantity=100, price="3.42"))
    assert len(ledger.trades()) == 3


def test_pending_fact_can_still_be_resolved(desk, ledger):
    clock, plan, d = desk.clock, desk.plan, desk.service
    payload = dict(security="159915", side="buy", count=100, price="3.4", effective_at=clock.advance())
    result = d.execute(
        "m", "pending_fill_receive", dict(account_id=1, source="broker", reason="待核实", payload=payload)
    )
    assert result["status"] == "recorded"
    fact = d.execute("m", "pending_fill_query", dict(account_id=1))[0]
    assert (
        d.execute("n", "pending_fill_resolve", dict(fact_id=fact["id"], strategy_id=plan["strategy_id"]))[
            "status"
        ]
        == "recorded"
    )
    assert len(ledger.trades()) == 1


def test_fee_preview_is_scoped_balanced_and_read_only(desk, ledger):
    from test_remote import code

    orders = [ledger.record_trade(1, "159915", "buy", 100, "3.4", desk.clock.advance())["id"]
              for _ in range(3)]
    before = ledger.trades()
    args = dict(strategy_id=1, broker_order="contract-A", reference="receipt-A",
                trade_ids=orders, totals={"commission": "5"})
    def preview(**changes):
        return desk.service.execute("fee-check", "trade_fee_preview", dict(args, **changes))
    result = preview()
    assert not result["applied"] and result["requires_review"] and not result["has_existing_actual"]
    assert result["fees"]["commission"]["difference"] == "-10.00"
    assert [t["overrides"]["commission"] for t in result["items"]] == ["1.67", "1.67", "1.66"]
    amounts = [dict(trade_id=i, fees=dict(commission=n)) for i, n in zip(orders, ["2", "2", "1"])]
    assert preview(allocations=amounts)["allocation"] == "provided"
    assert code(lambda: preview(trade_ids=orders*2)) == "invalid_input"
    assert code(lambda: preview(allocations=amounts, totals={"commission": "6"})) == "invalid_input"
    assert code(lambda: preview(trade_ids=[orders[0], 999])) == "not_found"
    manager = Business(ledger, agent(*access.ROLES["strategy"], strategies=[1]), KEY).call
    assert code(lambda: manager("trade_fee_preview", args)) == "forbidden"
    assert ledger.trades() == before
    ledger.edit_trade(orders[0], dict(overrides={"commission": "1.67"}), correction_reason="receipt")
    assert preview()["has_existing_actual"]
