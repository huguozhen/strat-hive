"""One current Feishu card per instruction. No ledger writes in the projection worker."""

from collections import defaultdict
from contextlib import closing
from datetime import datetime
from urllib.parse import quote
import json
import logging
import threading
import uuid

from strathive.core.events import brief_reason
from strathive.core.execution import ORDER_FIELDS
from strathive.remote.instruction_inbox import NotSent
from . import cards
from .projection import CARD_LAYOUT, Projection

log = logging.getLogger(__name__)
FIELDS = ("strategy_id", "strategy_name", "security_name", "code", "side", "status", "filled_quantity",
          "remaining_quantity", "progress", "authorized", "amount", "completion_needs_review", "broker",
          "check_orders", "new_quantity_max", "execution_ref", "expiring")
LABELS = dict(zip(ORDER_FIELDS, ("下限", "上限", "最低价", "最高价", "条件", "预约", "生效", "截止")))
DEVIATIONS = {"price_below_minimum":"低于限价", "price_above_maximum":"高于限价",
              "execution_outside_authorization":"授权外成交", "quantity_above_maximum":"超过计划"}


def snapshot(item, prior):
    revision = item["revision_record"]
    data = {k: item[k] for k in FIELDS}
    data.update(layout=CARD_LAYOUT, terms=revision["terms"], revision=revision["number"], instruction_id=item["id"],
                reason=revision["reason"], deviations=sorted({DEVIATIONS.get(d, d) for f in item["fills"]
                                                              for d in f["deviations"]}))
    if prior and prior["revision"] != data["revision"]:
        changes = []
        for key, label in LABELS.items():
            old, new = prior["terms"].get(key), data["terms"].get(key)
            if old != new:
                if key in ("valid_from", "valid_until"):
                    old, new = cards.local(old), cards.local(new)
                changes.append(f"{label} {old or '无'} → {new or '无'}")
        data["change"] = "指令已修改　" + "，".join(changes)
    else:
        data["change"] = (prior or {}).get("change", "")
    if item["status"] in ("cancelled", "rejected", "completed"):
        end = next((e for e in reversed(item["events"]) if e["action"] in
                    ("cancel", "reject", "complete", "auto_complete")), None)
        if end:
            data["change"] = cards.local(end["recorded_at"]) + "　" + brief_reason(end["reason"])
    return data


class CardFlow:
    def __init__(self, desk, feishu, *, buttons=True, background=False):
        self.desk, self.feishu, self.buttons = desk, feishu, buttons
        self.background = background
        self.inbox = desk.inbox
        self.locks = defaultdict(threading.Lock)
        with closing(desk.db()) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS instruction_view (
                scope TEXT, message TEXT, data TEXT, PRIMARY KEY(scope,message))""")
            db.execute("""CREATE TABLE IF NOT EXISTS receipt_ref (
                scope TEXT, message TEXT, trade_id INTEGER, PRIMARY KEY(scope,message))""")
        self.store = Projection(desk)
        self.inbox.accept_event = self.accept
        self.inbox.resolve_card = self.store.resolve
        desk.on_write = self.refresh
        desk.on_receipt = self.send_receipt
        desk.on_change = self.update_receipt

    def accept(self, payload, digest):
        result = self.store.accept(payload, digest)
        if result != 201:
            return result
        if not self.background:
            self.process(payload["data"]["instruction_id"])
        return 200  # durable inbox receipt, separate from the platform receipt

    def refresh(self, ident):
        with self.store.db() as db:
            self.store.mark(db, ident)
        if not self.background:
            self.process(ident)

    def run(self, stop):
        next_poll = 0
        while not stop.is_set():
            try:
                if self.desk.clock() >= next_poll:
                    next_poll = self.desk.clock() + 15
                    try:
                        self.store.poll()
                    except Exception as exc:
                        log.warning("card event feed: %s", type(exc).__name__)
                for ident in self.store.due():
                    if stop.is_set():
                        return
                    self.process(ident)
            except Exception as exc:
                log.warning("card reconciliation: %s", type(exc).__name__)
            stop.wait(1)

    def process(self, ident):
        with self.locks[ident]:
            row = self.store.get(ident)
            if not row or row["state"] in ("unknown", "legacy", "closed"):
                return
            try:
                due = self._apply(row)
            except Exception as exc:
                log.warning("instruction=%s card pending: %s", ident, type(exc).__name__)
                self.store.settle(row, error=type(exc).__name__)
            else:
                self.store.settle(row, due=due)

    def _view(self, data):
        intents = None
        if self.buttons:
            intents = {
                op: {
                    "oc": "ocf1", "k": "quick", "a": "strathive." + op,
                    "q": f"{label}指令 #{data['instruction_id']}（第 {data['revision']} 版，核对码 {data['execution_ref']}）{detail}",
                    "c": {"u": self.inbox.owner, "h": self.inbox.chat, "t": "group"},
                }
                for op, label, detail in (
                    ("fill", "我想登记", "的成交，请问我实际成交数量和价格。"),
                    ("stop", "不再执行", "的剩余部分。"),
                )
            }
        return cards.order(data, data["change"], intents)

    def _patch(self, message, view):
        self.feishu.request("PATCH", "im/v1/messages/" + quote(message, safe=""),
                            json={"content": json.dumps(view, ensure_ascii=False)})

    def _create(self, ident, data, view):
        # Claim before POST. A lost response or process crash requires reconciliation, never blind resend.
        if not self.store.claim(ident):
            raise RuntimeError("already claimed")
        token = str(uuid.uuid5(uuid.NAMESPACE_URL, f"card/{self.store.scope}/{ident}"))
        try:
            try:
                return self.inbox.send(self.inbox.chat, view, token), "ready"
            except NotSent:
                return self.inbox.send(self.inbox.chat, self._text(data), token), "text"
        except NotSent:
            self.store.update(ident, state="new")
            raise

    @staticmethod
    def _text(data):
        return (f"指令 #{data['instruction_id']} · 卡片不可用，执行前请查询最新指令。"
                + brief_reason(data["reason"]))

    def _retire(self, ident):
        with self.store.db() as db:
            stale = db.execute("SELECT message FROM obsolete_card WHERE scope=? AND ident=? AND done=0",
                               (self.store.scope, ident)).fetchall()
        for (message,) in stale:
            self._patch(message, cards.card(f"指令 #{ident} · 旧卡已失效", "请查看同编号主卡", "grey",
                                            [cards.md("请勿按此卡执行。补报真实成交时请注明成交时间和数量。")]))
            with self.store.db() as db:
                db.execute("UPDATE obsolete_card SET done=1 WHERE scope=? AND message=?", (self.store.scope, message))

    def _apply(self, row):
        ident, message, state = row["ident"], row["message"], row["state"]
        item = self.desk.call("instruction_query", {"instruction_id": ident})
        if item["id"] != ident or item["strategy_id"] != row["strategy"]:
            raise ValueError("instruction binding mismatch")
        prior = json.loads(row["data"]) if row["data"] else None
        data = snapshot(item, prior)
        live = data["status"] in ("pending", "executing", "suspended")
        if not message and not live:
            self.store.update(ident, state="closed")
            return None
        if prior != data or row["failures"]:
            view = self._view(data)
            if not message:
                message, state = self._create(ident, data, view)
                if not isinstance(message, str) or not message.strip():
                    raise OSError("missing Feishu receipt")
            elif state == "text":
                self.feishu.request("PUT", "im/v1/messages/" + quote(message, safe=""),
                                    json={"msg_type":"text", "content":json.dumps({"text": self._text(data)})})
            else:
                try:
                    self._patch(message, view)
                except Exception:
                    if self.background and not row["quiet"] and prior != data:
                        self._alert(data)
                    raise
            encoded = json.dumps(data, ensure_ascii=False)
            with self.store.db() as db:
                db.execute("""UPDATE main_card SET message=?,state=?,data=?,quiet=0 WHERE scope=? AND ident=?""",
                           (message, state, encoded, self.store.scope, ident))
                db.execute("INSERT OR REPLACE INTO instruction_view VALUES (?,?,?)",
                           (self.desk.scope, message, encoded))
            if not row["quiet"]:
                self._notify(data, prior, message)
        self._retire(ident)
        if live:
            now = self.desk.clock()
            moments = [datetime.fromisoformat(data["terms"][key]).timestamp() for key in ("valid_from", "valid_until")]
            return min([now + 60] + [t for t in moments if t > now])

    def _notify(self, data, prior, message):
        if data["terms"].get("urgent") and data["authorized"] and (
                not prior or prior["revision"] != data["revision"]):
            self.buzz(dict(name="instruction.revised", data=data), message)
        if not prior or not self.background:
            return
        stopped = prior.get("authorized") and not data["authorized"] and data["status"] not in ("completed","rejected")
        conflict = data["check_orders"] and not prior.get("check_orders")
        if not (stopped or conflict):
            return
        self._alert(data)

    def _alert(self, data):
        ident = data["instruction_id"]
        token = str(uuid.uuid5(uuid.NAMESPACE_URL, self.store.scope + data["execution_ref"]))
        with self.store.db() as db:
            if not db.execute("INSERT OR IGNORE INTO card_notice VALUES (?,?,?,'unknown')",
                              (self.store.scope, ident, token)).rowcount:
                return
        self.inbox.send(self.inbox.chat, f"指令 #{ident} 暂勿新增委托，请查询最新指令并核对券商挂单。", token)
        with self.store.db() as db:
            db.execute("UPDATE card_notice SET status='sent' WHERE scope=? AND token=?", (self.store.scope, token))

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
