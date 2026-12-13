"""End-to-end business flows formerly driven through the CLI, now through the MCP use cases."""

from concurrent.futures import ThreadPoolExecutor

from strathive.remote import access
from strathive.remote.business import Business
from test_ledger import CUTOFF, ledger
from test_remote import KEY, agent, code


def admin(ledger, name="admin"):
    return Business(ledger, agent(*access.GRANTS, all_objects=True, name=name), KEY)


def test_concurrent_writes_from_the_service_threads(ledger):
    service = admin(ledger)
    account = service.call("account_open", {"title": "test", "cash": "100", "stock_rate": "0.0003",
                                            "as_of": CUTOFF, "request_id": "open"})

    def deposit(n):
        return service.call("account_cash_flow", {"account_id": account["id"], "kind": "deposit", "amount": "1.25",
                                                  "effective_at": "2026-11-02T09:30:00", "request_id": f"d{n}"})

    with ThreadPoolExecutor(max_workers=2) as executor:
        rows = list(executor.map(deposit, range(2)))
    assert rows[0]["id"] != rows[1]["id"]
    assert service.call("account_query", {"account_id": account["id"]})["current"]["cash"] == "102.50"

    strategy = service.call("strategy_create", {"title": "Concurrent strategy", "request_id": "s"})

    def publish(n):
        current = service.call("strategy_query", {"strategy_id": strategy["id"]})
        try:
            return service.call("strategy_publish", {"strategy_id": strategy["id"], "request_id": f"v{n}",
                                                     "expected_revision": current["revision"]})
        except Exception as exc:  # the loser re-reads, as an agent would after revision_conflict
            assert getattr(exc, "code", None) == "revision_conflict"
            current = service.call("strategy_query", {"strategy_id": strategy["id"]})
            return service.call("strategy_publish", {"strategy_id": strategy["id"], "request_id": f"v{n}b",
                                                     "expected_revision": current["revision"]})

    with ThreadPoolExecutor(max_workers=2) as executor:
        versions = list(executor.map(publish, range(2)))
    assert sorted(version["number"] for version in versions) == [1, 2]

    matched = service.call("reconciliation_compare", {
        "account_id": account["id"], "csv_text": "type,cash,security,quantity,unit_cost\ncash,102.50,,,\n"})
    assert matched["status"] == "matched"
    assert code(lambda: service.call("account_query", {"account_id": 999})) == "not_found"
    assert code(lambda: service.call("account_open", {"title": "Bad time", "cash": "1", "stock_rate": "0.0003",
                                                      "as_of": "0001-01-01T00:00:00", "request_id": "bad"})) \
        == "invalid_input"


def test_opening_to_broker_reconciliation(ledger):
    service = admin(ledger)
    strategy = service.call("strategy_create", {"title": "示例策略", "request_id": "s"})
    opened = service.call("account_open", {
        "title": "示例", "cash": "1000", "stock_rate": "0.0003", "as_of": "2026-11-01T09:00:00",
        "request_id": "opening",
        "positions": [{"security": "SH.600000", "quantity": 100, "unit_cost": "9", "position_date": "2026-10-01"}]})
    carryover = opened["carryover_run_id"]
    edited = service.call("strategy_update", {"strategy_id": strategy["id"], "expected_revision": strategy["revision"],
                                              "description": "next", "request_id": "e"})
    service.call("strategy_publish", {"strategy_id": strategy["id"], "expected_revision": edited["revision"],
                                      "first": True, "request_id": "p"})
    successor = service.call("run_create", {"account_id": opened["id"], "strategy_id": strategy["id"],
                                            "title": "B", "request_id": "r"})
    assert successor["version"]["number"] == 1
    assert service.call("run_query", {"run_id": carryover})["version"] is None
    sale = {"run_id": carryover, "security": "SH.600000", "side": "sell", "quantity": 10, "price": "10",
            "effective_at": "2026-11-02T09:30:00", "overrides": {"commission": "0.20"}, "request_id": "sale",
            "reason": "存量减仓"}
    recorded = service.call("trade_record", sale)
    assert service.call("trade_record", sale) == recorded
    changes = {"price": "11"}
    preview = service.call("trade_correct_preview", {"trade_id": recorded["id"], "changes": changes,
                                                     "reason": "按回单"})
    service.call("trade_correct", {"trade_id": recorded["id"], "changes": changes, "reason": "按回单",
                                   "preview_id": preview["preview_id"], "request_id": "fix"})
    closed = service.call("run_close", {"run_id": carryover, "effective_at": "2026-11-03T09:30:00",
                                        "successor_run_id": successor["id"], "request_id": "close",
                                        "expected_revision": service.call("run_query", {"run_id": carryover})["revision"]})
    assert closed["successor"]["opening_unpriced"] == ["SH.600000"]
    assert closed["current"]["closing"]["returned_cash"] == "109.74"
    result = service.call("reconciliation_compare", {
        "account_id": opened["id"], "cost_basis": "moving_average_v1",
        "csv_text": "type,cash,security,quantity,unit_cost\ncash,1109.74,,,\nposition,,SH.600000,90,9\n"})
    assert result == {"account_id": opened["id"], "status": "matched", "differences": [], "cost_incomparable": []}
    assert code(lambda: service.call("run_start", {
        "run_id": successor["id"], "cash": "10", "effective_at": "2026-11-04T09:00:00", "request_id": "start",
        "expected_revision": service.call("run_query", {"run_id": successor["id"]})["revision"]})) == "ledger_conflict"


def test_account_commission_rates_by_security_kind(ledger):
    service = admin(ledger)
    account = service.call("account_open", {"title": "分类费率", "cash": "1000000", "stock_rate": "0.0003",
                                            "etf_rate": "0.0001", "as_of": CUTOFF, "request_id": "o"})
    assert (account["commission_rate"], account["etf_commission_rate"]) == ("0.0003", "0.0001")
    assert [a["id"] for a in service.call("account_query", {})] == [account["id"]]
    updated = service.call("account_update", {"account_id": account["id"], "etf_rate": "0.0002", "request_id": "u1"})
    assert (updated["commission_rate"], updated["etf_commission_rate"]) == ("0.0003", "0.0002")
    updated = service.call("account_update", {"account_id": account["id"], "stock_rate": "0.0004", "request_id": "u2"})
    assert (updated["commission_rate"], updated["etf_commission_rate"]) == ("0.0004", "0.0002")
    strategy = service.call("strategy_create", {"title": "费率验证", "request_id": "s"})
    run = service.call("run_create", {"account_id": account["id"], "strategy_id": strategy["id"], "title": "交易",
                                      "request_id": "r"})
    service.call("run_start", {"run_id": run["id"], "cash": "1000000", "effective_at": "2026-11-02T09:00:00",
                               "expected_revision": run["revision"], "request_id": "start"})
    for n, (security, fee) in enumerate((("SH.600000", "40.00"), ("SZ.159915", "20.00"))):
        trade = service.call("trade_record", {"run_id": run["id"], "security": security, "side": "buy",
                                              "quantity": 10000, "price": "10", "request_id": f"t{n}",
                                              "effective_at": "2026-11-02T09:30:00", "reason": "测试"})
        assert trade["fees"]["commission"] == fee


def test_strategy_body_versions_activity_and_saved_performance(ledger):
    service = admin(ledger)
    strategy = service.call("strategy_create", {"title": "人工", "definition": {"body": "人判断，Agent 复核"},
                                                "request_id": "s"})
    assert strategy["definition"] == {"body": "人判断，Agent 复核"}
    account = service.call("account_open", {"title": "券商", "cash": "1000", "stock_rate": "0.0003", "as_of": CUTOFF,
                                            "request_id": "o"})
    run = service.call("run_create", {"account_id": account["id"], "strategy_id": strategy["id"], "title": "交易",
                                      "request_id": "r"})
    service.call("run_start", {"run_id": run["id"], "cash": "500", "effective_at": "2026-11-02T09:30:00",
                               "expected_revision": run["revision"], "request_id": "start"})
    version = service.call("strategy_publish", {"strategy_id": strategy["id"], "first": True, "request_id": "v",
                                                "expected_revision": strategy["revision"]})
    service.call("run_apply_version", {"run_id": run["id"], "version": version["number"], "request_id": "a",
                                       "expected_revision": service.call("run_query", {"run_id": run["id"]})["revision"]})
    assert service.call("run_query", {"run_id": run["id"], "view": "versions"})[0]["version"]["id"] == version["id"]
    service.call("run_activity_add", {"run_id": run["id"], "kind": "pre_trade_review", "request_id": "act"})
    report = service.call("review_save", {"run_id": run["id"], "kind": "performance", "offline": True,
                                          "request_id": "perf"})
    assert report["snapshot"]["performance"]["profit"] == "0.00"
    assert service.call("valuation_query", {"account_id": account["id"], "offline": True})["total_assets"] == "1000.00"
