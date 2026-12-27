"""The HTTP API for scripts: the same tools, grants, validation, results and errors as MCP."""
import asyncio
import json

import httpx
import pytest

from strathive.remote import access
from strathive.remote.server import RateLimit, http_status
from strathive.core.rules import LedgerError
from test_ledger import ledger
from test_remote import service, two_strategies
from test_strategy_management import setup_strategy

READS = ["market_read", "market_watch", "strategy_read", "account_read", "strategy_edit", "strategy_decide"]


def mcp_calls(url, token, calls):
    """Results of several calls in one MCP session: structured result, or the error body."""
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    async def session():
        out = []
        async with streamablehttp_client(url, headers={"Authorization": f"Bearer {token}"}) as (read, write, _):
            async with ClientSession(read, write) as client:
                await client.initialize()
                for tool, arguments in calls:
                    result = await client.call_tool(tool, arguments)
                    out.append({"error": json.loads(result.content[0].text)} if result.isError
                               else result.structuredContent)
        return out
    return asyncio.run(session())


def http_calls(base, token, calls):
    out = []
    for tool, arguments in calls:
        response = httpx.post(f"{base}/api/v2/tools/{tool}", json=arguments,
                              headers={"Authorization": f"Bearer {token}"}, timeout=30)
        body = response.json()
        assert (response.status_code == 200) == ("result" in body), (tool, response.status_code, body)
        if "error" in body:
            assert response.status_code == http_status(body["error"]["code"])
        out.append(body)
    return out


def every_http_tool(clock, account, strategy):
    """One call per HTTP tool; successes and refusals both have to match across protocols."""
    calls = [
        ("security_lookup", {"query": "159915"}),
        ("data_capabilities", {}),
        ("history_quality", {}),
        ("market_snapshot", {"securities": ["159915"], "depth": 1}),
        ("intraday_bars", {"securities": ["159915"], "last": 2}),
        ("history_bars", {"securities": ["159915"], "start": "2026-12-01", "end": "2026-12-02"}),
        ("history_export", {"securities": ["159915"], "start": "2026-12-01", "end": "2026-12-02"}),
        ("history_export_status", {"export_id": "missing"}),
        ("market_bars", {"securities": ["159915"], "start": "2026-12-01"}),
        ("reference_quote", {"securities": ["159915"], "offline": True}),
        ("market_calendar", {"start": "2026-12-01", "end": "2026-12-11"}),
        ("market_close", {"securities": ["159915"], "session_date": "2026-12-10"}),
        ("market_watch_set", {"watch_id": "script", "request_id": "w-1",
                              "items": [{"security": "159915", "kinds": ["snapshot", "1m"]}]}),
        ("market_watch_status", {}),
        ("strategy_query", {"strategy_id": strategy}),
        ("daily_report", {"day": clock.at[:10], "offline": True}),
        ("trade_query", {"strategy_id": strategy}),
        ("instruction_query", {"strategy_id": strategy}),
        ("valuation_query", {"strategy_id": strategy, "offline": True}),
        ("strategy_fee_query", {"strategy_id": strategy, "security": "159915", "side": "buy", "quantity": 100, "price": "3"}),
        ("strategy_performance", {"strategy_id": strategy, "offline": True}),
        ("review_query", {"strategy_id": strategy}),
        ("performance_period", {"strategy_id": strategy, "start": clock.at, "as_of": clock.at}),
        ("performance_period", {"strategy_id": strategy, "start": clock.at, "as_of": clock.at, "view": "summary"}),
        ("performance_compare", {"strategy_ids": [strategy], "start_date": "2026-11-01", "end_date": "2026-11-01",
                                 "view": "summary"}),
        ("performance_compare", {"strategy_ids": [strategy], "start_date": "2026-11-01", "end_date": "2026-11-01"}),
        ("assessment_query", {"strategy_id": strategy}),
        ("position_history", {"strategy_id": strategy, "start_date": "2026-11-01", "end_date": "2026-11-01"}),
        ("position_cycles", {"strategy_id": strategy, "start_date": "2026-11-01", "end_date": "2026-11-01"}),
        ("account_history", {"account_id": account, "start_date": "2026-11-01", "end_date": "2026-11-01"}),
        ("decision_query", {"strategy_id": strategy}),
        ("hypothesis_query", {"strategy_id": strategy}),
        ("hypothesis_record", {"strategy_id": strategy, "operation": "create", "record": {}, "request_id": "invalid"}),
        ("decision_link", {"strategy_id": strategy}),
        ("issue_record", {"strategy_id": strategy, "kind": "other", "source": "broker", "reference": "test",
                          "occurred_at": clock.at, "reason": "check", "evidence": "document", "request_id": "issue"}),
        ("issue_query", {"account_id": account, "limit": 1, "cursor": None}),
        ("asset_adjustment_query", {"account_id": account, "limit": 1, "cursor": None}),
        ("advisory_query", {"strategy_id": strategy}),
        ("account_query", {"account_id": account}),
        ("pending_fill_query", {"account_id": account}),
        ("reconciliation_query", {"account_id": account}),
        ("reconciliation_compare", {"account_id": account, "cash": "10000", "positions": []}),
        ("strategy_query", {"strategy_id": strategy}),
        ("event_feed", {"after": 0}),
        ("trader_watch_request", {"strategy_id": strategy, "request_id": "watch-1", "reason": "午后开盘盯盘",
                                  "start": "2026-11-02T13:00:00+08:00", "end": "2026-11-02T13:15:00+08:00"}),
        ("trader_watch_query", {"strategy_id": strategy, "watch_id": 1}),
        ("strategy_activity_add", {"strategy_id": strategy, "kind": "no_signal", "request_id": "a-1", "summary": "无信号"}),
        ("instruction_submit", {"strategy_id": strategy, "security": "159915", "side": "buy", "request_id": "i-1",
                                "terms": {"valid_from": clock.at, "valid_until": "2026-11-02T15:00:00+08:00",
                                          "quantity_min": 10, "quantity_max": 20}}),
        ("instruction_revise", {"instruction_id": 1, "expected_revision": 1, "request_id": "i-2", "reason": "收窄",
                                "terms": {"valid_from": clock.at, "valid_until": "2026-11-02T15:00:00+08:00",
                                          "quantity_min": 10, "quantity_max": 15}}),
        ("instruction_note", {"instruction_id": 1, "expected_revision": 2, "request_id": "i-3", "reason": "等回落"}),
        ("instruction_transition", {"instruction_id": 1, "action": "reject", "expected_revision": 3,
                                    "request_id": "i-4", "reason": "策略无权拒绝"}),
    ]
    assert {tool for tool, _ in calls} == access.HTTP_TOOLS - access.HTTP_ONLY
    return calls


def test_http_and_mcp_return_identical_results_and_errors(service):
    ledger, url = service
    base = url.removesuffix("/mcp")
    clock, account, strategy = setup_strategy(ledger)
    token = access.grant(access.load(), "script", [g for g in READS if g != "account_read"], strategies=[strategy])
    calls = every_http_tool(clock, account, strategy)
    reader = access.grant(access.load(), "reader", ["account_read"], accounts=[account])
    successes = 0
    for credential, tools in [(token, access.HTTP_TOOLS - access.GRANTS["account_read"]),
                              (reader, access.GRANTS["account_read"])]:
        subset = [call for call in calls if call[0] in tools]
        http_calls(base, credential, subset)
        over_mcp = mcp_calls(url, credential, subset)
        over_http = http_calls(base, credential, subset)
        for (tool, _), left, right in zip(subset, over_mcp, over_http):
            assert left == right, tool
            if tool in {"issue_query", "asset_adjustment_query"}:
                assert set(right["result"]) == {"items", "total", "next_cursor"}
                assert len(right["result"]["items"]) <= 1
        successes += sum("result" in r for r in over_http)
    assert successes >= 18


def test_strategy_credentials_are_local_across_transports(service):
    ledger, url = service
    _, _, sid, other = two_strategies(ledger)
    token = access.grant(access.load(), "external", [], roles=["strategy"], strategies=[sid])
    calls = [("strategy_query", {}), ("strategy_query", {"strategy_id": other, "view": "definition"}),
             ("account_query", {}), ("event_feed", {"strategy_id": other}),
             ("review_query", {"strategy_id": other}), ("strategy_query", {"strategy_id": sid})]
    for rows in (mcp_calls(url, token, calls), http_calls(url.removesuffix("/mcp"), token, calls)):
        assert [s["id"] for s in rows[0]["result"]] == [sid]
        assert all(r["error"]["code"] == "forbidden" for r in rows[1:-1])
        assert rows[-1]["result"]["identity"]["id"] == sid


def test_removed_review_tools_are_unknown_even_with_former_grants(service):
    ledger, url = service
    _, _, strategy = setup_strategy(ledger)
    token = access.grant(access.load(), "steward", ["strategy_read", "strategy_manage"], strategies=[strategy])
    removed = ("review_visualization", "service_record")
    assert access.TOOLS.isdisjoint(removed)
    calls = [(name, {"strategy_id": strategy}) for name in removed]
    for results in (mcp_calls(url, token, calls), http_calls(url.removesuffix("/mcp"), token, calls)):
        assert [r["error"]["code"] for r in results] == ["not_found", "not_found"]


def test_http_serves_reads_and_strategy_decisions_and_keeps_mcp_defences(service):
    ledger, url = service
    base = url.removesuffix("/mcp")
    clock, account, strategy = setup_strategy(ledger)
    token = access.grant(access.load(), "writer", ["strategy_read", "strategy_manage"], strategies=[strategy])
    auth = {"Authorization": f"Bearer {token}"}
    catalog = httpx.get(f"{base}/api/v2/tools", headers=auth).json()["tools"]
    assert {t["name"] for t in catalog} == access.GRANTS["strategy_read"]
    assert all(t["input_schema"]["type"] == "object" and t["description"] for t in catalog)

    write = httpx.post(f"{base}/api/v2/tools/strategy_activity_add", headers=auth,
                       json={"strategy_id": strategy, "kind": "no_signal", "request_id": "x", "summary": "s"})
    assert write.status_code == 404 and write.json()["error"]["code"] == "not_found"
    activities = httpx.post(f"{base}/api/v2/tools/strategy_query", headers=auth,
                            json={"strategy_id": strategy, "view": "activities"}).json()["result"]
    assert not any(a.get("summary") == "s" for a in activities)  # the refused write left nothing
    denied = httpx.post(f"{base}/api/v2/tools/account_query", headers=auth, json={})
    assert denied.status_code == 403 and denied.json()["error"] == {
        "code": "forbidden", "message": denied.json()["error"]["message"], "retryable": False}
    typo = httpx.post(f"{base}/api/v2/tools/strategy_query", headers=auth, json={"run": strategy})
    assert typo.status_code == 400 and "run" in typo.json()["error"]["message"]
    assert httpx.post(f"{base}/api/v2/tools/strategy_query", headers=auth, content=b"[1]").status_code == 400
    assert httpx.post(f"{base}/api/v2/tools/strategy_query", headers=auth, content=b"{bad").status_code == 400
    assert httpx.post(f"{base}/api/v2/tools/strategy_query", json={"strategy_id": strategy}).status_code == 401
    assert httpx.post(f"{base}/api/v2/tools/strategy_query", json={"strategy_id": strategy},
                      headers={**auth, "Host": "attacker.example"}).status_code == 403
    assert httpx.post(f"{base}/api/v2/tools/strategy_query", json={"strategy_id": strategy},
                      headers={**auth, "Origin": "http://attacker.example"}).status_code == 403
    ok = httpx.post(f"{base}/api/v2/tools/strategy_query", json={"strategy_id": strategy}, headers=auth)
    assert ok.status_code == 200 and ok.json()["result"]["identity"]["id"] == strategy

    # A strategy script proposes, revises and withdraws instructions over HTTP; recording fills stays MCP.
    script = {"Authorization": "Bearer " + access.grant(access.load(), "grid", ["strategy_read", "strategy_decide"], strategies=[strategy])}
    names = {t["name"] for t in httpx.get(f"{base}/api/v2/tools", headers=script).json()["tools"]}
    assert names == access.GRANTS["strategy_read"] | access.GRANTS["strategy_decide"]
    terms = {"valid_from": clock.at, "valid_until": "2026-11-02T15:00:00+08:00", "quantity_min": 10, "quantity_max": 20}
    cursor = httpx.post(f"{base}/api/v2/tools/event_feed", headers=script, json={}).json()["result"]["next_after"]
    plan = httpx.post(f"{base}/api/v2/tools/instruction_submit", headers=script,
                      json={"strategy_id": strategy, "security": "159915", "side": "buy", "terms": terms,
                            "request_id": "grid-1", "reason": "跌破网格下沿"})
    assert plan.status_code == 200 and plan.json()["result"]["status"] == "pending"
    feed = httpx.post(f"{base}/api/v2/tools/event_feed", headers=script, json={"after": cursor}).json()["result"]
    assert [e["name"] for e in feed["events"]] == ["instruction.submitted"]
    assert feed["events"][0]["source"] == "grid" and "跌破网格下沿" in feed["events"][0]["data"]["text"]
    fill = httpx.post(f"{base}/api/v2/tools/trade_record", headers=auth,
                      json={"strategy_id": strategy, "security": "159915", "side": "buy", "quantity": 10, "price": "4",
                            "effective_at": clock.at, "request_id": "f", "instruction_id": plan.json()["result"]["id"]})
    assert fill.status_code == 404


def test_rate_limit_counts_calls_per_agent():
    now = [0.0]
    limit = RateLimit(clock=lambda: now[0])
    for _ in range(3):
        limit.take("A", 3)
    with pytest.raises(LedgerError) as refused:
        limit.take("A", 3)
    assert refused.value.code == "rate_limited" and http_status("rate_limited") == 429
    limit.take("B", 3)  # another agent has its own budget
    now[0] = 61
    limit.take("A", 3)


def test_rate_limit_applies_to_http_with_a_retryable_error(service):
    ledger, url = service
    base = url.removesuffix("/mcp")
    config = access.load()
    config["market"] = {"rate_per_minute": 2}
    access.save(config)
    token = access.grant(access.load(), "loop", ["market_read"])
    auth = {"Authorization": f"Bearer {token}"}
    codes = [httpx.post(f"{base}/api/v2/tools/data_capabilities", json={}, headers=auth).status_code
             for _ in range(3)]
    assert codes == [200, 200, 429]
    body = httpx.post(f"{base}/api/v2/tools/data_capabilities", json={}, headers=auth).json()
    assert body["error"]["code"] == "rate_limited" and body["error"]["retryable"] is True


def test_only_history_operator_can_preview_over_http(service):
    _, url = service
    base = url.removesuffix('/mcp')
    token = access.grant(access.load(), 'repairs', ['market_read', 'history_repair'])
    other = access.grant(access.load(), 'viewer', ['market_read'])
    with pytest.raises(LedgerError):
        access.grant(access.load(), 'wrong', ['history_repair', 'account_write'])
    names = {t['name'] for t in httpx.get(base + '/api/v2/tools',
        headers={'Authorization': 'Bearer ' + token}).json()['tools']}
    assert access.HTTP_ONLY - {'history_route_change'} <= names and 'history_quality' in names
    assert 'history_route_change' not in names
    admin = access.grant(access.load(), 'routing', ['market_read','history_route'])
    with pytest.raises(LedgerError):
        access.grant(access.load(), 'mixed', ['history_route','account_write'])
    change = [('history_route_change',dict(dataset='daily',kind='stock',mode='legacy',
                                           start='2026-12-17',expected_revision=0))]
    assert http_calls(base, token, change)[0]['error']['code']=='forbidden'
    assert http_calls(base, admin, change)[0]['error']['code']=='history_backend_unavailable'
    assert mcp_calls(url, admin, change)[0]['error']['code']=='forbidden'
    extend = [('history_extend_preview',dict(period='1d',securities=['SH.600519'],start='2023-12-14',end='2023-12-18'))]
    assert http_calls(base, other, extend)[0]['error']['code']=='forbidden'
    assert mcp_calls(url, token, extend)[0]['error']['code']=='forbidden'
    assert http_calls(base, token, extend)[0]['error']['code']=='history_backend_unavailable'
    research = [('history_directory', {'session_date': '2026-12-01'}), ('history_minutes', {})]
    assert all(r['error']['code'] == 'forbidden' for r in mcp_calls(url, other, research))
    assert all(r['error']['code'] == 'history_backend_unavailable' for r in http_calls(base, other, research))
    review = [('market_close_review', {'session_date': '2026-12-01', 'securities': ['SH.600519']})]
    assert mcp_calls(url, other, review)[0]['error']['code'] == 'forbidden'
    assert http_calls(base, other, review)[0]['error']['code'] == 'source_unavailable'
    attempt = [('history_repair_preview', {'scope': 'daily'})]
    assert mcp_calls(url, token, attempt)[0]['error']['code'] == 'forbidden'
    assert http_calls(base, other, attempt)[0]['error']['code'] == 'forbidden'
