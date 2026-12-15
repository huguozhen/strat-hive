"""Build real old schemas through Alembic for upgrading tests."""

from pathlib import Path
from decimal import Decimal
from hashlib import sha256
import json

from alembic import command
from sqlalchemy import MetaData, Table

from strathive.core.rules import COST_BASIS, timestamp, fees_for

from test_ledger import CATALOG, CUTOFF, FIRST, allocation, holdings


def old_holdings(store, revision):
    store.migrations.set_main_option("script_location", str(Path(__file__).parent / "legacy"))
    positions = holdings()
    allocations = [allocation({"id": 1}, "原运行", 100, "10")]
    opened = timestamp(CUTOFF)
    at = timestamp(FIRST)
    expected = {"cash": "1000.00", "cash_occupied": "810.00", "cost_basis": COST_BASIS,
                "unallocated_cash": "1000.00", "positions": [
        {"symbol": "SH.600000", "quantity": 100, "unit_cost": "9.00000000"}],
        "runs": {"1": {"cash": "0.00", "available_cash": "0.00", "initial_cash": "0.00", "initial_capital": "1000.00",
                       "opening_unpriced": [], "legacy_funding": False, "closing": None,
                       "cash_occupied": "810.00", "cost_basis": COST_BASIS, "positions": [
                           {"symbol": "SH.600000", "quantity": 100, "unit_cost": "9.00000000"}]}}}
    # Freeze a legacy projection with a sell so upgrade exercises inbound run FKs.
    calculated, fees = fees_for("stock", "sell", at, Decimal("100"), Decimal("0.0003"), {})
    net = Decimal("100") - Decimal(sum(fees.values())) / 100
    expected["cash"] = format(Decimal("1000") + net, ".2f")
    expected["runs"]["1"]["cash"] = expected["runs"]["1"]["available_cash"] = format(net, ".2f")
    for row in (expected["positions"][0], expected["runs"]["1"]["positions"][0]):
        row.update(quantity=90)
    with store.engine.begin() as connection:
        store.migrations.attributes["connection"] = connection
        command.upgrade(store.migrations, revision)
        store.migrations.attributes.clear()
        meta = MetaData()

        def insert(table_name, **values):
            connection.execute(Table(table_name, meta, autoload_with=connection).insert(), values)

        insert("strategy", id=1, name="旧策略", description="旧规则")
        account = dict(id=1, name="原账户", commission_rate="0.0003", opened_at=opened,
                       initial_cash=100000, current=expected)
        if revision >= "0004":
            account["etf_commission_rate"] = "0.0003"
        insert("account", **account)
        insert("instrument", **CATALOG[0])
        if revision == "0002":
            insert("instrument", **CATALOG[1])
        insert("strategy_version", id=1, strategy_id=1, number=1, created_at=opened, name="旧策略",
               description="旧规则", source="created")
        insert("run", id=1, strategy_version_id=1, account_id=1, name="原运行", status="active",
               started_at=opened, opening_cash=0)
        price_meta = {"valuation_meta": {"provider": "old-price", "session_date": "2026-10-30"}} if revision == "0005" else {}
        insert("opening_position", id=1, run_id=1, symbol="SH.600000", quantity=100, unit_cost="9",
               position_date="2026-10-01", valuation_price="10", **price_meta)
        insert("ledger_event", id=1, account_id=1, run_id=1, effective_at=at, kind="trade", amount=0, details={})
        insert("trade", id=1, run_id=1, symbol="SH.600000", side="sell", quantity=10, price="10",
               commission_rate="0.0003", calculated=calculated, fees=fees, overrides={}, reason="", note="")
        original = {**account, "opening_valuations": [{"run_id": 1, "symbol": "SH.600000", "quantity": 100,
                                                       "unit_cost": "9", "price": "10", "source": None}]}
        inputs = dict(title="原账户", cash="1000", rate="0.0003", as_of=CUTOFF,
                      positions=positions, allocations=allocations)
        insert("write_request", id="old-opening", result=original,
               fingerprint=sha256(json.dumps(["account.open", inputs], sort_keys=True).encode()).hexdigest())
    with store.engine.begin() as connection:
        connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
        store.migrations.attributes["connection"] = connection
        command.upgrade(store.migrations, "0007")
        store.migrations.attributes.clear()
    return original, positions, allocations
