"""Funding, replay and return calculations over real SQLite transactions."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3

import pytest

from strathive.adapters.inspect import inspect
from strathive.bootstrap import build
from strathive.core.rules import LedgerError
from strathive.remote.access import ROLES
from strathive.remote.business import Business
from strathive.remote.valuations import ValuationWorker
from test_ledger import CUTOFF, ledger
from test_remote import KEY, agent, code
from test_strategy_management import Clock, setup_strategy


def test_scoped_funding_and_phase_profit(ledger):
    clock, account, sid = setup_strategy(ledger)
    ledger.move(account, "deposit", "5000", clock.advance())
    service = Business(ledger, agent(*ROLES["assistant"], all_objects=True), KEY)
    manager = Business(ledger, agent(*ROLES["strategy"], strategies=[sid]), KEY)
    args = dict(strategy_id=sid, kind="allocate", amount="5000", reason="追加",
                expected_revision=ledger.strategies(sid)["revision"], request_id="first")
    assert code(lambda: manager.call("strategy_cash_flow", args)) == "forbidden"
    before = clock.at
    clock.advance()
    receipt = service.call("strategy_cash_flow", args)
    assert receipt["cash"] == "15000.00" and receipt["unallocated_cash"] == "0.00"
    assert receipt == service.call("strategy_cash_flow", args)
    assert code(lambda: service.call("strategy_cash_flow", dict(args, amount="1"))) == "request_conflict"
    assert code(lambda: service.call("strategy_cash_flow", dict(args, request_id="stale"))) == "revision_conflict"
    assert ledger.strategy_performance(sid, as_of=before)["net_cash_flow"] == "0.00"
    paused = ledger.transition(sid, "paused")
    clock.advance()
    release = dict(args, kind="release", expected_revision=paused["revision"], request_id="second", amount="3000")
    result = service.call("strategy_cash_flow", release)
    assert result["cash"] == "12000.00" and result["unallocated_cash"] == "3000.00"
    assert ledger.accounts(account)["current"]["cash"] == "15000.00"
    query = manager.call("strategy_query", dict(strategy_id=sid))
    assert [f["cash_delta"] for f in query["assets"]["cash_flows"]] == ["5000.00", "-3000.00"]
    assert query["identity"]["account_id"] == account
    feed = manager.call("event_feed", dict(after=0, names=["strategy.cash_flow"]))
    assert len(feed["events"]) == 2 and "unallocated_cash" not in str(feed)
    ledger.liquidate_strategy(sid, result["revision"], "退出")
    with pytest.raises(LedgerError, match="active or paused"):
        ledger.strategy_cash_flow(sid, "release", "10", "退出", result["revision"] + 1)
    ledger.close_strategy(sid, clock.advance())
    perf = ledger.strategy_performance(sid)
    assert perf["profit"] == "0.00" and perf["return_rate"] == "0.00000000"
    assert set(perf["phase_profit"].values()) == {"0.00"}
    assert ledger.accounts(account)["current"]["unallocated_cash"] == "15000.00"


def test_twr_reprices_after_late_fill_and_backfill(ledger, monkeypatch):
    clock = Clock()
    ledger.clock = clock
    account = ledger.open_account("券商", "150000", "0.0003", CUTOFF)
    sid = ledger.create_strategy("TWR")["id"]
    ledger.start_strategy(sid, account["id"], "100000", clock.at)
    trade = ledger.record_trade(sid, "159915", "buy", 10000, "10", clock.advance(), overrides={"commission": "0"})
    # Same timestamp as the fill. Only the earlier ledger events belong in the valuation.
    monkeypatch.setattr(ledger.data, "quotes", lambda *a, **kw: {"prices": {}})
    result = ledger.strategy_cash_flow(sid, "allocate", "50000", "追加", 2)
    assert result["flow"]["missing"] == ["SZ.159915"]
    at = clock.at
    clock.advance()
    def quote(value, when):
        return {"prices": {"SZ.159915": dict(price=value, provider="test", freshness="current", as_of=when)}}
    monkeypatch.setattr(ledger.data, "quotes", lambda *a, **kw: quote("12.6", clock.at))
    perf = ledger.strategy_performance(sid)
    assert perf["profit"] == "26000.00" and perf["return_rate"] is None
    assert "missing_cash_flow_valuation" in perf["reason_codes"]
    review = ledger.save_review(sid, kind="performance")
    monkeypatch.setattr(ledger.data, "recent_prices", lambda symbols, time: quote("11", at))
    ValuationWorker(ledger).run_once()
    assert ledger.pending_valuations() == []
    assert ledger.reviews(review_id=review["id"])["stale"]
    perf = ledger.strategy_performance(sid)
    assert perf["return_rate"] == "0.21000000"
    assert [p["return_rate"] for p in perf["return_periods"]] == ["0.10000000"] * 2
    ledger.edit_trade(trade["id"], {"price": "9"}, correction_reason="价格订正")
    updated = ledger.strategy_performance(sid)
    assert updated["assets"]["cash_flows"][0]["value_before"] == "120000.00"
    assert updated["profit"] == "36000.00" and updated["return_rate"] != perf["return_rate"]


def test_release_guards_and_zero_capital(ledger):
    clock, account, sid = setup_strategy(ledger)
    revision = ledger.strategies(sid)["revision"]
    def release(amount):
        return ledger.strategy_cash_flow(sid, "release", amount, "调资", revision)
    for bad in ("10000.01", "0", "0.001", "-1"):
        with pytest.raises(LedgerError):
            release(bad)
    order = ledger.submit_instruction(sid, "159915", "buy", dict(valid_from=clock.at,
        valid_until="2026-11-02T15:00:00+08:00", quantity_min=100, quantity_max=200))
    with pytest.raises(LedgerError, match="outstanding buy"):
        release("1")
    ledger.change_instruction(order["id"], "cancel", reason="已撤")
    assert release("10000")["cash"] == "0.00"
    ledger.strategy_cash_flow(sid, "allocate", "500", "重新投入", revision + 1)
    perf = ledger.strategy_performance(sid)
    assert perf["return_rate"] is None and "capital_restarted" in perf["reason_codes"]
    assert [p["series"] for p in perf["return_periods"]] == [1, 2]
    revision += 2
    ledger.receive_trade_fact(account, dict(security="159915", side="buy", count=100, price="3",
                                           effective_at=clock.at), source="test", reason="待认领")
    with pytest.raises(LedgerError, match="outstanding fills"):
        release("1")
    assert ledger.strategies(sid)["revision"] == revision


def test_shared_cash_not_spent_twice(ledger):
    clock = Clock()
    ledger.clock = clock
    account = ledger.open_account("券商", "100", "0.0003", CUTOFF)
    ids = [ledger.create_strategy(title)["id"] for title in ("a", "b")]
    for sid in ids:
        ledger.start_strategy(sid, account["id"], "0", clock.at)
    def attempt(sid):
        try:
            ledger.strategy_cash_flow(sid, "allocate", "100", "首次投入", 2, request_id=str(sid))
            return sid
        except LedgerError as exc:
            assert exc.code in ("busy", "ledger_conflict")
    with ThreadPoolExecutor(max_workers=2) as pool:
        winner, = filter(None, pool.map(attempt, ids))
    assert ledger.strategy_performance(winner)["return_rate"] == "0.00000000"
    current = ledger.accounts(account["id"])["current"]
    assert current["unallocated_cash"] == "0.00" and current["cash"] == "100.00"


def test_format_upgrade_backup_and_old_reader(ledger, tmp_path):
    clock, account, sid = setup_strategy(ledger)
    store = ledger.store
    from strathive.adapters.schema import metadata, BASE_TABLES
    with store.engine.begin() as db:
        for table in reversed(list(metadata.tables.values())):
            if table.name not in BASE_TABLES:
                table.drop(db)
        db.exec_driver_sql("UPDATE alembic_version SET version_num='1000'")
    backup = Path(store.initialize(existing=True)["migration_backup"])
    assert inspect(backup)["revision"] == "1000"
    assert inspect(store.path)["revision"] == "1002"
    ledger.strategy_cash_flow(sid, "release", "1000", "调资", ledger.strategies(sid)["revision"])
    reader, old_store = build(store.path)
    old_store.head = "1000"
    with pytest.raises(LedgerError, match="db inspect"):
        reader.accounts(account)
    recovered, target = build(tmp_path / "recovered.sqlite3")
    target.restore(backup)
    target.initialize(existing=True)
    assert recovered.accounts(account)["current"]["unallocated_cash"] == "0.00"
    assert ledger.accounts(account)["current"]["unallocated_cash"] == "1000.00"


def test_handoff_does_not_transfer_cash_flows(ledger):
    clock, account, sid = setup_strategy(ledger)
    ledger.strategy_cash_flow(sid, "release", "1000", "调整", ledger.strategies(sid)["revision"])
    target = ledger.create_strategy("承接")["id"]
    ledger.close_strategy(sid, clock.advance(), target, "7000")
    report = ledger.daily_report("2026-11-02", offline=True)["strategies"]
    assert [r["valuation"]["net_cash_flow"] for r in report] == ["-1000.00", "0.00"]
    assert [r["valuation"]["profit"] for r in report] == ["0.00", "0.00"]
    assert ledger.strategy_performance(target)["opening_value"] == "7000.00"
    assert ledger.accounts(account)["current"]["unallocated_cash"] == "3000.00"
