"""Desired hosting state. Only strategy IDs cross the business/platform boundary."""
from contextlib import closing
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
    verify_pending: bool = False
    verification_warning: str = ""
    # False lets the owner talk in the manager's group without @. Needs the Feishu "all group messages" scope.
    mention: bool = True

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

    def name(self, sid):
        prefix = hashlib.sha256(self.instance.encode()).hexdigest()[:12]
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

    def register(self, strategy, mode, *, chat=None, transfer=False, model=None, runtime=None, thinking=None, display_name=None):
        require(type(strategy) is int and strategy > 0, "positive strategy ID required")
        require(mode in {"managed", "external"}, "choose managed or external")
        require(mode == "managed" or (model is runtime is thinking is display_name is None), "managed options only")
        for value in (model, runtime, thinking, display_name):
            require(value is None or (isinstance(value, str) and value.strip() == value and
                    0 < len(value) <= 128 and value.isprintable()), "invalid manager option")
        require(model is None or re.fullmatch(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_./:+-]+", model), "expected provider/model")
        require(mode == "managed" or not chat, "external agents manage their own channel")
        require(not chat or re.fullmatch(r"oc_[A-Za-z0-9]+", chat), "invalid group ID")
        with self.registry.lock:
            current = self.call("strategy_query", {"strategy_id": strategy})["identity"]
            require(current["status"] != "closed", "strategy closed")
            item = self.registry.get(strategy)
            if item and item.mode != mode:
                require(transfer is True, "explicit handoff required")
            if mode == "managed":
                agent = self.registry.name(strategy)
                try:
                    resolved, actual = self.platform.preflight(agent, current["name"], model, runtime, thinking)
                except LedgerError as exc:
                    return dict(strategy=strategy, mode=mode, agent=agent, step="preflight",
                                error=exc.code, hint=str(exc))
            if item and item.mode != mode:
                item.step = "transferring"
                self.registry.save(item)
                self._retire(item)
                item = None
            if item:
                require(item.step != "transferring", "finish the pending handoff first")
            if not item:
                item = Assignment(strategy, mode, welcome="pending" if mode == "managed" else "external")
            require(not chat or item.chat in (None, chat), "already bound to a different group")
            if mode == "managed":
                item.verify_pending = True
                item.model, item.runtime = resolved, actual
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
            require(item.step != "transferring", "finish the pending handoff first")
            item.mention = required
            self.registry.save(item)
            return self.sync(strategy)

    def _retire(self, item):
        name = self.registry.name(item.strategy)
        self.platform.revoke(name, item.strategy)
        if item.mode == "managed":
            self.platform.clear_jobs(name)
            self.platform.detach(name, item.chat)

    def sync(self, sid):
        with self.registry.lock:
            item = self.registry.get(sid)
            require(item, "strategy not registered")
            if item.step == "transferring":
                return asdict(item)
            agent = self.registry.name(sid)
            ready = item.step == "ready"
            item.error = item.hint = ""
            try:
                item.step = "read"
                detail = self.call("strategy_query", {"strategy_id": sid})
                identity = detail["identity"]
                item.status = identity["status"]
                if item.status == "closed":
                    item.step = "retire"
                    self._retire(item)
                    item.step = "archived"
                else:
                    item.step = "credential"
                    self.platform.credential(agent, sid, issue=not item.issued)
                    if not item.issued:
                        item.issued = True
                        self.registry.save(item)
                    if item.mode == "managed":
                        item.step = "workspace"
                        self.platform.workspace(agent, sid)
                        item.step = "group"
                        if not item.chat:
                            item.chat = self.platform.group(agent, sid, identity["name"])
                            self.registry.save(item)
                        item.step = "route"
                        item.display_name = self.platform.bind(
                            agent, item.chat, sid=sid, title=identity["name"], mention=item.mention,
                            model=item.pending_model, display_name=item.pending_name, selected=item.model,
                            runtime=item.pending_runtime, thinking=item.pending_thinking)
                        item.pending_model = item.pending_name = item.pending_runtime = item.pending_thinking = None
                        if not ready:
                            item.step = "gateway"
                            name = self.platform.wait_for_agent(agent)
                            item.display_name = name or item.display_name
                        item.step = "session"
                        self.platform.session(agent, item.chat)
                        # Check and report jobs StratHive created before 0.5.2; managers schedule their own now.
                        item.step = "cleanup"
                        jobs = self.platform.clear_jobs(agent)
                        if item.verify_pending:
                            item.step = "verify"
                            self.platform.verify_manager(agent, item)
                            item.verify_pending = False
                            item.verification_warning = ""
                        elif item.welcome == "existing" and not item.skills and not item.verification_warning:
                            # An upgrade must not take an existing manager offline on a diagnostic failure.
                            try:
                                self.platform.verify_manager(agent, item)
                            except Exception as exc:
                                item.verification_warning = getattr(exc, "code", type(exc).__name__)
                        item.review = assess(self.platform.root / "workspaces" / agent, jobs, detail,
                                             int(time.time()))
                    item.step = "ready"
            except Exception as exc:
                item.error = getattr(exc, "code", type(exc).__name__)
                if isinstance(exc, LedgerError):
                    item.hint = str(exc)
                elif item.step == "session":
                    item.hint = "请检查 Gateway 在线状态和经理加载情况，重载后 Bridge 会自动续办。"
            finally:
                item.checked = int(time.time())
                self.registry.save(item)
            return dict(asdict(item), agent=agent)

    def route(self, sid):
        item = self.registry.get(sid)
        require(item and item.mode == "managed" and item.step == "ready", "no managed session available")
        require(self.call("strategy_query", {"strategy_id": sid})["identity"]["status"] != "closed",
                "strategy closed")
        return f"agent:{self.registry.name(sid)}:feishu:group:{item.chat}"
