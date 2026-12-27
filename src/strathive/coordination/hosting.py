"""Desired hosting state. Only strategy IDs cross the business/platform boundary."""
from contextlib import ExitStack, closing
from dataclasses import asdict, dataclass, field
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import threading
import time

from strathive.core.rules import LedgerError, require
from .supervision import assess


@dataclass
class Assignment:
    strategy: int
    mode: str
    chat: str | None = None
    status: str = ""
    step: str = "registered"
    error: str = ""
    checked: int = 0
    issued: bool = False
    display_name: str = ""
    model: str = ""
    runtime: str = ""
    hint: str = ""
    pending_model: str | None = None
    pending_name: str | None = None
    pending_runtime: str | None = None
    pending_thinking: str | None = None
    thinking: str = ""
    effective_thinking: str = ""
    skills: list[str] = field(default_factory=list)
    # Existing assignments must never be greeted on upgrade.
    welcome: str = "existing"
    review: dict = field(default_factory=dict)
    # Keep old notification metadata on upgrade. Reviews are now only read on demand.
    notice: str = ""
    notice_at: int = 0
    notice_result: str = ""
    welcome_attempt: int = 0
    loading_since: int = 0
    verify_pending: bool = False
    verification_warning: str = ""
    # False lets the owner talk in the manager's group without @. Needs the Feishu "all group messages" scope.
    mention: bool = True
    # Old registrations always describe investment managers, even if supervision was manual.
    role: str = "manager"
    # Keep the owner-authorized claim flag stable across retries, even if a reply is lost.
    claim_legacy: bool = False
    term: int = 0
    active: bool = False
    appointed_at: int = 0
    dismissed_at: int = 0
    previous: list[dict] = field(default_factory=list)

    @property
    def connected(self):
        """A later diagnostic failure does not retire an established binding."""
        established = self.step == "ready" or (
            self.issued and self.welcome in {"existing", "sent"} and
            self.step in {"read", "workspace", "route", "session", "gateway", "cleanup"})
        return (self.mode == "managed" and self.chat and self.status != "closed" and established
                and (self.role != "advisor" or self.active))

    @classmethod
    def load(cls, state):
        # 0.5.0 and 0.5.1 also stored check/report schedules; managers now arrange their own.
        return cls(**{k: v for k, v in json.loads(state).items() if k in cls.__dataclass_fields__})


class Registry:
    def __init__(self, path: Path, instance: str, *, readonly=False):
        require(bool(re.fullmatch(r"[a-z0-9-]{1,32}", instance)), "invalid instance")
        self.path, self.instance = path, instance
        self.lock = threading.RLock()
        self.readonly = readonly
        if readonly:
            return
        with closing(sqlite3.connect(path)) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS assignment (
                instance TEXT, strategy INTEGER, state TEXT NOT NULL,
                PRIMARY KEY(instance,strategy))""")

    def _connect(self):
        if self.readonly:
            return sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True)
        return sqlite3.connect(self.path)

    def name(self, sid, item=None):
        # Each new advisor gets a fresh identity. Old scheduled calls cannot address a
        # rehired advisor by the same agent ID, even when the Feishu group is reused.
        item = item or self.get(sid)
        seed = self.instance
        if item and item.role == "advisor":
            require(item.strategy == sid and item.term, "advisor term required", "invalid_assignment")
            seed += f"/advisor/{item.term}"
        prefix = hashlib.sha256(seed.encode()).hexdigest()[:12]
        return f"sh-{prefix}-{sid}"

    def get(self, sid):
        with closing(self._connect()) as db:
            row = db.execute("SELECT state FROM assignment WHERE instance=? AND strategy=?",
                             (self.instance, sid)).fetchone()
        return Assignment.load(row[0]) if row else None

    def save(self, item):
        with closing(self._connect()) as db, db:
            db.execute("INSERT OR REPLACE INTO assignment VALUES(?,?,?)",
                       (self.instance, item.strategy, json.dumps(asdict(item))))

    def all(self):
        with closing(self._connect()) as db:
            return [Assignment.load(s) for s, in db.execute(
                "SELECT state FROM assignment WHERE instance=? ORDER BY strategy", (self.instance,))]


class Coordinator:
    def __init__(self, registry, assistant, platform):
        self.registry, self.call, self.platform = registry, assistant, platform

    @staticmethod
    def _eligible(identity, role, *, claim_legacy=False):
        owner = identity.get("decision_owner", "legacy")
        return ((role == "manager" and owner in ("manager", "legacy")) or
                (role == "advisor" and (owner == "user" or (claim_legacy and owner == "legacy"))))

    def register(self, strategy, mode, *, role="manager", chat=None, transfer=False, model=None,
                 runtime=None, thinking=None, display_name=None, owner_request=False):
        require(type(strategy) is int and strategy > 0, "positive strategy ID required")
        require(mode in {"managed", "external"}, "choose managed or external")
        require(role == "manager" or (role == "advisor" and mode == "managed" and not transfer),
                "investment advisors require a managed user strategy", "invalid_assignment")
        require(mode == "managed" or (model is runtime is thinking is display_name is None), "managed options only")
        for value in (model, runtime, thinking, display_name):
            require(value is None or (isinstance(value, str) and value.strip() == value and
                    0 < len(value) <= 128 and value.isprintable()), "invalid manager option")
        require(model is None or re.fullmatch(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_./:+-]+", model), "expected provider/model")
        require(mode == "managed" or not chat, "external agents manage their own channel")
        require(not chat or (re.fullmatch(r"oc_[A-Za-z0-9]+", chat) and chat != self.platform.cfg["desk"]),
                "invalid or reserved group ID")
        with self.registry.lock:
            current = self.call("strategy_query", {"strategy_id": strategy})["identity"]
            require(current["status"] != "closed", "strategy closed")
            claim = owner_request and role == "advisor" and current.get("decision_owner") == "legacy"
            require(self._eligible(current, role, claim_legacy=claim),
                    "请先核对策略决策归属和任职角色。", "owner_conflict")
            item = self.registry.get(strategy)
            if item:
                require(item.role == role, "决策角色交接需单独核对原有任职和授权。", "role_conflict")
                require(item.step not in ("archived", "dismissing"), "finish retirement first")
            if not item or item.step == "dismissed":
                previous = item
                item = Assignment(strategy, mode, role=role, welcome="pending" if mode == "managed" else "external")
                if role == "advisor":
                    item.claim_legacy = claim
                    item.term = previous.term + 1 if previous else 1
                    if previous:
                        item.chat, item.mention = previous.chat, previous.mention
                        item.previous = [*previous.previous, dict(agent=self.registry.name(strategy, previous),
                                         appointed_at=previous.appointed_at, dismissed_at=previous.dismissed_at)]
            require(not chat or item.chat in (None, chat), "already bound to a different group")
            if item.mode != mode:
                require(transfer is True, "explicit handoff required")
            if mode == "managed":
                agent = self.registry.name(strategy, item)
                try:
                    if role == "advisor":
                        require(not current.get("advisor") or (item.issued and current["advisor"] == agent),
                                "请先核对在任助理。", "assignment_changed")
                        self.platform.check_advisor(agent, strategy)
                        if item.step == "ready" and model is runtime is thinking is display_name is None:
                            return self.sync(strategy)
                    selected, runtime_id = self.platform.preflight(agent, model, runtime, thinking)
                except LedgerError as exc:
                    return dict(strategy=strategy, mode=mode, role=role, agent=agent, step="preflight",
                                error=exc.code, hint=str(exc))
            if item.mode != mode:
                item.step = "transferring"
                self.registry.save(item)
                self._retire(item)
                item = Assignment(strategy, mode, welcome="pending" if mode == "managed" else "external")
            require(item.step != "transferring", "finish the pending handoff first")
            if mode == "managed":
                item.verify_pending = True
                item.model, item.runtime = selected, runtime_id
                item.pending_model, item.pending_name = model, display_name
                item.pending_runtime, item.pending_thinking = runtime, thinking
                if thinking is not None:
                    item.thinking = thinking
            item.chat = chat or item.chat
            require(not item.chat or not any(x.chat == item.chat and x.strategy != strategy
                                              for x in self.registry.all()), "group already claimed")
            item.step = "registered"
            self.registry.save(item)
            return self.sync(strategy)

    def set_mention(self, strategy, required):
        require(type(required) is bool, "true or false required")
        with self.registry.lock:
            item = self.registry.get(strategy)
            require(item and item.mode == "managed", "only managed strategies have a group")
            require(item.step not in ("transferring", "dismissing", "dismissed", "archived"),
                    "no current managed assignment")
            item.mention = required
            self.registry.save(item)
            return self.sync(strategy)

    def _retire(self, item):
        name = self.registry.name(item.strategy, item)
        # A failed credential or cron operation must not skip the other revocations.
        with ExitStack() as cleanup:
            if item.mode == "managed":
                cleanup.callback(self.platform.detach, name, item.chat)
                cleanup.callback(self.platform.clear_jobs, name, retiring=item.role == "advisor")
                if item.role == "advisor":
                    cleanup.callback(self._assignment, item, name, active=False)
            self.platform.revoke(name, item.strategy, role=item.role)

    def _assignment(self, item, agent, *, active):
        fields = dict(strategy_id=item.strategy, agent=agent, active=active,
                      request_id=("assignment-on-" if active else "assignment-off-") + agent)
        if active and item.claim_legacy:
            fields["claim_legacy"] = True
        result = self.call("owner_assignment", fields)
        require((result["advisor"] == agent) == active, "请核对任职回执。", "assignment_changed")
        item.claim_legacy = False
        item.active = active
        if active:
            item.appointed_at = int(time.time())
        else:
            item.dismissed_at = item.dismissed_at or int(time.time())
        self.registry.save(item)

    def dismiss(self, strategy, *, expected_agent):
        """Fence old calls before cleanup. Partial retirement resumes without re-enrolling."""
        require(type(strategy) is int and strategy > 0, "positive strategy ID required")
        with self.registry.lock:
            item = self.registry.get(strategy)
            require(item and item.role == "advisor" and self.registry.name(strategy, item) == expected_agent,
                    "请核对当前投资助理身份。", "assignment_changed")
            if item.step not in ("dismissed", "archived"):
                item.step = "dismissing"
                self.registry.save(item)
            return self.sync(strategy)

    def sync(self, sid):
        with self.registry.lock:
            item = self.registry.get(sid)
            require(item, "strategy not registered")
            agent = self.registry.name(sid, item)
            if item.step in ("transferring", "archived", "dismissed"):
                return dict(asdict(item), agent=agent)
            item.error = item.hint = ""
            try:
                if item.step != "dismissing":
                    item.step = "read"
                    detail = self.call("strategy_query", {"strategy_id": sid})
                    identity = detail["identity"]
                    item.status = identity["status"]
                if item.step == "dismissing":
                    self._retire(item)
                    item.step = "dismissed"
                elif item.status == "closed":
                    item.step = "retire"
                    self.registry.save(item)
                    self._retire(item)
                    item.step = "archived"
                else:
                    item.step = "owner"
                    require(self._eligible(identity, item.role, claim_legacy=item.claim_legacy),
                            "请核对策略决策归属。", "owner_conflict")
                    if item.role == "advisor":
                        require(item.mode == "managed" and identity.get("advisor") in
                                ((agent,) if item.active else (None, agent)),
                                "投资助理任职已改变，请核对授权。", "assignment_changed")
                    item.step = "credential"
                    self.platform.credential(agent, sid, issue=not item.issued, role=item.role)
                    if not item.issued:
                        item.issued = True
                        self.registry.save(item)
                    if item.mode == "managed":
                        item.step = "workspace"
                        self.platform.workspace(agent, sid, role=item.role,
                                                previous=item.previous[-1]["agent"] if item.previous else None)
                        item.step = "group"
                        if not item.chat:
                            item.chat = self.platform.group(agent, sid, identity["name"])
                            self.registry.save(item)
                        item.step = "route"
                        with self.platform.binding(
                            agent, item.chat, sid=sid, title=identity["name"], mention=item.mention,
                            role=item.role, model=item.pending_model, display_name=item.pending_name,
                            selected=item.model, runtime=item.pending_runtime, thinking=item.pending_thinking,
                        ) as name:
                            item.display_name = name
                            item.pending_model = item.pending_name = item.pending_runtime = item.pending_thinking = None
                            item.step = "session"
                            self.platform.session(agent, item.chat)
                            if item.verify_pending:
                                item.step = "verify"
                                self.platform.verify_manager(agent, item)
                            item.step = "route"
                        item.verify_pending = False
                        item.loading_since = 0
                        # Check and report jobs StratHive created before 0.5.2; managers schedule their own now.
                        item.step = "cleanup"
                        jobs = self.platform.clear_jobs(agent)
                        if item.welcome == "existing" and not item.skills and not item.verification_warning:
                            # An upgrade must not take an existing manager offline on a diagnostic failure.
                            try:
                                self.platform.verify_manager(agent, item)
                            except Exception as exc:
                                item.verification_warning = getattr(exc, "code", type(exc).__name__)
                        item.review = assess(self.platform.root / "workspaces" / agent, jobs, detail,
                                             int(time.time()), role=item.role)
                        if item.role == "advisor" and not item.active:
                            item.step = "appointment"
                            self._assignment(item, agent, active=True)
                    item.step = "ready"
            except Exception as exc:
                item.error = getattr(exc, "code", type(exc).__name__)
                if item.error == "gateway_loading":
                    item.step = "gateway"
                    item.loading_since = item.loading_since or int(time.time())
                    item.error = ""
                    item.hint = str(exc)
                    if time.time() - item.loading_since > 300:
                        item.hint = "仍在自动续办。请检查 Gateway 的配置重载日志、策略身份和配置锁，无需重新登记。"
                elif isinstance(exc, LedgerError):
                    item.hint = str(exc)
                elif item.step == "session":
                    item.hint = "请检查 Gateway 在线状态和策略 Agent 加载情况，重载后 Bridge 会自动续办。"
            finally:
                item.checked = int(time.time())
                self.registry.save(item)
            return dict(asdict(item), agent=agent)

    def route(self, sid):
        item = self.registry.get(sid)
        require(item and item.connected, "没有可用的托管会话，请让管家核对任职和群绑定。")
        identity = self.call("strategy_query", {"strategy_id": sid})["identity"]
        require(identity["status"] != "closed", "strategy closed")
        agent = self.registry.name(sid, item)
        require(self._eligible(identity, item.role) and (item.role != "advisor" or
                (item.active and identity.get("advisor") == agent)),
                "assignment changed", "forbidden")
        return f"agent:{agent}:feishu:group:{item.chat}"
