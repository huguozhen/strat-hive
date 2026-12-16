"""Feishu views are projections. Only a stored view can resolve an inbound button."""

from contextlib import closing
from datetime import datetime
from decimal import Decimal
import json
import logging
import re
import secrets
import sqlite3
import threading
import time
import uuid

from strathive.core.events import TITLES
from strathive.core.rules import LedgerError, SHANGHAI, require
from strathive.remote.instruction_inbox import NotSent
from . import cards
from .desk import _key

log = logging.getLogger(__name__)


class CardFlow:
    def __init__(self, desk, feishu, strategies):
        self.desk, self.feishu, self.strategies = desk, feishu, strategies
        self.inbox = desk.inbox
        self.until = 0
        self.lock = threading.RLock()
        self.ready = threading.Event()
        with closing(self.db()) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS manual_request(id TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS card_view(
                    scope TEXT, message TEXT, version TEXT, state TEXT, PRIMARY KEY(scope,message));
                CREATE TABLE IF NOT EXISTS card_job(
                    version TEXT PRIMARY KEY, message TEXT, payload TEXT, attempts INTEGER DEFAULT 0,
                    retry REAL DEFAULT 0, scope TEXT);
                CREATE TABLE IF NOT EXISTS card_outbox(
                    version TEXT PRIMARY KEY, state TEXT, view TEXT);
            """)
        self.inbox.send_instruction = self.notify
        self.desk.manual = self.manual
        self.desk.on_write = self.refresh
        self.desk.on_receipt = self.send_receipt

    def db(self):
        return sqlite3.connect(self.inbox.path, timeout=2, isolation_level=None)

    @property
    def active(self):
        return time.monotonic() < self.until

    def publish(self, state, view, *, message=None, token=None):
        version = secrets.token_hex(16)
        allowed = []

        def bind(component):
            for behavior in component.get("behaviors", []):
                value = behavior["value"]
                allowed.append(value["strathive"])
                value["version"] = version
            for child in component.get("elements", []) + component.get("columns", []):
                bind(child)

        bind(view["body"])
        state["allowed"] = allowed
        if message:
            self.feishu.request(
                "PATCH",
                "im/v1/messages/" + message,
                json={"content": json.dumps(view, ensure_ascii=False)},
            )
        else:
            message = self.inbox.send(self.inbox.chat, view, token or str(uuid.uuid4()))
        with closing(self.db()) as db:
            db.execute(
                "INSERT OR REPLACE INTO card_view VALUES(?,?,?,?)",
                (self.desk.scope, message, version, json.dumps(state)),
            )
        return message

    def notify(self, payload, token):
        d = payload["data"]
        if self.active and d.get("terms"):
            try:
                return self.publish(
                    dict(mode="order", data=d),
                    cards.order(d, TITLES[payload["name"]]),
                    token=token,
                )
            except NotSent:
                log.warning("Card delivery rejected, falling back to text")
        return self.inbox.send(self.inbox.chat, d["text"], token)

    def manual(self, values, message=None):
        require(self.active, "卡片未连接，请直接发策略、证券、方向、数量、价格和理由。")
        choices = [s for s in self.strategies() if s["status"] not in ("draft", "closed")]
        require(choices, "暂无可用策略。")
        values = {
            k: str(v)
            for k, v in values.items()
            if k
            in (
                "strategy_id",
                "security",
                "side",
                "quantity",
                "price",
                "reason",
                "effective_at",
            )
        }
        state = dict(mode="manual", choices=[{"id": v["id"], "name": v["name"]} for v in choices], data=None)
        token = str(uuid.uuid5(uuid.NAMESPACE_URL, self.desk.scope + message)) if message else None
        if message:
            with closing(self.db()) as db:
                if db.execute("SELECT 1 FROM manual_request WHERE id=?", (token,)).fetchone():
                    return
        self.publish(state, cards.form(None, "manual", values, choices), token=token)
        if message:
            with closing(self.db()) as db:
                db.execute("INSERT OR IGNORE INTO manual_request VALUES(?)", (token,))

    def send_receipt(self, key, trade_id, answer):
        if self.active:
            token = str(uuid.uuid5(uuid.NAMESPACE_URL, key))
            mid = self.publish(dict(mode="receipt", data=None, receipt=answer), cards.receipt(answer), token=token)
            with closing(self.db()) as db:
                db.execute("INSERT OR REPLACE INTO receipt_ref VALUES(?,?,?)", (self.desk.scope, mid, trade_id))

    def enqueue(self, payload):
        fields = payload.get("fields", {})
        require(
            isinstance(fields, dict) and all(isinstance(v, str) and len(v) <= 1000 for v in fields.values()),
            "请核对表单内容。",
        )
        mid, version = payload["message"], payload["version"]
        with closing(self.db()) as db:
            row = db.execute(
                "SELECT state FROM card_view WHERE scope=? AND message=? AND version=?",
                (self.desk.scope, mid, version),
            ).fetchone()
            require(
                row and payload["action"] in json.loads(row[0])["allowed"],
                "操作已过期，请使用最新卡片。",
                "forbidden",
            )
            db.execute(
                "INSERT OR IGNORE INTO card_job(version,message,payload,scope) VALUES(?,?,?,?)",
                (version, mid, json.dumps(payload), self.desk.scope),
            )
        self.ready.set()

    def run(self, stop):
        while not stop.is_set():
            self.ready.wait(1)
            self.ready.clear()
            try:
                while not stop.is_set() and self.process():
                    pass
            except Exception:
                log.exception("card worker failed")

    def process(self):
        with self.lock, closing(self.db()) as db:
            row = db.execute(
                """SELECT j.version,j.message,j.payload,v.state,j.attempts FROM card_job j
              LEFT JOIN card_view v ON j.version=v.version AND j.scope=v.scope AND j.message=v.message
              WHERE j.scope=? AND j.retry<=? ORDER BY j.rowid LIMIT 1""",
                (self.desk.scope, time.time()),
            ).fetchone()
            if not row:
                return False
            version, mid, raw, encoded, attempts = row
            if encoded:
                state = json.loads(encoded)
                payload = json.loads(raw)
                try:
                    # Persist the rendered result before PATCH. Transport retries must never
                    # recreate a warning, reopen an edited draft or reapply the command.
                    cached = db.execute("SELECT state,view FROM card_outbox WHERE version=?", (version,)).fetchone()
                    if cached:
                        state, view = map(json.loads, cached)
                    else:
                        state, view = self.render(state, payload)
                        db.execute(
                            "INSERT INTO card_outbox VALUES(?,?,?)", (version, json.dumps(state), json.dumps(view))
                        )
                    self.publish(state, view, message=mid)
                except Exception as exc:
                    log.warning("card update pending: %s", type(exc).__name__)
                    db.execute(
                        "UPDATE card_job SET attempts=attempts+1,retry=? WHERE version=?",
                        (time.time() + min(60, 2 ** min(6, attempts)), version),
                    )
                    return False
            db.execute("DELETE FROM card_job WHERE version=?", (version,))
            db.execute("DELETE FROM card_outbox WHERE version=?", (version,))
            return True

    def render(self, state, payload):
        original = json.loads(json.dumps(state))
        try:
            view = self.transition(state, payload)
        except (LedgerError, ValueError, TypeError) as exc:
            state = original
            error = str(exc) if isinstance(exc, LedgerError) else "请核对数量、价格和时间。"
            if (
                state["mode"] in ("manual", "note", "fill", "stop")
                and payload["action"] == "submit"
                and getattr(exc, "code", "") != "revision_conflict"
            ):
                view = cards.form(
                    state["data"],
                    state["mode"],
                    payload.get("fields", {}),
                    state.get("choices", []),
                    error,
                )
            else:
                view = cards.card(
                    "请核对记录",
                    "操作未完成",
                    "orange",
                    [
                        cards.md(cards.plain(error)),
                        cards.button(
                            "查看最新状态",
                            "back" if state["data"] else "again",
                        ),
                    ],
                )
        return state, view

    def latest(self, d):
        item = self.desk.call("instruction_query", {"instruction_id": d["instruction_id"]})
        rev = item["revision_record"]
        require(rev["number"] == d["revision"], "指令条款已变，请使用新通知。")
        d.update(
            status=item["status"],
            filled_quantity=item["filled_quantity"],
            remaining_quantity=item["remaining_quantity"],
        )
        if item["filled_quantity"]:
            ids = {f["trade_id"] for f in item["fills"]}
            trades = self.desk.call("trade_query", {"strategy_id": item["strategy_id"]})
            d["amount"] = str(sum(Decimal(t["gross"]) for t in trades if t["id"] in ids))
        return item

    def transition(self, s, p):
        op, mid, version = p["action"], p["message"], p["version"]
        d = s["data"]
        if op == "again":
            # Preserve the original receipt so later natural-language corrections
            # still refer to the exact fill, even after another entry.
            self.manual({}, version)
            return (
                cards.receipt(s["receipt"])
                if s.get("receipt")
                else cards.card("已打开新表单", "请在新卡片中填写", "blue", [])
            )
        if op == "edit":
            with closing(self.db()) as db:
                require(
                    db.execute(
                        "DELETE FROM confirmation WHERE code=? AND claimed IS NULL",
                        (s["code"],),
                    ).rowcount,
                    "该操作已经提交，请核对记录。",
                )
            return cards.form(d, s["mode"], s["values"], s.get("choices", []))
        if op == "detail":
            return cards.card(
                "指令详情",
                d["strategy_name"],
                "blue",
                [cards.md(cards.plain(d["reason"]) or "暂无补充说明"), cards.button("返回指令", "back")],
            )
        if op in ("fill", "stop", "note", "back"):
            item = self.latest(d)
            if op == "back" or item["status"] not in ("pending", "executing"):
                s["mode"] = "order"
                return cards.order(d)
            s.update(mode=op, revision=item["revision"])
            return cards.form(d, op, {})
        key = _key(self.desk.scope, "view", version)
        with closing(self.db()) as db:
            replay = db.execute("SELECT command FROM answer WHERE id=?", (key,)).fetchone()
        if op == "submit" and not replay:
            f = p.get("fields", {}).copy()
            s["values"] = f.copy()
            if s["mode"] == "manual":
                require(
                    f.keys() <= {"strategy_id", "security", "side", "quantity", "price", "reason", "effective_at"},
                    "请核对表单字段。",
                )
            action = {
                "manual": "人工成交",
                "fill": "成交",
                "note": "备注",
                "stop": "停止",
            }[s["mode"]]
            if s["mode"] in ("fill", "manual"):
                require(
                    re.fullmatch(r"[1-9]\d{0,8}", f.get("quantity", "")),
                    "请填写正整数数量。",
                )
                f["quantity"] = int(f["quantity"])
                if s["mode"] == "manual":
                    f["strategy_id"] = int(f.get("strategy_id", "0"))
                    require(
                        any(x["id"] == f["strategy_id"] for x in s["choices"]),
                        "请核对策略。",
                    )
                else:
                    require(
                        f.keys() <= {"quantity", "price", "effective_at"},
                        "请核对表单字段。",
                    )
                when = f.pop("effective_at", "").strip()
                if when:
                    at = datetime.fromisoformat(when)
                    f["effective_at"] = (at if at.tzinfo else at.replace(tzinfo=SHANGHAI)).isoformat()
            context = dict(parent=mid if d else None, revision=s.get("revision"), submitted=True)
            with closing(sqlite3.connect(self.inbox.path)) as db, db:
                preview = self.desk._prepare(db, context, action, f)
            s["code"] = preview["code"]
            if not preview["direct"]:
                return cards.warning(preview["preview"])
        answer = self.desk._commit(key, version, s.get("code"), card=mid)
        if not d:
            s.clear()
            s.update(mode="receipt", data=None, receipt=answer)
            return cards.receipt(answer)
        # A successful ledger write must not turn back into an editable form
        # if a subsequent query sees a newer revision.
        try:
            self.latest(d)
        except LedgerError:
            return cards.card("已记录", "请查看最新指令", "green", [cards.md(cards.plain(answer))])
        s["mode"] = "order"
        if op == "accept":
            answer = "已按实际成交记账。"
        elif p.get("fields", {}).get("reason"):
            answer = "已记录　" + p["fields"]["reason"]
        else:
            answer = ""
        return cards.order(d, answer)

    def refresh(self, instruction_id):
        """Text changes update the current card without resending the notification."""
        with closing(self.db()) as db:
            row = db.execute(
                """SELECT v.message,v.state FROM card_view v JOIN delivery d ON v.message=d.message
                WHERE v.scope=? AND d.source=? AND d.instruction_id=? ORDER BY d.rowid DESC LIMIT 1""",
                (self.desk.scope, self.inbox.source, instruction_id),
            ).fetchone()
        if row:
            mid, raw = row
            state = json.loads(raw)
            self.latest(state["data"])
            state["mode"] = "order"
            self.publish(state, cards.order(state["data"]), message=mid)
