import json
import subprocess

import pytest

from strathive.coordination.hosting import Coordinator, Registry
from strathive.coordination.platform import Feishu, Platform
from strathive.core.rules import LedgerError
from strathive.remote import access
from strathive.remote.business import Business
from test_ledger import ledger
from test_remote import KEY, agent, service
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


class TestPlatformAdapter(Platform):
    __test__ = False

    def cli(self, *args):
        if args[0] == "skills":
            return {"skills": [{"name": name} for name in
                    ("strathive-manager-openclaw", "strathive-advisor", "strathive-data-service")]}
        if args[:3] == ("gateway", "call", "sessions.list"):
            params = json.loads(args[-1])
            entry = json.loads(self.config_path.read_text())["agents"]["entries"][params["agentId"]]
            model = entry.get("model", "demo/model")
            runtime = entry.get("models", {}).get(model, {}).get("agentRuntime", {"id": "openclaw"})
            provider, name = model.split("/", 1)
            return {"sessions": [dict(key=params["search"], model=name, modelProvider=provider, agentRuntime=runtime,
                                      thinkingDefault=entry.get("thinkingDefault", "medium"),
                                      thinkingLevel=getattr(self, "override", None),
                                      thinkingLevels=[{"id": "high"}, {"id": "medium"}])]}
        if args[:3] == ("gateway", "call", "agent"):
            self.turns.append(json.loads(args[-1]))
            return {"status": "ok", "result": {"deliveryStatus": {"status": "sent", "succeeded": True}}}
        if args[0] == "sessions":
            if self.offline:
                raise TimeoutError
            return {"sessions": list(self.sessions.values())}
        if args[0] == "gateway":
            if args[2] == "agents.list":
                return {"agents": [{"id": a} for a in json.loads(self.config_path.read_text())["agents"]["entries"]]}
            data = json.loads(args[-1])
            self.sessions[data["key"]] = data
            return data
        if args[1] == "list":
            return {"jobs": list(self.jobs.values())}
        if args[1] == "rm":
            return self.jobs.pop(args[-1])
        if args[1] == "disable":
            self.jobs[args[-1]]["enabled"] = False
            return self.jobs[args[-1]]
        assert args[1] == "add"
        self.added += 1
        job = dict(id=str(self.added), name=args[args.index("--name")+1],
                   enabled=True, agentId=args[args.index("--agent")+1])
        self.jobs[job["id"]] = job
        return job


@pytest.fixture
def host(ledger, tmp_path, monkeypatch):
    path = tmp_path / "openclaw.json"
    path.write_text(json.dumps(dict(agents={"entries": {"main": {"workspace": str(tmp_path / "main")}}},
        plugins={"allow": []}, tools={}, bindings=[], channels={"feishu": dict(
            allowFrom=["owner"], groupSenderAllowFrom=["owner"], requireMention=True, groupAllowFrom=[],
            dmPolicy="allowlist", groupPolicy="allowlist")})))
    platform = TestPlatformAdapter(dict(openclaw_config=str(path), skills="skills", port=8644,
                                        desk="oc_desk", mcp="http://127.0.0.1:9876/mcp", issue_credentials=True), tmp_path, FakeFeishu())
    platform.jobs, platform.sessions, platform.offline, platform.added = {}, {}, False, 0
    platform.turns = []
    platform.install()
    assistant = Business(ledger, agent(*access.ROLES["assistant"], all_objects=True), KEY)
    owner = Business(ledger, agent("owner_bridge", name="test-owner", all_objects=True), KEY)

    def call(tool, args):
        return (owner if tool == "owner_assignment" else assistant).call(tool, args)

    return Coordinator(Registry(tmp_path / "hosting.db", "test"), call, platform)


def test_recover_group_without_duplicate_and_reconcile_lifecycle(host, ledger, tmp_path):
    clock, account, sid = setup_strategy(ledger)
    p = host.platform
    p.offline = True
    result = host.register(sid, "managed")
    assert result["step"] == "session" and result["error"] == "TimeoutError"
    p.offline = False
    host = Coordinator(Registry(tmp_path / "hosting.db", "test"), host.call, p)
    assert host.sync(sid)["step"] == "ready"
    assert host.route(sid) in p.sessions
    assert len(p.feishu.groups) == 1 and p.added == 0  # StratHive schedules nothing itself
    name = host.registry.name(sid)
    credential = p.token_file(name).read_text().strip()
    assert access.authenticate(access.load(), credential).strategies == {sid}
    ledger.close_strategy(sid, clock.advance())
    assert host.sync(sid)["step"] == "archived"
    assert not p.token_file(name).exists()
    assert access.authenticate(access.load(), credential) is None
    with pytest.raises(LedgerError):
        host.route(sid)


def test_upgrade_removes_old_schedules_and_keeps_the_managers_own(host, ledger):
    clock, account, sid = setup_strategy(ledger)
    p = host.platform
    agent = host.registry.name(sid)
    p.jobs.update({"1": dict(id="1", name=f"strathive.{agent}.check.abc", enabled=True, agentId=agent),
                   "2": dict(id="2", name="盘中看盘", enabled=True, agentId=agent)})
    import sqlite3
    from contextlib import closing
    with closing(sqlite3.connect(host.registry.path)) as db, db:  # an assignment saved by 0.5.1
        db.execute("INSERT INTO assignment VALUES(?,?,?)", ("test", sid, json.dumps(dict(
            strategy=sid, mode="managed", interval=300, report="20:00", jobs={"check": "1"}, step="ready"))))
    assert host.sync(sid)["step"] == "ready"
    assert set(p.jobs) == {"2"}


def test_external_and_handoff(host, ledger):
    a, b = [ledger.create_strategy("同名")["id"] for _ in range(2)]
    p = host.platform
    assert host.register(a, "external")["step"] == "ready"
    assert not p.feishu.groups and not p.sessions and not p.jobs
    with pytest.raises(LedgerError):
        host.route(a)
    before = p.token_file(host.registry.name(a)).read_text().strip()
    assert host.register(b, "managed")["step"] == "ready"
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


def test_install_sets_ownership_and_named_account_bindings(ledger, tmp_path):
    """Issues #40 and #41 on a profile with one agent and a named Feishu account."""
    path = tmp_path / "openclaw.json"
    path.write_text(json.dumps(dict(agents={"entries": {"main": {"workspace": str(tmp_path / "main")}}},
        tools={}, channels={"telegram": {"enabled": True}, "feishu": dict(
            defaultAccount="main", accounts={"main": {"appId": "x", "groupAllowFrom": []}},
            allowFrom=["owner"], groupSenderAllowFrom=["owner"], dmPolicy="allowlist", groupPolicy="allowlist")})))
    p = TestPlatformAdapter(dict(openclaw_config=str(path), skills="skills", port=8644, desk="oc_desk",
                                 issue_credentials=True), tmp_path, FakeFeishu())
    p.jobs, p.sessions, p.offline, p.added = {}, {}, False, 0
    p.install()
    cfg = json.loads(path.read_text())
    assert cfg["agents"]["ownership"] == "explicit"
    desk = [b for b in cfg["bindings"] if b["agentId"] == "instruction"]
    assert [b["match"]["accountId"] for b in desk] == ["main"]
    channel = cfg["channels"]["feishu"]
    assert channel["groupPolicy"] == "open" and channel["groupSenderAllowFrom"] == ["owner"]
    assert "groupAllowFrom" not in channel and "groupAllowFrom" not in channel["accounts"]["main"]
    assert {"agentId": "main", "match": {"channel": "telegram", "accountId": "*"}} in cfg["bindings"]
    # An old binding without accountId is replaced, not duplicated.
    cfg["bindings"] = [dict(b, match={k: v for k, v in b["match"].items() if k != "accountId"})
                       if b["agentId"] == "instruction" else b for b in cfg["bindings"]]
    path.write_text(json.dumps(cfg))
    p.install()
    desk = [b for b in json.loads(path.read_text())["bindings"] if b["agentId"] == "instruction"]
    assert [b["match"].get("accountId") for b in desk] == ["main"]
    assert p.account() == "main"


def test_manager_entry_keeps_owner_fields_and_tool_levels(host, ledger):
    """Issues #43 and #45: sync merges into the entry; full managers keep native tools."""
    clock, account, sid = setup_strategy(ledger)
    p = host.platform
    assert host.register(sid, "managed")["step"] == "ready"
    agent = host.registry.name(sid)
    read = lambda: json.loads(p.config_path.read_text())
    entry = read()["agents"]["entries"][agent]
    assert entry["tools"]["profile"] == "full" and "strathive_call" in entry["tools"]["alsoAllow"]
    cfg = read()
    cfg["agents"]["entries"][agent].update(model={"primary": "anthropic/claude-sonnet-5-5"},
                                           agentRuntime={"id": "claude-cli"}, name="老王", identity={"emoji": "x"})
    p.config_path.write_text(json.dumps(cfg))
    notes = p.root / "workspaces" / agent / "AGENTS.md"
    notes.write_text(notes.read_text() + "\n我的回测放在 backtests/。\n")
    host.sync(sid)
    entry = read()["agents"]["entries"][agent]
    assert entry["model"] == {"primary": "anthropic/claude-sonnet-5-5"} and entry["agentRuntime"] == {"id": "claude-cli"}
    assert entry["name"] == "老王" and entry["identity"] == {"emoji": "x"}
    text = notes.read_text()
    assert "我的回测放在 backtests/" in text and "执行命令" in text and text.count("strathive:begin") == 1
    # A 0.5.0 manager cut down to the minimal profile gets full tools back.
    cfg = read()
    cfg["agents"]["entries"][agent]["tools"]["profile"] = "minimal"
    p.config_path.write_text(json.dumps(cfg))
    host.sync(sid)
    assert read()["agents"]["entries"][agent]["tools"]["profile"] == "full"


def test_desk_install_preserves_and_recovers_fields(host):
    p = host.platform
    cfg = json.loads(p.config_path.read_text())
    entry = cfg["agents"]["entries"]["instruction"]
    entry.update(model={"primary": "custom"}, runtime={"x": 1}, identity={"name": "desk"})
    p.config_path.write_text(json.dumps(cfg))
    assert not p.install()["changes"]
    p.backup(p.config_path.read_text())
    del entry["model"]
    entry["identity"]["name"] = "updated"
    p.config_path.write_text(json.dumps(cfg))
    assert p.install(dry_run=True, restore_desk=True)["desk_backup"]["fields"] == ["model"]
    assert "warning" in p.install()
    p.install(restore_desk=True)
    restored = json.loads(p.config_path.read_text())["agents"]["entries"]["instruction"]
    assert restored == dict(entry, model={"primary": "custom"})
    assert not p.install()["changes"]


def test_data_agent_routes_and_privileges(host, tmp_path, monkeypatch):
    from strathive.coordination import data_agent, check

    p = host.platform
    p.cfg["instance"] = "test"
    config = json.loads(p.config_path.read_text())
    config["agents"]["entries"]["main"]["model"] = "provider/main"
    p.config_path.write_text(json.dumps(config))
    repo = tmp_path / "source"
    (repo / ".git").mkdir(parents=True)
    monkeypatch.setattr(data_agent, "validate", lambda *a: None)
    skill = tmp_path / "data-skill/SKILL.md"
    (skill.parent / "scripts").mkdir(parents=True)
    (skill.parent / "references").mkdir()
    (skill.parent / "scripts/hub.py").write_text("client")
    (skill.parent / "references/hub.md").write_text("guide")
    skill.write_text("role")

    def run(**args):
        data_agent.provision(p, repo, skill, **args)
        return json.loads(p.config_path.read_text())

    run(dry_run=True)
    assert not p.feishu.groups
    p.offline = False
    existing = tmp_path / "main/AGENTS.md"
    existing.write_text("operator context")
    cfg = run()
    installed = p.root / "workspaces/data/skills/strathive-data-agent"
    assert (installed / "scripts/hub.py").read_text() == "client"
    assert (installed / "references/hub.md").read_text() == "guide"
    (installed / "local.md").write_text("personal")
    assert cfg == run() and len(p.feishu.groups) == 1
    assert (installed / "local.md").read_text() == "personal"
    assert "operator context" in existing.read_text()
    assert existing.read_text().count(data_agent.BEGIN) == 1
    assert check._desk_tools(cfg)[0]
    assert cfg["tools"]["sessions"]["visibility"] == "self"
    assert cfg["agents"]["entries"]["data"]["tools"]["profile"] == "full"
    assert cfg["agents"]["entries"]["data"]["model"] == "provider/main"
    cfg["agents"]["entries"]["data"]["model"] = "provider/custom"
    cfg["agents"]["entries"]["data"]["tools"]["alsoAllow"].append("example")
    p.config_path.write_text(json.dumps(cfg))
    assert run() == cfg
    assert "instruction" not in cfg["agents"]["entries"]["data"]["tools"]["agentToAgent"]["send"]
    assert cfg["agents"]["entries"]["instruction"]["tools"]["agentToAgent"]["send"] == ["data"]
    assert not p.token_file("data").exists()
    assert (p.root / "workspaces/data/data-service").resolve() == repo.resolve()
    data_notes = p.root / "workspaces/data/AGENTS.md"
    data_notes.write_text(data_notes.read_text().replace(data_agent.BEGIN, data_agent.BEGIN + "\n保留七条规范"))
    agent = "sh-012345abcdef-6"
    chat = p.group(agent, 6, "example")
    p.workspace(agent, 6)
    with p.binding(agent, chat, sid=6, title="example"):
        p.session(agent, chat)
    cfg = json.loads(p.config_path.read_text())
    assert agent in cfg["agents"]["entries"]["data"]["tools"]["agentToAgent"]["send"]
    assert "保留七条规范" in data_notes.read_text() and agent in data_notes.read_text()
    assert cfg["agents"]["entries"][agent]["tools"]["agentToAgent"]["send"] == ["main", "data"]
    brief = p.root / "workspaces" / agent / "AGENTS.md"
    assert data_agent.BEGIN in brief.read_text()
    before = brief.read_text()
    p.workspace(agent, 6)
    assert brief.read_text() == before
    assert data_agent.group_key("data", (p.root / "data.group").read_text().strip()) in before
    assert (brief.parent / "skills/strathive-manager-openclaw/references/data.md").is_file()
    p.detach(agent, chat)
    assert data_agent.BEGIN not in brief.read_text()
    assert "保留七条规范" in data_notes.read_text() and agent not in data_notes.read_text()
    cfg = json.loads(p.config_path.read_text())
    assert agent not in cfg["agents"]["entries"]["data"]["tools"]["agentToAgent"]["send"]
    assert "data" not in cfg["agents"]["entries"][agent]["tools"]["agentToAgent"]["send"]


def test_data_agent_rejects_conflicting_group(host):
    from strathive.coordination import data_agent

    p = host.platform
    with pytest.raises(LedgerError):
        data_agent.configure(p, json.loads(p.config_path.read_text()), "oc_desk")


@pytest.mark.parametrize("runtime,provider", [("codex", "openai"), ("claude-cli", "anthropic"), ("openclaw", "deepseek")])
def test_manager_runtime_preflight_and_resume(host, ledger, monkeypatch, runtime, provider):
    sid = ledger.create_strategy("网格")["id"]
    p = host.platform
    agent = host.registry.name(sid)
    model = provider + "/demo"

    def register(expected=runtime):
        return host.register(sid, "managed", model=model, runtime=expected, thinking="high", display_name="王经理")
    assert register("other")["error"] == "runtime_mismatch"
    assert not p.token_file(agent).exists() and not p.feishu.groups
    cli = p.cli

    def deferred(*args):
        if args[:3] == ("gateway", "call", "sessions.create"):
            raise subprocess.CalledProcessError(1, args, stderr=f'Unknown agent id "{agent}"')
        return cli(*args)

    monkeypatch.setattr(p, "cli", deferred)
    result = register()
    assert result["step"] == "gateway" and not result["error"] and "自动续办" in result["hint"]
    assert not p.sessions
    assert "groupAllowFrom" not in json.loads(p.config_path.read_text())["channels"]["feishu"]
    monkeypatch.setattr(p, "cli", cli)
    result = host.sync(sid)
    assert result["step"] == "ready" and result["display_name"] == "王经理"
    assert len(p.feishu.groups) == len(p.sessions) == 1
    workspace = p.root / "workspaces" / agent
    brief = (workspace / "AGENTS.md").read_text()
    assert f"策略 #{sid}" in brief
    assert all(term in brief for term in ("strathive-manager", "strathive-data-service", "飞书", "自主唤醒"))
    assert not p.jobs  # Only the manager knows the mandate and its execution cadence.
    entry = json.loads(p.config_path.read_text())["agents"]["entries"][agent]
    assert entry["identity"]["name"] == "王经理" and entry["model"] == model
    assert entry["models"][model]["agentRuntime"]["id"] == runtime
    assert entry["thinkingDefault"] == result["effective_thinking"] == "high"
    assert result["skills"] == ["strathive-data-service", "strathive-manager-openclaw"]
    assert register()["step"] == "ready"
    assert host.route(sid) in p.sessions


def test_missing_metadata_is_advisory_but_wrong_model_never_receives_welcome(host, ledger, monkeypatch):
    from strathive.coordination.supervision import follow_up

    sid = ledger.create_strategy("网格")["id"]
    p = host.platform
    cli = p.cli
    metadata = {"model": "other", "modelProvider": "openai"}

    def probe(*args):
        if args[0] == "skills":
            raise TimeoutError
        if args[:3] == ("gateway", "call", "sessions.list"):
            return {"sessions": [dict(key=json.loads(args[-1])["search"], **metadata)]}
        return cli(*args)

    monkeypatch.setattr(p, "cli", probe)
    assert host.register(sid, "managed", model="openai/demo", runtime="codex")["error"] == "session_mismatch"
    follow_up(host, sid, 0)
    assert not p.turns
    metadata.clear()
    result = host.sync(sid)
    assert result["step"] == "ready" and result["runtime"] == "codex"
    assert result["verification_warning"] == "skills_unverified,session_unverified"


def test_welcome_once_with_verified_session_and_skills(host, ledger, monkeypatch):
    from strathive.coordination.supervision import follow_up, retry_welcome
    sid = ledger.create_strategy("入职")["id"]
    p = host.platform
    assert host.register(sid, "managed", thinking="random")["error"] == "invalid_thinking"
    assert not p.feishu.groups
    p.override = "medium"
    result = host.register(sid, "managed", thinking="high")
    assert result["step"] == "ready" and result["verification_warning"] == "thinking_mismatch"
    p.override = None
    with monkeypatch.context() as m:
        cli = p.cli
        m.setattr(p, "cli", lambda *args: {"skills": []} if args[0] == "skills" else cli(*args))
        result = host.register(sid, "managed", thinking="high")
        assert result["step"] == "ready" and result["verification_warning"] == "skills_missing"
    assert not host.register(sid, "managed", thinking="high")["verification_warning"]
    follow_up(host, sid, 0)
    assert host.registry.get(sid).welcome == "sent"
    host.register(sid, "managed", display_name="杨经理")
    follow_up(host, sid, 0)
    assert len(p.turns) == len(p.feishu.groups) == 1
    turn = p.turns[0]
    assert turn["sessionKey"] == host.route(sid) and turn["replyTo"] == "chat:" + host.registry.get(sid).chat and turn["deliver"]
    assert "strathive-manager-openclaw" in turn["message"] and "strathive-data-service" in turn["message"]
    with pytest.raises(LedgerError):
        retry_welcome(host, sid)


def test_welcome_ambiguous_stays_silent_until_explicit_retry(host, ledger, monkeypatch):
    from strathive.coordination.supervision import follow_up, retry_welcome
    _, _, sid = setup_strategy(ledger)
    p = host.platform
    host.register(sid, "managed")
    with monkeypatch.context() as m:
        def timeout(*args):
            assert host.registry.get(sid).welcome == "sending"
            raise TimeoutError()
        m.setattr(p, "dispatch", timeout)
        follow_up(host, sid, 0)
    assert host.registry.get(sid).welcome == "unknown"
    follow_up(host, sid, 0)
    follow_up(host, sid, 0)
    assert not p.turns
    retry_welcome(host, sid)
    follow_up(host, sid, 0)
    assert host.registry.get(sid).welcome == "sent"
    host.register(sid, "external", transfer=True)
    follow_up(host, sid, 0)
    assert len(p.turns) == 1 and p.turns[0]["deliver"]


def test_existing_manager_review_updates_without_agent_turns(host, ledger):
    from strathive.coordination.supervision import follow_up

    _, _, sid = setup_strategy(ledger)
    p = host.platform
    assert host.register(sid, "managed")["step"] == "ready"
    item = host.registry.get(sid)
    item.welcome = "existing"
    # Prior versions persisted the last AI notification. An old timestamp must not trigger a new one.
    item.notice, item.notice_at, item.notice_result = "daily", 1, "completed"
    host.registry.save(item)
    plan = p.root / "workspaces" / host.registry.name(sid) / "WAKE.json"
    for value, expected in [(None, "unreported"), ({"mode": "waiting"}, "waiting"),
                            ({"mode": "task", "next_at": "2099-01-01T12:00:00+08:00"}, "declared")]:
        if value:
            plan.write_text(json.dumps(value))
        result = host.sync(sid)
        assert result["step"] == "ready" and result["review"]["wake"] == expected
        assert result["review"]["issues"] == ([] if expected == "declared" else [expected])
        follow_up(host, sid, 0)
        assert not p.turns
    assert host.registry.get(sid).notice_at == 1


def test_watchdog_plan_and_actual_execution(tmp_path):
    from strathive.coordination.supervision import assess
    plan = tmp_path / "WAKE.json"
    detail = {"identity": {"status": "draft"}}
    def review(jobs=()):
        return assess(tmp_path, jobs, detail, 1000)
    assert review()["issues"] == []
    plan.write_text('{"mode":"waiting"}')
    assert review()["issues"] == []
    detail["identity"]["status"] = "active"
    plan.write_text('{"mode":"task","next_at":"1970-01-01T00:10:00Z"}')
    assert review()["issues"] == ["overdue"]
    plan.write_text('{"mode":"cron","job_id":"a"}')
    assert review([{"id":"b"}])["issues"] == ["job_missing"]
    jobs = [{"id":"a", "state":{"nextRunAtMs": 1100000}}]
    assert review(jobs)["wake"] == "scheduled"
    detail["monitoring"] = {"execution_health":{"status":"overdue"}}
    assert review(jobs)["issues"] == ["activity_overdue"]
    jobs[0]["state"]["lastRunStatus"] = "error"
    assert "job_failed" in review(jobs)["issues"]
    detail["identity"]["status"] = "paused"
    assert not review(jobs)["issues"]


def test_existing_manager_skill_migration(host, ledger):
    from strathive.coordination.hosting import Assignment
    from strathive.coordination.supervision import follow_up
    sid = ledger.create_strategy("旧经理")["id"]
    p = host.platform
    agent = host.registry.name(sid)
    path = p.root / "workspaces" / agent
    legacy = path / "skills/strathive-manager"
    legacy.mkdir(parents=True)
    (legacy / "SKILL.md").write_text("原有自定义内容")
    host.registry.save(Assignment.load(json.dumps({"strategy": sid, "mode": "managed"})))
    assert host.sync(sid)["welcome"] == "existing"
    follow_up(host, sid, 0)
    assert not p.turns and not legacy.exists()
    assert next((p.root / "backups").glob("*-manager-*/SKILL.md")).read_text() == "原有自定义内容"
    managed = path / "skills/strathive-manager-openclaw"
    (managed / "SKILL.md").write_text("旧版")
    (managed / "scripts/check_wake.py").unlink()
    (path / "tick.sh").write_text("自管调度")
    assert host.sync(sid)["welcome"] == "existing"
    assert "final=false" in (managed / "SKILL.md").read_text()
    assert (managed / "scripts/check_wake.py").is_file()
    assert (managed / "references/wake.md").is_file()
    assert (path / "tick.sh").read_text() == "自管调度"
    assert not p.turns


def test_managed_access_backfill_and_retirement(host, ledger, tmp_path):
    from strathive.coordination import check, manager_data
    from strathive.coordination.supervision import follow_up

    sid = ledger.create_strategy("存量")["id"]
    p = host.platform
    agent = host.registry.name(sid)
    workspace = p.root / "workspaces" / agent
    real = tmp_path / "research"
    real.mkdir()
    workspace.parent.mkdir(exist_ok=True)
    workspace.symlink_to(real, target_is_directory=True)
    assert host.register(sid, "managed")["step"] == "ready"
    follow_up(host, sid, 0)
    original = host.registry.get(sid)
    token = p.token_file(agent).read_text().strip()
    cfg = json.loads(p.config_path.read_text())
    tools = cfg["agents"]["entries"][agent]["tools"]
    assert tools["agentToAgent"]["send"] == ["main"]
    assert "sessions_send" in tools["alsoAllow"]
    # Simulate a pre-upgrade manager with an unrelated allowance and private notes.
    tools["agentToAgent"]["send"] = ["data", "instruction", "sh-aaaaaaaaaaaa-4", "*"]
    tools["alsoAllow"].remove("sessions_send")
    tools["alsoAllow"].append("custom_tool")
    p.config_path.write_text(json.dumps(cfg))
    notes = real / "TOOLS.md"
    notes.write_text("我自己的工具说明\n")
    wake = real / "WAKE.json"
    wake.write_text('{"mode":"waiting"}')
    direct = "agent:main:feishu:direct:owner"
    p.sessions[direct] = {"key": direct}

    def audit():
        return check._manager_access(p, host.registry, json.loads(p.config_path.read_text()), access.load())

    assert audit()[1]["failing"][sid] == ["communication", "workspace"]
    assert host.sync(sid)["step"] == "ready"
    assert audit()[0]
    assert workspace.is_symlink() and notes.read_text().endswith("我自己的工具说明\n")
    assert "http://127.0.0.1:9876" in notes.read_text() and "/mcp" not in notes.read_text()
    assert direct in notes.read_text() and token not in notes.read_text()
    entry = json.loads(p.config_path.read_text())["agents"]["entries"][agent]
    assert entry["tools"]["agentToAgent"]["send"] == ["main"]
    assert "custom_tool" in entry["tools"]["alsoAllow"]
    stamps = [file.stat().st_mtime_ns for file in (notes, p.config_path, wake)]
    assert host.sync(sid)["step"] == "ready"
    follow_up(host, sid, 0)
    assert stamps == [file.stat().st_mtime_ns for file in (notes, p.config_path, wake)]
    assert len(p.turns) == len(p.feishu.groups) == 1 and host.registry.get(sid).chat == original.chat
    assert p.token_file(agent).read_text().strip() == token
    p.sessions.pop(direct)
    assert audit()[1]["failing"][sid] == ["session"]
    notes.write_text(notes.read_text() + "追加的笔记")
    assert host.register(sid, "external", transfer=True)["step"] == "ready"
    assert audit()[0] and direct not in notes.read_text() and manager_data.BEGIN not in notes.read_text()
    assert notes.read_text().endswith("我自己的工具说明\n追加的笔记")
    cfg = json.loads(p.config_path.read_text())
    assert not cfg["agents"]["entries"][agent]["tools"]["agentToAgent"]["send"]
    cfg["agents"]["entries"]["main"]["tools"]["agentToAgent"]["send"].append(agent)
    p.config_path.write_text(json.dumps(cfg))
    assert audit()[1]["failing"][sid] == ["stale_route"]


def test_manager_data_launcher_uses_live_identity(host, service, tmp_path):
    import shlex
    import subprocess
    from strathive.coordination import check
    from strathive.coordination.platform import atomic

    ledger, url = service
    p = host.platform
    sid = ledger.create_strategy("脚本")["id"]
    config = tmp_path / "custom config.json"
    config.write_text(json.dumps(dict(mcp=url, instance=host.registry.instance)))
    p.cfg.update(mcp=url, config_path=config)
    assert host.register(sid, "managed")["step"] == "ready"
    agent = host.registry.name(sid)
    workspace = p.root / "workspaces" / agent
    note = (workspace / "TOOLS.md").read_text()
    command = shlex.split(note.split("```sh\n")[1].splitlines()[0])
    script = workspace / "research.py"
    script.write_text("""
import os, sys, urllib.request
assert sys.argv[1:] == ['option with spaces']
url = os.environ['STRATHIVE_URL'] + '/api/v2/tools'
auth = 'Bearer ' + os.environ['STRATHIVE_TOKEN']
request = urllib.request.Request(url, headers={'Authorization': auth})
with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=5) as reply:
    assert b'history_bars' in reply.read()
print('ok')
""")

    def run(ok=True, cwd=workspace):
        result = subprocess.run([*command, "option with spaces"], cwd=cwd, capture_output=True, text=True, timeout=15)
        assert (result.returncode == 0) == ok, result.stderr
        assert result.stdout == ("ok\n" if ok else "")
        assert p.token_file(agent).read_text().strip() not in result.stderr + result.stdout + note

    run()
    other = ledger.create_strategy("不同工作区")["id"]
    assert host.register(other, "managed")["step"] == "ready"
    other_dir = p.root / "workspaces" / host.registry.name(other)
    (other_dir / "research.py").write_text(script.read_text())
    run(False, other_dir)
    token_file = p.token_file(agent)
    old = token_file.read_text()
    access.grant(access.load(), agent, [], strategies=[sid], roles=["strategy"], rotate=True,
                 deliver=lambda new: atomic(token_file, new))
    assert token_file.read_text() != old
    run()
    token_file.chmod(0o644)
    run(False)
    report = check._manager_access(p, host.registry, json.loads(p.config_path.read_text()), access.load())
    assert "credential" in report[1]["failing"][sid]
    token_file.chmod(0o600)
    valid = token_file.read_text()
    atomic(token_file, access.grant(access.load(), "other", [], strategies=[sid + 1], roles=["strategy"]))
    run(False)
    atomic(token_file, valid)
    assert host.register(sid, "external", transfer=True)["step"] == "ready"
    run(False)


def test_channel_reload_does_not_delay_new_agent_or_welcome(host, ledger, monkeypatch):
    """Simulate Gateway deferring Feishu changes while background exec sessions run (#76)."""
    from strathive.coordination.supervision import follow_up

    sid = ledger.create_strategy("网格")["id"]
    p = host.platform
    live = json.loads(p.config_path.read_text())
    write, cli = p._write, p.cli

    def reload(previous, cfg):
        nonlocal live
        text = write(previous, cfg)
        if cfg["channels"] == live["channels"]:
            live = json.loads(p.config_path.read_text())
        return text

    def gateway(*args):
        if args[:3] == ("gateway", "call", "agents.list"):
            return {"agents": [{"id": name} for name in live["agents"]["entries"]]}
        if args[:3] == ("gateway", "call", "sessions.create"):
            assert json.loads(args[-1])["agentId"] in live["agents"]["entries"]
        return cli(*args)

    monkeypatch.setattr(p, "_write", reload)
    monkeypatch.setattr(p, "cli", gateway)
    result = host.register(sid, "managed", model="openai/demo", runtime="codex", thinking="high")
    assert result["step"] == "ready", (result["step"], result["error"])
    assert live["agents"]["entries"][result["agent"]]["model"] == "openai/demo"
    installed = json.loads(p.config_path.read_text())
    assert "groupAllowFrom" not in installed["channels"]["feishu"]
    assert live == installed
    assert any(b["agentId"] == result["agent"] and b["match"]["peer"]["id"] == result["chat"]
               for b in live["bindings"])
    follow_up(host, sid, 0)
    follow_up(host, sid, 0)
    assert len(p.turns) == len(p.feishu.groups) == 1


def test_concurrent_config_change_during_binding_is_preserved(host, ledger, monkeypatch):
    sid = ledger.create_strategy("网格")["id"]
    p = host.platform
    assert host.register(sid, "managed")["step"] == "ready"
    session = p.session

    def edit(agent, chat):
        session(agent, chat)
        cfg = json.loads(p.config_path.read_text())
        cfg["agents"]["entries"]["main"]["name"] = "用户设置"
        p.config_path.write_text(json.dumps(cfg))

    with monkeypatch.context() as patch:
        patch.setattr(p, "session", edit)
        result = host.set_mention(sid, False)
    assert result["error"] == "config_conflict" and not p.turns
    assert host.sync(sid)["step"] == "ready" and len(p.feishu.groups) == 1
    assert json.loads(p.config_path.read_text())["agents"]["entries"]["main"]["name"] == "用户设置"


def test_owner_only_groups_survive_upgrade_and_never_recreate_chat_lists(host, ledger):
    p = host.platform
    cfg = json.loads(p.config_path.read_text())
    channel = cfg["channels"]["feishu"]
    channel.update(groupPolicy="allowlist", groupAllowFrom=["oc_desk"], defaultAccount="main",
                   accounts={"main": {"groupPolicy": "allowlist", "groupAllowFrom": ["oc_desk"]}, "other": {}})
    p.config_path.write_text(json.dumps(cfg))
    p.install()
    before = json.loads(p.config_path.read_text())["channels"]["feishu"]
    assert before["accounts"]["other"] == {"groupPolicy": "allowlist", "groupAllowFrom": ["oc_desk"]}
    for scope in (before, before["accounts"]["main"]):
        assert scope["groupPolicy"] == "open" and "groupAllowFrom" not in scope
    _, _, sid = setup_strategy(ledger)
    assert host.register(sid, "managed")["step"] == "ready"
    assert host.sync(sid)["step"] == "ready"
    host.register(sid, "external", transfer=True)
    assert json.loads(p.config_path.read_text())["channels"]["feishu"] == before


def test_open_groups_cannot_override_owner_only_sender(host):
    p = host.platform
    cfg = json.loads(p.config_path.read_text())
    cfg["channels"]["feishu"]["groups"] = {"*": {"allowFrom": ["someone"]}}
    with pytest.raises(LedgerError, match="sender"):
        p.prepare(cfg)


def test_later_diagnostic_failure_preserves_session_until_retired(host, ledger):
    sid = ledger.create_strategy("existing")["id"]
    assert host.register(sid, "managed", chat="oc_existing")["step"] == "ready"
    route = host.route(sid)
    item = host.registry.get(sid)
    item.welcome = "sent"
    item.step = "session"
    item.error = "unavailable"
    host.registry.save(item)
    assert host.route(sid) == route
    item.step = "dismissed"
    host.registry.save(item)
    with pytest.raises(LedgerError):
        host.route(sid)


def test_family_group_members_do_not_gate_sync_or_delivery(host, ledger, monkeypatch):
    from strathive.coordination.supervision import follow_up

    sid = ledger.create_strategy("家庭策略")["id"]
    p = host.platform
    group = {"chat_type": "private", "user_count": "1", "bot_count": "1"}
    probes = []

    def request(method, path, **kwargs):
        assert (method, path) == ("GET", "im/v1/chats/oc_family")
        probes.append(path)
        return group.copy()

    p.feishu = Feishu("owner", "app", "test")
    monkeypatch.setattr(p.feishu, "request", request)
    assert host.register(sid, "managed", chat="oc_family")["step"] == "ready"
    route = host.route(sid)
    group.update(user_count="3", bot_count="2")
    assert host.sync(sid)["step"] == "ready"
    follow_up(host, sid, 0)
    group.clear()
    assert host.sync(sid)["step"] == "ready"
    follow_up(host, sid, 0)
    assert host.route(sid) == route
    assert [turn["replyTo"] for turn in p.turns] == ["chat:oc_family"]
    assert json.loads(p.config_path.read_text())["channels"]["feishu"]["groupSenderAllowFrom"] == ["owner"]
    assert not probes
