"""Reconcile real SQLite replay against explicit F008 fixtures, with no external data."""
from datetime import datetime
from decimal import Decimal

import pytest

from strathive.application import archive, close_job
from strathive.core.rules import LedgerError
from strathive.data.models import Price
from strathive.remote.business import Business
from strathive.remote.valuations import CloseWorker
from test_ledger import CUTOFF, FIRST, SECOND, ledger
from test_remote import KEY, agent, code

D1, D2, D3, D4 = ("2026-11-0" + str(i) for i in range(2, 6))
THIRD = D3 + "T10:00:00"
ETF = "SZ.159915"


@pytest.fixture
def book(ledger, monkeypatch):
    ledger.clock = lambda: datetime.fromisoformat("2026-11-05T16:20:00+08:00")
    prices = {D1: "10.50", D2: "12", D3: "10.80", D4: "10.80"}

    def quotes(symbols, day):
        return dict(prices={s: Price(s, prices[day], "close", "test", None, day, ledger.now()).to_dict()
                            for s in symbols if day in prices})
    monkeypatch.setattr(ledger.data, "calendar", lambda market: ["2026-10-30", D1, D2, D3, D4, "2026-11-06"])
    monkeypatch.setattr(ledger.data, "close_prices", quotes)
    aid = ledger.open_account("A", "20000", "0.0003", CUTOFF)["id"]
    sid = ledger.create_strategy("S")["id"]
    ledger.start_strategy(sid, aid, "10000", FIRST)
    return ledger, aid, sid, prices


def sample(app, sid):
    app.record_trade(sid, ETF, "buy", 200, "10", FIRST)
    app.record_trade(sid, ETF, "sell", 100, "11.1", THIRD)
    second = app.record_trade(sid, ETF, "sell", 100, "10.9", THIRD)
    buy = app.record_trade(sid, ETF, "buy", 100, "10.5", THIRD)
    return second["id"], buy["id"]


def test_two_cycles_then_reprice_and_merge_across_revisions(book):
    app, aid, sid, _ = book
    sale, buy = sample(app, sid)
    before = app.accounts(aid)
    close_job.run(app, aid, D1, D3)
    assert not any(r["changed"] for r in close_job.run(app, aid, D1, D3)["published"])
    assert before == app.accounts(aid)
    with app.store.transaction() as tx:
        original = archive.period(tx, sid, D1, D3)
        day = archive.period(tx, sid, D3, D3)
        assert day["period"]["profit"] == "-185.00"
        assert day["since_start"]["profit"] == original["period"]["profit"] == "210.00"
        assert [d["profit"] for d in original["daily"]] == ["95.00", "300.00", "-185.00"]
        assert original["period"]["drawdown"]["maximum"] == format(Decimal("10210") / 10395 - 1, ".8f")
        parts = day["positions"][0]["cycles"]
        assert [c["period_profit"] for c in parts] == ["-210.00", "25.00"]
        assert [c["cycle_profit"] for c in parts] == ["185.00", "25.00"]
        assert parts[0]["trade_ids"][-1] == sale and parts[1]["trade_ids"] == [buy]
    app.edit_trade(sale, {"price": "11"}, correction_reason="price")
    with app.store.transaction() as tx:
        assert archive.period(tx, sid, D1, D3)["status"] == "stale"
        assert archive.period(tx, sid, D1, D2)["status"] == "complete"
    close_job.run(app, aid, D3, D3)
    with app.store.transaction() as tx:
        assert archive.period(tx, sid, D3, D3)["period"]["profit"] == "-175.00"
    app.edit_trade(sale, {"price": "10.9", "quantity": 90}, correction_reason="remaining ten")
    close_job.run(app, aid, D3, D3)
    with app.store.transaction() as tx:
        latest = archive.period(tx, sid, D3, D3)
        assert latest["period"]["profit"] == "-186.00" and latest["since_start"]["profit"] == "209.00"
        assert len(latest["positions"][0]["cycles"]) == 1 and latest["positions"][0]["quantity"] == 110
        current = archive.history(tx, sid, D3, D3)[0]
        assert current["revision"] == 3
        assert current["lineage"] == [dict(symbol=ETF, event_id=buy, previous=parts[1]["id"], current=parts[0]["id"])]
        assert archive.history(tx, sid, D3, D3, revision=1)[0]["profit"] == "-185.00"
        assert archive.cycle_ref(tx, sid, ETF, parts[1]["id"], parts[1]["cycle_revision"])
        assert not archive.cycle_ref(tx, sid+1, ETF, parts[1]["id"], parts[1]["cycle_revision"])


def test_read_scope_retries_cursor_offline_and_manual_price(book, monkeypatch):
    app, aid, sid, prices = book
    app.record_trade(sid, ETF, "buy", 200, "10", FIRST)
    steward = Business(app, agent("account_read", "account_write", accounts=[aid]), KEY).call
    manager = Business(app, agent("strategy_read", strategies=[sid]), KEY).call
    request = dict(account_id=aid, start_date=D1, end_date=D3)
    assert code(lambda: manager("archive_preview", request)) == "forbidden"
    plan = steward("archive_preview", request)
    write = dict(request, expected_signature=plan["signature"], request_id="fill")
    posted = steward("archive_apply", write)
    assert code(lambda: steward("archive_apply", dict(write, request_id="different"))) == "revision_conflict"
    query = dict(strategy_id=sid, start_date=D1, end_date=D3)
    result = manager("position_history", dict(query, limit=1))
    cursor = result["next_cursor"]
    assert cursor and manager("position_history", dict(query, limit=1, cursor=cursor))["items"][0]["date"] == D2
    assert "account_id" not in str(result) and "unallocated" not in str(result)
    assert code(lambda: manager("position_history", dict(query, strategy_id=sid+1))) == "not_found"
    assert manager("account_history", request) == steward("account_history", request)
    assert steward("account_history", request)["items"][0]["account"]["unallocated_cash"] == "10000.00"
    prices[D2] = "999"
    close_job.run(app, aid, D1, D3)
    monkeypatch.setattr(app, "data", object())
    assert steward("archive_apply", write) == posted
    assert manager("position_history", query)["items"][1]["ending_value"] == "10395.00"
    patch = dict(account_id=aid, session_date=D2, symbol=ETF, price="11.5", source="checked close",
                 reason="explicit correction", expected_revision=1, request_id="manual")
    assert steward("archive_correct", patch) == steward("archive_correct", patch)
    assert code(lambda: manager("position_history", dict(query, limit=1, cursor=cursor))) == "revision_conflict"
    assert manager("position_history", query)["items"][-1]["stale"]
    assert code(lambda: manager("position_cycles", query)) == "revision_conflict"
    assert code(lambda: steward("archive_correct", dict(patch, request_id="new"))) == "revision_conflict"


def test_missing_middle_price_and_concurrent_ledger_change(book):
    app, aid, sid, prices = book
    app.record_trade(sid, ETF, "buy", 200, "10", FIRST)
    del prices[D2]
    plan = close_job.prepare(app, aid, {D1: "2026-10-30"})
    app.record_trade(sid, ETF, "sell", 100, "12", SECOND)
    with pytest.raises(LedgerError, match="facts changed"):
        with app.store.transaction(write=True) as tx:
            close_job.publish(app, tx, plan, reason="concurrent")
    close_job.run(app, aid, D1, D3)
    with app.store.transaction() as tx:
        result = archive.period(tx, sid, D1, D3)
        assert result["status"] == "partial"
        assert result["period"]["profit"] == result["positions"][0]["contribution"] == "270.00"
        assert result["period"]["drawdown"]["maximum"] is None
        assert result["daily"][1]["profit"] is None
    prices[D2] = "12"
    CloseWorker(app).run_once()
    with app.store.transaction() as tx:
        assert archive.period(tx, sid, D1, D3)["status"] == "complete"


def test_dividend_after_reentry_quantity_and_cost(book):
    app, aid, sid, _ = book
    sample(app, sid)
    payout = app.record_adjustment(sid, "dividend", D4+"T09:00:00", "receipt", "A", 2, amount="100",
                                   security=ETF, record_date=D2, entitled_quantity=200)
    app.record_adjustment(sid, "tax", D4+"T09:01:00", "receipt", "B", 3, amount="5", dividend_id=payout["event_id"])
    app.record_adjustment(sid, "split", D4+"T09:02:00", "receipt", "C", 4, security=ETF,
                          record_date=D3, entitled_quantity=100, changed_quantity=100)
    app.record_adjustment(sid, "fee", D4+"T09:03:00", "receipt", "D", 5, amount="1")
    close_job.run(app, aid, D1, D4)
    manager = Business(app, agent("strategy_read", strategies=[sid]), KEY).call
    query = dict(strategy_id=sid, start_date=D4, end_date=D4)
    first, second = manager("position_cycles", query)["items"]
    assert first["period_profit"] == "95.00" and first["cycle_profit"] == "280.00" and first["ending_at"]
    assert second["quantity"] == 200 and second["period_profit"] == "1080.00" and not second["ending_at"]
    row = manager("position_history", query)["items"][0]
    assert row["profit"] == "1174.00" and row["independent_cash"] == "-1.00"
    assert row["positions"][0]["ending"]["book_cost"] == "1055.00"


def test_handoff_across_week_boundary_and_ownership(book):
    app, aid, sid, _ = book
    app.record_trade(sid, ETF, "buy", 200, "10", FIRST)
    target = app.create_strategy("Successor")["id"]
    app.close_strategy(sid, D2+"T16:00:00", target, "300", valuations=[
        {"security": ETF, "price": "12", "source": "boundary"}])
    close_job.run(app, aid, D1, D4)
    with app.store.transaction() as tx:
        original = archive.period(tx, sid, D1, D4)
        assert original["period"]["profit"] == "395.00"
        assert original["positions"][0]["cycles"][0]["cycle_profit"] == "395.00"
        assert original["daily"][-1]["date"] == D3
        received = archive.period(tx, target, D1, D4)
        assert received["period"]["profit"] == "-240.00"
        assert received["positions"][0]["cycles"][0]["cycle_profit"] == "-240.00"
        day = archive.history(tx, target, D3, D3)[0]
        assert day["positions"][0]["floating_profit"] == "155.00"


def test_worker_coverage_and_recovery(book, monkeypatch):
    app, aid, sid, _ = book
    app.record_trade(sid, ETF, "buy", 100, "10", FIRST)
    worker = CloseWorker(app)
    with monkeypatch.context() as m:
        m.setattr(app.data, "calendar", lambda market: [])
        worker.run_once()
        with app.store.transaction() as tx:
            assert not tx.find("close_batch")
            assert tx.get("close_generation", aid)["failure"] == "source_unavailable"
    worker.run_once()
    worker.run_once()
    with app.store.transaction() as tx:
        assert tx.get("close_generation", aid)["failure"] is None
        assert len(tx.find("close_batch")) == 1
        assert archive.period(tx, sid, D4, D4)["period"]["profit"] == "0.00"


def test_calendar_proves_coverage_and_reports_missing_edges(book):
    app, aid, sid, _ = book
    start, end = D1+"T11:00:00", D3+"T16:00:00"
    with app.store.transaction() as tx:
        assert archive.window_dates(tx, sid, start, end) == ([], "calendar_unavailable")
    close_job.run(app, aid, D2, D2)
    with app.store.transaction() as tx:
        expected, reason = archive.window_dates(tx, sid, start, end)
        assert expected == [D1, D2, D3] and reason is None
        partial = archive.period(tx, sid, expected[0], expected[-1])
        assert partial["status"] == "partial" and not partial["period"]
        assert {"missing_start", "missing_end"} <= set(partial["reasons"])
        assert archive.window_dates(tx, sid, start, "2026-11-09T17:00:00") == ([], "calendar_gap")
        assert archive.window_dates(tx, sid, D1+"T14:30:00.000001", D2+"T14:30:00") == ([D1], None)


def test_twenty_session_chunks_reuse_exact_opening_even_if_filled_in_reverse(book, monkeypatch):
    from datetime import date, timedelta
    app, aid, sid, prices = book
    start = date.fromisoformat(D1)
    sessions = [(start+timedelta(days=i)).isoformat() for i in range(29) if i % 7 < 5]
    assert len(sessions) == 21
    app.clock = lambda: datetime.fromisoformat("2026-11-30T16:20:00+08:00")
    monkeypatch.setattr(app.data, "calendar", lambda market: ["2026-10-30", *sessions])
    prices.update(dict.fromkeys(sessions, "10.00"))
    prices[sessions[-2]] = "10.50"
    app.record_trade(sid, ETF, "buy", 100, "10", FIRST)
    with pytest.raises(LedgerError, match="20 sessions"):
        close_job.run(app, aid, sessions[0], sessions[-1])
    close_job.run(app, aid, sessions[-1], sessions[-1])
    prices[sessions[-2]] = "80"
    close_job.run(app, aid, sessions[0], sessions[-2])
    with app.store.transaction() as tx:
        full = archive.period(tx, sid, sessions[0], sessions[-1])
        assert full["status"] == "complete"
        assert full["daily"][-2]["ending_value"] == full["daily"][-1]["opening_value"] == "10045.00"
        assert full["daily"][-1]["profit"] == "-50.00"
        assert full["period"]["profit"] == "-5.00"


def test_worker_does_not_starve_later_missing_quotes(book):
    app, aid, sid, prices = book
    app.record_trade(sid, ETF, "buy", 100, "10", FIRST)
    prices.clear()
    close_job.run(app, aid, D1, D4)
    worker = CloseWorker(app)
    prices.update({D3: "11", D4: "12"})
    worker.run_once()
    worker.run_once()
    with app.store.transaction() as tx:
        assert archive.period(tx, sid, D4, D4)["period"]["profit"] == "100.00"
        assert archive.period(tx, sid, D1, D1)["status"] == "partial"


def test_shared_fractional_cent_and_trade_void_without_historical_fk(book):
    app, aid, sid, prices = book
    other = app.create_strategy("other")["id"]
    app.start_strategy(other, aid, "1000", FIRST)
    first = app.record_trade(sid, ETF, "buy", 1, "10", FIRST)
    second = app.record_trade(other, ETF, "buy", 1, "10", FIRST)
    prices[D1] = "10.005"
    close_job.run(app, aid, D1, D1)
    with app.store.transaction() as tx:
        assert archive.history(tx, sid, D1, D1)[0]["positions"][0]["ending"]["value"] == "10.01"
        assert archive.history(tx, other, D1, D1)[0]["positions"][0]["ending"]["value"] == "10.00"
    for fill in (first, second):
        app.delete_trade(fill["id"], reason="void")
    close_job.run(app, aid, D1, D1)
    with app.store.transaction() as tx:
        assert not tx.find("instrument", symbol=ETF)
        assert archive.history(tx, other, D1, D1)[0]["positions"] == []
        assert archive.history(tx, other, D1, D1, revision=1)[0]["positions"][0]["instrument"]["symbol"] == ETF


def test_pending_shared_account_change_reuses_unaffected_strategy_signature(book):
    app, aid, sid, _ = book
    second = app.create_strategy("other")["id"]
    app.start_strategy(second, aid, "2000", FIRST)
    app.record_trade(sid, ETF, "buy", 100, "10", FIRST)
    fill = app.record_trade(second, ETF, "buy", 50, "10", FIRST)
    close_job.run(app, aid, D1, D3)
    with app.store.transaction() as tx:
        unchanged = archive.period(tx, sid, D1, D3)
        changed = archive.period(tx, second, D1, D3)
    app.edit_trade(fill["id"], {"price": "9"}, correction_reason="new price")
    with app.store.transaction() as tx:
        for strategy in (sid, second):
            assert archive.period(tx, strategy, D1, D3)["status"] == "stale"
    close_job.run(app, aid, D1, D3)
    with app.store.transaction() as tx:
        assert archive.period(tx, sid, D1, D3) == unchanged
        assert archive.period(tx, second, D1, D3)["signature"] != changed["signature"]
    app.edit_trade(fill["id"], {"note": "source"}, correction_reason="note only")
    with app.store.transaction() as tx:
        assert archive.period(tx, sid, D1, D3) == unchanged


def test_capital_restart_does_not_link_two_invested_series(book):
    app, aid, sid, _ = book
    app.clock = lambda: datetime.fromisoformat(D1 + "T14:00:00+08:00")
    app.strategy_cash_flow(sid, "release", "10000", "full release", 2)
    app.clock = lambda: datetime.fromisoformat(D2 + "T10:00:00+08:00")
    app.strategy_cash_flow(sid, "allocate", "5000", "new series", 3)
    app.clock = lambda: datetime.fromisoformat(D2 + "T16:00:00+08:00")
    close_job.run(app, aid, D1, D2)
    with app.store.transaction() as tx:
        report = archive.period(tx, sid, D1, D2)
        assert report["period"]["return_rate"] is None
        assert report["period"]["drawdown"]["maximum"] is None
        assert report["period"]["return_reason"] == "capital_restarted"
        assert [s["series"] for s in report["period"]["segments"]] == [1, 2]


def test_first_known_session_does_not_absorb_prior_history(book, monkeypatch):
    app, aid, sid, _ = book
    app.record_trade(sid, ETF, "buy", 100, "10", FIRST)
    monkeypatch.setattr(app.data, "calendar", lambda market: [D2, D3, D4])
    with pytest.raises(LedgerError, match="missing previous session"):
        close_job.run(app, aid, D2, D2)
    with app.store.transaction() as tx:
        assert archive.history(tx, sid, D2, D2) == []


def test_posted_split_invalidates_handoff_and_subsequent_funding(book, monkeypatch):
    app, aid, sid, prices = book
    prices.update({D1: "12", D2: "6"})
    app.record_trade(sid, ETF, "buy", 100, "10", FIRST)
    target = app.create_strategy("Successor")["id"]
    handoff = app.close_strategy(sid, D2+"T09:00:00", target, "1000")
    assert handoff["successor"]["initial_capital"] == "2200.00"
    app.clock = lambda: datetime.fromisoformat(D2+"T09:10:00+08:00")
    monkeypatch.setattr(app.data, "quotes", lambda *a, **kw: dict(prices={}))
    flow = app.strategy_cash_flow(target, "allocate", "100", "more", 2)["flow"]
    assert flow["value_before"] == "2200.00"
    app.clock = lambda: datetime.fromisoformat(D2+"T16:00:00+08:00")
    close_job.run(app, aid, D1, D2)
    app.record_adjustment(sid, "split", D2+"T08:30:00", "broker", "split", handoff["revision"],
                          security=ETF, record_date=D1, entitled_quantity=100, changed_quantity=100)
    current = app.accounts(aid)["current"]
    original, receiver = current["strategies"][str(sid)], current["strategies"][str(target)]
    assert original["closing"]["unpriced"] == receiver["opening_unpriced"] == [ETF]
    assert original["closing"]["ending_value"] is receiver["initial_capital"] is None
    assert receiver["cash_flows"][0]["value_before"] is None
    assert receiver["opening_invalidated"] == receiver["cash_flows"][0]["invalidated_prices"] == [ETF]
    assert app.strategies(target)["incoming_valuations"] == [{}]
    assert app.pending_valuations() == []
    assert app.boundary_plan(target)["flow_prices"] == app.boundary_plan(target)["prices"] == {}
    assert current["cash"] == "18995.00" and current["positions"][0]["quantity"] == 200
    close_job.run(app, aid, D1, D2)
    with app.store.transaction() as tx:
        for strategy in (sid, target):
            day = archive.period(tx, strategy, D2, D2)
            assert day["status"] == "partial" and day["period"]["profit"] is None
            assert day["period"]["return_rate"] is None and "missing_price" in day["reasons"]
            assert "invalidated_carried_close" in day["reasons"]
    for strategy in (sid, target):
        manager = Business(app, agent("strategy_read", strategies=[strategy]), KEY)
        view = manager.call("performance_period", dict(strategy_id=strategy, start_date=D2, end_date=D2))
        assert view["blocked"] and "invalidated_carried_close" in view["trust_flags"]


def test_archive_keeps_accepted_quote_when_correction_temporarily_removes_holding(book):
    app, aid, sid, prices = book
    prices[D1] = "12"
    fill = app.record_trade(sid, ETF, "buy", 100, "10", FIRST)
    close_job.run(app, aid, D1, D2)
    steward = Business(app, agent("account_read", "account_write", accounts=[aid]), KEY).call
    patch = dict(account_id=aid, session_date=D1, symbol=ETF, price="11", source="verified",
                 reason="explicit correction", expected_revision=1, request_id="manual")
    steward("archive_correct", patch)
    for instant in (SECOND, FIRST):
        app.edit_trade(fill["id"], {"effective_at": instant}, correction_reason="broker time")
        close_job.run(app, aid, D1, D2)
    with app.store.transaction() as tx:
        day, = archive.history(tx, sid, D1, D1)
        assert day["revision"] == 4 and day["profit"] == "95.00"
        assert day["positions"][0]["ending"]["mark"]["source"] == "manual"
        assert archive.history(tx, sid, D2, D2)[0]["opening_value"] == day["ending_value"]
    assert not any(b["changed"] for b in close_job.run(app, aid, D1, D2)["published"])
    steward("archive_correct", dict(patch, price="11.5", expected_revision=4, request_id="updated"))
    with app.store.transaction() as tx:
        assert archive.history(tx, sid, D1, D1)[0]["profit"] == "145.00"


def test_withdrawn_calendar_session_preserves_audit_and_recomputes_neighbors(book, monkeypatch):
    app, aid, sid, _ = book
    app.record_trade(sid, ETF, "buy", 100, "10", SECOND)
    close_job.run(app, aid, D1, D4)
    worker = CloseWorker(app)
    sessions = ["2026-10-30", D1, D3, D4, "2026-11-06"]
    monkeypatch.setattr(app.data, "calendar", lambda _: sessions)
    worker.run_once()
    with app.store.transaction() as tx:
        assert [r["date"] for r in archive.history(tx, sid, D1, D4)] == [D1, D3, D4]
        old, = archive.history(tx, sid, D2, D2, revision=1)
        assert old["withdrawn"] and old["stale"] and not old["is_current"]
        assert archive.period(tx, sid, D1, D4)["status"] == "complete"
        next_day, = archive.history(tx, sid, D3, D3)
        assert next_day["previous_date"] == D1 and next_day["profit"] == "75.00"
    sessions.insert(2, D2)
    worker.run_once()
    with app.store.transaction() as tx:
        assert archive.period(tx, sid, D1, D4)["status"] == "complete"
        assert archive.history(tx, sid, D2, D2)[0]["is_current"]
        assert archive.history(tx, sid, D3, D3)[0]["previous_date"] == D2


def test_archive_revision_queries_distinguish_pending_and_superseded(book):
    app, aid, sid, _ = book
    fill = app.record_trade(sid, ETF, "buy", 100, "10", FIRST)
    close_job.run(app, aid, D1, D1)
    read = Business(app, agent("account_read", "strategy_read", accounts=[aid], strategies=[sid]), KEY).call
    queries = [("account_history", dict(account_id=aid, start_date=D1, end_date=D1)),
               ("position_history", dict(strategy_id=sid, start_date=D1, end_date=D1))]
    app.edit_trade(fill["id"], {"price": "10.10"}, correction_reason="ticket")
    for tool, query in queries:
        pending = read(tool, query)["items"][0]
        assert pending == read(tool, dict(query, revision=1))["items"][0]
        assert pending["pending_recalculation"] and pending["stale"] and pending["is_current"]
    close_job.run(app, aid, D1, D1)
    for tool, query in queries:
        old = read(tool, dict(query, revision=1))["items"][0]
        assert old["stale"] and old["superseded"] and not old["pending_recalculation"] and not old["is_current"]
        assert not read(tool, query)["items"][0]["stale"]


def test_cycles_do_not_infer_period_profits_across_missing_edges(book):
    app, aid, sid, _ = book
    app.record_trade(sid, ETF, "buy", 100, "10", FIRST)
    close_job.run(app, aid, D1, D1)
    close_job.run(app, aid, D3, D3)
    read = Business(app, agent("strategy_read", strategies=[sid]), KEY).call
    for first, last in ((D1, D2), (D2, D3), (D1, D3)):
        output = read("position_cycles", dict(strategy_id=sid, start_date=first, end_date=last))
        assert output["coverage"] == "partial" and output["missing_dates"] == [D2]
        assert output["items"] == [] and "incomplete_session_coverage" in output["reasons"]


def test_archive_rechecks_one_broker_snapshot_once_per_batch(book, monkeypatch):
    app, aid, sid, _ = book
    other = app.create_strategy("other")["id"]
    app.start_strategy(other, aid, "2000", FIRST)
    app.record_reconciliation(aid, "20000", [], snapshot_at=D1+"T15:00:00", source="broker")
    app.record_trade(sid, ETF, "buy", 100, "10", SECOND)
    from strathive.core import monitoring
    calls = []
    real = monitoring.snapshot_at

    def counted(*args, **kwargs):
        calls.append(args[2])
        return real(*args, **kwargs)

    monkeypatch.setattr(monitoring, "snapshot_at", counted)
    close_job.run(app, aid, D1, D4)
    assert len(calls) == 1


def test_handoff_warns_of_already_known_invalidated_close(book):
    app, aid, sid, _ = book
    app.record_trade(sid, ETF, "buy", 100, "10", FIRST)
    app.record_adjustment(sid, "split", D2+"T08:30:00", "broker", "split", 2,
                          security=ETF, record_date=D1, entitled_quantity=100, changed_quantity=100)
    target = app.create_strategy("Successor")["id"]
    handoff = app.close_strategy(sid, D2+"T09:00:00", target)
    assert handoff["valuation_warning"]["reason"] == "invalidated_carried_close"
    assert app.pending_valuations() == []


def test_missing_or_contradictory_opening_metadata_never_fabricates_basis(book):
    from test_ledger import holdings
    app, _, _, _ = book
    opened = app.open_account("another", "1000", "0.0003", CUTOFF, holdings())
    aid, sid = opened["id"], opened["carryover_strategy_id"]
    for price in (None, "10"):
        with app.store.transaction(write=True) as tx:
            lot, = tx.find("opening_position", strategy_id=sid)
            tx.update("opening_position", lot["id"], valuation_price=price,
                      valuation_meta={"provider": "legacy", "price": "99"})
        close_job.run(app, aid, D1, D1)
        with app.store.transaction() as tx:
            day, = archive.history(tx, sid, D1, D1)
            if price is None:
                assert day["opening_value"] is None and day["return_rate"] is None
            else:
                assert day["opening_value"] == "1000.00"
                assert day["provisional"] and "opening_price_conflict" in day["reasons"]
