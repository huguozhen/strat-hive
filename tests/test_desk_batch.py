from test_desk import desk, ledger
from test_notify import submit


def test_mixed_batch_retry_and_lookup_by_instruction(desk, ledger):
    clock, plan, service = desk.clock, desk.plan, desk.service
    clock.advance(1200)
    second = submit(ledger, clock, plan["strategy_id"])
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


def test_batch_warning_only_resubmit_the_affected_row(desk, ledger):
    from test_desk import manual

    d = desk.service
    fields = dict(trades=[manual(), manual(), manual(price="3.42")])
    result = d.execute("batch", "trade_record", fields)
    assert result["recorded"] == 2
    assert [r["status"] for r in result["results"]] == ["recorded", "warning", "recorded"]
    assert result == d.execute("batch", "trade_record", fields)
    assert len(ledger.trades()) == 2
    retry = d.execute("another", "trade_record", manual(distinct_fill=True))
    assert retry["status"] == "recorded" and len(ledger.trades()) == 3
