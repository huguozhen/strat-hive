"""The MCP service process: several listen addresses, one ledger writer, status for operators, clean stops."""

import asyncio
import json
import signal
import socket
import subprocess
import sys
import time

import httpx
import pytest
from typer.testing import CliRunner

from strathive import schedule
from strathive.cli import app as cli
from strathive.core.rules import LedgerError
from strathive.remote import access, runtime
from strathive.remote.server import Authenticate, allowed_host_headers


def strathive(*args, timeout=30):
    return subprocess.run([sys.executable, "-m", "strathive", *args], capture_output=True, text=True, timeout=timeout)


def free_port(host):
    with socket.socket() as probe:
        probe.bind((host, 0))
        return probe.getsockname()[1]


def call(url, token, tool, arguments):
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    async def session():
        async with streamablehttp_client(url, headers={"Authorization": f"Bearer {token}"}) as (read, write, _):
            async with ClientSession(read, write) as client:
                await client.initialize()
                return await client.call_tool(tool, arguments)
    result = asyncio.run(session())
    assert not result.isError, result.content
    return result.structuredContent["result"]


def start(db, listen, *extra):
    args = [arg for value in listen for arg in ("--listen", value)]
    process = subprocess.Popen([sys.executable, "-m", "strathive", "--db", str(db), "remote", "serve", *args,
                                "--allow-network", "10.0.0.0/8", *extra], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               text=True)
    deadline = time.time() + 30
    while time.time() < deadline:
        try:
            if all(httpx.get(f"http://{value}/health", timeout=1).status_code == 200 for value in listen):
                return process
        except httpx.HTTPError:
            time.sleep(0.2)
        assert process.poll() is None, process.stdout.read()
    process.kill()
    raise AssertionError("service did not start")


def stop(process):
    process.send_signal(signal.SIGTERM)
    assert process.wait(timeout=40) == 0


def test_one_service_on_loopback_and_lan_addresses(tmp_path):
    db = tmp_path / "ledger.sqlite3"
    assert strathive("--db", str(db), "db", "init").returncode == 0
    token = access.grant(access.load(), "ops", ["deployment", "account_read", "account_write"], all_objects=True)
    listen = [f"127.0.0.1:{free_port('127.0.0.1')}", f"127.0.0.2:{free_port('127.0.0.2')}"]
    service = start(db, listen)
    try:
        opening = {"title": "券商", "cash": "1000", "stock_rate": "0.0003", "as_of": "2026-11-01T09:00:00",
                   "request_id": "open-1"}
        account = call(f"http://{listen[1]}/mcp", token, "account_open", opening)
        assert call(f"http://{listen[0]}/mcp", token, "account_query", {})[0]["id"] == account["id"]

        status = json.loads(strathive("remote", "status").stdout)["data"]
        assert status["running"] and status["reachable"] and status["listen"] == listen
        assert status["performance_stage"] == "archive"
        assert status["agents"]["ops"]["calls"] == 2 and "admin_secret" not in status
        assert "market" in status and status["ledger"] == str(db.resolve())
        assert httpx.get(f"http://{listen[0]}/admin/status").status_code == 403

        refused = strathive("--db", str(db), "db", "init")
        assert json.loads(refused.stdout)["error"]["code"] == "service_running"
        assert strathive("--db", str(db), "db", "backup", "--file", str(tmp_path / "b.sqlite3")).returncode == 0
        assert json.loads(strathive("--db", str(db), "remote", "serve", "--listen",
                                    f"127.0.0.1:{free_port('127.0.0.1')}").stdout)["error"]["code"] == "service_running"
    finally:
        stop(service)
    assert runtime.current() is None
    assert json.loads(strathive("remote", "status").stdout)["data"] == {"running": False}

    service = start(db, listen[:1], "--performance-stage", "review")
    try:
        assert json.loads(strathive("remote", "status").stdout)["data"]["performance_stage"] == "review"
        # A write whose answer was lost before the stop is retried after the restart: one account, same receipt.
        assert call(f"http://{listen[0]}/mcp", token, "account_open", opening)["id"] == account["id"]
        assert len(call(f"http://{listen[0]}/mcp", token, "account_query", {})) == 1
    finally:
        stop(service)


def test_listen_addresses_and_source_networks():
    assert runtime.parse_listen("127.0.0.1:8765") == ("127.0.0.1", 8765)
    assert runtime.parse_listen("[::1]:8765") == ("::1", 8765)
    for bad in ("hive.lan:8765", "0.0.0.0:8765", "127.0.0.1", "127.0.0.1:70000"):
        with pytest.raises(LedgerError):
            runtime.parse_listen(bad)
    assert allowed_host_headers([("127.0.0.1", 8765), ("192.168.1.20", 8765)], ["hive.lan:8765"]) == [
        "127.0.0.1:8765", "192.168.1.20:8765", "hive.lan:8765", "localhost:8765"]

    gate = Authenticate(None, None, networks=runtime.networks(["192.168.1.0/24"]))
    assert gate._network_allowed({"client": ("192.168.1.7", 5000)})
    assert gate._network_allowed({"client": ("127.0.0.1", 5000)})
    assert not gate._network_allowed({"client": ("192.168.2.7", 5000)})
    assert Authenticate(None, None)._network_allowed({"client": ("8.8.8.8", 1)})


def test_service_unit_is_registered_with_its_listen_options(tmp_path, monkeypatch):
    calls, state = [], {"enabled": False}

    def systemctl(*args, timeout=15):
        calls.append(args)
        if args[0] in ("enable", "disable"):
            state["enabled"] = args[0] == "enable"
        out = ""
        if args[0] == "show":
            out = (f"UnitFileState={'enabled' if state['enabled'] else 'disabled'}\n"
                   f"ActiveState={'active' if state['enabled'] else 'inactive'}\nSubState=running\n"
                   "MainPID=0\nNRestarts=0\nResult=success\n")
        return subprocess.CompletedProcess(args, 0, out, "")

    monkeypatch.setattr(schedule, "systemctl", systemctl)
    monkeypatch.setattr(schedule, "command", lambda: ["/usr/bin/strathive"])
    runner = CliRunner()
    db = tmp_path / "ledger.sqlite3"

    def run(*args):
        result = runner.invoke(cli, ["--db", str(db), "remote", "service", *args])
        return result.exception or json.loads(result.stdout)["data"]

    assert run("status") == {"unit": "strathive-remote", "registered": False}
    assert isinstance(run("enable"), LedgerError)
    assert isinstance(run("register", "--listen", "127.0.0.1:8765"), LedgerError)  # no ledger yet
    assert runner.invoke(cli, ["--db", str(db), "db", "init"]).exit_code == 0
    assert isinstance(run("register", "--listen", "hive.lan:8765"), LedgerError)
    registered = run("register", "--listen", "127.0.0.1:8765", "--listen", "192.168.1.20:8765",
                     "--allow-network", "192.168.1.0/24")
    assert registered["registered"] and not registered["enabled"]
    unit = (schedule.unit_directory() / "strathive-remote.service").read_text()
    assert (f'ExecStart="/usr/bin/strathive" --db "{db.resolve()}" remote serve "--listen" "127.0.0.1:8765"'
            ' "--listen" "192.168.1.20:8765" "--allow-network" "192.168.1.0/24"\n') in unit
    assert "Restart=on-failure" in unit and "Environment=" in unit.split("[Install]")[0]
    run("register", "--listen", "127.0.0.1:8765", "--performance-stage", "delivery")
    assert '"--performance-stage" "delivery"' in (schedule.unit_directory() / "strathive-remote.service").read_text()
    assert run("enable")["enabled"] and ("enable", "--now", "strathive-remote.service") in calls
    assert not run("disable")["enabled"] and ("disable", "--now", "strathive-remote.service") in calls


def test_market_only_deployment_needs_no_ledger(tmp_path):
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    db = tmp_path / "absent.sqlite3"
    token = access.grant(access.load(), "quant", ["market_read", "strategy_read"])
    listen = [f"127.0.0.1:{free_port('127.0.0.1')}"]
    assert json.loads(strathive("--db", str(db), "remote", "serve", "--listen", listen[0]).stdout)["error"]["code"] \
        == "not_initialized"
    service = start(db, listen, "--no-ledger")

    async def session():
        async with streamablehttp_client(f"http://{listen[0]}/mcp",
                                         headers={"Authorization": f"Bearer {token}"}) as (read, write, _):
            async with ClientSession(read, write) as client:
                await client.initialize()
                names = {tool.name for tool in (await client.list_tools()).tools}
                capabilities = await client.call_tool("data_capabilities", {})
                refused = await client.call_tool("strategy_query", {})
                return names, capabilities, refused
    try:
        names, capabilities, refused = asyncio.run(session())
        assert "strategy_query" not in names and "data_capabilities" in names
        assert capabilities.structuredContent["result"]["ledger"] is False
        assert json.loads(refused.content[0].text)["code"] == "ledger_unavailable"
        assert json.loads(strathive("remote", "status").stdout)["data"]["ledger"] is None
    finally:
        stop(service)
    assert not db.exists()
