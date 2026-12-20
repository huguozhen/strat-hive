"""Feishu cards project ledger state. Quick actions only start an agent conversation."""

from contextlib import closing
from decimal import Decimal
from urllib.parse import quote
import json
import logging
import uuid

from strathive.core.events import TITLES
from strathive.remote.instruction_inbox import NotSent
from . import cards


class CardFlow:
    def __init__(self, desk, feishu, *, buttons=True):
        self.desk, self.feishu, self.buttons = desk, feishu, buttons
        self.inbox = desk.inbox
        with closing(desk.db()) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS instruction_view (
                scope TEXT, message TEXT, data TEXT, PRIMARY KEY(scope,message))""")
            db.execute("""CREATE TABLE IF NOT EXISTS receipt_ref (
                scope TEXT, message TEXT, trade_id INTEGER, PRIMARY KEY(scope,message))""")
        self.inbox.send_instruction = self.notify
        self.inbox.after_delivery = self.buzz
        desk.on_write = self.refresh
        desk.on_receipt = self.send_receipt
        desk.on_change = self.update_receipt

    def _publish(self, data, *, message=None, token=None, notice=""):
        intents = None
        if self.buttons:
            intents = {
                op: {
                    "oc": "ocf1",
                    "k": "quick",
                    "a": "strathive." + op,
                    "q": f"{label}指令 #{data['instruction_id']}（第 {data['revision']} 版）{detail}",
                    "c": {"u": self.inbox.owner, "h": self.inbox.chat, "t": "group"},
                }
                for op, label, detail in (
                    ("fill", "我想登记", "的成交，请问我实际成交数量和价格。"),
                    ("stop", "不再执行", "的剩余部分。"),
                )
            }
        view = cards.order(data, notice, intents)
        if message:
            self.feishu.request(
                "PATCH", "im/v1/messages/" + message, json={"content": json.dumps(view, ensure_ascii=False)}
            )
        else:
            message = self.inbox.send(self.inbox.chat, view, token)
        with closing(self.desk.db()) as db, db:
            db.execute(
                "INSERT OR REPLACE INTO instruction_view VALUES (?,?,?)",
                (self.desk.scope, message, json.dumps(data)),
            )
        return message

    def notify(self, payload, token):
        data = payload["data"]
        if data.get("terms"):
            try:
                return self._publish(data, token=token, notice=TITLES[payload["name"]])
            except NotSent:
                logging.getLogger(__name__).warning("Card rejected, falling back to text")
        return self.inbox.send(self.inbox.chat, data["text"], token)

    def buzz(self, payload, message):
        data = payload["data"]
        if payload["name"] not in ("instruction.submitted", "instruction.revised") or not data.get("terms", {}).get("urgent"):
            return
        ident = data["instruction_id"]
        # Delayed webhooks must not escalate cancelled, expired, paused or superseded orders.
        current = self.desk.call("instruction_query", {"instruction_id": ident})
        revision = current["revision_record"]
        if (current["status"] not in ("pending", "executing") or not current["authorized"]
                or revision["number"] != data["revision"] or not revision["terms"].get("urgent")):
            return
        try:
            result = self.feishu.request("PATCH", f"im/v1/messages/{quote(message, safe='')}/urgent_app",
                                         params={"user_id_type": "open_id"}, json={"user_id_list": [self.inbox.owner]})
            if result.get("invalid_user_id_list"):
                logging.getLogger(__name__).warning("instruction=%s buzz rejected recipient", ident)
            else:
                logging.getLogger(__name__).info("instruction=%s app buzz accepted", ident)
        except Exception as exc:
            logging.getLogger(__name__).warning("instruction=%s app buzz unconfirmed: %s", ident,
                                                getattr(exc, "code", type(exc).__name__))

    def send_receipt(self, key, trade):
        token = str(uuid.uuid5(uuid.NAMESPACE_URL, key))
        mid = self.inbox.send(self.inbox.chat, cards.receipt(trade), token)
        with closing(self.desk.db()) as db, db:
            db.execute(
                "INSERT OR REPLACE INTO receipt_ref VALUES(?,?,?)", (self.desk.scope, mid, trade["id"])
            )

    def update_receipt(self, trade):
        with closing(self.desk.db()) as db:
            rows = db.execute(
                "SELECT message FROM receipt_ref WHERE scope=? AND trade_id=?", (self.desk.scope, trade["id"])
            ).fetchall()
        for (message,) in rows:
            view = cards.receipt(trade, corrected=True)
            self.feishu.request(
                "PATCH", "im/v1/messages/" + message, json={"content": json.dumps(view, ensure_ascii=False)}
            )

    def refresh(self, instruction_id):
        with closing(self.desk.db()) as db:
            row = db.execute(
                """SELECT v.message,v.data FROM instruction_view v JOIN delivery d ON v.message=d.message
                WHERE v.scope=? AND d.source=? AND d.instruction_id=? ORDER BY d.rowid DESC LIMIT 1""",
                (self.desk.scope, self.inbox.source, instruction_id),
            ).fetchone()
        if not row:
            return
        data = json.loads(row[1])
        item = self.desk.call("instruction_query", {"instruction_id": instruction_id})
        if item["revision_record"]["number"] != data["revision"]:
            return
        for key in ("status", "filled_quantity", "remaining_quantity"):
            data[key] = item[key]
        if item["filled_quantity"]:
            ids = {f["trade_id"] for f in item["fills"]}
            trades = self.desk.call("trade_query", {"strategy_id": item["strategy_id"]})
            data["amount"] = str(sum(Decimal(t["gross"]) for t in trades if t["id"] in ids))
        self._publish(data, message=row[0])
