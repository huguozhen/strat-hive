"""Remote business service: grants, receipts, previews and the HTTP MCP entry."""

import asyncio
from datetime import datetime
import json
import socket
import threading
import time

import httpx
import pytest
from typer.testing import CliRunner

from strathive.cli import app as cli
from strathive.core.rules import LedgerError
from strathive.remote import access
from strathive.remote.access import Principal
from strathive.remote.business import Business
from test_ledger import ledger
from test_strategy_management import setup_strategy

KEY = b"k" * 32


def agent(*grants, strategies=(), accounts=(), all_objects=False, name="agent"):
    return Principal(name, frozenset(grants), frozenset(strategies), frozenset(accounts), all_objects)


def code(call):
    with pytest.raises(LedgerError) as caught:
        call()
    return caught.value.code


def two_strategies(ledger):
    clock, account, strategy = setup_strategy(ledger)
    ledger.move(account, "deposit", "5000", clock.advance())
    other = ledger.create_strategy("B")["id"]
    ledger.start_strategy(other, account, "5000", clock.advance())
    return clock, account, strategy, other


def test_shared_reads_do_not_widen_write_grants(ledger):
    clock, account, strategy, other = two_strategies(ledger)
    scoped = Business(ledger, agent("strategy_read", "strategy_decide", strategies=[strategy]), KEY)
    assert {r["id"] for r in scoped.call("strategy_query", {})} == {strategy, other}
    assert "ledger_trust" in scoped.call("strategy_query", {"strategy_id": strategy})["monitoring"]
    assert scoped.call("strategy_query", {"strategy_id": other})["identity"]["account_id"] == account
    assert scoped.call("strategy_query", {"strategy_id": other, "view": "definition"}) == ledger.strategies(other)["definition"]
    assert code(lambda: scoped.call("strategy_query", {"strategy_id": 999})) == "not_found"
    assert scoped.call("account_query", {})[0]["id"] == account
    assert code(lambda: scoped.call("db_backup", {})) == "not_found"

    terms = {"valid_from": clock.at, "valid_until": "2026-11-02T15:00:00+08:00",
             "quantity_min": 10, "quantity_max": 20, "price_max": "4.00"}
    assert code(lambda: scoped.call("instruction_submit", dict(strategy_id=other, security="159915", side="buy",
                  terms=terms, request_id="foreign"))) == "forbidden"
    assert not ledger.instructions()
    plan = scoped.call("instruction_submit", {"strategy_id": strategy, "security": "159915", "side": "buy",
                                              "terms": terms, "request_id": "plan-1"})
    reject = {"instruction_id": plan["id"], "action": "reject", "expected_revision": plan["revision"],
              "request_id": "reject-1", "reason": "用户：不做"}
    assert code(lambda: scoped.call("instruction_transition", reject)) == "forbidden"
    steward = Business(ledger, agent("instruction_record", strategies=[strategy]), KEY)
    assert steward.call("instruction_transition", reject)["status"] == "rejected"
    assert [e["name"] for e in scoped.call("event_feed", {"after": 0})["events"]] == \
        ["instruction.submitted", "instruction.rejected"]
    assert not scoped.call("event_feed", {"after": 0, "strategy_id": other})["events"]
    account_agent = Business(ledger, agent("account_read", "strategy_read", accounts=[account]), KEY)
    assert {r["id"] for r in account_agent.call("strategy_query", {})} == {strategy, other}
    assert "monitoring" in account_agent.call("strategy_query", {"strategy_id": strategy})


def test_fill_retry_is_recorded_once_and_stays_in_its_run(ledger):
    clock, account, a, b = two_strategies(ledger)
    ledger.record_trade(a, "159915", "buy", 300, "4", clock.advance(), reason="测试")
    ledger.record_trade(b, "159915", "buy", 200, "4", clock.advance(), reason="测试")
    writer = Business(ledger, agent("strategy_decide", "instruction_record", strategies=[a]), KEY)
    sell = {"strategy_id": a, "security": "159915", "side": "sell", "quantity": 100, "price": "4.1",
            "effective_at": clock.advance(), "request_id": "sell-1", "reason": "止盈"}
    first = writer.call("trade_record", sell)
    assert writer.call("trade_record", sell) == first  # receipt lost, same request resent
    assert code(lambda: writer.call("trade_record", {**sell, "quantity": 50, "reason": "测试"})) == "request_conflict"
    assert code(lambda: writer.call("trade_record", {**sell, "strategy_id": b, "request_id": "x", "reason": "测试"})) == "forbidden"

    current = ledger.accounts(account)["current"]
    held = {key: {p["symbol"]: p["quantity"] for p in strategy["positions"]} for key, strategy in current["strategies"].items()}
    assert held[str(a)] == {"SZ.159915": 200} and held[str(b)] == {"SZ.159915": 200}
    assert len(ledger.trades(a)) == 2
    cash = sum(float(strategy["cash"]) for strategy in current["strategies"].values()) + float(current["unallocated_cash"])
    assert round(cash, 2) == float(current["cash"])


def test_void_preview_apply_conflict_and_retry(ledger):
    clock, account, strategy = setup_strategy(ledger)
    writer = Business(ledger, agent("strategy_decide", "instruction_record", "trade_change", strategies=[strategy]), KEY)
    trade = writer.call("trade_record", {"strategy_id": strategy, "security": "159915", "side": "buy", "quantity": 100,
                                         "price": "4", "effective_at": clock.advance(), "request_id": "buy-1", "reason": "测试"})
    request = {"trade_id": trade["id"], "reason": "券商撤单"}

    # 1. Preview changes nothing.
    before = ledger.accounts(account)
    preview = writer.call("trade_void_preview", request)
    assert ledger.accounts(account) == before and ledger.trade_audit(trade["id"]) == []
    assert preview["before"]["assets"] != preview["after"]["assets"]

    # 2. Applying at the same revision gives exactly the previewed state.
    applied = writer.call("trade_void", {**request, "preview_id": preview["preview_id"], "request_id": "void-1"})
    assert ledger.accounts(account)["current"]["strategies"][str(strategy)] == preview["after"]["assets"]

    # 4. A retry after a lost reply returns the original receipt and changes nothing more.
    after = ledger.accounts(account)
    assert writer.call("trade_void", {**request, "preview_id": preview["preview_id"], "request_id": "void-1"}) == applied
    assert ledger.accounts(account) == after and len(ledger.trade_audit(trade["id"])) == 1

    # 3. Another caller's write invalidates an older preview.
    second = writer.call("trade_record", {"strategy_id": strategy, "security": "159915", "side": "buy", "quantity": 10,
                                          "price": "4", "effective_at": clock.advance(), "request_id": "buy-2", "reason": "测试"})
    stale = writer.call("trade_correct_preview", {"trade_id": second["id"], "changes": {"price": "4.01"},
                                                  "reason": "回单价格"})
    ledger.move(account, "deposit", "1", clock.advance())
    correct = {"trade_id": second["id"], "changes": {"price": "4.01"}, "reason": "回单价格", "request_id": "fix-1"}
    assert code(lambda: writer.call("trade_correct", {**correct, "preview_id": stale["preview_id"]})) == "revision_conflict"
    assert code(lambda: writer.call("trade_correct", correct)) == "revision_conflict"
    fresh = writer.call("trade_correct_preview", {k: correct[k] for k in ("trade_id", "changes", "reason")})
    assert writer.call("trade_correct", {**correct, "preview_id": fresh["preview_id"]})["result"]["price"] == "4.01"
    # A note-only correction needs no preview.
    writer.call("trade_correct", {"trade_id": second["id"], "changes": {"note": "已核"}, "reason": "补注",
                                  "request_id": "note-1"})
    assert code(lambda: Business(ledger, agent("strategy_decide", "instruction_record", strategies=[strategy]), KEY).call("trade_void_preview", request)) \
        == "forbidden"


def test_weekly_review_traces_fill_to_last_weeks_plan(ledger):
    clock, account, strategy = setup_strategy(ledger)
    clock.time = datetime.fromisoformat("2026-11-06T14:00:00+08:00")  # Friday
    terms = {"valid_from": clock.at, "valid_until": "2026-11-09T15:00:00+08:00",
             "quantity_min": 10, "quantity_max": 20, "price_max": "4.00"}
    plan = ledger.submit_instruction(strategy, "159915", "buy", terms)
    clock.time = datetime.fromisoformat("2026-11-09T10:00:00+08:00")  # Monday
    fill = ledger.record_trade(strategy, "159915", "buy", 10, "4.50", clock.at, instruction_id=plan["id"])
    clock.advance(3600)

    reviewer = Business(ledger, agent("strategy_read", "strategy_manage", strategies=[strategy]), KEY)
    review = reviewer.call("review_save", {"strategy_id": strategy, "request_id": "week-46", "offline": True,
                                           "content": {"start": "2026-11-09T00:00:00+08:00"}})
    snapshot = review["snapshot"]
    assert [d["trade_id"] for d in snapshot["execution"]["deviations"]] == [fill["id"]]
    assert "price_above_maximum" in snapshot["execution"]["deviations"][0]["deviations"]
    assert snapshot["performance"]["return_basis"] == "since_strategy_opening"
    assert "ledger_trust" in snapshot["performance"]
    assert reviewer.call("review_query", {"strategy_id": strategy, "review_id": review["id"]}) == {**review, "stale": False}


def test_agent_tokens_are_managed_on_the_server(tmp_path):
    runner = CliRunner()

    def grant(*args):
        result = runner.invoke(cli, ["remote", "agent", "grant", *args])
        return result.exception or json.loads(result.stdout)["data"]

    path = tmp_path / "bot.token"
    refused = grant("bot", "--grant", "strategy_read")
    assert isinstance(refused, LedgerError) and "--token-file" in str(refused) and "bot" not in access.load().get("agents", {})
    missing = grant("bot", "--grant", "strategy_read", "--token-file", str(tmp_path / "no" / "t"))
    assert isinstance(missing, LedgerError) and "bot" not in access.load().get("agents", {})
    issued = grant("bot", "--grant", "strategy_read", "--strategy", "3", "--token-file", str(path))
    token = path.read_text().strip()
    assert issued["token_issued"] and issued["strategies"] == [3] and "token" not in issued
    assert path.stat().st_mode & 0o777 == 0o600 and access.authenticate(access.load(), token).strategies == {3}
    changed = grant("bot", "--grant", "strategy_decide", "--strategy", "3")
    assert not changed["token_issued"] and access.authenticate(access.load(), token).grants == {"strategy_decide"}
    steward = grant("bot", "--role", "assistant")
    assert set(steward["grants"]) == set(access.ROLES["assistant"])
    # The steward files new strategies; only a strategy's own agent edits it.
    steward_tools = access.principal("bot", access.load()["agents"]["bot"]).tools
    assert "strategy_create" in steward_tools and not steward_tools & {"strategy_update", "strategy_publish"}
    assert isinstance(grant("bot", "--role", "admin"), LedgerError)
    assert isinstance(grant("other", "--grant", "strategy_read", "--token-file", str(path)), LedgerError)
    rotated = grant("bot", "--grant", "strategy_decide", "--strategy", "3", "--rotate", "--token-file", str(path))
    assert rotated["token_issued"] and access.authenticate(access.load(), token) is None
    token = path.read_text().strip()
    listed = runner.invoke(cli, ["remote", "agent", "list"]).stdout
    assert token not in listed and access.load()["agents"]["bot"]["token_sha256"] not in listed
    assert isinstance(grant("x", "--grant", "root", "--token-file", str(tmp_path / "x")), LedgerError)
    runner.invoke(cli, ["remote", "agent", "revoke", "bot"])
    assert access.authenticate(access.load(), token) is None


@pytest.fixture
def service(ledger, tmp_path):
    import uvicorn
    from strathive.remote.server import build_app

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    asgi, _ = build_app(ledger, listen=[("127.0.0.1", port)], market=market(ledger, tmp_path)[0])
    server = uvicorn.Server(uvicorn.Config(asgi, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.02)
    yield ledger, f"http://127.0.0.1:{port}/mcp"
    server.should_exit = True
    thread.join(5)


def test_mcp_client_sees_only_granted_tools(service):
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    ledger, url = service
    clock, account, strategy = setup_strategy(ledger)
    config = access.load()
    token = access.grant(config, "hermes", ["strategy_read", "strategy_manage"], strategies=[strategy])

    async def session():
        async with streamablehttp_client(url, headers={"Authorization": f"Bearer {token}"}) as (read, write, _):
            async with ClientSession(read, write) as client:
                await client.initialize()
                names = {tool.name for tool in (await client.list_tools()).tools}
                added = await client.call_tool("strategy_activity_add", {
                    "strategy_id": strategy, "kind": "no_signal", "request_id": "obs-1", "summary": "五根 1m 无突破"})
                accounts = await client.call_tool("account_query", {})
                typo = await client.call_tool("strategy_activity_add", {
                    "strategy_id": strategy, "kind": "no_signal", "request_id": "obs-2", "evidnce": {}})
                hidden = await client.call_tool("strategy_query", {"strategy_id": strategy + 100})
                return names, added, accounts, typo, hidden

    names, added, accounts, typo, hidden = asyncio.run(session())
    error = lambda result: result.isError and json.loads(result.content[0].text)
    assert error(typo)["code"] == "invalid_input" and "evidnce" in error(typo)["message"]
    assert error(hidden)["code"] == "not_found"
    assert names == (access.READ_TOOLS - access.HTTP_ONLY) | access.GRANTS["strategy_manage"]
    assert not added.isError and added.structuredContent["result"]["source"] == "hermes"
    assert not accounts.isError and accounts.structuredContent["result"]

    probe = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    headers = {"Accept": "application/json, text/event-stream"}
    assert httpx.post(url, json=probe, headers=headers).status_code == 401
    assert httpx.post(url, json=probe, headers={**headers, "Authorization": f"Bearer {token}",
                                                "Host": "attacker.example"}).status_code in (400, 421)
    access.revoke(access.load(), "hermes")
    assert httpx.post(url, json=probe, headers={**headers, "Authorization": f"Bearer {token}"}).status_code == 401
    assert httpx.get(url.replace("/mcp", "/health")).json() == {"ok": True}


# -- market tools ---------------------------------------------------------------
from strathive.data.intraday.service import Intraday
from strathive.data.intraday.watch import WatchRegistry
from strathive.data.intraday.collector import Collector
from strathive.data.service import Data
from strathive.remote.market import Market
from test_intraday import Clock, Source, SESSIONS


def market(ledger, tmp_path):
    clock = Clock("10:00:02")
    source = Source(clock)
    intraday = Intraday([source], clock_source=clock, sessions=lambda: SESSIONS)
    watches = WatchRegistry(tmp_path / "watch.sqlite3")
    data = Data(config={}, catalog=ledger.store.catalog, providers={})
    return Market(data, intraday, watches, Collector(intraday, watches)), source


def test_market_only_agent_reads_quotes_without_ledger_access(ledger, tmp_path):
    service, source = market(ledger, tmp_path)
    reader = Business(ledger, agent("market_read"), KEY, service)
    assert reader.call("security_lookup", {"query": "159915"})["symbol"] == "SZ.159915"
    cold = reader.call("market_snapshot", {"securities": ["159915", "浦发银行"], "depth": 1})
    assert [r["symbol"] for r in cold["results"]] == ["SZ.159915", "SH.600000"]
    assert all(r["cache"] == "refreshed" for r in cold["results"]) and len(source.calls) == 1
    hot = reader.call("market_snapshot", {"securities": ["SZ.159915"]})
    assert hot["results"][0]["cache"] == "hit" and len(source.calls) == 1
    bars = reader.call("intraday_bars", {"securities": ["SZ.159915"], "last": 5})["results"][0]
    assert len(bars["bars"]) == 5 and bars["coverage"]["availability"] == "complete"
    assert code(lambda: reader.call("history_bars", {"securities": ["SZ.159915"], "start": "2026-12-01",
                                                     "end": "2026-12-01"})) == "history_backend_unavailable"
    assert code(lambda: reader.call("market_snapshot", {"securities": ["999999"]})) == "not_found"
    assert code(lambda: reader.call("strategy_query", {})) == "forbidden"
    assert code(lambda: reader.call("market_watch_set", {"watch_id": "w", "items": [], "request_id": "r"})) == "forbidden"
    capabilities = reader.call("data_capabilities", {})
    assert capabilities["intraday_sources"][0]["source"] == "fake" and capabilities["history"]["enabled"] is False
    assert "cache" not in json.dumps(capabilities["history"])  # no server paths


def test_watch_lists_are_per_agent_and_shared_upstream(ledger, tmp_path):
    clock, account, strategy = setup_strategy(ledger)
    service, source = market(ledger, tmp_path)
    a = Business(ledger, agent("market_watch", strategies=[strategy], name="A"), KEY, service)
    b = Business(ledger, agent("market_watch", name="B"), KEY, service)
    first = a.call("market_watch_set", {"watch_id": "day", "request_id": "a1", "strategy_id": strategy,
                                        "items": [{"security": "159915", "kinds": ["snapshot", "1m"]}]})
    b.call("market_watch_set", {"watch_id": "day", "request_id": "b1",
                                "items": [{"security": "SZ.159915", "kinds": ["1m"]}]})
    assert code(lambda: b.call("market_watch_set", {"watch_id": "x", "request_id": "b2", "strategy_id": strategy,
                                                    "items": []})) == "forbidden"
    assert first["expires_at"] == "2026-12-11T15:00:00+08:00"
    service.collector.tick()
    assert service.collector.upstream["poll"] == {"snapshot": ["SZ.159915"], "1m": ["SZ.159915"]}
    status, = a.call("market_watch_status", {})
    assert status["revision"] == first["revision"] and status["items"][0]["snapshot"]["state"] == "ready"
    assert [w["watch_id"] for w in b.call("market_watch_status", {})] == ["day"]
    assert code(lambda: b.call("market_watch_status", {"watch_id": "other"})) == "not_found"
    a.call("market_watch_set", {"watch_id": "day", "request_id": "a2", "items": [], "expected_revision": 1})
    assert a.call("market_watch_status", {}) == []
    assert service.watches.demand(service.intraday.clock()) == {"snapshot": [], "1m": ["SZ.159915"]}


def test_market_identity_over_mcp(service):
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    ledger, url = service
    token = access.grant(access.load(), "quant", ["market_read"])

    async def session():
        async with streamablehttp_client(url, headers={"Authorization": f"Bearer {token}"}) as (read, write, _):
            async with ClientSession(read, write) as client:
                await client.initialize()
                names = {tool.name for tool in (await client.list_tools()).tools}
                book = await client.call_tool("market_snapshot", {"securities": ["SZ.159915"], "depth": 1})
                return names, book

    names, book = asyncio.run(session())
    assert names == access.GRANTS["market_read"] - access.HTTP_ONLY
    assert not names & {"history_minutes", "history_directory"}
    result = book.structuredContent["result"]["results"][0]
    assert not book.isError and result["snapshot"]["bids"][0] == {"price": "4.037", "volume": 82500}


def test_strategy_grants_name_their_strategies(ledger):
    clock, account, strategy = setup_strategy(ledger)
    other = ledger.create_strategy("另一策略")["id"]
    author = Business(ledger, Principal("author", frozenset({"strategy_read","strategy_edit"}), strategies=frozenset({strategy})), KEY)
    assert {s["id"] for s in author.call("strategy_query", {})} == {strategy, other}
    current = author.call("strategy_query", {"strategy_id": strategy})
    edited = author.call("strategy_update", {"strategy_id": strategy, "expected_revision": current["identity"]["revision"],
                                             "description": "v2", "request_id": "e"})
    assert edited["version"]["number"] == 1
    assert author.call("strategy_query", {"strategy_id": other})["identity"]["id"] == other
    assert code(lambda: author.call("strategy_update", {"strategy_id": other, "expected_revision": 1,
                                                         "request_id": "x"})) == "forbidden"
    assert code(lambda: author.call("strategy_create", {"title": "新", "request_id": "c"})) == "forbidden"


def test_market_only_business_refuses_ledger_tools(ledger):
    reader = Business(ledger, agent("market_read", "strategy_read", strategies=[1]), KEY, ledger=False)
    assert code(lambda: reader.call("strategy_query", {})) == "ledger_unavailable"


def test_the_steward_files_a_strategy_and_its_agent_writes_it(ledger):
    steward = Business(ledger, agent(*access.ROLES["assistant"], all_objects=True), KEY)
    filed = steward.call("strategy_create", {"title": "网格-ETF", "description": "510300 网格", "request_id": "s-1"})
    assert code(lambda: steward.call("strategy_update", {"strategy_id": filed["id"], "expected_revision": filed["revision"],
                                                         "definition": {"body": "x"}, "request_id": "u-0"})) == "forbidden"
    owner = Business(ledger, agent(*access.ROLES["strategy"], strategies=[filed["id"]]), KEY)
    assert code(lambda: owner.call("strategy_create", {"title": "另一个", "request_id": "s-2"})) == "forbidden"
    written = owner.call("strategy_update", {
        "strategy_id": filed["id"], "expected_revision": filed["revision"], "request_id": "u-1", "reason":"init",
        "definition": {"body": "跌破下沿买入，回到上沿卖出", "parameters": {"model": "example", "reasoning": "high"},
                       "resources": [{"purpose": "信号脚本", "uri": "git:grid/signal.py", "revision": "abc123"}]}})
    assert written["version"]["number"] == 1
