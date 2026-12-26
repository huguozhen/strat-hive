"""Per-strategy events. Indicators, polling and schedules belong to strategy scripts."""
from contextlib import closing
from datetime import datetime
import hmac
import json
import logging
import re
import sqlite3
import threading
import time
import uuid

import httpx

from strathive.core.rules import LedgerError, require, timestamp
from strathive.remote import access
from strathive.remote.instruction_inbox import NotSent

from . import research_card
from .data_agent import routes
from .manager_data import remote_url, token_for, watch_token

log = logging.getLogger(__name__)
ACTIONS = ("notify", "wake")
REPORT = "review."
PURPOSES = {
    "active": {"opportunity", "risk", "research", "review", "exit"},
    "draft": {"research"},
    "paused": {"risk", "review"},
    "liquidating": {"risk", "review", "exit"},
}
READ = (access.GRANTS["market_read"] | access.GRANTS["strategy_read"] |
        {"market_watch_status"}) - {"history_export", "history_export_status"}


def _time(value):
    return datetime.fromisoformat(timestamp(value)).timestamp()


def _identifier(value):
    require(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:+-]{0,127}", value),
            "stable watch event ID required")
    return value


def _event(inputs, role):
    require(inputs.keys() <= {"event_id", "observed_at", "expires_at", "fact", "purpose", *ACTIONS},
            "unexpected event fields")
    _identifier(inputs.get("event_id"))
    event = {"purpose": "opportunity", **inputs}
    require(event["purpose"] in PURPOSES["active"], "unknown watch purpose")
    require(_time(event["observed_at"]) < _time(event["expires_at"]), "invalid watch interval")
    for key in ("fact", *ACTIONS):
        if key == "fact" or key in event:
            value = event.get(key)
            if key == "notify" and isinstance(value, dict):
                research_card.validate(event, role)
                continue
            require(isinstance(value, str) and value.strip() and len(value) <= 3000,
                    f"expected nonempty {key} text, at most 3000 characters")
    return event


class Watch:
    """One Bridge process owns the queue. Only a fresh scoped capability may enqueue work."""

    def __init__(self, host, sender, clock=time.time):
        self.host, self.sender, self.clock = host, sender, clock
        self.platform = host.platform
        self.instance = host.registry.instance
        self.path = self.platform.root / "watch.db"
        self.signals = {kind: threading.Event() for kind in ACTIONS}

    def connect(self):
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        return db

    def recover(self):
        # Called once per server start, never by a status/check command. Bindings and
        # credentials are rechecked when dispatching, including persisted queued work.
        with closing(self.connect()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS event (
                    id INTEGER PRIMARY KEY, instance TEXT, sid INTEGER, event_id TEXT,
                    binding TEXT, body TEXT, expires REAL, created REAL, UNIQUE(instance,sid,event_id));
                CREATE TABLE IF NOT EXISTS action (
                    event INTEGER, kind TEXT, state TEXT, attempts INTEGER DEFAULT 0, updated REAL,
                    receipt TEXT, error TEXT, PRIMARY KEY(event,kind));
                CREATE INDEX IF NOT EXISTS watch_queue ON action(kind,event) WHERE state='queued';
                CREATE TABLE IF NOT EXISTS legacy_review_confirmation (event INTEGER PRIMARY KEY, proof TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS mute (
                    instance TEXT, sid INTEGER, kind TEXT, until_at REAL, PRIMARY KEY(instance,sid,kind));
            """)
            db.execute("""UPDATE action SET state='unknown',error='interrupted',updated=?
                          WHERE state='processing' AND event IN (SELECT id FROM event WHERE instance=?)""",
                       (self.clock(), self.instance))

    def _binding(self, sid):
        item = self.host.registry.get(sid)
        require(item and item.mode == "managed" and item.step == "ready" and item.status != "closed"
                and (item.role != "advisor" or item.active)
                and item.chat and item.chat != self.platform.cfg["desk"], "active assignment required", "forbidden")
        agent = self.host.registry.name(sid, item)
        token = token_for(access.load(), self.platform.token_file(agent), agent, sid, item.role)
        # Never persist a token, even the restricted one. This fingerprint changes
        # on transfer, group change, agent rehire or credential rotation.
        binding = access.digest(watch_token(token, agent, item.chat))
        return binding, agent, item, token

    def _read(self, action, token, name, args):
        require(isinstance(args, dict) and isinstance(name, str), "invalid query")
        if action == "read":
            require(name in READ, "watch read not granted", "forbidden")
            path = "/api/v2/tools/" + name
        else:
            require(re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_-]{0,119}", name), "invalid data product")
            path = "/data/v1/" + name
        # The original single-strategy grant is still checked by Remote. No caller
        # supplied URL, headers, file name or privilege-bearing HTTP methods.
        result = httpx.post(remote_url(self.platform.cfg["mcp"]) + path, json=args,
                            headers={"Authorization": "Bearer " + token},
                            trust_env=False, follow_redirects=False, timeout=30)
        if result.is_error:
            error = result.json()["error"]
            raise LedgerError(error["code"], error["message"])
        result.raise_for_status()
        return result.json()["result"]

    def handle(self, authorization, data):
        require(isinstance(data, dict), "JSON object required")
        sid, action = data.get("strategy_id"), data.get("action")
        require(type(sid) is int and 0 < sid < 2**63 and re.fullmatch(r"Bearer [0-9a-f]{64}", authorization),
                "watch credentials required", "forbidden")
        try:
            binding, _, item, token = self._binding(sid)
        except (OSError, LedgerError):
            raise LedgerError("forbidden", "inactive watch assignment") from None
        require(hmac.compare_digest(access.digest(authorization[7:]), binding), "wrong watch token", "forbidden")
        fields = {k: v for k, v in data.items() if k not in ("action", "strategy_id")}
        if action in ("read", "product"):
            require(fields.keys() <= {"name", "args"}, "unexpected query fields")
            return self._read(action, token, fields["name"], fields.get("args", {}))
        if action in ("event", "retry"):
            require(not _identifier(fields.get("event_id")).startswith(REPORT), "reserved event ID", "forbidden")
        return self._operate(sid, binding, action, fields, role=item.role)

    def _advisor(self, sid, agent):
        binding, current, item, _ = self._binding(sid)
        require(item.role == "advisor" and agent == current, "inactive advisor", "forbidden")
        return binding

    def report(self, sid, agent, event_id, observed_at, expires_at, summary):
        """Trusted Bridge only. Saved reports follow their own subscription, independent of watch mute."""
        return self._operate(sid, self._advisor(sid, agent), "event",
                             dict(event_id=REPORT + _identifier(event_id), observed_at=observed_at,
                                  expires_at=expires_at, purpose="review", fact="投资助理复盘", notify=summary))

    def report_status(self, sid, agent, event_id):
        return self._operate(sid, self._advisor(sid, agent), "status", {"event_id": REPORT + _identifier(event_id)})

    def pending_reports(self, sid, agent):
        """Outstanding deliveries bound to this appointment. No message text or credentials."""
        binding = self._advisor(sid, agent)
        with closing(self.connect()) as db:
            rows = db.execute("""SELECT e.event_id,e.expires,a.state,a.error FROM event e JOIN action a ON a.event=e.id
                                 WHERE e.instance=? AND e.sid=? AND e.binding=? AND e.event_id GLOB ?
                                 AND a.kind='notify' AND a.state IN ('queued','processing','failed','unknown','awaiting_confirmation')
                                 AND e.expires>? ORDER BY e.id""",
                              (self.instance, sid, binding, REPORT + "[0-9]*", self.clock()))
            return [dict(review_id=int(row["event_id"][len(REPORT):]), expires=row["expires"],
                         state=row["state"], error=row["error"]) for row in rows
                    if row["event_id"][len(REPORT):].isdecimal()]

    def report_retry(self, sid, agent, event_id, *, confirmation=None):
        return self._operate(sid, self._advisor(sid, agent), "retry",
                             {"event_id": REPORT + _identifier(event_id), "kind": "notify"},
                             confirmation=confirmation)

    def _operate(self, sid, binding, action, fields, *, role=None, confirmation=None):
        scope = self.instance, sid
        with closing(self.connect()) as db, db:
            if action == "status":
                return self._status(db, scope, fields)
            db.execute("BEGIN IMMEDIATE")
            if action == "mute":
                return self._mute(db, scope, fields)
            if action == "event":
                event = _event(fields, role)
                body = json.dumps(event, sort_keys=True)
                row = self._find(db, scope, event["event_id"])
                if row:
                    require(row["body"] == body, "event ID already used", "request_conflict")
                    return self._view(db, row)
                now, expires = self.clock(), _time(event["expires_at"])
                require(_time(event["observed_at"]) <= now, "future watch observation")
                key = db.execute("""INSERT INTO event(instance,sid,event_id,binding,body,expires,created)
                                     VALUES(?,?,?,?,?,?,?)""",
                                 (*scope, event["event_id"], binding, body, expires, now)).lastrowid
                for kind in ACTIONS:
                    if kind in event:
                        state = self._pending(db, scope, kind, expires, event["event_id"])
                        db.execute("INSERT INTO action(event,kind,state,updated) VALUES(?,?,?,?)",
                                   (key, kind, state, now))
            else:
                require(action == "retry" and fields.keys() == {"event_id", "kind"}
                        and fields["kind"] in ACTIONS, "invalid watch action")
                event = fields
                row = self._find(db, scope, _identifier(fields["event_id"]))
                require(row and row["binding"] == binding, "assignment changed", "forbidden")
                kind = fields["kind"]
                state = self._pending(db, scope, kind, row["expires"], row["event_id"])
                # Safe only after a definite failure before sending. In particular
                # never replay completed, unknown, muted, expired or running calls.
                changed = db.execute("""UPDATE action SET state=?,updated=?,error=NULL
                                     WHERE event=? AND kind=? AND (state='failed' OR
                                     (state='awaiting_confirmation' AND ?))""",
                                     (state, self.clock(), row["id"], kind, bool(confirmation))).rowcount
                if changed and confirmation:
                    db.execute("INSERT OR REPLACE INTO legacy_review_confirmation VALUES (?,?)",
                               (row["id"], confirmation))
            view = self._view(db, self._find(db, scope, event["event_id"]))
        for kind in view["actions"]:
            self.signals[kind].set()
        return view

    @staticmethod
    def _find(db, scope, event_id):
        return db.execute("SELECT * FROM event WHERE instance=? AND sid=? AND event_id=?",
                          (*scope, event_id)).fetchone()

    @staticmethod
    def _view(db, row):
        actions = db.execute("SELECT kind,state,attempts,updated,receipt,error FROM action WHERE event=?", (row["id"],))
        result = {a["kind"]: dict(a) for a in actions}
        if result.get("wake", {}).get("receipt"):
            result["wake"]["receipt"] = json.loads(result["wake"]["receipt"])
        return {"event": json.loads(row["body"]), "created": row["created"], "actions": result}

    def _status(self, db, scope, fields):
        if not fields:
            rows = db.execute("SELECT * FROM event WHERE instance=? AND sid=? ORDER BY id DESC LIMIT 20", scope)
            mutes = db.execute("SELECT kind,until_at FROM mute WHERE instance=? AND sid=? AND until_at>?",
                               (*scope, self.clock()))
            return {"recent": [self._view(db, row) for row in rows], "muted_until": dict(mutes)}
        if fields.keys() == {"message_id"}:
            require(isinstance(fields["message_id"], str) and fields["message_id"], "invalid message ID")
            row = db.execute("""SELECT e.* FROM event e JOIN action a ON a.event=e.id
                                WHERE instance=? AND sid=? AND a.kind='notify' AND a.receipt=?""",
                             (*scope, fields["message_id"])).fetchone()
        else:
            require(fields.keys() == {"event_id"}, "provide event_id or message_id")
            row = self._find(db, scope, _identifier(fields["event_id"]))
        require(row, "unknown watch event", "not_found")
        return self._view(db, row)

    def _mute(self, db, scope, fields):
        require(fields.keys() == {"kind", "until"} and fields["kind"] in ACTIONS, "invalid mute operation")
        key = (*scope, fields["kind"])
        if fields["until"] is None:
            db.execute("DELETE FROM mute WHERE instance=? AND sid=? AND kind=?", key)
        else:
            until = _time(fields["until"])
            require(until > self.clock(), "future mute end required")
            db.execute("INSERT OR REPLACE INTO mute VALUES (?,?,?,?)", (*key, until))
            db.execute("""UPDATE action SET state='muted',updated=? WHERE state='queued'
                          AND event IN (SELECT id FROM event WHERE instance=? AND sid=?
                          AND event_id NOT GLOB ?) AND kind=?""",
                       (self.clock(), *scope, REPORT + "*", fields["kind"]))
        return fields

    def _pending(self, db, scope, kind, expires, event_id):
        if self.clock() >= expires:
            return "expired"
        if event_id.startswith(REPORT):
            return "queued"
        muted = db.execute("SELECT 1 FROM mute WHERE instance=? AND sid=? AND kind=? AND until_at>?",
                           (*scope, kind, self.clock())).fetchone()
        return "muted" if muted else "queued"

    def _verify_route(self, agent, chat):
        targets = routes(json.loads(self.platform.config_path.read_text()))
        require(targets.get(agent) == chat and list(targets.values()).count(chat) == 1,
                "watch route changed", "route_changed")

    def _dispatch(self, row, kind):
        sid, event = row["sid"], json.loads(row["body"])
        if self.clock() >= row["expires"]:
            return "expired", None, None
        binding, agent, item, _ = self._binding(sid)
        chat = item.chat
        require(binding == row["binding"], "watch assignment changed", "forbidden")
        self._verify_route(agent, chat)
        identity = self.host.call("strategy_query", {"strategy_id": sid})["identity"]
        require(self.host._eligible(identity, item.role) and
                (item.role != "advisor" or identity.get("advisor") == agent),
                "watch role changed", "forbidden")
        if event["purpose"] not in PURPOSES.get(identity["status"], ()):
            return "suppressed", None, "strategy_state"
        if kind == "notify":
            if isinstance(event["notify"], dict):
                message = research_card.render(sid, event, item.role)
            else:
                title = "风险提醒" if event["purpose"] == "risk" else "盯盘"
                if event["purpose"] == "review" and item.role == "advisor":
                    title = "投资助理 · 复盘"
                message = (f"【{title}】{event['notify']}\n"
                           f"{identity['name']} #{sid} · {event['observed_at']} · {event['event_id']}")
            self.platform.feishu.verify(chat)
        key = str(uuid.uuid5(uuid.NAMESPACE_URL, f"strathive/{binding}/{kind}/{event['event_id']}"))
        if event["event_id"].startswith(REPORT):
            number = event["event_id"][len(REPORT):]
            if number.isdecimal():
                from .advisor_reviews import preflight
                try:
                    reason = preflight(self, sid, agent, int(number), row["confirmation"])
                except Exception:
                    # Sender has not run. A trusted retry can repeat the entire preflight.
                    return "failed", None, "review_unverified"
                if reason == "legacy_confirmation":
                    return "awaiting_confirmation", None, reason
                if reason == "delivery_disabled":
                    return "failed", None, reason
                if reason:
                    return "suppressed", None, reason
                self._verify_route(agent, chat)
        # Network probes above can take time. Check eligibility again at hand-off.
        require(self._binding(sid)[0] == binding, "watch assignment changed", "forbidden")
        with closing(self.connect()) as db:
            state = self._pending(db, (self.instance, sid), kind, row["expires"], row["event_id"])
            if state != "queued":
                return state, None, None
        try:
            if kind == "notify":
                receipt = self.sender(chat, message, key)
                return ("sent", receipt, None) if receipt else ("unknown", None, "missing_receipt")
            run = self.platform.watch_wake(agent, event, key)
            return "completed", json.dumps(run), None
        except (NotSent, FileNotFoundError):
            return "failed", None, "not_sent"
        except Exception as exc:
            # Even a timed-out Agent could already have produced side effects.
            return "unknown", None, type(exc).__name__

    def process(self, kind):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT e.*,c.proof AS confirmation FROM event e JOIN action a ON a.event=e.id
                                LEFT JOIN legacy_review_confirmation c ON c.event=e.id
                                WHERE e.instance=? AND a.kind=? AND a.state='queued' ORDER BY e.id LIMIT 1""",
                             (self.instance, kind)).fetchone()
            if not row:
                return False
            key = row["id"], kind
            db.execute("UPDATE action SET state='processing',attempts=attempts+1,updated=? WHERE event=? AND kind=?",
                       (self.clock(), *key))
        # No SQL transaction or global assignment lock during a model turn.
        try:
            state, receipt, error = self._dispatch(row, kind)
        except Exception as exc:
            state, receipt, error = "failed", None, getattr(exc, "code", type(exc).__name__)
        with closing(self.connect()) as db, db:
            db.execute("UPDATE action SET state=?,receipt=?,error=?,updated=? WHERE event=? AND kind=?",
                       (state, receipt, error, self.clock(), *key))
        return True

    def run(self, kind, stop):
        signal = self.signals[kind]
        while not stop.is_set():
            signal.clear()
            try:
                if self.process(kind):
                    continue
            except Exception as exc:
                log.warning("watch %s worker error=%s", kind, type(exc).__name__)
            signal.wait(5)
