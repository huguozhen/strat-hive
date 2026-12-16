from test_desk import desk, ledger
from test_notify import submit


def test_mixed_batch_retry_and_lookup_by_instruction(desk, ledger):
    reply, clock, plan, _, _, _, service, _ = desk
    clock.advance(1200)
    second = submit(ledger, clock, plan["strategy_id"])
    reply("三笔成交", "batch", None)
    items = [
        dict(strategy_id=1, security="159915", side="buy", quantity=100, price="3.41"),
        dict(instruction_id=plan["id"], quantity=200, price="3.42"),
        dict(instruction_id=second["id"], quantity=300, price="3.43"),
    ]
    result = service.execute("batch", "trade_record", {"trades": items})
    assert result["recorded"] == 3
    assert len(ledger.trades()) == 3
    for order, expected in [(plan, 200), (second, 300)]:
        rows = service.execute("batch", "trade_query", {"instruction_id": order["id"]})
        assert [row["quantity"] for row in rows] == [expected]
        assert ledger.instructions(order["id"])["filled_quantity"] == expected
    assert result == service.execute("batch", "trade_record", {"trades": items})
    assert len(ledger.trades()) == 3


def test_run_binding_is_durable_and_isolates_queued_messages(desk):
    import pytest
    from strathive.core.rules import LedgerError
    from strathive.coordination.desk import Desk

    reply, _, _, _, _, _, service, _ = desk
    reply("第一笔", "a", None)
    reply("第二笔", "b", None)
    with pytest.raises(LedgerError, match="source_text"):
        service.execute(None, "desk_context", {}, run="one")
    assert service.execute(None, "desk_context", {"source_text": "第二笔"}, run="two")["text"] == "第二笔"
    assert service.execute(None, "desk_context", {}, run="one")["text"] == "第一笔"
    again = Desk(service.inbox, service.call, clock=service.clock)
    assert again.execute(None, "desk_context", {}, run="two")["text"] == "第二笔"
    with pytest.raises(LedgerError):
        again.execute(None, "desk_context", {}, run="unknown")


def test_identical_fills_do_not_count_one_receipt_twice(desk, ledger):
    from test_desk import manual

    reply, _, _, _, _, _, d, _ = desk
    reply("两笔", "m", None)
    result = d.execute("m", "trade_record", dict(trades=[manual(), manual()]))
    assert result["recorded"] == 1
    assert result["results"][1]["status"] == "possible_duplicate"
    assert len(ledger.trades()) == 1
