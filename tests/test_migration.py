"""验证旧账本的迁移与回滚备份。"""

from pathlib import Path
import sqlite3

import pytest
from alembic import command
from sqlalchemy import MetaData, Table

from strathive.application import archive, close_job
from strathive.bootstrap import build
from strathive.adapters.convert import convert
from strathive.core.rules import LedgerError

from test_ledger import CUTOFF
from legacy_fixture import old_holdings


@pytest.mark.parametrize("day", ["2026-11-02", "2026-11-03"])
def test_legacy_funding_and_open_ended_run_migrate(tmp_path, monkeypatch, day):
    ledger, store = build(tmp_path / "ledger.db")
    store.migrations.set_main_option("script_location", str(Path(__file__).parent / "legacy"))
    opened = "2026-11-01T01:00:00.000000+00:00"
    with store.engine.begin() as connection:
        store.migrations.attributes["connection"] = connection
        command.upgrade(store.migrations, "0001")
        store.migrations.attributes.clear()
        meta = MetaData()

        def insert(table, **values):
            connection.execute(Table(table, meta, autoload_with=connection).insert(), values)

        insert("strategy", id=1, name="旧策略", description="旧描述")
        insert("account", id=1, name="A", commission_rate="0.0003", opened_at=opened,
               initial_cash=100_000, current={"cash": "1000.00", "unallocated_cash": "400.00",
                                            "positions": [], "pools": {"2": {"cash": "500.00", "positions": []},
                                                                       "3": {"cash": "100.00", "positions": []}}})
        insert("pool", id=2, account_id=1, name="已绑定", initial_cash=0)
        insert("pool", id=3, account_id=1, name="未绑定", initial_cash=0)
        insert("run", id=7, strategy_id=1, pool_id=2, name="旧运行", status="ended")
        insert("ledger_event", id=8, account_id=1, pool_id=2, effective_at="2026-11-02T01:00:00.000000+00:00",
               kind="allocate", amount=50_000)
        insert("ledger_event", id=9, account_id=1, pool_id=3, effective_at=day+"T01:00:00.000000+00:00",
               kind="allocate", amount=10_000)

    with store.engine.begin() as connection:
        store.migrations.attributes["connection"] = connection
        command.upgrade(store.migrations, "0007")
    # The frozen asset projection must be present before offline conversion.
    import json
    with sqlite3.connect(store.path) as con:
        data = json.loads(con.execute("SELECT current FROM account").fetchone()[0])
        data.pop("pools", None)
        data.update(cash_occupied="0.00", cost_basis="moving_average_v1")
        data["runs"] = {key: dict(cash=cash, available_cash=cash, initial_cash="0.00", initial_capital=None,
                                  opening_unpriced=[], legacy_funding=True, closing=None,
                                  cash_occupied="0.00", cost_basis="moving_average_v1", positions=[])
                        for key,cash in [("7","500.00"), ("8","100.00")]}
        con.execute("UPDATE account SET current=?", (json.dumps(data),))
    target = tmp_path / "converted.db"
    convert(store.path, target)
    ledger, store = build(target)
    run = ledger.strategies(7)
    assert run["status"] == "paused"
    assert run["version"]["description"] == "旧描述" and run["version"]["source"] == "migration"
    assert run["current"]["cash"] == "500.00"
    assert ledger.strategies(8)["current"]["cash"] == "100.00"
    assert ledger.accounts(1)["current"]["unallocated_cash"] == "400.00"
    assert ledger.accounts(1)["commission_rate"] == ledger.accounts(1)["etf_commission_rate"] == "0.0003"
    # The legacy movement is visible to F008 but must not change the frozen migration comparison.
    monkeypatch.setattr(ledger.data, "calendar", lambda _: ["2026-10-30", "2026-11-02", "2026-11-03"])
    close_job.run(ledger, 1, "2026-11-02", "2026-11-03")
    with store.transaction() as tx:
        period = archive.period(tx, 8, "2026-11-02", "2026-11-03")
        assert period["period"]["net_cash_flow"] == "100.00"
        if day == "2026-11-03":
            assert period["period"]["profit"] == "0.00"
            assert period["period"]["return_reason"] == "missing_cash_flow_valuation"
        assert period["period"]["return_rate"] is None
        assert period["since_start"]["return_rate"] is None
    ledger.close_strategy(7, "2026-11-03T09:00")
    assert ledger.accounts(1)["current"]["unallocated_cash"] == "900.00"
    with store.engine.connect() as connection:
        assert connection.exec_driver_sql("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("revision", ["0003", "0004", "0005"])
def test_existing_positions_versions_and_receipts_survive_upgrade(tmp_path, revision, monkeypatch):
    ledger, store = build(tmp_path / "uniform.db")
    original, positions, allocations = old_holdings(store, revision)
    target = tmp_path / "converted.db"
    before = store.path.read_bytes()
    report = convert(store.path, target, dry_run=True)
    assert not target.exists()
    assert report["mapping"] == convert(store.path, target)["mapping"]
    assert before == store.path.read_bytes()
    ledger, store = build(target)
    migrated = ledger.accounts(1)
    assert migrated["commission_rate"] == migrated["etf_commission_rate"] == "0.0003"
    expected = original["current"]
    expected["strategies"] = expected.pop("runs")
    assert migrated["current"] == expected
    assert ledger.strategies(1)["version"]["description"] == "旧规则"
    assert ledger.strategy_versions(1)[0]["source"] == "migration"
    assert ledger.trade(1)["quantity"] == 10
    values = ledger.strategies(1)["opening_valuations"]
    assert values[0]["price"] == "10"
    if revision == "0005":
        assert values[0]["source"]["provider"] == "old-price"
    monkeypatch.setattr(ledger.data, "calendar", lambda _: ["2026-10-30", "2026-11-02"])
    monkeypatch.setattr(ledger.data, "close_prices", lambda *_: dict(prices={}))
    close_job.run(ledger, 1, "2026-11-02", "2026-11-02")
    with store.transaction() as tx:
        day, = archive.history(tx, 1, "2026-11-02", "2026-11-02")
        assert day["opening_value"] == "1000.00" and day["ending_value"] is None
        mark = day["positions"][0]["opening"]["mark"]
        assert mark["price"] == "10"
        if revision == "0005":
            assert mark["provider"] == "old-price"
    with pytest.raises(LedgerError, match="request ID"):
        ledger.open_account("原账户", "1000", "0.0003", CUTOFF, positions, allocations,
                               request_id="old-opening")
    assert len(ledger.accounts()) == 1


def test_shared_profile_splits_versions_and_detaches_draft(tmp_path):
    source, target = tmp_path / "old.db", tmp_path / "new.db"
    _, store = build(source)
    old_holdings(store, "0005")
    with sqlite3.connect(source) as con:
        con.execute("""INSERT INTO run(id,strategy_id,strategy_version_id,account_id,name,status,opening_cash,revision,purpose)
                       VALUES(2,1,1,1,'draft','draft',0,1,'normal')""")
    report = convert(source, target)
    first, second = report["mapping"]
    assert first["versions"][1] != second["versions"][1]
    assert second["suggested_account_id"] == 1
    app, _ = build(target)
    assert app.strategies(2)["account_id"] is None
    assert app.strategies(2)["version"]["strategy_id"] == 2
    app.edit_strategy(2, definition={"body": "different"}, reason="independent")
    assert len(app.versions(1)) == 1 and len(app.versions(2)) == 2
    with pytest.raises(LedgerError, match="already exists"):
        convert(source, target)
    with sqlite3.connect(source) as con:
        con.execute("UPDATE run SET opening_cash=1 WHERE id=2")
    with pytest.raises(LedgerError, match="financial facts"):
        convert(source, tmp_path / "failed.db")
    assert not (tmp_path / "failed.db").exists()
