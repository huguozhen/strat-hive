import json

import pytest

from strathive.coordination.hosting import Coordinator, Registry
from strathive.coordination.platform import Platform
from strathive.core.rules import LedgerError
from strathive.remote import access
from strathive.remote.business import Business
from test_ledger import ledger
from test_remote import KEY, agent
from test_strategy_management import setup_strategy


class FakeFeishu:
    app_id = "app"
    owner = "owner"

    def __init__(self):
        self.groups = {}

    def create(self, title, key):
        assert key not in self.groups
        self.titles = getattr(self, "titles", []) + [title]
        self.groups[key] = f"oc_{len(self.groups)}"
        return self.groups[key]

    def verify(self, chat):
        assert chat in self.groups.values() or chat == "oc_desk"


class TestPlatformAdapter(Platform):
    __test__ = False

    def cli(self, *args):
        if args[0] == "sessions":
            if self.offline:
                raise TimeoutError
            return {"sessions": list(self.sessions.values())}
        if args[0] == "gateway":
            data = json.loads(args[-1])
            self.sessions[data["key"]] = data
            return data
        if args[1] == "list":
            return {"jobs": list(self.jobs.values())}
        if args[1] == "rm":
            return self.jobs.pop(args[-1])
        assert args[1] == "add"
        self.added += 1
        job = dict(id=str(self.added), name=args[args.index("--name")+1],
                   enabled=True, agentId=args[args.index("--agent")+1])
        self.jobs[job["id"]] = job
        return job


@pytest.fixture
def host(ledger, tmp_path):
    path = tmp_path / "openclaw.json"
    path.write_text(json.dumps(dict(agents={"entries": {"main": {"workspace": str(tmp_path / "main")}}},
        plugins={"allow": []}, tools={}, bindings=[], channels={"feishu": dict(
            allowFrom=["owner"], groupSenderAllowFrom=["owner"], requireMention=True, groupAllowFrom=[],
            dmPolicy="allowlist", groupPolicy="allowlist")})))
    platform = TestPlatformAdapter(dict(openclaw_config=str(path), skills="skills", port=8644,
                                        desk="oc_desk", issue_credentials=True), tmp_path, FakeFeishu())
    platform.jobs, platform.sessions, platform.offline, platform.added = {}, {}, False, 0
    platform.install()
    assistant = Business(ledger, agent(*access.ROLES["assistant"], all_objects=True), KEY)
    return Coordinator(Registry(tmp_path / "host.db", "test"), assistant.call, platform)


def test_recover_group_without_duplicate_and_reconcile_lifecycle(host, ledger, tmp_path):
    clock, account, sid = setup_strategy(ledger)
    p = host.platform
    p.offline = True
    result = host.register(sid, "managed", interval=300, report="20:00")
    assert result["step"] == "session" and result["error"] == "TimeoutError" and not p.jobs
    p.offline = False
    host = Coordinator(Registry(tmp_path / "host.db", "test"), host.call, p)
    assert host.sync(sid)["step"] == "ready"
    assert host.route(sid) in p.sessions
    assert set(host.sync(sid)["jobs"]) == {"check", "report"}
    assert p.added == 2 and len(p.feishu.groups) == 1
    assert ledger.assess_strategy(sid)["monitoring_policy"]["configuration"]["interval_seconds"] == 300
    name = host.registry.name(sid)
    credential = p.token_file(name).read_text().strip()
    assert access.authenticate(access.load(), credential).strategies == {sid}
    ledger.transition(sid, "paused")
    assert set(host.sync(sid)["jobs"]) == {"report"}
    ledger.transition(sid, "active")
    assert set(host.sync(sid)["jobs"]) == {"report", "check"}
    host.call("strategy_liquidate", dict(strategy_id=sid, expected_revision=ledger.strategies(sid)["revision"],
                                          reason="exit", request_id="exit"))
    assert set(host.sync(sid)["jobs"]) == {"exit", "report"}
    with pytest.raises(LedgerError):
        ledger.transition(sid, "active")
    ledger.close_strategy(sid, clock.advance())
    assert host.sync(sid)["step"] == "archived"
    assert not p.jobs and not p.token_file(name).exists()
    assert access.authenticate(access.load(), credential) is None
    with pytest.raises(LedgerError):
        host.route(sid)


def test_external_and_handoff(host, ledger):
    a, b = [ledger.create_strategy("同名")["id"] for _ in range(2)]
    p = host.platform
    assert host.register(a, "external")["step"] == "ready"
    assert not p.feishu.groups and not p.sessions and not p.jobs
    with pytest.raises(LedgerError):
        host.route(a)
    before = p.token_file(host.registry.name(a)).read_text().strip()
    assert host.register(b, "managed", interval=300)["step"] == "ready"
    assert not p.jobs
    with pytest.raises(LedgerError):
        host.register(a, "managed")
    assert host.register(a, "managed", transfer=True)["step"] == "ready"
    assert access.authenticate(access.load(), before) is None
    assert host.route(a) != host.route(b)
    assert len(p.feishu.groups) == 2
    assert host.register(b, "external", transfer=True)["step"] == "ready"
    with pytest.raises(LedgerError):
        host.route(b)


def test_operator_revocation_stays_revoked(host, ledger):
    sid = ledger.create_strategy("独立")["id"]
    host.register(sid, "external")
    access.revoke(access.load(), host.registry.name(sid))
    assert host.sync(sid)["error"] == "credential_revoked"
    host.platform.token_file(host.registry.name(sid)).unlink()
    assert host.sync(sid)["error"] == "credential_revoked"
    assert not access.load()["agents"]


def test_manager_display_name_and_optional_free_talk(host, ledger):
    clock, account, sid = setup_strategy(ledger)
    p = host.platform
    assert host.register(sid, "managed")["step"] == "ready"
    agent, chat = host.registry.name(sid), host.registry.get(sid).chat
    cfg = lambda: json.loads(p.config_path.read_text())
    title = ledger.strategies(sid)["name"]
    assert cfg()["agents"]["entries"][agent]["name"] == f"投资经理 · {title}（#{sid}）"
    assert p.feishu.titles == [f"策略#{sid} · {title}"]
    assert agent.startswith("sh-") and "groups" not in cfg()["channels"]["feishu"]
    assert host.set_mention(sid, False)["step"] == "ready"
    channel = cfg()["channels"]["feishu"]
    assert channel["groups"] == {chat: {"requireMention": False}} and channel["requireMention"] is True
    assert host.sync(sid)["mention"] is False
    assert host.set_mention(sid, True)["step"] == "ready" and "groups" not in cfg()["channels"]["feishu"]
    host.set_mention(sid, False)
    ledger.close_strategy(sid, clock.advance())
    assert host.sync(sid)["step"] == "archived" and "groups" not in cfg()["channels"]["feishu"]
    with pytest.raises(LedgerError):
        host.set_mention(sid, "off")


def test_foreign_group_override_still_blocks_binding(host, ledger):
    clock, account, sid = setup_strategy(ledger)
    assert host.register(sid, "managed")["step"] == "ready"
    chat = host.registry.get(sid).chat
    cfg = json.loads(host.platform.config_path.read_text())
    cfg["channels"]["feishu"]["groups"] = {chat: {"requireMention": False, "allowFrom": ["someone"]}}
    host.platform.config_path.write_text(json.dumps(cfg))
    assert host.sync(sid)["step"] == "route"
