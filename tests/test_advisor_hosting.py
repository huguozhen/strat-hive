"""Managed advisor terms use the real business layer and simulated OpenClaw and Feishu."""
import json
from pathlib import Path
import shlex
import subprocess
import time

import pytest

from strathive.coordination import check, manager_data, supervision
from strathive.coordination.ownership import install_owner
from strathive.core.rules import LedgerError
from strathive.remote import access
from strathive.remote.business import Business
from test_hosting import host
from test_ledger import CUTOFF, holdings, ledger
from test_remote import KEY, agent, service
from test_strategy_management import Clock, setup_strategy


def create(host):
    return host.call("strategy_create", dict(title="用户决策", decision_owner="user", request_id="user"))["id"]


def hire(host, sid):
    host.platform.cfg.setdefault("instance", host.registry.instance)
    install_owner(host.platform)
    return host.register(sid, "managed", role="advisor")


def claim(ledger, sid):
    user = Business(ledger, agent("owner_bridge", name="test-owner", all_objects=True), KEY)
    preview = user.call("owner_preview", dict(strategy_id=sid, agent="main", action="claim",
                                              data={}, reference="test"))
    return user.call("owner_confirm", dict(**preview, message_ref="a" * 64, confirmed_at=ledger.now()))


def test_existing_carryover_has_no_manager_authority_and_is_not_restarted(host, ledger):
    ledger.clock = Clock()
    account = ledger.open_account("测试", "10000", "0.0003", CUTOFF, holdings())
    strategy, = ledger.strategies()
    sid = strategy["id"]
    assert strategy["purpose"] == "carryover" and strategy["status"] == "active"
    with pytest.raises(LedgerError, match="决策归属"):
        hire(host, sid)
    claim(ledger, sid)
    with pytest.raises(LedgerError, match="决策归属"):
        host.register(sid, "managed")
    with pytest.raises(LedgerError, match="managed"):
        host.register(sid, "external", role="advisor")
    result = hire(host, sid)
    assert result["step"] == "ready" and result["active"] and result["appointed_at"]
    assert result["role"] == "advisor" and result["display_name"].startswith("投资助理")
    assert result["review"]["issues"] == []
    assert result["skills"] == ["strathive-advisor", "strathive-data-service"]
    assert ledger.accounts(account["id"])["current"] == account["current"]
    assert ledger.strategies() == [strategy]
    p, name = host.platform, result["agent"]
    entry = json.loads(p.config_path.read_text())["agents"]["entries"][name]
    assert entry["skills"] == ["strathive-advisor", "strathive-data-service"]
    workspace = p.root / "workspaces" / name
    assert (workspace / "skills/strathive-advisor/SKILL.md").exists()
    assert not (workspace / "skills/strathive-manager-openclaw").exists()
    assert "投资助理" in (workspace / "AGENTS.md").read_text()
    principal = access.authenticate(access.load(), p.token_file(name).read_text().strip())
    assert principal.strategies == {sid} and principal.grants == set(access.ROLES["advisor"])
    assert not principal.tools & {"instruction_submit", "strategy_update", "owner_confirm", "trade_record"}
    assert "advisory_check" in principal.tools
    assert Business(ledger, principal, KEY).call("strategy_query", {"strategy_id": sid})["identity"]["advisor"] == name
    assert host.route(sid) in p.sessions
    assert hire(host, sid)["agent"] == name
    supervision.follow_up(host, sid, 0)
    supervision.follow_up(host, sid, 0)
    assert len(p.turns) == len(p.feishu.groups) == 1
    assert "strathive-advisor" in p.turns[0]["message"] and "接手清单" in p.turns[0]["message"]
    assert "strathive-manager-openclaw" not in p.turns[0]["message"]


def test_dismissal_and_rehire_preserve_strategy_only(host, ledger, monkeypatch):
    clock, account, sid = setup_strategy(ledger)
    ledger.transition(sid, "paused")
    before = ledger.accounts(account)["current"]
    claim(ledger, sid)
    result = hire(host, sid)
    assert result["step"] == "ready" and result["status"] == "paused"
    old = result["agent"]
    p = host.platform
    workspace = p.root / "workspaces" / old
    config = p.root / "config.json"
    config.write_text(json.dumps(dict(mcp=p.cfg["mcp"], instance=host.registry.instance)))
    (workspace / "strategy/records.json").write_text('{"progress":42}')
    (workspace / "private.txt").write_text("keep in old workspace")
    (workspace / "strategy/skip").symlink_to(workspace / "private.txt")
    p.sessions["main"] = dict(key="agent:main:feishu:direct:owner")
    p.jobs["a"] = dict(id="a", agentId=old, enabled=True, name="advisor.review.weekly",
                       description='strathive-review-v1 {"period":"weekly","day":6,"at":"10:00"}',
                       state={"nextRunAtMs": int(time.time() + 3600) * 1000}, payload={"message": "private"})
    p.jobs["b"] = dict(id="b", agentId="other", enabled=True, name="复盘")
    review = host.sync(sid)["review"]
    assert review["wake"] == "scheduled" and review["review_jobs"] == 1 and not review["issues"]
    original_dir = Path.cwd()
    monkeypatch.chdir(workspace)
    _, token = manager_data.credentials(config, old)
    stale = Business(ledger, access.authenticate(access.load(), token), KEY)
    assert host.set_mention(sid, False)["mention"] is False
    for _ in range(2):
        item = host.dismiss(sid, expected_agent=old)
        assert item["step"] == "dismissed" and not item["active"]
    assert host.sync(sid)["step"] == "dismissed" and not p.token_file(old).exists()
    assert not p.jobs["a"]["enabled"] and p.jobs["b"]["enabled"]
    assert access.authenticate(access.load(), token) is None
    assert check._manager_access(p, host.registry, json.loads(p.config_path.read_text()), access.load())[0]
    with pytest.raises(LedgerError):
        host.set_mention(sid, True)
    with pytest.raises(LedgerError):
        manager_data.credentials(config, old)
    monkeypatch.chdir(original_dir)
    replacement = hire(host, sid)
    current = replacement["agent"]
    assert replacement["step"] == "ready" and current != old
    assert replacement["previous"][0]["agent"] == old
    assert replacement["chat"] == result["chat"] and not replacement["mention"]
    assert len(p.feishu.groups) == 1
    new_workspace = p.root / "workspaces" / current
    assert (new_workspace / "strategy/records.json").read_text() == '{"progress":42}'
    handoff = (new_workspace / f"strategy/review-handoff-{old}.json").read_text()
    assert "private" not in handoff and json.loads(handoff)["weekly"]["plan"]["period"] == "weekly"
    assert not (new_workspace / "strategy/skip").is_symlink()
    assert not (new_workspace / "private.txt").exists()
    assert check._manager_access(p, host.registry, json.loads(p.config_path.read_text()), access.load())[0]
    with pytest.raises(LedgerError):
        host.dismiss(sid, expected_agent=old)
    with pytest.raises(LedgerError):
        stale.call("strategy_query", {"strategy_id": sid})
    monkeypatch.chdir(workspace)
    with pytest.raises(LedgerError):
        manager_data.credentials(config, old)
    with pytest.raises(LedgerError):
        manager_data.credentials(config, current)
    monkeypatch.chdir(new_workspace)
    assert manager_data.credentials(config, current)[1] != token
    assert ledger.accounts(account)["current"] == before
    ledger.close_strategy(sid, clock.advance())
    assert host.sync(sid)["step"] == "archived"
    assert not p.token_file(current).exists()
    with pytest.raises(LedgerError, match="strategy closed"):
        hire(host, sid)


def test_conflicting_legacy_access_prevents_hiring(host):
    sid = create(host)
    assert host.register(sid, "managed", role="advisor")["error"] == "owner_credential"
    assert not host.registry.get(sid) and not host.platform.feishu.groups
    access.grant(access.load(), "other", [], roles=["strategy"], strategies=[sid])
    assert hire(host, sid)["error"] == "credential_conflict"
    assert not host.registry.get(sid) and not host.platform.feishu.groups
    access.revoke(access.load(), "other")
    assert hire(host, sid)["step"] == "ready"


def test_advisor_identity_survives_manual_grant(host):
    sid = create(host)
    p = host.platform
    p.cfg["issue_credentials"] = False
    pending = hire(host, sid)
    assert pending["error"] == "grant_required" and not p.feishu.groups
    reserved = pending["agent"]
    token = access.grant(access.load(), reserved, [], strategies=[sid], roles=["advisor"])
    path = p.token_file(reserved)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(token)
    path.chmod(0o600)
    assert host.sync(sid)["step"] == "ready"
    assert host.registry.name(sid) == reserved
    access.revoke(access.load(), reserved)
    assert host.sync(sid)["error"] == "credential_revoked"
    assert host.dismiss(sid, expected_agent=reserved)["step"] == "dismissed"
    assert host.call("strategy_query", {"strategy_id": sid})["identity"]["advisor"] is None


@pytest.mark.parametrize("retiring", [False, True])
def test_failed_assignment_change_stays_inactive_until_reconciled(host, monkeypatch, retiring):
    sid = create(host)
    call = host.call
    if retiring:
        existing = hire(host, sid)

    def fail(tool, fields):
        if tool == "owner_assignment":
            call(tool, fields)  # A lost reply is retried with the same request ID.
            raise TimeoutError
        return call(tool, fields)

    with monkeypatch.context() as patch:
        patch.setattr(host, "call", fail)
        result = host.dismiss(sid, expected_agent=existing["agent"]) if retiring else hire(host, sid)
        assert result["error"] == "TimeoutError"
        assert result["step"] == ("dismissing" if retiring else "appointment")
        with pytest.raises(LedgerError):
            host.route(sid)
        supervision.follow_up(host, sid, 0)
        assert not host.platform.turns
    assert host.sync(sid)["step"] == ("dismissed" if retiring else "ready")
    assert len(host.platform.feishu.groups) == 1


def test_owner_bridge_check_uses_an_isolated_grant(service, tmp_path):
    _, url = service
    path = tmp_path / "owner.token"
    path.write_text(access.grant(access.load(), "user-actions", ["owner_bridge"], all_objects=True))
    path.chmod(0o600)
    assert check._owner({"mcp": url}, path, access.load())[0]
    path.write_text(access.grant(access.load(), "manager", [], roles=["strategy"], strategies=[1]))
    with pytest.raises(LedgerError):
        check._owner({"mcp": url}, path, access.load())


def test_watch_launcher_stops_on_dismissal(host):
    sid = create(host)
    result = hire(host, sid)
    p = host.platform
    config = p.root / "config.json"
    config.write_text(json.dumps(dict(mcp=p.cfg["mcp"], instance=host.registry.instance, port=p.cfg["port"])))
    workspace = p.root / "workspaces" / result["agent"]
    command = shlex.split(next(line for line in (workspace / "TOOLS.md").read_text().splitlines()
                              if " --watch " in line))
    (workspace / "my_watch.py").write_text("""
from pathlib import Path
import os, signal, time
assert "STRATHIVE_TOKEN" not in os.environ and "STRATHIVE_WATCH_TOKEN" in os.environ
def stop(*args):
    Path("stopped").touch()
    raise SystemExit()
signal.signal(signal.SIGTERM, stop)
Path("started").touch()
time.sleep(20)
""")
    process = subprocess.Popen(command, cwd=workspace, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        for _ in range(120):
            if (workspace / "started").exists() or process.poll() is not None:
                break
            time.sleep(0.05)
        assert (workspace / "started").exists()
        assert host.dismiss(sid, expected_agent=result["agent"])["step"] == "dismissed"
        process.communicate(timeout=10)
        assert process.returncode != 0 and (workspace / "stopped").exists()
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=10)


def test_owner_hire_claims_only_at_appointment_and_retries_once(host, ledger, monkeypatch):
    _, account, sid = setup_strategy(ledger)
    before = ledger.accounts(account)["current"]
    p = host.platform
    p.cfg["instance"] = host.registry.instance
    install_owner(p)
    p.offline = True
    result = host.register(sid, "managed", role="advisor", owner_request=True)
    assert result["step"] == "session" and not result["active"]

    def identity():
        return host.call("strategy_query", {"strategy_id": sid})["identity"]

    assert identity()["decision_owner"] == "legacy"
    p.offline = False
    call = host.call

    def lost_reply(tool, fields):
        result = call(tool, fields)
        if tool == "owner_assignment":
            raise TimeoutError
        return result

    with monkeypatch.context() as patch:
        patch.setattr(host, "call", lost_reply)
        assert host.sync(sid)["error"] == "TimeoutError"
    assert identity()["advisor"] == result["agent"] and identity()["decision_owner"] == "user"
    assert host.sync(sid)["step"] == "ready"
    with ledger.store.transaction() as tx:
        for kind in ("decision_owner", "advisor_assignment"):
            assert len(tx.find("strategy_activity", strategy_id=sid, kind=kind)) == 1
    assert ledger.accounts(account)["current"] == before and len(p.feishu.groups) == 1


def test_owner_hire_does_not_replace_manager_or_claim_on_abort(host, ledger):
    _, _, sid = setup_strategy(ledger)
    p = host.platform
    p.cfg["instance"] = host.registry.instance
    install_owner(p)

    def register(strategy):
        return host.register(strategy, "managed", role="advisor", owner_request=True)

    manager = host.call("strategy_create", dict(title="自主", decision_owner="manager", request_id="m"))
    with pytest.raises(LedgerError, match="决策归属"):
        register(manager["id"])
    access.grant(access.load(), "other", [], roles=["strategy"], strategies=[sid])
    assert register(sid)["error"] == "credential_conflict"
    assert not host.registry.get(sid) and not p.feishu.groups
    access.revoke(access.load(), "other")
    p.offline = True
    pending = register(sid)
    assert host.dismiss(sid, expected_agent=pending["agent"])["step"] == "dismissed"
    assert host.call("strategy_query", {"strategy_id": sid})["identity"]["decision_owner"] == "legacy"
    with pytest.raises(LedgerError, match="retired"):
        host.call("owner_assignment", dict(strategy_id=sid, agent=pending["agent"], active=True,
                                           claim_legacy=True, request_id="late"))
    assert host.call("strategy_query", {"strategy_id": sid})["identity"]["decision_owner"] == "legacy"


def test_deferred_advisor_resumes_on_welcome_worker_after_restart(host, ledger, monkeypatch):
    from types import SimpleNamespace
    from strathive.coordination.service import Bridge
    from strathive.coordination.hosting import Coordinator, Registry

    _, _, sid = setup_strategy(ledger)
    p = host.platform
    p.cfg["instance"] = host.registry.instance
    install_owner(p)
    cli = p.cli

    def loading(*args):
        if args[:3] == ("gateway", "call", "sessions.create"):
            agent = json.loads(args[-1])["agentId"]
            raise subprocess.CalledProcessError(1, args, output=f'Unknown agent id "{agent}"')
        return cli(*args)

    with monkeypatch.context() as patch:
        patch.setattr(p, "cli", loading)
        result = host.register(sid, "managed", role="advisor", owner_request=True,
                               model="openai/demo", runtime="codex", thinking="high")
    assert result["step"] == "gateway" and not result["error"] and result["welcome"] == "pending"
    assert not result["active"] and not p.turns
    assert host.call("strategy_query", {"strategy_id": sid})["identity"]["decision_owner"] == "legacy"
    resumed = Coordinator(Registry(host.registry.path, host.registry.instance), host.call, p)
    ticks = iter([False, False, True])
    stop = SimpleNamespace(wait=lambda _: next(ticks), is_set=lambda: False)
    Bridge.follow_ups(SimpleNamespace(host=resumed, stop=stop))
    item = resumed.registry.get(sid)
    assert item.step == "ready" and item.active and item.welcome == "sent" and not item.error
    assert item.runtime == "codex" and not item.loading_since and item.welcome_attempt == 1
    assert len(p.feishu.groups) == len(p.sessions) == len(p.turns) == 1
    assert p.turns[0]["sessionKey"] == resumed.route(sid)
