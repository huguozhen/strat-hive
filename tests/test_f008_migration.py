"""Versioned DDL, read-only probes, crash rollback and consistent restoration."""
import sqlite3
from pathlib import Path

import pytest
from alembic import command

from strathive.adapters.inspect import inspect
from strathive.bootstrap import build
from strathive.core.rules import LedgerError


def source_store(path, version):
    _, store = build(path)
    with store.engine.begin() as db:
        store.migrations.attributes["connection"] = db
        command.upgrade(store.migrations, version)
        db.exec_driver_sql("INSERT INTO notification_cursor VALUES ('old', 42, 'earlier')")
        db.exec_driver_sql("INSERT INTO write_request VALUES ('id','original','{}')")
    return store


@pytest.mark.parametrize("version", ["1000", "1001"])
def test_upgrade_keeps_old_receipts_and_refuses_implicit_upgrade(tmp_path, version):
    store = source_store(tmp_path / "test.db", version)
    assert inspect(store.path)["format"] == "upgrade-required"
    with pytest.raises(LedgerError, match="db init"):
        store.initialize(existing=True, upgrade=False)
    with pytest.raises(LedgerError, match="db inspect"):
        with store.transaction():
            pass
    assert not list(tmp_path.glob("*.bak"))
    backup = Path(store.initialize()["migration_backup"])
    assert inspect(backup)["revision"] == version
    assert "strategy_close" not in inspect(backup)["records"]
    assert inspect(store.path)["revision"] == "1002"
    assert inspect(store.path)["records"]["strategy_close"] == 0
    with store.transaction() as tx:
        assert tx.get("notification_cursor", "old")["last_event_id"] == 42
        assert tx.get("write_request", "id")["fingerprint"] == "original"
    assert "migration_backup" not in store.initialize()
    store.head = "1001"
    with pytest.raises(LedgerError, match="db inspect"):
        with store.transaction():
            pass


def test_abort_between_ddl_and_validation_leaves_old_ledger(tmp_path, monkeypatch):
    store = source_store(tmp_path / "test.db", "1001")
    real = command.upgrade
    def fail(*args):
        real(*args)
        raise RuntimeError("simulated interruption")
    monkeypatch.setattr(command, "upgrade", fail)
    with pytest.raises(RuntimeError, match="interruption"):
        store.initialize()
    assert inspect(store.path)["revision"] == "1001"
    assert "assessment" not in inspect(store.path)["records"]
    with sqlite3.connect(store.path) as db:
        db.execute("DROP TABLE strategy_activity")
    with pytest.raises(LedgerError, match="incompatible"):
        store.initialize()
