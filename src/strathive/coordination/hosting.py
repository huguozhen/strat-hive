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

from strathive.core.rules import require


@dataclass
class Assignment:
    strategy: int
    mode: str
    interval: int | None = None
    report: str | None = None
    chat: str | None = None
    jobs: dict = field(default_factory=dict)
    status: str = ""
    step: str = "registered"
    error: str = ""
    checked: int = 0
    issued: bool = False
    # False lets the owner talk in the manager's group without @. Needs the Feishu "all group messages" scope.
    mention: bool = True

    def schedules(self):
        jobs = {}
        if self.status in {"active", "liquidating"} and self.interval:
            jobs["exit" if self.status == "liquidating" else "check"] = self.interval
        if self.status != "closed" and self.report:
            jobs["report"] = self.report
        return jobs


class Registry:
    def __init__(self, path: Path, instance: str):
        require(bool(re.fullmatch(r"[a-z0-9-]{1,32}", instance)), "invalid instance")
        self.path, self.instance = path, instance
        self.lock = threading.RLock()
        with closing(sqlite3.connect(path)) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS assignment (
                instance TEXT, strategy INTEGER, state TEXT NOT NULL,
                PRIMARY KEY(instance,strategy))""")

    def name(self, sid):
        prefix = hashlib.sha256(self.instance.encode()).hexdigest()[:12]
        return f"sh-{prefix}-{sid}"

    def get(self, sid):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT state FROM assignment WHERE instance=? AND strategy=?",
                             (self.instance, sid)).fetchone()
        return Assignment(**json.loads(row[0])) if row else None

    def save(self, item):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT OR REPLACE INTO assignment VALUES(?,?,?)",
                       (self.instance, item.strategy, json.dumps(asdict(item))))

    def all(self):
        with closing(sqlite3.connect(self.path)) as db:
            return [Assignment(**json.loads(s)) for s, in db.execute(
                "SELECT state FROM assignment WHERE instance=? ORDER BY strategy", (self.instance,))]


class Coordinator:
    def __init__(self, registry, assistant, platform):
        self.registry, self.call, self.platform = registry, assistant, platform

    def register(self, strategy, mode, *, interval=None, report=None, chat=None, transfer=False):
        require(type(strategy) is int and strategy > 0, "positive strategy ID required")
        require(mode in {"managed", "external"}, "choose managed or external")
        require(interval is None or type(interval) is int and 60 <= interval < 10**9, "invalid interval")
        require(report is None or re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", report), "expected HH:MM")
        require(mode == "managed" or not (report or chat), "external agents manage their own channel and schedule")
        require(not chat or re.fullmatch(r"oc_[A-Za-z0-9]+", chat), "invalid group ID")
        with self.registry.lock:
            current = self.call("strategy_query", {"strategy_id": strategy})["identity"]
            require(current["status"] != "closed", "strategy closed")
            item = self.registry.get(strategy)
            if item and item.mode != mode:
                require(transfer is True, "explicit handoff required")
                item.step = "transferring"
                self.registry.save(item)
                self._retire(item)
                item = None
            if item:
                require(item.step != "transferring", "finish the pending handoff first")
            if not item:
                item = Assignment(strategy, mode)
            require(not chat or item.chat in (None, chat), "already bound to a different group")
            item.chat = chat or item.chat
            require(not item.chat or not any(x.chat == item.chat and x.strategy != strategy
                                              for x in self.registry.all()), "group already claimed")
            item.interval, item.report = interval, report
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
            self.platform.schedule(name, item.chat, {})
            self.platform.detach(name, item.chat)
        item.jobs = {}

    def _monitor(self, item, detail):
        policy = detail["monitoring"].get("monitoring_policy") or {}
        existing = policy.get("configuration", {})
        if not item.interval and existing.get("mode") != "external":
            return
        mode = "external" if item.interval else "off"
        config = dict(existing, mode=mode)
        if item.interval:
            config["interval_seconds"] = item.interval
        else:
            config.pop("interval_seconds", None)
        if config != existing:
            revision = policy.get("revision", 0)
            self.call("strategy_monitoring_configure", dict(strategy_id=item.strategy, configuration=config,
                      expected_policy_revision=revision,
                      request_id=f"policy-{self.registry.name(item.strategy)}-{revision}-{item.interval}"))

    def sync(self, sid):
        with self.registry.lock:
            item = self.registry.get(sid)
            require(item, "strategy not registered")
            if item.step == "transferring":
                return asdict(item)
            agent = self.registry.name(sid)
            item.error = ""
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
                        self.platform.bind(agent, item.chat, sid=sid, title=identity["name"],
                                           mention=item.mention)
                        item.step = "session"
                        self.platform.session(agent, item.chat)
                        item.step = "schedule"
                        item.jobs = self.platform.schedule(agent, item.chat, item.schedules())
                    item.step = "monitor"
                    self._monitor(item, detail)
                    item.step = "ready"
            except Exception as exc:
                item.error = getattr(exc, "code", type(exc).__name__)
                if item.mode == "managed" and item.step == "credential" and item.jobs:
                    self.platform.schedule(agent, item.chat, {})
                    item.jobs = {}
            finally:
                item.checked = int(time.time())
                self.registry.save(item)
            return asdict(item)

    def route(self, sid):
        item = self.registry.get(sid)
        require(item and item.mode == "managed" and item.step == "ready", "no managed session available")
        require(self.call("strategy_query", {"strategy_id": sid})["identity"]["status"] != "closed",
                "strategy closed")
        return f"agent:{self.registry.name(sid)}:feishu:group:{item.chat}"
