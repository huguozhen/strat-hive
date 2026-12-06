"""End-to-end management scenarios over actual SQLite transactions."""

from datetime import datetime, timedelta
import json

import pytest
from typer.testing import CliRunner

from strathive.core.rules import LedgerError
from strathive.cli import app
from test_ledger import ledger, CUTOFF


class Clock:
    def __init__(self):
        self.time = datetime.fromisoformat("2026-11-02T09:30:00+08:00")

    def __call__(self):
        return self.time

    def advance(self, seconds=1):
        self.time += timedelta(seconds=seconds)
        return self.at

    @property
    def at(self):
        return self.time.isoformat()


def setup_run(ledger):
    clock = Clock()
    ledger.clock = clock
    account = ledger.open_account("券商", "10000", "0.0003", CUTOFF)
    strategy = ledger.create_strategy("混合策略", definition={"body": "Agent 提议，由我复核执行",
        "parameters": {"signal": {"model": "example"}, "pre_trade_review": {"model": "other"}},
        "resources": [{"purpose": "复核规则", "uri": "file:review.md", "revision": "r1"}]})
    run = ledger.create_run(strategy["id"], account["id"], "正式运行")
    ledger.start_run(run["id"], "10000", clock.at)
    return clock, account["id"], strategy["id"], run["id"]


def test_versions_apply_independently_and_preserve_runtime_assets(ledger):
    clock, account, strategy, run = setup_run(ledger)
    assert ledger.runs(run)["version"] is None
    v1 = ledger.create_version(strategy, first=True, request_id="publish")
    assert v1 == ledger.create_version(strategy, first=True, request_id="publish")
    assert ledger.runs(run)["version"] is None
    draft = ledger.create_run(strategy, account, "另一运行")
    assert draft["version"]["id"] == v1["id"]
    before = ledger.accounts(account)["current"]
    applied = ledger.apply_run_version(run, 1, request_id="apply")
    assert ledger.apply_run_version(run, 1, request_id="apply") == applied

    ledger.edit_strategy(strategy, definition={"body": "新版"})
    assert ledger.versions(strategy, 1)["definition"]["resources"][0]["revision"] == "r1"
    v2 = ledger.create_version(strategy)
    assert ledger.runs(run)["version"]["id"] == v1["id"]
    clock.advance()
    paused = ledger.transition(run, "paused")
    with pytest.raises(LedgerError, match="current revision"):
        ledger.apply_run_version(run, 2, expected_revision=paused["revision"] - 1)
    ledger.apply_run_version(run, 2, expected_revision=paused["revision"])
    assert ledger.runs(run)["status"] == "paused"
    assert ledger.runs(draft["id"])["version"]["id"] == v1["id"]
    assert ledger.accounts(account)["current"] == before
    clock.advance()
    ledger.transition(run, "active")
    ledger.apply_run_version(run, 1)
    assert [row["version_id"] for row in ledger.run_versions(run)] == [v1["id"], v2["id"], v1["id"]]
    with pytest.raises(LedgerError, match="version time"):
        ledger.apply_run_version(run, 2, effective_at=CUTOFF)
    clock.advance()
    assert ledger.close_run(run, clock.at)["status"] == "closed"
    with pytest.raises(LedgerError, match="closed runs"):
        ledger.apply_run_version(run, 2)


def test_instruction_lifecycle_and_facts(ledger):
    clock, account, strategy, run = setup_run(ledger)
    v1 = ledger.create_version(strategy)
    ledger.apply_run_version(run, 1)
    terms = {"valid_from": clock.at, "valid_until": "2026-11-02T15:00:00+08:00",
             "quantity_min": 10, "quantity_max": 20, "price_max": "4.00"}
    assets = ledger.accounts(account)["current"]
    clock.advance()
    instruction = ledger.submit_instruction(run, "159915", "buy", terms, source="agent")
    ident = instruction["id"]
    ledger.change_instruction(ident, "accept")
    assert ledger.accounts(account)["current"] == assets

    clock.advance()
    v2 = ledger.create_version(strategy)
    ledger.apply_run_version(run, 2)
    clock.advance()
    first = ledger.record_trade(run, "159915", "buy", 10, "4.50", clock.at, instruction_id=ident,
                                external_source="broker", external_trade_id="t-1")
    assert first["decision_version_id"] == v1["id"] and first["execution_version_id"] == v2["id"]
    view = ledger.instructions(ident)
    assert view["authorized"] and view["remaining_quantity"] == 10
    assert view["fills"][0]["deviations"] == ["price_above_maximum"]

    clock.advance()
    ledger.transition(run, "paused")
    assert not ledger.instructions(ident)["authorized"]
    with pytest.raises(LedgerError, match="active run"):
        ledger.submit_instruction(run, "159915", "buy", terms)
    clock.advance()
    second = ledger.record_trade(run, "159915", "buy", 12, "4.00", clock.at, instruction_id=ident)
    assert second["executed_while_paused"]
    view = ledger.instructions(ident)
    assert view["progress"] == "overfilled"
    assert "execution_outside_authorization" in view["fills"][1]["deviations"]
    ledger.delete_trade(second["id"], reason="券商回单更正")
    assert ledger.trade_audit(second["id"])[0]["previous"]["quantity"] == 12
    assert ledger.instructions(ident)["completion_needs_review"]

    newer = ledger.create_run(strategy, account, "后续运行")
    clock.advance()
    ledger.start_run(newer["id"], "0", clock.at)
    clock.advance()
    after = ledger.accounts(account)["current"]
    payload = {"security": "159915", "side": "buy", "count": 1, "price": "4", "effective_at": clock.at}
    fact = ledger.receive_trade_fact(account, payload, source="broker", reason="归属待确定", external_trade_id="t-2")
    assert ledger.accounts(account)["current"] == after
    resolved = ledger.resolve_trade_fact(fact["id"], run, request_id="fact")
    assert resolved["resolved_trade_id"] is not None
    assert ledger.resolve_trade_fact(fact["id"], run, request_id="fact") == resolved
    with pytest.raises(LedgerError, match="different content"):
        ledger.receive_trade_fact(account, {**payload, "count": 2}, source="broker", reason="冲突",
                                  external_trade_id="t-2")
    with pytest.raises(LedgerError, match="does not match"):
        ledger.receive_trade_fact(account, {**payload, "effective_at": first["effective_at"], "count": 11},
                                  source="broker", reason="冲突", external_trade_id="t-1")


def test_pause_reconfirmation_and_rollback_closing(ledger):
    clock, account, _, run = setup_run(ledger)
    terms = {"valid_from": clock.at, "valid_until": "2026-11-02T15:00:00+08:00",
             "quantity_min": 1, "quantity_max": 10}
    ident = ledger.submit_instruction(run, "159915", "buy", terms)["id"]
    ledger.change_instruction(ident, "accept")
    clock.advance()
    ledger.transition(run, "paused")
    clock.advance()
    ledger.transition(run, "active")
    assert not ledger.instructions(ident)["authorized"]
    ledger.change_instruction(ident, "reconfirm")
    assert ledger.instructions(ident)["authorized"]
    clock.advance()
    ledger.record_trade(run, "159915", "buy", 1, "4", clock.at, instruction_id=ident)
    clock.advance()
    with pytest.raises(LedgerError, match="open instructions"):
        ledger.close_run(run, clock.at)
    with pytest.raises(LedgerError, match="sell or hand off"):
        ledger.close_run(run, clock.at, cancel_open_instructions=True)
    assert ledger.instructions(ident)["status"] == "accepted"
    assert ledger.accounts(account)["current"]["positions"][0]["quantity"] == 1


def test_historical_reconciliation_and_supervision(ledger):
    clock, account, _, run = setup_run(ledger)
    assert ledger.assess_run(run)["execution_health"]["status"] == "not_configured"
    ledger.configure_monitoring(run, {"mode": "external", "interval_seconds": 60,
                                       "timeout_seconds": 10, "reconciliation_seconds": 3600})
    at = clock.at
    clock.advance(1)
    ledger.add_activity(run, "started", source="agent", execution_id="batch")
    clock.advance(20)
    assert "execution_timeout" in {e["code"] for e in ledger.assess_run(run)["issues"]}
    ledger.add_activity(run, "failed", source="agent", execution_id="batch")
    clock.advance(1)
    ledger.add_activity(run, "heartbeat", source="agent")
    assert ledger.assess_run(run)["execution_health"]["status"] == "failed"
    clock.advance(1)
    info = ledger.add_activity(run, "finished", source="agent", execution_id="batch", external_event_id="evt")
    assert ledger.add_activity(run, "finished", source="agent", execution_id="batch", external_event_id="evt") == info
    ledger.add_activity(run, "pre_trade_review", summary="不成交")
    assert ledger.assess_run(run)["execution_health"]["status"] == "healthy"

    clock.advance(1)
    trade = ledger.record_trade(run, "159915", "buy", 10, "4.00", clock.at)
    broker = ledger.record_reconciliation(account, "10000", [], snapshot_at=at, source="broker")
    assert broker["result"]["status"] == "matched"
    assert ledger.accounts(account)["current"]["positions"][0]["quantity"] == 10
    ledger.edit_trade(trade["id"], {"quantity": 11}, correction_reason="数量更正")
    assert ledger.assess_run(run)["ledger_trust"]["stale"]
    daily = ledger.daily_report("2026-11-02", offline=True)
    assert daily["runs"][0]["valuation"]["missing_prices"] == ["SZ.159915"]
    assert daily["runs"][0]["activities"][-1]["kind"] == "pre_trade_review"


def test_performance_timeline_and_saved_review(ledger):
    clock, _, strategy, run = setup_run(ledger)
    v1 = ledger.create_version(strategy)
    ledger.apply_run_version(run, 1)
    clock.advance()
    buy = ledger.record_trade(run, "159915", "buy", 10, "4", clock.at)
    clock.advance()
    v2 = ledger.create_version(strategy)
    ledger.apply_run_version(run, 2)
    assert ledger.run_performance(run, offline=True)["profit"] is None
    clock.advance()
    sale = ledger.record_trade(run, "159915", "sell", 10, "6", clock.at)
    clock.advance()
    ledger.close_run(run, clock.at)
    saved = ledger.save_review(run, kind="performance", offline=True, request_id="report")
    perf = saved["snapshot"]["performance"]
    assert perf["ending_value"] == "10010.00" and perf["profit"] == "10.00"
    assert perf["return_rate"] == "0.00100000"
    assert [e["version_id"] for e in perf["version_timeline"]] == [v1["id"], v2["id"]]
    assert not ledger.reviews(review_id=saved["id"])["stale"]
    ledger.edit_trade(sale["id"], {"price": "7"}, correction_reason="以券商回单为准")
    assert ledger.reviews(review_id=saved["id"])["stale"]
    assert ledger.save_review(run, kind="performance", offline=True, request_id="report") == saved
    assert ledger.trade(buy["id"])["execution_version_id"] == v1["id"]


def test_cli_management_path(ledger, tmp_path):
    runner = CliRunner()
    def invoke(*args):
        result = runner.invoke(app, ["--db", str(ledger.store.path), *args])
        assert result.exit_code == 0, (result.output, result.exception)
        return json.loads(result.output)["data"]

    body = tmp_path / "method.md"
    body.write_text("人判断，Agent 复核")
    strategy = invoke("strategy", "create", "--name", "人工", "--body-file", str(body))
    assert strategy["definition"] == {"body": "人判断，Agent 复核"}
    account = invoke("account", "open", "--name", "券商", "--cash", "1000", "--commission-rate", "0.0003",
                     "--as-of", CUTOFF)
    run = invoke("run", "create", "--strategy-id", str(strategy["id"]), "--account-id", str(account["id"]),
                 "--name", "交易")
    rid = str(run["id"])
    invoke("run", "start", "--run-id", rid, "--cash", "500", "--at", "2026-11-02T09:30:00")
    v = invoke("strategy", "version", "enable", "--strategy-id", str(strategy["id"]))
    invoke("run", "version", "apply", "--run-id", rid, "--version", str(v["number"]))
    assert invoke("run", "version", "list", "--run-id", rid)[0]["version"]["id"] == v["id"]
    invoke("run", "activity", "add", "--run-id", rid, "--kind", "pre_trade_review")
    report = invoke("run", "performance", "--run-id", rid, "--offline", "--save")
    assert report["snapshot"]["performance"]["profit"] == "0.00"
