"""Opening and handoff marks can arrive after the original ledger write."""
import threading

from strathive.core.rules import LedgerError
from strathive.remote.business import Business
from strathive.remote.valuations import ValuationWorker
from test_ledger import CUTOFF, holdings
from test_market import make_ledger
from test_remote import KEY, agent


def test_partial_opening_recovers_without_repricing_or_rewriting_receipt(tmp_path, monkeypatch):
    app, _ = make_ledger(tmp_path)
    business = Business(app, agent("deployment", all_objects=True), KEY)
    provider = app.data.providers["fake"]
    fetch = provider.close_prices
    positions = holdings() + [dict(holdings()[0], security="159915")]
    args = dict(title="a", cash="1000", stock_rate="0.0003", as_of=CUTOFF, positions=positions,
                request_id="open")
    monkeypatch.setattr(provider, "close_prices", lambda symbols, day: fetch(["SH.600000"], day))
    opened = business.call("account_open", args)
    warning = opened["valuation_warning"]
    assert warning["missing"] == ["SZ.159915"]
    assert warning["session_date"] == "2026-10-30"  # Sunday opening
    assert warning["reason"] == "missing_close"
    assert app.strategies(1)["current"]["initial_capital"] is None
    worker = ValuationWorker(app)
    worker.run_once()
    assert app.accounts(1)["ledger_revision"] == 0
    provider.price = "15"
    monkeypatch.setattr(provider, "close_prices", fetch)
    worker.run_once()
    run = app.strategies(1)
    assert run["current"]["initial_capital"] == "2700.00"
    assert {p["symbol"]: p["price"] for p in run["opening_valuations"]} == {"SH.600000": "12", "SZ.159915": "15"}
    assert all(p["source"]["session_date"] == "2026-10-30" for p in run["opening_valuations"])
    assert business.call("account_open", args) == opened
    worker.run_once()
    assert app.accounts(1)["ledger_revision"] == 1
    assert app.pending_valuations() == []


def test_handoff_respects_explicit_marks_and_repairs_both_runs(tmp_path):
    app, _ = make_ledger(tmp_path)
    app.open_account("a", "1000", "0.0003", CUTOFF, holdings() + [dict(holdings()[0], security="159915")])
    target = app.create_strategy("s")
    app.data.config["selection"]["close"] = []
    business = Business(app, agent("account_write", all_objects=True), KEY)
    result = business.call("strategy_close", dict(strategy_id=1, effective_at="2026-11-03T16:00:00+08:00",
                           expected_revision=app.strategies(1)["revision"], request_id="handoff",
                           handoff=dict(strategy_id=target["id"], expected_revision=1, cash="0", valuations=[dict(security="600000", price="8", source="manual")])))
    assert result["valuation_warning"]["missing"] == ["SZ.159915"]
    assert app.pending_valuations() == [target["id"]]
    app.data.config["selection"]["close"] = ["fake"]
    ValuationWorker(app).run_once()
    closing = app.strategies(1)["current"]["closing"]
    assert closing["positions"][0]["valuation"] == {"price": "8", "source": "manual"}
    assert closing["ending_value"] == app.strategies(target["id"])["current"]["initial_capital"] == "2000.00"


def test_startup_repairs_existing_missing_marks_and_retries_revision_conflict(tmp_path, monkeypatch):
    app, _ = make_ledger(tmp_path)
    provider = app.data.providers["fake"]
    fetch = provider.close_prices

    def timeout(symbols, day):
        raise LedgerError("source_timeout", "timeout")

    monkeypatch.setattr(provider, "close_prices", timeout)
    opened = app.open_account("a", "1000", "0.0003", CUTOFF, holdings())
    assert opened["valuation_warning"]["errors"] == {"fake": "source_timeout"}

    def concurrent_write(symbols, day):
        app.move(1, "deposit", "500", "2026-11-02T10:00:00")
        return fetch(symbols, day)

    monkeypatch.setattr(provider, "close_prices", concurrent_write)
    ValuationWorker(app).run_once()
    assert app.pending_valuations() == [1]
    monkeypatch.setattr(provider, "close_prices", fetch)
    worker = ValuationWorker(app)
    finished = threading.Event()
    scan = worker.run_once

    def once():
        scan()
        finished.set()

    monkeypatch.setattr(worker, "run_once", once)
    worker.start()
    try:
        assert finished.wait(5)
    finally:
        worker.stop()
    assert app.strategies(1)["current"]["initial_capital"] == "1200.00"
    assert app.accounts(1)["current"]["cash"] == "1500.00"


def test_calendar_outage_recovers_report_for_original_date(tmp_path):
    app, _ = make_ledger(tmp_path)
    app.clock = app.data.clock
    app.data.config["selection"]["calendar"] = []
    opened = app.open_account("a", "1000", "0.0003", CUTOFF, holdings())
    warning = opened["valuation_warning"]
    assert warning["session_date"] is None
    assert warning["reason"] == "source_unavailable"
    app.data.config["selection"]["calendar"] = ["fake"]
    day = "2026-11-03T16:00:00+08:00"
    before = app.strategy_performance(1, as_of=day)
    assert before["status"] == "unavailable"
    assert before["reason_codes"] == ["missing_opening_valuation"]
    app.data.providers["fake"].price = "10"
    ValuationWorker(app).run_once()
    after = app.strategy_performance(1, as_of=day)
    assert after["status"] == "calculated"
    assert after["profit"] == "200.00"


def test_one_failed_run_does_not_block_other_accounts(tmp_path, monkeypatch):
    app, _ = make_ledger(tmp_path)
    app.data.config["selection"]["close"] = []
    for title in ("a", "b"):
        app.open_account(title, "1000", "0.0003", CUTOFF, holdings())
    app.data.config["selection"]["close"] = ["fake"]
    provider = app.data.providers["fake"]
    fetch = provider.close_prices

    def fail_once(symbols, day):
        monkeypatch.setattr(provider, "close_prices", fetch)
        raise RuntimeError("provider unavailable")

    monkeypatch.setattr(provider, "close_prices", fail_once)
    worker = ValuationWorker(app)
    worker.run_once()
    assert app.pending_valuations() == [1]
    assert app.strategies(2)["current"]["initial_capital"] == "1200.00"
    worker.run_once()
    assert app.pending_valuations() == []
