"""Feishu cards project ledger state. Quick actions only start an agent conversation."""

from contextlib import closing
from decimal import Decimal
import json
import logging
import re
import secrets
import uuid

from strathive.core.events import TITLES
from strathive.core.rules import require
from strathive.remote.instruction_inbox import NotSent
from . import cards


class CardFlow:
    def __init__(self, desk, feishu, *, buttons=True):
        self.desk, self.feishu, self.buttons = desk, feishu, buttons
        self.inbox = desk.inbox
        with closing(desk.db()) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS instruction_card (
                scope TEXT, message TEXT, fill TEXT, stop TEXT, data TEXT, PRIMARY KEY(scope,message))""")
        self.inbox.send_instruction = self.notify
        desk.on_write = self.refresh
        desk.on_receipt = self.send_receipt
        desk.on_change = self.update_receipt

    def _publish(self, data, *, message=None, token=None, notice=""):
        tokens = {op: secrets.token_hex(16) for op in ("fill", "stop")}
        intents = None
        if self.buttons:
            intents = {
                op: {
                    "oc": "ocf1",
                    "k": "quick",
                    "a": "strathive." + op,
                    "q": f"{label} #{data['instruction_id']} [sh:{op}:{tokens[op]}]",
                    "c": {"u": self.inbox.owner, "h": self.inbox.chat, "t": "group"},
                }
                for op, label in (("fill", "记录成交"), ("stop", "结束指令"))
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
                "INSERT OR REPLACE INTO instruction_card VALUES (?,?,?,?,?)",
                (self.desk.scope, message, tokens["fill"], tokens["stop"], json.dumps(data)),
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

    def intent(self, text, parent):
        match = re.search(r"\[sh:(fill|stop):([0-9a-f]{32})\]", text)
        require(self.buttons and match, "请引用原指令回复成交信息。", "forbidden")
        with closing(self.desk.db()) as db:
            row = db.execute(
                f"SELECT message,data FROM instruction_card WHERE scope=? AND {match[1]}=?",
                (self.desk.scope, match[2]),
            ).fetchone()
        require(row and (not parent or parent == row[0]), "卡片已更新，请使用最新指令。")
        data = json.loads(row[1])
        require(data["status"] in ("pending", "executing"), "指令已结束，请直接说明需要补录的成交。")
        return dict(parent=row[0], button=match[1], text="记录成交" if match[1] == "fill" else "结束剩余指令")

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
                """SELECT v.message,v.data FROM instruction_card v JOIN delivery d ON v.message=d.message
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
