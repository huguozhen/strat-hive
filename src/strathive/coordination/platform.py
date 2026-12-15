"""Local OpenClaw and Feishu adapters. Run under the service operator account."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import uuid

import httpx

from strathive.core.rules import require
from strathive.remote import access


def atomic(path, text):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w") as out:
            out.write(text)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


class Feishu:
    def __init__(self, owner, app_id, secret):
        self.owner, self.app_id, self.secret = owner, app_id, secret

    def token(self):
        return self.request("POST", "auth/v3/tenant_access_token/internal", auth=False,
                            json={"app_id": self.app_id, "app_secret": self.secret})["tenant_access_token"]

    def request(self, method, path, *, auth=True, **options):
        headers = {"Authorization": "Bearer " + self.token()} if auth else {}
        r = httpx.request(method, "https://open.feishu.cn/open-apis/" + path, headers=headers,
                          timeout=4, trust_env=False, follow_redirects=False, **options)
        r.raise_for_status()
        data = r.json()
        require(data["code"] == 0, "Feishu request rejected", f"feishu_{data['code']}")
        return data["data"] if auth else data

    def read_reply(self, message, chat, parent):
        items = self.request("GET", "im/v1/messages/" + message)["items"]
        require(len(items) == 1, "message missing")
        row = items[0]
        require(row["message_id"] == message and row["chat_id"] == chat and row["sender"]["id"] == self.owner
                and row["sender"]["sender_type"] == "user" and not row.get("deleted"),
                "sender or group mismatch", "forbidden")
        require(row["msg_type"] in {"text", "image", "post"}, "请用文字或图片提供回单。")
        actual = row.get("parent_id") or None
        require(not parent or parent == actual, "引用与原消息不符，请重新核对。")
        if row["msg_type"] != "text":
            # Rich content can inform a draft, never authorize one.
            return dict(parent=actual, text="")
        text = json.loads(row["body"]["content"])["text"]
        for mention in row.get("mentions") or []:
            text = text.replace(mention["key"], "")
        return dict(parent=actual, text=text.strip())

    def verify(self, chat):
        info = self.request("GET", "im/v1/chats/" + chat)
        require(info["chat_type"] == "private" and int(info["bot_count"]) == int(info["user_count"]) == 1,
                "expected private group with one bot and one member", "verify_group")

    def create(self, name, key):
        data = self.request("POST", "im/v1/chats",
                            params={"user_id_type": "open_id", "uuid": str(uuid.uuid5(uuid.NAMESPACE_URL, key))},
                            json={"name": name, "chat_mode": "group", "chat_type": "private",
                                  "user_id_list": [self.owner]})
        return data["chat_id"]


class Platform:
    def __init__(self, cfg, directory, feishu):
        self.cfg, self.root, self.feishu = cfg, directory, feishu
        self.config_path = Path(cfg["openclaw_config"])

    def cli(self, *args):
        output = subprocess.run([self.cfg["openclaw"], *args, "--json"], capture_output=True,
                                text=True, check=True, timeout=55)
        return json.loads(output.stdout)

    def token_file(self, agent):
        return self.root / "credentials" / (agent + ".token")

    def credential(self, agent, sid, *, issue):
        path = self.token_file(agent)
        config = access.load()
        if agent in config.get("agents", {}):
            require(path.is_file(), "missing token; rotate explicitly", "missing_credential")
            found = access.authenticate(config, path.read_text().strip())
            require(found and found.name == agent and found.strategies == {sid}
                    and found.grants == set(access.ROLES["strategy"]), "credential mismatch", "credential_mismatch")
            return
        require(issue and not path.exists(), "revoked credential; inspect before reissuing", "credential_revoked")
        require(self.cfg.get("issue_credentials") is True, "manual grant required", "grant_required")
        access.grant(config, agent, [], roles=["strategy"], strategies=[sid],
                     deliver=lambda token: atomic(path, token + "\n"))

    def revoke(self, agent, sid):
        config = access.load()
        entry = config.get("agents", {}).get(agent)
        if entry:
            require(entry["strategies"] == [sid] and set(entry["grants"]) == set(access.ROLES["strategy"]),
                    "refusing to revoke unrelated credential")
            access.revoke(config, agent)
        self.token_file(agent).unlink(missing_ok=True)

    def skill(self, workspace, role):
        name = "strathive-" + role
        shutil.copytree(Path(self.cfg["skills"]) / name, workspace / "skills" / name, dirs_exist_ok=True)

    def workspace(self, agent, sid):
        path = self.root / "workspaces" / agent
        self.skill(path, "manager")
        atomic(path / "AGENTS.md", f"你是策略 #{sid} 的投资经理。按 strathive-manager 工作。"
               "先用 strathive_call 查本策略。不得管理其他策略或操作系统。\n")

    def group(self, agent, sid, title):
        # A lost create response must be reconciled manually before issuing another invitation.
        pending = self.root / (agent + ".group")
        if pending.exists():
            chat = pending.read_text().strip()
            require(chat.startswith("oc_"), "verify unknown Feishu creation outcome", "group_uncertain")
            return chat
        atomic(pending, "pending")
        chat = self.feishu.create(f"StratHive · #{sid} {title[:24]}", self.feishu.app_id + agent)
        atomic(pending, chat)
        return chat

    def _write(self, previous, cfg):
        content = json.dumps(cfg, ensure_ascii=False, indent=2) + "\n"
        if json.loads(previous) != cfg:
            require(self.config_path.read_text() == previous, "concurrent OpenClaw edit", "config_conflict")
            atomic(self.config_path, content)

    def install(self):
        original = self.config_path.read_text()
        cfg = json.loads(original)
        desk = self.cfg["desk"]
        self.feishu.verify(desk)
        channel = cfg["channels"]["feishu"]
        require(channel["allowFrom"] == channel["groupSenderAllowFrom"] == [self.feishu.owner]
                and channel["groupPolicy"] == channel["dmPolicy"] == "allowlist"
                and channel.get("requireMention") is True, "dedicated owner-only Feishu profile required")
        entries = cfg["agents"]["entries"]
        main = entries["main"]
        path = Path(main["workspace"])
        self.skill(path, "assistant")
        if self.cfg.get("admin_skill", True):
            self.skill(path, "admin")
        desk_path = self.root / "workspaces" / "instruction"
        self.skill(desk_path, "instruction")
        # The minimal profile has no filesystem tool to open SKILL.md.
        skill = desk_path / "skills" / "strathive-instruction" / "SKILL.md"
        atomic(desk_path / "AGENTS.md", skill.read_text().split("---", 2)[-1].strip() + "\n")
        entries["instruction"] = dict(name="指令中台", workspace=str(desk_path),
                                      tools={"profile": "minimal", "alsoAllow": ["strathive_desk"], "agentToAgent": {"send": []}})
        plugins = cfg["plugins"]
        plugin = "strathive-bridge"
        add(plugins["allow"], plugin)
        add(plugins.setdefault("load", {}).setdefault("paths", []), str(Path(__file__).with_name("plugin")))
        plugins.setdefault("entries", {})[plugin] = dict(enabled=True, config=dict(
            directory=str(self.root), port=self.cfg["port"], owner=self.feishu.owner, chat=desk))
        tools = main.setdefault("tools", {})
        for tool in ["strathive_call", "strathive_host", "sessions_send"]:
            add(tools.setdefault("alsoAllow", []), tool)
        cfg["tools"]["sessions"] = {"visibility": "self"}
        global_policy = cfg["tools"].setdefault("agentToAgent", {"allow": []})
        global_policy["enabled"] = True
        add(global_policy["allow"], "main")
        tools.setdefault("agentToAgent", {}).setdefault("send", [])
        self._route(cfg, "instruction", desk)
        self._write(original, cfg)

    def _route(self, cfg, agent, chat):
        peer = dict(kind="group", id=chat)
        for b in cfg["bindings"]:
            match = b["match"]
            if match.get("channel") == "feishu" and match.get("peer") == peer:
                require(b["agentId"] == agent, "group already bound")
        add(cfg["channels"]["feishu"]["groupAllowFrom"], chat)
        binding = dict(agentId=agent, match=dict(channel="feishu", peer=peer))
        if binding not in cfg["bindings"]:
            cfg["bindings"].insert(0, binding)

    def bind(self, agent, chat):
        require(chat != self.cfg["desk"], "reserved group")
        original = self.config_path.read_text()
        cfg = json.loads(original)
        channel = cfg["channels"]["feishu"]
        require(channel.get("groupPolicy") == "allowlist" and channel.get("groupSenderAllowFrom") == [self.feishu.owner]
                and not channel.get("groups", {}).get(chat), "verify group access")
        entries = cfg["agents"]["entries"]
        workspace = str(self.root / "workspaces" / agent)
        require(agent not in entries or entries[agent]["workspace"] == workspace, "agent collision")
        self.feishu.verify(chat)
        entries[agent] = dict(name="投资经理 " + agent, workspace=workspace,
                              tools={"profile": "minimal", "alsoAllow": ["strathive_call"],
                                     "agentToAgent": {"send": []}})
        self._route(cfg, agent, chat)
        add(cfg["tools"]["agentToAgent"]["allow"], agent)
        add(entries["main"]["tools"]["agentToAgent"]["send"], agent)
        self._write(original, cfg)

    def detach(self, agent, chat):
        if not chat:
            return
        original = self.config_path.read_text()
        cfg = json.loads(original)
        entries = cfg["agents"]["entries"]
        if agent not in entries:
            return
        for values in (cfg["tools"]["agentToAgent"]["allow"], entries["main"]["tools"]["agentToAgent"]["send"]):
            if agent in values:
                values.remove(agent)
        cfg["bindings"] = [b for b in cfg["bindings"] if b["agentId"] != agent]
        groups = cfg["channels"]["feishu"]["groupAllowFrom"]
        if chat in groups:
            groups.remove(chat)
        entries[agent]["tools"]["alsoAllow"] = []
        self._write(original, cfg)

    def session(self, agent, chat):
        key = f"agent:{agent}:feishu:group:{chat}"
        sessions = self.cli("sessions", "--agent", agent)["sessions"]
        if not any(s["key"] == key for s in sessions):
            created = self.cli("gateway", "call", "sessions.create", "--params",
                               json.dumps({"key": key, "agentId": agent}))
            require(created.get("key") == key, "failed to initialize session")

    def schedule(self, agent, chat, wanted):
        prefix = "strathive." + agent + "."
        desired = {}
        for kind, value in wanted.items():
            message = (f"策略 #{agent.split('-')[-1]}，先用 strathive_call 查策略状态、当前版本、未结指令和活动。"
                       "状态不符时仅返回 NO_REPLY。按 strathive-manager 执行。")
            if kind == "report":
                message += "非已结束状态下向本人汇报进展，标明数据时间和缺口，不提交指令。"
                hour, minute = value.split(":")
                options = ["--cron", f"{minute} {hour} * * *", "--tz", "Asia/Shanghai",
                           "--announce", "--channel", "feishu", "--account", "default", "--to", chat]
            else:
                message += ("仅清仓中检查退出和减仓。" if kind == "exit" else "仅运行中按方法检查。")
                message += "处理新增事件，完成后记录 decision 或 no_signal 活动及 next_after，失败记录原因。"
                options = ["--every", f"{value}s", "--no-deliver"]
            fingerprint = hashlib.sha256(json.dumps([options, message]).encode()).hexdigest()[:12]
            desired[prefix + kind + "." + fingerprint] = (kind, message, options)
        jobs = {}
        for job in self.cli("cron", "list", "--all", "--agent", agent)["jobs"]:
            name = job["name"]
            if not name.startswith(prefix) or job.get("agentId") != agent:
                continue
            if name not in desired or not job["enabled"] or job.get("reauthorizationRequired"):
                self.cli("cron", "rm", job["id"])
            else:
                kind, _, _ = desired.pop(name)
                jobs[kind] = job["id"]
        for name, (kind, message, options) in desired.items():
            job = self.cli("cron", "add", "--agent", agent, "--name", name, "--session", "isolated",
                           "--tools", "strathive_call", "--message", message, *options)
            jobs[kind] = job["id"]
        return jobs


def add(values, value):
    if value not in values:
        values.append(value)
