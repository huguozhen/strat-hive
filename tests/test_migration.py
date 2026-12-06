"""验证旧账本的迁移与回滚备份。"""

from pathlib import Path
import sqlite3

import pytest
from alembic import command
from sqlalchemy import MetaData, Table

from strathive.bootstrap import build

from test_ledger import CUTOFF
from legacy_fixture import old_holdings


def test_legacy_funding_and_open_ended_run_migrate(tmp_path):
    ledger, store = build(tmp_path / "ledger.db")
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
        insert("ledger_event", id=9, account_id=1, pool_id=3, effective_at="2026-11-02T01:00:00.000000+00:00",
               kind="allocate", amount=10_000)

    result = store.initialize()
    assert Path(result["migration_backup"]).is_file()
    run = ledger.runs(7)
    assert run["status"] == "paused" and run["legacy_status"] == "ended"
    assert run["version"]["description"] == "旧描述" and run["version"]["source"] == "migration"
    assert run["current"]["cash"] == "500.00"
    assert ledger.runs(8)["current"]["cash"] == "100.00"
    assert ledger.accounts(1)["current"]["unallocated_cash"] == "400.00"
    assert ledger.accounts(1)["commission_rate"] == ledger.accounts(1)["etf_commission_rate"] == "0.0003"
    ledger.close_run(7, "2026-11-03T09:00")
    assert ledger.accounts(1)["current"]["unallocated_cash"] == "900.00"
    with store.engine.connect() as connection:
        assert connection.exec_driver_sql("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("revision", ["0003", "0004", "0005"])
def test_existing_positions_versions_and_receipts_survive_upgrade(tmp_path, revision):
    ledger, store = build(tmp_path / "uniform.db")
    original, positions, allocations = old_holdings(store, revision)
    result = store.initialize()
    with sqlite3.connect(result["migration_backup"]) as backup:
        assert backup.execute("SELECT version_num FROM alembic_version").fetchone() == (revision,)
    migrated = ledger.accounts(1)
    assert migrated["commission_rate"] == migrated["etf_commission_rate"] == "0.0003"
    assert migrated["current"] == original["current"]
    assert ledger.runs(1)["version"]["description"] == "旧规则"
    assert ledger.run_versions(1)[0]["source"] == "migration"
    assert ledger.trade(1)["quantity"] == 10
    values = ledger.runs(1)["opening_valuations"]
    assert values[0]["price"] == "10"
    if revision == "0005":
        assert values[0]["source"]["provider"] == "old-price"
    assert ledger.open_account("原账户", "1000", "0.0003", CUTOFF, positions, allocations,
                               request_id="old-opening") == original
    assert len(ledger.accounts()) == 1
