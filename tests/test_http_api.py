"""The HTTP API for scripts: the same tools, grants, validation, results and errors as MCP."""
import asyncio
import json

import httpx
import pytest

from strathive.remote import access
from strathive.remote.server import RateLimit, http_status
from strathive.core.rules import LedgerError
from test_ledger import ledger
from test_remote import service
from test_strategy_management import setup_run

READS = ["market_read", "market_watch", "run_read", "account_read", "strategy"]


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
        response = httpx.post(f"{base}/api/v1/tools/{tool}", json=arguments,
                              headers={"Authorization": f"Bearer {token}"}, timeout=30)
        body = response.json()
        assert (response.status_code == 200) == ("result" in body), (tool, response.status_code, body)
        if "error" in body:
            assert response.status_code == http_status(body["error"]["code"])
        out.append(body)
    return out


def every_http_tool(clock, account, strategy, run):
    """One call per HTTP tool; successes and refusals both have to match across protocols."""
    calls = [
        ("security_lookup", {"query": "159915"}),
        ("data_capabilities", {}),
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
        ("run_query", {"run_id": run}),
        ("trade_query", {"run_id": run}),
        ("instruction_query", {"run_id": run}),
        ("valuation_query", {"run_id": run, "offline": True}),
        ("run_performance", {"run_id": run, "offline": True}),
        ("review_query", {"run_id": run}),
        ("account_query", {"account_id": account}),
        ("pending_fill_query", {"account_id": account}),
        ("reconciliation_query", {"account_id": account}),
        ("reconciliation_compare", {"account_id": account, "cash": "10000", "positions": []}),
        ("strategy_query", {"strategy_id": strategy}),
    ]
    assert {tool for tool, _ in calls} == access.HTTP_TOOLS
    return calls


def test_http_and_mcp_return_identical_results_and_errors(service):
    ledger, url = service
    base = url.removesuffix("/mcp")
    clock, account, strategy, run = setup_run(ledger)
    token = access.grant(access.load(), "script", READS, runs=[run], accounts=[account], strategies=[strategy])
    calls = every_http_tool(clock, account, strategy, run)
    http_calls(base, token, calls)                 # warm caches: first reads report "refreshed"
    over_mcp = mcp_calls(url, token, calls)
    over_http = http_calls(base, token, calls)
    for (tool, _), left, right in zip(calls, over_mcp, over_http):
        assert left == right, tool
    assert sum("result" in r for r in over_http) >= 18  # most calls succeed, the rest are refusals


def test_http_exposes_reads_only_and_keeps_mcp_defences(service):
    ledger, url = service
    base = url.removesuffix("/mcp")
    clock, account, strategy, run = setup_run(ledger)
    token = access.grant(access.load(), "writer", ["run_read", "run_write"], runs=[run])
    auth = {"Authorization": f"Bearer {token}"}
    catalog = httpx.get(f"{base}/api/v1/tools", headers=auth).json()["tools"]
    assert {t["name"] for t in catalog} == access.GRANTS["run_read"]
    assert all(t["input_schema"]["type"] == "object" and t["description"] for t in catalog)

    write = httpx.post(f"{base}/api/v1/tools/run_activity_add", headers=auth,
                       json={"run_id": run, "kind": "no_signal", "request_id": "x", "summary": "s"})
    assert write.status_code == 404 and write.json()["error"]["code"] == "not_found"
    activities = httpx.post(f"{base}/api/v1/tools/run_query", headers=auth,
                            json={"run_id": run, "view": "activities"}).json()["result"]
    assert not any(a.get("summary") == "s" for a in activities)  # the refused write left nothing
    denied = httpx.post(f"{base}/api/v1/tools/account_query", headers=auth, json={})
    assert denied.status_code == 403 and denied.json()["error"] == {
        "code": "forbidden", "message": denied.json()["error"]["message"], "retryable": False}
    typo = httpx.post(f"{base}/api/v1/tools/run_query", headers=auth, json={"run": run})
    assert typo.status_code == 400 and "run" in typo.json()["error"]["message"]
    assert httpx.post(f"{base}/api/v1/tools/run_query", headers=auth, content=b"[1]").status_code == 400
    assert httpx.post(f"{base}/api/v1/tools/run_query", headers=auth, content=b"{bad").status_code == 400
    assert httpx.post(f"{base}/api/v1/tools/run_query", json={"run_id": run}).status_code == 401
    assert httpx.post(f"{base}/api/v1/tools/run_query", json={"run_id": run},
                      headers={**auth, "Host": "attacker.example"}).status_code == 403
    assert httpx.post(f"{base}/api/v1/tools/run_query", json={"run_id": run},
                      headers={**auth, "Origin": "http://attacker.example"}).status_code == 403
    ok = httpx.post(f"{base}/api/v1/tools/run_query", json={"run_id": run}, headers=auth)
    assert ok.status_code == 200 and ok.json()["result"]["id"] == run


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
    codes = [httpx.post(f"{base}/api/v1/tools/data_capabilities", json={}, headers=auth).status_code
             for _ in range(3)]
    assert codes == [200, 200, 429]
    body = httpx.post(f"{base}/api/v1/tools/data_capabilities", json={}, headers=auth).json()
    assert body["error"]["code"] == "rate_limited" and body["error"]["retryable"] is True
