"""Verify a human message against the exact proposal sent by Bridge, outside the model turn."""
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time
import uuid

from strathive.core.rules import require, SHANGHAI
from strathive.core.strategies import method_digest
from strathive.remote import access
from strathive.remote.ownership import ACTIONS, TITLES
from strathive.remote.schemas import _model

from .platform import atomic, verify_owner_token


def token_path(platform):
    return Path(platform.cfg.get("owner_token") or platform.root / "owner.token").expanduser()


def install_owner(platform):
    """Dedicated operator credential, never added to any role's tool list."""
    path = token_path(platform)
    cfg = access.load()
    if path.is_file():
        verify_owner_token(path, cfg)
        return
    name = "owner-" + platform.cfg["instance"]
    require(name not in cfg.get("agents", {}), "owner bridge grant exists, restore credential")
    access.grant(cfg, name, ["owner_bridge"], all_objects=True, deliver=lambda token: atomic(path, token + "\n"))


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(", ", ": "))


def _digest(text):
    return hashlib.sha256(" ".join(text.split()).encode()).hexdigest()


def _time(value):
    time = datetime.fromisoformat(value)
    if time.tzinfo is None:
        time = time.replace(tzinfo=SHANGHAI)
    return time.astimezone(SHANGHAI).strftime("%Y-%m-%d %H:%M:%S")


def proposal_text(ticket, code):
    action, data, facts = ticket["action"], ticket["data"], ticket["facts"]
    rows = [f"【用户确认 · {TITLES[action]}】", f"策略 #{ticket['strategy_id']} {_json(facts['name'])}"]
    if action == "claim":
        rows.append("沿用原资产与历史，不自动启停。请先核对原授权、待认领成交和券商在途。")
    if facts.get("open_instructions"):
        rows.append("相关未结和在途 " + _json(facts["open_instructions"]))
    if "previous_method" in facts:
        rows.append("原方法 " + _json(facts["previous_method"]))
    if "intent" in facts:
        intent = facts["intent"]
        side = "买入" if intent["side"] == "buy" else "卖出"
        rows.append(f"D{data['intent_id']} 第 {data['revision']} 版 · {side} {intent['symbol']} "
                    f"{intent['quantity']} 股/份，试算价 {intent['price']}")
        rows.append("复核（北京时间 " + _time(intent["ledger_as_of"]) + "）" + _json(intent["checks"]))
    if "trade" in facts:
        rows.append("实际成交 " + _json(facts["trade"]))
    if "current_order" in facts:
        rows.append("现有执行情况 " + _json(facts["current_order"]))
    if "terms" in data:
        terms = data["terms"]
        rows.extend([f"累计数量 {terms['quantity_min']} 至 {terms['quantity_max']}，"
                     f"价格下限 {terms.get('price_min') or '不限'}，上限 {terms.get('price_max') or '不限'}",
                     f"北京时间 {_time(terms['valid_from'])} 至 {_time(terms['valid_until'])}（不含结束时刻）",
                     "加急" if terms.get("urgent") else "普通通知"])
        for key, label in (("trigger_condition", "触发条件"), ("watch_id", "盯盘预约")):
            if key in terms:
                rows.append(label + " " + _json(terms[key]))
    if action == "respond":
        rows.append({"accept": "决定采用", "defer": "暂缓", "withdraw": "撤回决定",
                     "decline": "放弃", "exception": "仅批准例外"}[data["decision"]])
    if data:
        rows.append("完整内容 " + _json({k: v for k, v in data.items() if k != "terms"}))
    rows.append(f"10 分钟内回复「确认 {code}」生效。未确认不办理。")
    text = "\n".join(rows)
    require(len(text.encode()) < 19000, "确认内容过长，请拆分或精简")
    return text


TOOLS = ("owner_prepare", "owner_confirm", "owner_message")


def catalog(name):
    if name == "owner_message":
        return {"description": "仅限本策略群用户明确给出单条完整动作。只传原始消息编号，禁止传正文。",
                "type": "object", "required": ["message_id"], "properties": {"message_id": {"type": "string"}}}
    if name == "owner_prepare":
        return {"description": "发送待确认摘要。用户决策策略专用，未确认不执行。",
                "type": "object", "required": ["strategy_id", "request_id", "action", "data"],
                "properties": {"strategy_id": {"type": "integer"}, "request_id": {"type": "string"},
                               "action": {"enum": list(ACTIONS)}, "data": {"type": "object"}},
                "action_inputs": {k: _model(fn).model_json_schema() for k, fn in ACTIONS.items()}}
    return {"description": "核验用户原始飞书消息并办理，严禁拼装授权。优先传用户回复的 message_id，缺少时尝试定位本会话入站记录。",
            "type": "object", "required": ["code"],
            "properties": {"code": {"type": "string"}, "message_id": {"type": "string"}}}


class Confirmations:
    def __init__(self, platform, call):
        self.platform, self.call = platform, call
        self.path = platform.root / "owner.db"
        self.lock = threading.Lock()
        self.inbound = {}
        with closing(self._db()) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS proposal (
                code TEXT PRIMARY KEY, reference TEXT UNIQUE NOT NULL, context TEXT NOT NULL,
                fingerprint TEXT NOT NULL, preview TEXT NOT NULL, chat TEXT, sent TEXT,
                proof TEXT, result TEXT)""")

    def _db(self):
        db = sqlite3.connect(self.path, isolation_level=None)
        db.row_factory = sqlite3.Row
        return db

    def remember(self, payload):
        """Transport hook only. No model arguments or message bodies enter this cache."""
        session, mid = payload["session"], payload["message_id"]
        owner = self.platform.cfg["owner"]
        require(payload.get("sender") == owner and (
            session == f"agent:main:feishu:direct:{owner}" or
            re.fullmatch(r"agent:sh-[a-f0-9]{12}-[1-9]\d*:feishu:group:[^:]+", session)),
            "wrong inbound context", "forbidden")
        at, parent, digest = payload["at"], payload["parent"], payload["digest"]
        require(re.fullmatch(r"om_[A-Za-z0-9_]{1,120}", mid) and type(at) is int
                and isinstance(parent, str) and re.fullmatch(r"[0-9a-f]{64}", digest), "invalid inbound")
        with self.lock:
            self._expire()
            if len(self.inbound) < 128:
                self.inbound.setdefault((session, mid), (at, parent, digest, time.monotonic()))

    def _expire(self):
        cutoff = time.monotonic() - 600
        self.inbound = {k: v for k, v in self.inbound.items() if v[3] > cutoff}

    def invoke(self, agent, session, tool, args, item=None):
        context = method_digest([self.platform.cfg["instance"], self.platform.cfg["owner"], agent, session])
        require(isinstance(args, dict), "object required")
        with self.lock, closing(self._db()) as db:
            self._expire()
            if tool == "owner_message":
                require(item and set(args) == {"message_id"} and args["message_id"],
                        "advisor group and original Feishu message ID required", "forbidden")
                for msg, text, proof in self._messages(session, item.chat, args["message_id"]):
                    require(not msg.get("parent_id"), "引用回复请使用确认单。")
                    return self.call(tool, dict(strategy_id=item.strategy, agent=agent, text=text, **proof))
                require(False, "用户原话无法核实，请使用待确认摘要。", "forbidden")
            if tool == "owner_prepare":
                require(set(args) == {"strategy_id", "request_id", "action", "data"}
                        and type(args["strategy_id"]) is int and isinstance(args["request_id"], str)
                        and 0 < len(args["request_id"].strip()) <= 128, "invalid proposal")
                require(item is None or args["strategy_id"] == item.strategy, "wrong strategy", "forbidden")
                return self._prepare(db, context, agent, args, item.chat if item else None)
            require(tool == "owner_confirm" and set(args) <= {"code", "message_id"}
                    and isinstance(args.get("code"), str), "provide confirmation code")
            row = db.execute("SELECT * FROM proposal WHERE context=? AND code=?",
                             (context, args["code"].strip().upper())).fetchone()
            require(row and row["sent"], "unknown proposal", "not_found")
            if row["result"]:
                return json.loads(row["result"])
            if row["proof"]:
                proof = json.loads(row["proof"])
            else:
                proof = self._verify(session, row, args.get("message_id"))
                db.execute("UPDATE proposal SET proof=? WHERE code=?", (_json(proof), row["code"]))
            result = self.call("owner_confirm", {**json.loads(row["preview"]), **proof})
            db.execute("UPDATE proposal SET result=? WHERE code=?", (_json(result), row["code"]))
            return result

    def _prepare(self, db, context, agent, args, chat):
        ref = method_digest([context, args["request_id"]])
        fingerprint = method_digest(args)
        row = db.execute("SELECT * FROM proposal WHERE reference=?", (ref,)).fetchone()
        if row is None:
            preview = self.call("owner_preview", dict(strategy_id=args["strategy_id"], action=args["action"],
                                                     data=args["data"], agent=agent, reference=ref))
            code = secrets.token_hex(5).upper()
            db.execute("INSERT INTO proposal(code,reference,context,fingerprint,preview) VALUES(?,?,?,?,?)",
                       (code, ref, context, fingerprint, _json(preview)))
            row = db.execute("SELECT * FROM proposal WHERE reference=?", (ref,)).fetchone()
        require(row["fingerprint"] == fingerprint, "request changed", "request_conflict")
        if row["result"]:
            return json.loads(row["result"])
        if not row["sent"]:
            text = proposal_text(json.loads(row["preview"])["ticket"], row["code"])
            if chat:
                self.platform.feishu.verify(chat)
            sent = self.platform.feishu.request(
                "POST", "im/v1/messages", params={"receive_id_type": "chat_id" if chat else "open_id"},
                json={"receive_id": chat or self.platform.cfg["owner"], "msg_type": "text",
                      "content": _json({"text": text}), "uuid": str(uuid.uuid5(uuid.NAMESPACE_URL, ref))})
            require(sent.get("message_id") and sent.get("chat_id") and (not chat or chat == sent["chat_id"]),
                    "confirmation delivery unknown", "unavailable")
            db.execute("UPDATE proposal SET chat=?,sent=? WHERE code=?",
                       (sent["chat_id"], sent["message_id"], row["code"]))
        return dict(status="awaiting_user", code=row["code"], message="已发待确认摘要，尚未执行。")

    def _messages(self, session, chat, message_id):
        request = self.platform.feishu.request
        if message_id:
            require(isinstance(message_id, str) and re.fullmatch("om_[A-Za-z0-9_-]{1,120}", message_id),
                    "invalid Feishu message ID")
            messages = request("GET", "im/v1/messages/" + message_id,
                               params={"user_id_type": "open_id"})["items"]
        else:
            messages = request("GET", "im/v1/messages", params={"container_id_type": "chat",
                               "container_id": chat, "sort_type": "ByCreateTimeDesc", "page_size": 20,
                               "user_id_type": "open_id"})["items"]
        owner = self.platform.cfg["owner"]
        for msg in messages:
            sender = msg.get("sender", {})
            if (sender.get("id") != owner or sender.get("sender_type") != "user" or msg.get("deleted")
                    or msg.get("chat_id") != chat or msg.get("msg_type") != "text"
                    or not msg.get("message_id") or message_id and message_id != msg["message_id"]):
                continue
            text = json.loads(msg["body"]["content"]).get("text", "").strip()
            for mention in msg.get("mentions") or []:
                key = mention.get("key")
                if key and text.startswith(key):
                    text = text[len(key):].strip()
            original = self.inbound.get((session, msg["message_id"]))
            if original:
                at, parent, digest, _ = original
                if (at != int(msg["create_time"]) or parent != (msg.get("parent_id") or "")
                        or digest != _digest(text)):
                    continue
            elif msg.get("updated"):
                continue
            sent_at = datetime.fromtimestamp(int(msg["create_time"]) / 1000, timezone.utc)
            yield msg, text, dict(message_ref=method_digest([owner, chat, msg["message_id"]]),
                                  confirmed_at=sent_at.isoformat())

    def _verify(self, session, row, message_id):
        action = json.loads(row["preview"])["ticket"]["action"]
        replies = {"确认", "确认办理"}
        if action == "submit":
            replies.update({"按这版发到中台", "就按这版发到中台"})
        if not message_id:
            expected = {_digest("确认" + sep + row["code"]) for sep in ("", " ")}
            matches = [mid for (source, mid), (_, parent, digest, _) in self.inbound.items()
                       if source == session and (parent == row["sent"] or digest in expected)]
            if len(matches) == 1:
                message_id = matches[0]
        for msg, text, proof in self._messages(session, row["chat"], message_id):
            if re.fullmatch(r"确认\s*" + row["code"], text, re.I):
                return proof
            if msg.get("parent_id") == row["sent"] and text in replies:
                return proof
        require(False, "未核实用户原文，请在原会话回复确认码。", "forbidden")
