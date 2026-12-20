"""Former file inputs travel as typed MCP arguments; shapes are published and checked with field paths."""

import json
from decimal import Decimal

import pytest

from strathive.adapters.files import broker_csv
from strathive.remote import access
from strathive.remote.business import Business
from strathive.remote.server import BusinessMCP
from test_ledger import CUTOFF, ledger
from test_remote import KEY, agent, code
from test_strategy_management import setup_strategy


def admin(ledger):
    return Business(ledger, agent(*access.GRANTS, all_objects=True), KEY)


def problem(call):
    from strathive.core.rules import LedgerError
    with pytest.raises(LedgerError) as caught:
        call()
    assert caught.value.code == "invalid_input"
    return str(caught.value)


def test_opening_holdings_and_numbers_from_json(ledger):
    service = admin(ledger)
    opened = service.call("account_open", {
        "title": "券商", "cash": 10000, "stock_rate": 0.0003, "as_of": CUTOFF, "request_id": "open",
        "positions": [{"security": "SH.600000", "quantity": 100, "unit_cost": 10.25}]})
    position, = ledger.strategies(opened["carryover_strategy_id"])["current"]["positions"]
    assert position["quantity"] == 100 and Decimal(position["unit_cost"]) == Decimal("10.25")
    assert "positions.0.unit_cost" in problem(lambda: service.call("account_open", {
        "title": "x", "cash": "1", "stock_rate": "0.0003", "request_id": "o2",
        "positions": [{"security": "600000", "quantity": 1, "unit_cost": "abc"}]}))
    assert "positions.0.cost" in problem(lambda: service.call("account_open", {
        "title": "x", "cash": "1", "stock_rate": "0.0003", "request_id": "o3",
        "positions": [{"security": "600000", "quantity": 1, "unit_cost": "1", "cost": "1"}]}))


def test_strategy_terms_monitoring_and_review_shapes(ledger):
    clock, account, strategy = setup_strategy(ledger)
    service = admin(ledger)
    definition = {"body": "Agent 提出计划，我决定是否交易。",
                  "parameters": {"signal": {"model": "signal-model"}},
                  "resources": [{"purpose": "交易前复核", "uri": "file:review.md", "revision": "r1"}]}
    created = service.call("strategy_update", {"strategy_id": strategy, "expected_revision":3, "reason":"test", "definition": definition, "request_id": "s"})
    assert ledger.strategies(created["id"])["definition"] == definition
    assert "definition.params" in problem(lambda: service.call("strategy_update", {
        "strategy_id":strategy,"expected_revision":4, "request_id": "s2", "definition": {"params": {}}}))
    assert "definition.resources.0.uri" in problem(lambda: service.call("strategy_update", {
        "strategy_id":strategy,"expected_revision":4, "request_id": "s3", "definition": {"resources": [{"purpose": "p"}]}}))

    terms = {"quantity_min": 100, "quantity_max": 300, "price_max": 4.5,
             "valid_from": clock.at, "valid_until": "2026-11-02T15:00:00+08:00"}
    plan = service.call("instruction_submit", {"strategy_id": strategy, "security": "159915", "side": "buy",
                                               "terms": terms, "request_id": "i"})
    assert ledger.instructions(plan["id"])["revision_record"]["terms"]["price_max"] == "4.5"
    assert "terms.valid_until" in problem(lambda: service.call("instruction_submit", {
        "strategy_id": strategy, "security": "159915", "side": "buy", "request_id": "i2",
        "terms": {k: v for k, v in terms.items() if k != "valid_until"}}))

    policy = {"mode": "external", "interval_seconds": 3600, "grace_seconds": 300, "timeout_seconds": 900,
              "reconciliation_seconds": 86400}
    configured = service.call("strategy_monitoring_configure", {"strategy_id": strategy, "configuration": policy,
                                                           "expected_policy_revision": 0, "request_id": "m"})
    assert configured["configuration"] == policy
    assert "configuration.mode" in problem(lambda: service.call("strategy_monitoring_configure", {
        "strategy_id": strategy, "configuration": {"mode": "auto"}, "expected_policy_revision": 1, "request_id": "m2"}))

    content = {"observation": "量能不足", "conclusion": "维持", "next_action": "观察", "tag": "kept"}
    review = service.call("review_save", {"strategy_id": strategy, "content": content, "offline": True, "request_id": "r"})
    assert review["content"] == content


def test_fills_corrections_and_pending_receipts(ledger):
    clock, account, strategy = setup_strategy(ledger)
    service = admin(ledger)
    fill = service.call("trade_record", {"strategy_id": strategy, "security": "159915", "side": "buy", "quantity": 100,
                                         "price": 4.05, "effective_at": clock.advance(), "request_id": "t",
                                         "overrides": {"commission": "0.5"}, "reason": "测试"})
    assert fill["price"] == "4.05"
    preview = service.call("trade_correct_preview", {"trade_id": fill["id"], "reason": "按回单",
                                                     "changes": {"overrides": {"commission": None}}})
    service.call("trade_correct", {"trade_id": fill["id"], "reason": "按回单", "request_id": "c",
                                   "changes": {"overrides": {"commission": None}}, "preview_id": preview["preview_id"]})
    assert ledger.trade(fill["id"])["overrides"] == {} and fill["overrides"]
    assert "changes.amount" in problem(lambda: service.call("trade_correct_preview", {
        "trade_id": fill["id"], "reason": "x", "changes": {"amount": "1"}}))
    assert "overrides.vat" in problem(lambda: service.call("trade_record", {
        "strategy_id": strategy, "security": "159915", "side": "buy", "quantity": 1, "price": "4", "request_id": "t2",
        "effective_at": clock.advance(), "overrides": {"vat": "1"}, "reason": "测试"}))

    payload = {"security": "SZ.159915", "side": "sell", "count": 100, "price": "4.10",
               "effective_at": clock.advance()}
    fact = service.call("pending_fill_receive", {"account_id": account, "payload": payload, "source": "broker",
                                                 "reason": "待归属", "request_id": "f"})
    assert fact["payload"] == payload
    assert "payload.quantity" in problem(lambda: service.call("pending_fill_receive", {
        "account_id": account, "source": "broker", "reason": "x", "request_id": "f2",
        "payload": {**payload, "quantity": 1}}))


def test_handoff_valuations(ledger):
    clock, account, strategy = setup_strategy(ledger)
    service = admin(ledger)
    service.call("trade_record", {"strategy_id": strategy, "security": "159915", "side": "buy", "quantity": 100,
                                  "price": "4", "effective_at": clock.advance(), "request_id": "t", "reason": "测试"})
    successor = service.call("strategy_create", { "title": "接续",
                                            "request_id": "n"})
    revision = ledger.strategies(strategy)["revision"]
    service.call("strategy_close", {"strategy_id": strategy, "effective_at": clock.advance(), "expected_revision": revision,
                               "request_id": "close", "handoff":{"strategy_id":successor["id"],"cash":"0","expected_revision":1,
                               "valuations": [{"security": "159915", "price": "4.10", "source": "用户提供的收盘价"}]}})
    position, = ledger.strategies(successor["id"])["current"]["positions"]
    assert position["symbol"] == "SZ.159915" and position["quantity"] == 100
    assert "valuations.0.source" in problem(lambda: service.call("strategy_close", {
        "strategy_id": successor["id"], "effective_at": clock.advance(), "expected_revision": 1, "request_id": "c2",
        "handoff":{"strategy_id":1,"cash":"0","expected_revision":1,"valuations": [{"security": "159915", "price": "4"}]}}))


def test_broker_csv_text_matches_the_file(ledger, tmp_path):
    clock, account, strategy = setup_strategy(ledger)
    service = admin(ledger)
    text = "type,cash,security,quantity,unit_cost\ncash,10000.00,,,\nposition,,SH.600000,100,\n"
    path = tmp_path / "broker.csv"
    path.write_text("﻿" + text, encoding="utf-8")
    cash, positions = broker_csv(path)
    from_text = service.call("reconciliation_compare", {"account_id": account, "csv_text": "﻿" + text})
    from_fields = service.call("reconciliation_compare", {"account_id": account, "cash": cash,
                                                          "positions": positions})
    assert from_text == from_fields and from_text["differences"]
    saved = service.call("reconciliation_record", {"account_id": account, "csv_text": text, "source": "券商导出",
                                                   "snapshot_at": clock.advance(), "request_id": "rec"})
    assert saved["snapshot"]["cash"] == "10000.00", saved["snapshot"]
    assert code(lambda: service.call("reconciliation_compare", {"account_id": account, "csv_text": text,
                                                                "cash": "1"})) == "invalid_input"
    assert code(lambda: service.call("reconciliation_compare", {
        "account_id": account, "csv_text": "type,cash\ncash,1\n"})) == "invalid_input"


def test_tool_catalog_publishes_the_shapes(ledger):
    server = BusinessMCP(ledger, registry=type("R", (), {"key": KEY})())
    schema = server._tool_manager.get_tool("instruction_submit").parameters
    assert "100 字" in schema["properties"]["reason"]["description"]
    assert {"urgent", "watch_id", "trigger_condition"} <= schema["$defs"]["InstructionTerms"]["properties"].keys()
    text = json.dumps(schema)
    assert all(field in text for field in ("quantity_min", "valid_until", "price_max"))
    terms = schema["$defs"]["InstructionTerms"]
    assert terms["additionalProperties"] is False and set(terms["required"]) >= {"quantity_min", "valid_from"}
    assert "csv_text" in server._tool_manager.get_tool("reconciliation_record").parameters["properties"]
    assert code(lambda: admin(ledger).call("strategy_query", {"run": 1})) == "invalid_input"
