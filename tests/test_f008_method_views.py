"""Read-only method attribution and cycle summaries over synthetic published closes."""
from decimal import Decimal

import pytest

from strathive.application import archive, close_job
from test_f008_periods import D1, D2, D3, SYMBOL, weekly
from test_f008_research import client
from test_ledger import ledger
from test_remote import code


def order(ledger, clock, sid):
    terms = dict(valid_from=clock.at, valid_until=D2+"T15:00:00", quantity_min=100, quantity_max=100)
    return client(ledger, sid)("instruction_submit", dict(strategy_id=sid, security=SYMBOL, side="buy",
                                                        terms=terms, request_id="order"))


@pytest.mark.parametrize("instant", [D1+"T18:00:00", D2+"T00:30:00"])
def test_only_proven_cash_switch_recovers_a_method_boundary(weekly, ledger, instant):
    clock, aid, sid, run, advance = weekly
    advance(instant)
    changed = ledger.edit_strategy(sid, definition=dict(body="new", parameters=dict(method_label="v6")),
                                   reason="cash switch")
    advance(D2+"T10:00:00")
    ledger.record_trade(sid, SYMBOL, "buy", 100, "10", clock.advance())
    advance(D2+"T16:00:00")
    ledger.edit_strategy(sid, definition=dict(body="third"), reason="holding")
    advance(D3+"T16:00:00")
    close_job.run(ledger, aid, D1, D3)
    scope = dict(start_date=D1, end_date=D3)
    report = run("performance_period", **scope)
    assert report["attribution"]["methods"][-1]["reason"] == "missing_change_valuation"
    methods = run("performance_period", **scope, view="methods")["methods"]
    assert methods["versions"][1]["method_label"] == "v6"
    first, second = methods["boundaries"]
    assert first["profit"] == "0.00" and first["cash"] == "10000.00"
    assert second["reason"] == "opening_positions"
    parts = methods["segments"]
    assert parts[1]["version_id"] == changed["version"]["id"]
    assert parts[1]["start"] == first["end"] and parts[1]["profit"] == "195.00"
    assert parts[-1]["reason"] == "missing_change_valuation"
    assert sum(Decimal(p["profit"]) for p in parts) == Decimal(report["assets"]["period"]["profit"])
    assert sum(p["days"] for p in parts) == 3
    assert run("performance_period", **scope)["signature"] == report["signature"]


@pytest.mark.parametrize(("case", "reason"), [
    ("working", "outstanding_order"), ("flat_again", "asset_changed"),
    ("missing", "unverified"), ("dispute", "unverified"),
])
def test_unproven_switch_leaves_session_unassigned(weekly, ledger, monkeypatch, case, reason):
    clock, aid, sid, run, advance = weekly
    if case == "working":
        plan = order(ledger, clock, sid)
        with ledger.store.transaction(write=True) as tx:
            ledger.report_order(tx, plan["id"], plan["revision"], plan["execution_ref"], "working", 100, "open")
    advance(D2+"T09:45:00")
    if case == "flat_again":
        for side in ("buy", "sell"):
            ledger.record_trade(sid, SYMBOL, side, 100, "10", clock.advance())
    if case == "dispute":
        run("issue_record", occurred_at=clock.at, source="broker", kind="other", reference="paper",
            evidence="document", reason="verify quantity", request_id="pending")
    advance(D2+"T10:00:00")
    ledger.edit_strategy(sid, definition=dict(body="new"), reason="cash switch")
    if case == "missing":
        ledger.record_trade(sid, SYMBOL, "buy", 100, "10", clock.advance())
        monkeypatch.setattr(ledger.data, "close_prices", lambda *_: dict(prices={}))
    advance(D2+"T15:05:00")
    close_job.run(ledger, aid, D1, D2)
    methods = run("performance_period", start_date=D2, end_date=D2, view="methods")["methods"]
    boundary, = methods["boundaries"]
    assert boundary["reason"] == reason and boundary["profit"] is None and boundary["cash"] is None
    assert methods["segments"][0]["version_id"] is None


def test_cycle_summary_reconciles_without_interpreting_split_fills(weekly, ledger, monkeypatch):
    clock, aid, sid, run, advance = weekly
    plan = order(ledger, clock, sid)
    for quantity in (40, 60):
        ledger.record_trade(sid, SYMBOL, "buy", quantity, "10", clock.advance(), instruction_id=plan["id"])
    advance(D2+"T10:00:00")
    for side in ("sell", "buy"):
        ledger.record_trade(sid, SYMBOL, side, 100, "11", clock.advance())
    advance(D2+"T15:05:00")
    close_job.run(ledger, aid, D1, D2)
    scope = dict(start_date=D1, end_date=D2)
    full = run("position_cycles", **scope, limit=1)
    assert full["items"][0]["additions"] == 1
    monkeypatch.setattr(archive, "_cycle_stats", lambda *_: pytest.fail("unexpected detailed cycle calculation"))
    assert code(lambda: run("position_cycles", **scope, view="summary", limit=1,
                            cursor=full["next_cursor"])) == "revision_conflict"
    items = run("position_cycles", **scope, view="summary")["items"]
    assert len(items) == 2 and items[0].items() <= full["items"][0].items()
    assert not {"days", "additions", "reductions", "giveback", "trade_ids"}.intersection(items[0])
    with ledger.store.transaction() as tx:
        assets = archive.period(tx, sid, D1, D2, summary=True)
    assert assets["positions"][0]["cycles"] == items
    assert sum(Decimal(i["period_profit"]) for i in items) == Decimal(assets["period"]["profit"])
