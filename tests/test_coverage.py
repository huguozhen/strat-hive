"""Every CLI command has a destination; MCP never exposes management; timers are managed locally."""

import json
import subprocess

import pytest
import typer.main
from typer.testing import CliRunner

from strathive import schedule
from strathive.cli import app
from strathive.core.rules import LedgerError
from strathive.data.service import Data
from strathive.remote import access
from strathive.remote.business import Business
from strathive.remote.coverage import DIAGNOSTICS, MANAGEMENT, RETIRED
from strathive.remote.market import Market
from strathive.data.intraday.service import Intraday
from test_ledger import ledger
from test_remote import KEY, agent, code
from test_strategy_management import setup_strategy


def leaves(command=None, path=()):
    command = command or typer.main.get_command(app)
    if getattr(command, "commands", None):
        for name, sub in command.commands.items():
            yield from leaves(sub, path + (name,))
    else:
        yield " ".join(path)


def test_cli_is_administration_only():
    commands = set(leaves())
    assert commands == MANAGEMENT and not set(RETIRED) & commands
    assert len(RETIRED) == 60 and len(MANAGEMENT) == 59
    assert set(RETIRED.values()) | set(DIAGNOSTICS.values()) <= access.TOOLS


def test_retired_commands_answer_with_their_tool(tmp_path):
    import subprocess, sys
    result = subprocess.run([sys.executable, "-m", "strathive", "trade", "add", "--run-id", "1"],
                            capture_output=True, text=True, timeout=30)
    error = json.loads(result.stdout)["error"]
    assert result.returncode == 2 and error["code"] == "invalid_input" and "trade_record" in error["message"]
    result = subprocess.run([sys.executable, "-m", "strathive", "--db", "x.sqlite3", "run", "pause"],
                            capture_output=True, text=True, timeout=30)
    assert "strategy_set_state" in json.loads(result.stdout)["error"]["message"]


def test_mcp_catalog_has_no_management_actions():
    everything = agent(*access.GRANTS, all_objects=True)
    assert everything.tools == access.TOOLS
    words = {"backup", "restore", "sync", "schedule", "install", "init", "configure_source", "maintain", "serve",
             "grant", "revoke", "migrate", "exec", "shell"}
    assert not {tool for tool in access.TOOLS if set(tool.split("_")) & words}
    assert not {c.replace(" ", "_") for c in MANAGEMENT - set(DIAGNOSTICS)} & access.TOOLS


def test_run_agents_see_their_supervision_without_account_reconciliation(ledger):
    clock, account, strategy = setup_strategy(ledger)
    ledger.receive_trade_fact(account, {"security": "159915", "side": "buy", "count": 1, "price": "4",
                                        "effective_at": clock.advance()}, source="broker", reason="待归属")
    clock.advance()
    own = Business(ledger, agent("strategy_read", strategies=[strategy]), KEY)
    owner = Business(ledger, agent("strategy_read", accounts=[account]), KEY)
    status = own.call("strategy_query", {"strategy_id": strategy, "view": "monitoring", "offline": True})
    full = owner.call("strategy_query", {"strategy_id": strategy, "view": "monitoring", "offline": True})
    assert "ledger_trust" not in status and full["ledger_trust"]["pending_facts"]
    assert any("fact_id" in i for i in full["issues"]) and not any("fact_id" in i for i in status["issues"])
    assert "ledger_trust" not in own.call("strategy_query", {"strategy_id": strategy})["monitoring"]
    assert code(lambda: own.call("strategy_query", {"strategy_id": strategy, "offline": True})) == "invalid_input"


class Calendar:
    name = "fake"

    def calendar(self, market):
        return ["2026-12-10", "2026-12-11", "2026-12-14"]

    def close_prices(self, symbols, session_date):
        return [{"symbol": s, "price": "4.067", "kind": "close", "provider": "fake", "as_of": None,
                 "session_date": session_date, "retrieved_at": "2026-12-11T08:00:00+00:00"} for s in symbols]


def test_calendar_and_close_tools(ledger):
    data = Data(config={"providers": {}, "selection": {"calendar": ["fake"], "close": ["fake"]}},
                providers={"fake": Calendar()},
                catalog=ledger.store.catalog)
    reader = Business(ledger, agent("market_read"), KEY, Market(data, Intraday([])))
    assert reader.call("market_calendar", {"start": "2026-12-11"}) == ["2026-12-11", "2026-12-14"]
    close = reader.call("market_close", {"securities": ["159915"], "session_date": "2026-12-11"})
    assert close["prices"]["SZ.159915"]["price"] == "4.067" and close["missing"] == []
    assert code(lambda: reader.call("market_close", {"securities": ["159915"], "session_date": "12/11"})) == "invalid_input"


@pytest.fixture
def systemd(monkeypatch):
    calls, enabled = [], set()

    def fake(*args, timeout=15):
        calls.append(args)
        if args[0] == "enable":
            enabled.add(args[-1].removesuffix(".timer"))
        if args[0] == "disable":
            enabled.discard(args[-1].removesuffix(".timer"))
        out = ""
        if args[0] == "show":
            unit = args[1]
            if unit.endswith(".timer"):
                state = "enabled" if unit.removesuffix(".timer") in enabled else "disabled"
                out = f"UnitFileState={state}\nActiveState={'active' if state == 'enabled' else 'inactive'}\n" \
                      "NextElapseUSecRealtime=Mon 2026-12-14 09:15:00 CST\nLastTriggerUSec=\n"
            else:
                out = "ActiveState=inactive\nResult=success\nExecMainExitTimestamp=\n"
        return subprocess.CompletedProcess(args, 0, out, "")

    monkeypatch.setattr(schedule, "systemctl", fake)
    monkeypatch.setattr(schedule, "command", lambda: ["/test/strathive"])
    return calls


def test_schedule_register_enable_disable_status(systemd):
    runner = CliRunner()

    def run(*args):
        result = runner.invoke(app, ["schedule", *args])
        assert result.exception is None, result.output
        return json.loads(result.stdout)["data"]

    refused = runner.invoke(app, ["schedule", "enable", "security-sync"]).exception
    assert isinstance(refused, LedgerError) and "register first" in str(refused)
    registered, = run("register", "security-sync")
    assert registered["registered"] and not registered["enabled"]
    assert not any(call[0] == "enable" for call in systemd)  # register keeps the current enable state
    assert run("enable", "security-sync")[0]["enabled"]
    assert run("register", "security-sync")[0]["enabled"]
    disabled, = run("disable", "security-sync")
    assert not disabled["enabled"] and disabled["next_run"].startswith("Mon")
    overview = run("status")
    assert len(overview) == 10 and sum(t["registered"] for t in overview) == 1
    assert isinstance(runner.invoke(app, ["schedule", "status", "nightly"]).exception, LedgerError)
    service = (schedule.unit_directory() / "strathive-security-sync.service").read_text()
    assert '"/test/strathive"' in service


class History:
    """Daily bars for every calendar day; each row carries the snapshot it was read from."""
    def __init__(self, limit=10000):
        self.snapshot, self.calls, self.limit, self.expired, self.leases = 7, [], limit, set(), {}

    def status(self):
        return {"enabled": True}

    def bars(self, symbols, start, end, period, adjustment, output=None, *, snapshot=None, lease_seconds=None):
        from datetime import date, timedelta
        self.calls.append((tuple(symbols), start, end))
        if snapshot in self.expired:
            raise LedgerError("snapshot_expired", "gone")
        version = self.snapshot if snapshot is None else snapshot
        if lease_seconds:
            self.leases[version] = lease_seconds
        days = (date.fromisoformat(end) - date.fromisoformat(start)).days + 1
        rows = [{"symbol": s, "session_date": (date.fromisoformat(start) + timedelta(n)).isoformat(),
                 "snapshot": version} for s in symbols for n in range(days)]
        if output:
            with open(output, "w") as stream:
                stream.writelines(json.dumps(row) + "\n" for row in rows)
        elif len(rows) > self.limit:
            raise LedgerError("history_export_required", "too many")
        return {"rows": None if output else rows, "row_count": len(rows), "snapshot": version, "coverage": {},
                "complete": True}


def test_history_pages_share_one_snapshot(ledger):
    history = History(limit=50)
    data = Data(config={"providers": {}}, providers={}, catalog=ledger.store.catalog)
    market = Market(data, Intraday([]), history=history)
    reader = Business(ledger, agent("market_read", name="A"), KEY, market)
    small = reader.call("history_bars", {"securities": ["159915"], "start": "2026-12-01", "end": "2026-12-10"})
    assert small["row_count"] == 10 and small["next_cursor"] is None and len(history.calls) == 1

    query = {"securities": ["159915", "600000"], "start": "2026-11-01", "end": "2026-11-30", "page_size": 20}
    page, rows = reader.call("history_bars", query), []
    while True:
        rows += page["rows"]
        if page["next_cursor"] is None:
            break
        page = reader.call("history_bars", {"cursor": page["next_cursor"]})
    assert len(rows) == 60 and len({(r["symbol"], r["session_date"]) for r in rows}) == 60
    assert all(len(call[0]) == 1 and len(range(int(call[1][-2:]), int(call[2][-2:]) + 1)) <= 20
               for call in history.calls[2:])
    assert {row["snapshot"] for row in rows} == {7}

    first = reader.call("history_bars", query)
    other = Business(ledger, agent("market_read", name="B"), KEY, market)
    assert code(lambda: other.call("history_bars", {"cursor": first["next_cursor"]})) == "forbidden"
    tampered = first["next_cursor"][:-1] + ("0" if first["next_cursor"][-1] != "0" else "1")
    assert code(lambda: reader.call("history_bars", {"cursor": tampered})) == "invalid_input"
    # A republish while paging does not change what the remaining pages read.
    history.snapshot = 8
    second = reader.call("history_bars", {"cursor": first["next_cursor"]})
    assert {row["snapshot"] for row in first["rows"] + second["rows"]} == {7} and history.leases == {7: 3600}
    history.expired.add(7)
    assert code(lambda: reader.call("history_bars", {"cursor": second["next_cursor"]})) == "snapshot_expired"


def test_release_table_matches_the_retired_commands():
    from pathlib import Path
    from strathive.remote.coverage import retired_table
    document = Path(__file__).parents[1] / "docs" / "F003-remote-services" / "旧业务命令对照.md"
    assert document.read_text(encoding="utf-8").endswith(retired_table())


def test_history_export_runs_in_the_background_and_downloads_with_the_token(ledger, tmp_path):
    import time
    from starlette.testclient import TestClient
    from strathive.remote.exports import Exports
    from strathive.remote.server import Registry, build_app

    history = History(limit=10)
    data = Data(config={"providers": {}}, providers={}, catalog=ledger.store.catalog)
    market = Market(data, Intraday([]), history=history, exports=Exports(tmp_path / "exports", per_agent=1))
    owner = Business(ledger, agent("market_read", name="A"), KEY, market)
    started = owner.call("history_export", {"securities": ["159915"], "start": "2026-11-01", "end": "2026-11-30"})
    assert started["state"] == "running" and "owner" not in started
    for _ in range(100):
        status = owner.call("history_export_status", {"export_id": started["export_id"]})
        if status["state"] != "running":
            break
        time.sleep(0.02)
    assert status["state"] == "done" and status["row_count"] == 30 and status["snapshot"] == 7
    other = Business(ledger, agent("market_read", name="B"), KEY, market)
    assert code(lambda: other.call("history_export_status", {"export_id": started["export_id"]})) == "not_found"

    config = access.load()
    tokens = {name: access.grant(config, name, ["market_read"]) for name in ("A", "B")}
    tokens["C"] = access.grant(config, "C", ["strategy_read"])
    asgi, _ = build_app(ledger, registry=Registry(), market=market)
    with TestClient(asgi, base_url="http://127.0.0.1:8765") as client:
        def get(name):
            return client.get(status["download_path"], headers={"Authorization": f"Bearer {tokens[name]}"})
        body = get("A")
        assert body.status_code == 200 and len(body.text.splitlines()) == 30
        import hashlib
        assert hashlib.sha256(body.content).hexdigest() == status["sha256"] == body.headers["x-content-sha256"]
        assert get("B").status_code == 404 and get("C").status_code == 403
        assert client.get(status["download_path"]).status_code == 401


def test_snapshot_leases_expire_and_extend(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from strathive.data.history import worker

    backend = object.__new__(worker.Backend)
    backend.root = tmp_path
    backend.lease(7, 3600)
    backend.lease(7, 60)                      # a shorter renewal never shortens the lease
    backend.lease(9, 60)
    held = backend.leases()
    assert set(held) == {7, 9} and held[7] > held[9]
    later = datetime.now(timezone.utc) + timedelta(minutes=5)
    assert set(backend.leases(later)) == {7}
    with pytest.raises(LedgerError):
        backend.lease(7, 0)


def test_calendar_retries_truncated_provider_and_distinguishes_unknown(ledger):
    from types import SimpleNamespace
    stale = SimpleNamespace(calendar=lambda market: ["2026-12-11", "2026-12-15"])
    full = SimpleNamespace(calendar=lambda market: ["2026-12-11", "2026-12-14", "2026-12-15", "2026-12-16"])
    data = Data(config={"providers": {}, "selection": {"calendar": ["galaxy", "cnequity"]}},
                providers={"galaxy": stale, "cnequity": full}, catalog=ledger.store.catalog)
    reader = Business(ledger, agent("market_read"), KEY, Market(data, Intraday([])))
    def check(date):
        return reader.call("market_calendar", dict(start=date, end=date, details=True))
    assert check("2026-12-16")["source"] == "cnequity"
    assert check("2026-12-16")["is_trading_day"]
    assert not check("2026-12-12")["is_trading_day"]
    assert reader.call("market_calendar", {})[-1] == "2026-12-16"
    assert code(lambda: check("2026-12-17")) == "source_unavailable"


def test_fast_history_export_does_not_mutate_start_receipt(tmp_path, monkeypatch):
    from strathive.remote import exports

    def produce(path):
        path.write_text("ok")
        return dict(row_count=1, snapshot=3, complete=True, coverage={})

    class InlineThread:
        def __init__(self, target, args, **kwargs):
            self.run = lambda: target(*args)

        def start(self):
            self.run()

    jobs = exports.Exports(tmp_path / "exports")
    monkeypatch.setattr(exports.threading, 'Thread', InlineThread)
    start = jobs.start("qa", {"format": "csv"}, produce)
    assert start["state"] == "running" and "download_path" not in start
    assert jobs.find("qa", start["export_id"])["state"] == "done"
