"""Read-only preflight and acceptance checks. Reports facts and file names, never secret values."""
import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from urllib.parse import urlsplit

from strathive import schedule
from strathive.core.rules import LedgerError, require
from strathive.remote import access, notify
from . import feishu_replies, manager_data
from .data_agent import group_key, routes
from .hosting import Registry
from .platform import desk_tools, feishu_account, feishu_credentials, feishu_scopes, openclaw_command, verify_owner_token

UNIT = "strathive-bridge"
ASSISTANT = {"strategy_create", "strategy_start", "account_open"}
DESK = {"trade_record", "instruction_transition"}


class Report:
    def __init__(self):
        self.checks = []

    def add(self, name, ok, detail=None, *, warn=False):
        self.checks.append({"check": name, "status": "ok" if ok else ("warn" if warn else "fail"),
                            **({"detail": detail} if detail is not None else {})})

    def guard(self, name, call, **options):
        try:
            ok, detail = call()
        except Exception as exc:  # report and continue; a check must never stop the others
            ok, detail = False, f"{type(exc).__name__}: {str(exc)[:200]}"
        self.add(name, ok, detail, **options)


def private(path):
    return path.is_file() and path.stat().st_mode & 0o077 == 0


def run(cfg, root, platform):
    from .projection import health
    report = Report()
    report.guard("desk.cards", lambda: health(root), warn=True)
    files = {"assistant_token": Path(cfg["assistant_token"]), "instruction_token": Path(cfg["instruction_token"]),
             "webhook_secret": Path(cfg["webhook_secret"]), "bridge_token": root / "bridge.token"}
    for name, path in files.items():
        report.add(f"file.{name}", private(path), str(path) if not path.is_file() else
                   ("0600" if private(path) else "permissions too open"))
    report.guard("feishu.credentials", lambda: (True, feishu_credentials(cfg["openclaw_config"])[2]))
    report.guard("openclaw.version", lambda: _openclaw_version(cfg))
    report.guard("openclaw.validate", lambda: _validate(cfg))
    oc = _read(cfg["openclaw_config"])
    report.guard("openclaw.plugin", lambda: _plugin(cfg, root, oc))
    report.guard("openclaw.feishu_replies", lambda: feishu_replies.check(platform, oc))
    report.guard("openclaw.agents", lambda: _agents(cfg, root, oc))
    report.guard("openclaw.desk_tools", lambda: _desk_tools(oc))
    report.guard("openclaw.main_tools", lambda: _main_tools(oc), warn=True)
    remote = access.load()
    report.guard("mcp.assistant", lambda: _role(cfg, "assistant_token", ASSISTANT, DESK))
    report.guard("mcp.instruction", lambda: _role(cfg, "instruction_token", DESK, ASSISTANT))
    report.guard("notify.subscription", lambda: _subscription(cfg, remote))
    report.guard("notify.single_receiver", lambda: _single_receiver(cfg, remote))
    registry = (Registry(root / "hosting.db", cfg["instance"], readonly=True)
                if (root / "hosting.db").exists() else None)
    from .ownership import token_path
    owner_path = token_path(platform)
    if owner_path.exists():
        report.guard("mcp.owner", lambda: _owner(cfg, owner_path, remote))
    else:
        # Missing credentials also fail hosting.access if a live appointment requires them.
        report.add("mcp.owner", False, "未配置用户确认凭证，无法启用投资助理。", warn=True)
    report.guard("hosting.assignments", lambda: _assignments(registry))
    report.guard("hosting.access", lambda: _manager_access(platform, registry, oc, remote))
    report.guard("openclaw.cron", lambda: _cron(platform, registry, oc))
    report.guard("coordinator.single", lambda: _single(root))
    report.guard("coordinator.service", lambda: _unit(UNIT), warn=True)
    report.guard("strathive.service", lambda: _unit("strathive-remote"), warn=True)
    failed = [c["check"] for c in report.checks if c["status"] == "fail"]
    return {"ok": not failed, "failed": failed, "checks": report.checks}


def _read(path):
    return json.loads(Path(path).read_text())


def _openclaw(cfg, *args, timeout=55):
    return subprocess.run([*openclaw_command(cfg), *args], capture_output=True, text=True, timeout=timeout)


def _openclaw_version(cfg):
    out = _openclaw(cfg, "--version")
    return out.returncode == 0, (out.stdout.strip().splitlines() or [""])[0][:80]


def _validate(cfg):
    out = _openclaw(cfg, "config", "validate")
    return out.returncode == 0, (out.stdout + out.stderr).strip().splitlines()[-1][:200] if out.returncode else "valid"


def _plugin(cfg, root, oc):
    entry = oc.get("plugins", {}).get("entries", {}).get("strathive-bridge", {})
    expected = dict(directory=str(root), port=cfg["port"], owner=cfg["owner"], chat=cfg["desk"])
    paths = oc.get("plugins", {}).get("load", {}).get("paths", [])
    plugin = str(Path(__file__).with_name("plugin"))
    allow = oc.get("plugins", {}).get("allow")
    ok = entry.get("enabled") is True and entry.get("config") == expected and plugin in paths and (
        allow is None or "strathive-bridge" in allow)
    stale = [p for p in paths if p.endswith("coordination/plugin") and p != plugin]
    return ok and not stale, {"loaded_from": plugin, "stale_paths": stale} if stale or not ok else "configured"


def _desk_tools(oc):
    tools = oc.get("agents", {}).get("entries", {}).get("instruction", {}).get("tools", {})
    allowed = set(tools.get("alsoAllow", []))
    expected = set(desk_tools())
    entries = oc.get("agents", {}).get("entries", {})
    if "data" in entries and tools.get("agentToAgent", {}).get("send") == ["data"]:
        expected.add("sessions_send")
    if allowed != expected or tools.get("profile") != "minimal":
        return False, dict(missing=sorted(expected - allowed), unexpected=sorted(allowed - expected),
                           fix="重新运行 strathive-bridge install，重启 OpenClaw Gateway")
    return True, sorted(expected)


def _agents(cfg, root, oc):
    entries = oc.get("agents", {}).get("entries", {})
    desk = entries.get("instruction", {})
    bound = [b for b in oc.get("bindings", []) if b.get("match", {}).get("peer") == {"kind": "group", "id": cfg["desk"]}]
    channel = oc.get("channels", {}).get("feishu", {})
    account = feishu_account(channel)
    # A group binding only applies to the account it names; omitted means "default" (issue #41).
    misrouted = sorted(b["agentId"] for b in oc.get("bindings", [])
                       if b.get("match", {}).get("channel") == "feishu" and (b["match"].get("peer") or {}).get("kind") == "group"
                       and b["match"].get("accountId", "default") not in (account, "*"))
    multi = len(entries) > 1 and oc.get("agents", {}).get("ownership") != "explicit" and not any(
        isinstance(e, dict) and e.get("default") is True for e in entries.values())
    ok = ("main" in entries and desk.get("workspace") == str(root / "workspaces" / "instruction")
          and [b["agentId"] for b in bound] == ["instruction"] and channel.get("allowFrom") == [cfg["owner"]]
          and channel.get("groupSenderAllowFrom") == [cfg["owner"]] and channel.get("requireMention") is True)
    for scope in feishu_scopes(channel):
        ok = ok and (scope.get("groupPolicy", channel.get("groupPolicy")) == "open"
                     and "groupAllowFrom" not in scope
                     and scope.get("groupSenderAllowFrom", [cfg["owner"]]) == [cfg["owner"]]
                     and all(not v.get("allowFrom") or v["allowFrom"] == [cfg["owner"]]
                             for v in (scope.get("groups") or {}).values()))
    # Groups where the owner may talk without @: only manager groups, never the desk.
    routes = {b["match"]["peer"]["id"]: b["agentId"] for b in oc.get("bindings", [])
              if b.get("match", {}).get("channel") == "feishu" and (b["match"].get("peer") or {}).get("kind") == "group"}
    free = sorted(chat for chat, value in (channel.get("groups") or {}).items()
                  if isinstance(value, dict) and value.get("requireMention") is False)
    ok = ok and all(chat != cfg["desk"] and routes.get(chat, "").startswith("sh-") for chat in free)
    ok = ok and not misrouted and not multi
    detail = {"agents": sorted(entries), "desk_bindings": len(bound), "feishu_account": account}
    if misrouted:
        detail["wrong_account"] = misrouted
    if multi:
        detail["ownership"] = "missing: OpenClaw rejects several agents without agents.ownership"
    if free:
        detail["free_talk"] = {chat: routes.get(chat) for chat in free}
        detail["hint"] = "免 @ 需要飞书应用已开通接收群内全部消息的权限"
    return ok, detail


def _main_tools(oc):
    tools = oc.get("agents", {}).get("entries", {}).get("main", {}).get("tools", {})
    profile = tools.get("profile") or oc.get("tools", {}).get("profile") or "default"
    daily = profile == "minimal" and "exec" not in tools.get("alsoAllow", [])
    return daily, {"profile": profile, "level": "daily" if daily else "admin (can run commands)"}


def _role(cfg, key, present, absent):
    from .service import mcp_client
    call = mcp_client(cfg["mcp"], cfg[key])
    names = set(call("tools/list", {}))
    if key == "instruction_token" and "trade_record" in names:
        schema = call("tools/list", {"name": "trade_record"})["trade_record"]
        if "warn_on_duplicate" not in schema.get("properties", {}):
            return False, "当前 MCP 服务缺少成交核对参数，请升级并重启 StratHive 业务服务。"
    return present <= names and not absent & names, {"tools": len(names)}


def _owner(cfg, path, remote):
    from .service import mcp_client
    verify_owner_token(path, remote)
    names = set(mcp_client(cfg["mcp"], path)("tools/list", {}))
    return names == access.GRANTS["owner_bridge"], {"tools": len(names)}


def _subscription(cfg, remote):
    entry = notify.subscriptions(remote).get(cfg["subscription"])
    if not entry:
        return False, "subscription missing"
    agent = remote.get("agents", {}).get(entry["agent"], {})
    url = urlsplit(entry["url"])
    ok = (agent.get("format_version") == 2 and "instruction_record" in agent.get("grants", ())
          and url.hostname == "127.0.0.1" and url.port == cfg["port"] and url.path == "/webhooks/strathive")
    return ok, {"agent": entry["agent"], "url": entry["url"]}


def _single_receiver(cfg, remote):
    targets = {}
    for name, entry in notify.subscriptions(remote).items():
        agent = remote.get("agents", {}).get(entry["agent"], {})
        if "instruction_record" in agent.get("grants", ()) or entry["url"].endswith("/webhooks/strathive"):
            targets[name] = entry["url"]
    return len(targets) == 1, targets


def _assignments(registry):
    if registry is None:
        return True, "no strategies registered"
    items = registry.all()
    chats = [i.chat for i in items if i.chat and i.step not in ("archived", "dismissed")]
    failing = {i.strategy: f"{i.step}: {i.error}" for i in items if i.error}
    return len(chats) == len(set(chats)) and not failing, {
        "registered": len(items), "managed": sum(i.mode == "managed" for i in items),
        "external": sum(i.mode == "external" for i in items), "failing": failing,
        "active_advisors": sum(i.role == "advisor" and i.active for i in items),
        "shared_groups": len(chats) - len(set(chats))}


def _manager_access(platform, registry, oc, remote):
    items = registry.all() if registry else []
    if not items:
        return True, "no strategies registered"
    entries = oc["agents"]["entries"]
    bound = routes(oc)
    policy = oc["tools"]["agentToAgent"]
    main = entries["main"]["tools"]
    marker = platform.root / "data.group"
    data = marker.is_file() and marker.read_text().strip() == bound.get("data")
    failures = {}

    def send(agent):
        return set(entries.get(agent, {}).get("tools", {}).get("agentToAgent", {}).get("send", []))

    sessions = None
    for item in items:
        sid = item.strategy
        agent = registry.name(sid, item)
        workspace = platform.root / "workspaces" / agent
        for prior in item.previous:
            old = prior["agent"]
            if (old in policy["allow"] or old in send("main") or old in send("data") or send(old)
                    or old in bound or old in remote.get("agents", {}) or platform.token_file(old).exists()):
                failures[sid] = ["stale_advisor"]
        if item.mode != "managed" or item.step in ("archived", "transferring", "dismissed", "dismissing"):
            if (agent in policy["allow"] or agent in send("main") or agent in send("data")
                    or send(agent) or agent in bound):
                failures[sid] = ["stale_route"]
            if (item.role == "advisor" and (item.active or agent in remote.get("agents", {})
                                            or platform.token_file(agent).exists())):
                failures.setdefault(sid, []).append("stale_advisor")
            continue
        issues = failures.get(sid, [])
        if sessions is None:
            rows = platform.cli("sessions", "--all-agents", "--limit", "all")["sessions"]
            sessions = {row["key"] for row in rows}
        if (not policy["enabled"] or oc["tools"]["sessions"]["visibility"] != "self"
                or not {"main", agent} <= set(policy["allow"]) or agent not in send("main")
                or "sessions_send" not in main.get("alsoAllow", [])
                or "sessions_send" not in entries.get(agent, {}).get("tools", {}).get("alsoAllow", [])
                or send(agent) != ({"main", "data"} if data else {"main"})
                or not item.chat or bound.get(agent) != item.chat):
            issues.append("communication")
        if ((marker.exists() or "data" in bound) != data or
                data and ("data" not in policy["allow"] or agent not in send("data")
                          or "sessions_send" not in entries["data"]["tools"].get("alsoAllow", [])
                          or group_key("data", bound["data"]) not in sessions)):
            issues.append("data_route")
        if (f"agent:main:feishu:direct:{platform.feishu.owner}" not in sessions
                or group_key(agent, item.chat) not in sessions):
            issues.append("session")
        try:
            manager_data.token_for(remote, platform.token_file(agent), agent, sid, item.role)
            if item.role == "advisor":
                platform.check_advisor(agent, sid, remote)
                if (not item.active or entries.get(agent, {}).get("skills") !=
                        ["strathive-advisor", "strathive-data-service"]
                        or not (workspace / "skills/strathive-advisor/SKILL.md").is_file()):
                    issues.append("advisor_role")
        except (OSError, ValueError, LedgerError):
            issues.append("credential")
        try:
            expected = manager_data.instructions(platform.cfg, platform.root, platform.feishu.owner, agent)
            current, updated = manager_data.tools_text(workspace / "TOOLS.md", expected)
            if current != updated or entries.get(agent, {}).get("workspace") != str(workspace):
                issues.append("workspace")
        except (OSError, ValueError, LedgerError):
            issues.append("workspace")
        if issues:
            failures[sid] = issues
    return not failures, {"failing": failures}


def _cron(platform, registry, oc):
    """StratHive no longer schedules anything: a job named strathive.* is left over from 0.5.0 or 0.5.1."""
    jobs = platform.cli("cron", "list", "--all")["jobs"]
    leftovers = [j["name"] for j in jobs if str(j.get("name", "")).startswith("strathive.")]
    if registry:
        retired = set()
        for item in registry.all():
            retired.update(previous["agent"] for previous in item.previous)
            if item.role == "advisor" and item.step in ("dismissed", "archived"):
                retired.add(registry.name(item.strategy, item))
        leftovers.extend(j["id"] for j in jobs if j.get("agentId") in retired and j.get("enabled"))
    return not leftovers, {"leftovers": leftovers} if leftovers else "none"


def _single(root):
    with (root / "operator.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True, "running"
        return False, "no coordinator process holds the directory"


def _unit(name):
    if not (schedule.unit_directory() / f"{name}.service").exists():
        return False, "not registered"
    state = dict(line.split("=", 1) for line in schedule.systemctl(
        "show", f"{name}.service", "-p", "UnitFileState,ActiveState,NRestarts").stdout.splitlines() if "=" in line)
    return state.get("ActiveState") == "active" and state.get("UnitFileState") == "enabled", state


def environment_file(path):
    path = str(path)
    require(os.path.isabs(path) and "\n" not in path, "EnvironmentFile needs an absolute single-line path")
    return path.replace("%", "%%")


def register_service(config, cfg):
    """Write the user unit; enabling stays an explicit `systemctl --user enable --now strathive-bridge`."""
    root = config.parent
    found = shutil.which(openclaw_command(cfg)[0])
    path = ":".join(dict.fromkeys(p for p in [os.path.dirname(found) if found else None,
                                                 "/usr/local/bin", "/usr/bin", "/bin"] if p))
    quote = lambda value: schedule.systemd_quote(str(value), command_arg=True)
    lines = ["[Unit]", "Description=StratHive OpenClaw coordinator", "After=network-online.target strathive-remote.service",
             "", "[Service]", "Type=simple",
             f"ExecStart={quote(sys.executable)} -I -m strathive.coordination serve --config {quote(config)}",
             f"Environment={schedule.systemd_quote('PATH=' + path)}", "UMask=0077", "Restart=on-failure",
             "RestartSec=10", "TimeoutStopSec=90"]
    if (root / "feishu.env").exists():
        # EnvironmentFile= takes a bare absolute path; quotes make systemd ignore it (issue #38).
        lines.append(f"EnvironmentFile={environment_file(root / 'feishu.env')}")
    for name in schedule.XDG:
        if name in os.environ:
            lines.append(f"Environment={schedule.systemd_quote(f'{name}={os.environ[name]}')}")
    lines += ["", "[Install]", "WantedBy=default.target", ""]
    directory = schedule.unit_directory()
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{UNIT}.service").write_text("\n".join(lines), encoding="utf-8")
    schedule.systemctl("daemon-reload")
    return {"unit": str(directory / f"{UNIT}.service"), "enable": f"systemctl --user enable --now {UNIT}"}
