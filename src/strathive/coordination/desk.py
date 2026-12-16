"""A deterministic instruction desk. Only authenticated human replies enter here.

Persist the exact MCP request *before* calling the ledger. The same message can
therefore recover a lost receipt even after the instruction has changed state.
"""
from contextlib import closing
from datetime import datetime
from decimal import Decimal, InvalidOperation
import hashlib
import json
import re
import secrets
import sqlite3
import time

from strathive.core.rules import SHANGHAI, LedgerError, require
from strathive.remote.instruction_inbox import InstructionInbox


def _key(*parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()


def _fill_price(fill):
    try:
        price = Decimal(str(fill["price"]))
        at = datetime.fromisoformat(fill["effective_at"])
    except (InvalidOperation, TypeError, ValueError):
        raise LedgerError("invalid_input", "请核对准确成交价和时间。") from None
    require(price.is_finite() and price > 0 and at.tzinfo and type(fill["quantity"]) is int
            and fill["quantity"] > 0, "请核对成交价、数量和带时区的时间。")
    return price


class Desk:
    def __init__(self, inbox: InstructionInbox, call, clock=time.time):
        self.inbox, self.call, self.clock = inbox, call, clock
        with closing(sqlite3.connect(inbox.path)) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS answer (
                    id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, command TEXT, result TEXT);
                CREATE TABLE IF NOT EXISTS confirmation (
                    code TEXT PRIMARY KEY, scope TEXT NOT NULL, expires REAL NOT NULL,
                    command TEXT NOT NULL, claimed TEXT);
                CREATE TABLE IF NOT EXISTS desk_turn (
                    scope TEXT PRIMARY KEY, token TEXT UNIQUE, expires REAL, context TEXT, awaiting INTEGER);
            """)
        self.scope = _key(inbox.source, inbox.chat, inbox.owner)

    def reply(self, *, chat, sender, message, parent, text):
        require(chat == self.inbox.chat and sender == self.inbox.owner and message and isinstance(text, str),
                "消息来源不匹配", "forbidden")
        key = _key(self.scope, message)
        fingerprint = _key(parent, text)
        match = re.fullmatch(r"确认\s+([a-f0-9]{12})", text.strip())
        if not match:
            return self._begin(key, fingerprint, parent, text)
        require(not parent, "请单独发送确认码。")
        return self._commit(key, fingerprint, match[1])

    def card_event(self, *, chat, sender, event, notification=None, action=None, code=None):
        """Internal adapter seam only. The caller must verify the platform signature
        and resolve button data server-side. Never expose as a model tool or HTTP route.
        """
        require(chat == self.inbox.chat and sender == self.inbox.owner and event,
                "消息来源不匹配", "forbidden")
        key = _key(self.scope, "card", event)
        if code:
            return self._commit(key, _key(code), code)
        require(notification and action in {"停止", "成交", "备注"}, "请核对卡片操作。")
        return self._begin(key, _key(notification, action), notification, "", action)

    def _begin(self, key, fingerprint, parent, text, card_action=None):
        """Called only after channel verification. A verified card can supply its original
        notification as parent and a namespaced event key, then use propose like chat.
        """
        with closing(sqlite3.connect(self.inbox.path, timeout=10)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            seen = db.execute("SELECT fingerprint FROM answer WHERE id=?", (key,)).fetchone()
            if seen:
                require(seen[0] == fingerprint, "消息发生变化，请重新发送。", "request_conflict")
                return {"duplicate": True}
            context = {"text": text, "parent": parent, "card_action": card_action}
            ids = set(re.findall(r"[#＃]([1-9][0-9]{0,17})(?![0-9])", re.sub(r"策略\s*[#＃]", "策略", text)))
            if ids:
                context["ident"] = int(next(iter(ids)))
                context["ambiguous"] = len(ids) > 1
            elif not parent:
                previous = db.execute("SELECT context FROM desk_turn WHERE scope=? AND awaiting AND expires>?",
                                      (self.scope, self.clock())).fetchone()
                if previous:
                    context = dict(json.loads(previous[0]), text=text, continuation=True)
            db.execute("INSERT INTO answer(id,fingerprint) VALUES (?,?)", (key, fingerprint))
            db.execute("DELETE FROM confirmation WHERE scope=? AND claimed IS NULL", (self.scope,))
            db.execute("INSERT OR REPLACE INTO desk_turn VALUES (?,?,?,?,0)",
                       (self.scope, secrets.token_hex(12), self.clock()+600, json.dumps(context)))
            return {"dispatch": True}

    def propose(self, action, fields, turn=None):
        """The Agent can inspect, request a follow-up or draft. It cannot commit."""
        require(isinstance(fields, dict), "参数必须为对象。")
        with closing(sqlite3.connect(self.inbox.path, timeout=10)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT token,context FROM desk_turn WHERE scope=? AND expires>?",
                             (self.scope, self.clock())).fetchone()
            require(row and (action == "inspect" or turn == row[0]), "对话已更新或过期，请重新引用通知。")
            token, raw = row
            context = json.loads(raw)
            if action == "inspect":
                result = dict(turn=token, text=context["text"], card_action=context["card_action"],
                              continuation=context.get("continuation", False))
                if context["parent"] or context.get("ident"):
                    item = self._target(context)
                    result["instruction"] = {k: item[k] for k in (
                        "id", "revision", "strategy_id", "symbol", "side", "filled_quantity",
                        "remaining_quantity", "status", "revision_record")}
                    context.setdefault("revision", item["revision"])
                    require(context["revision"] == item["revision"], "指令已变化，请重新引用。")
                    db.execute("UPDATE desk_turn SET context=? WHERE scope=?", (json.dumps(context), self.scope))
                return result
            if action == "clarify":
                require("revision" in context or fields == {"action": "人工成交"}, "请引用原通知或带上 #编号。")
                db.execute("UPDATE desk_turn SET awaiting=1 WHERE scope=?", (self.scope,))
                return {"awaiting": True}
            require(context["card_action"] in (None, action), "卡片操作不一致，请重新引用原通知。")
            preview = self._prepare(db, context, action, fields.copy())
            db.execute("DELETE FROM desk_turn WHERE scope=?", (self.scope,))
            return preview

    def _commit(self, key, fingerprint, code):
        with closing(sqlite3.connect(self.inbox.path, timeout=10)) as db:
            with db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("SELECT fingerprint,command,result FROM answer WHERE id=?", (key,)).fetchone()
                if row:
                    require(row[0] == fingerprint, "消息发生变化，请重新发送。", "request_conflict")
                    if row[2]:
                        return row[2]
                    command = json.loads(row[1])
                else:
                    pending = db.execute("UPDATE confirmation SET claimed=? WHERE code=? AND scope=? AND expires>? "
                                         "AND claimed IS NULL RETURNING command",
                                         (key, code, self.scope, self.clock())).fetchone()
                    require(pending, "确认码无效、已使用或已过期。")
                    command = json.loads(pending[0])
                    db.execute("INSERT INTO answer VALUES (?,?,?,NULL)", (key, fingerprint, pending[0]))
            tool, args = command
            result = self.call(tool, dict(args, request_id=key))
            response = self._receipt(tool, args, result)
            with db:
                db.execute("UPDATE answer SET result=? WHERE id=?", (response, key))
            return response

    def _confirm(self, db, command, description):
        code = secrets.token_hex(6)
        db.execute("INSERT INTO confirmation VALUES (?,?,?,?,NULL)",
                   (code, self.scope, self.clock()+600, json.dumps(command)))
        return dict(code=code, preview=f"{description}\n尚未写入。核对后在本群单独发送「确认 {code}」，10 分钟内有效，发新消息后失效。")

    def _target(self, context):
        require(not context.get("ambiguous"), "请一次只处理一条指令。")
        parent, ident = context["parent"], context.get("ident")
        ref = self.inbox.resolve(chat=self.inbox.chat, sender=self.inbox.owner, parent_id=parent, instruction_id=ident)
        require(ref or (not parent and ident), "请直接引用对应通知，或单独发送 #编号 和操作。引用与编号须一致。")
        ident = ref.instruction_id if ref else ident
        item = self.call("instruction_query", {"instruction_id": ident})
        revision = item["revision_record"]
        if ref:
            require(ref.strategy_id == item["strategy_id"], "策略不匹配，请核对。")
            require(ref.revision == revision["number"], "条款已变，请核对最新通知。历史回单先走待归属。")
        return item

    def _prepare(self, db, context, action, args):
        standalone = {
            "人工成交": ({"strategy_id", "security", "side", "quantity", "price", "reason"},
                         {"effective_at", "external_source", "external_trade_id"}),
            "更正": ({"trade_id", "reason", "changes"}, set()),
            "作废": ({"trade_id", "reason"}, set()),
            "待归属": ({"account_id", "source", "payload", "reason"}, {"external_trade_id", "candidate_strategy_id"}),
            "认领": ({"fact_id", "strategy_id"}, {"trade_id"}),
        }
        if action in standalone:
            require(not context["parent"] and not context.get("ident"), "请单独发起回单处理，不能引用其他指令。")
            required, optional = standalone[action]
            require(required <= args.keys() <= required | optional, "请核对回单字段 " + ", ".join(sorted(required)))
            if action == "人工成交":
                require(type(args["strategy_id"]) is int and args["strategy_id"] > 0
                        and args["side"] in ("buy", "sell")
                        and all(isinstance(args[k], str) and args[k].strip() for k in ("security", "reason")),
                        "请核对策略、证券、方向和下单理由。")
                args.setdefault("effective_at", datetime.fromtimestamp(self.clock(), SHANGHAI).isoformat(timespec="seconds"))
                price = _fill_price(args)
                direction = "买入" if args["side"] == "buy" else "卖出"
                detail = (f"人工成交 · 策略 {args['strategy_id']}（无关联指令）\n"
                          f"{direction} {args['security']} × {args['quantity']}，成交价 {price}\n"
                          f"时间 {args['effective_at']}\n理由 {args['reason']}")
                if "external_source" in args or "external_trade_id" in args:
                    require(all(isinstance(args.get(k), str) and args[k].strip()
                                for k in ("external_source", "external_trade_id")), "券商和成交编号请一起提供或同时省略。")
                    detail += f"\n券商 {args['external_source']}，成交编号 {args['external_trade_id']}"
                # _commit persists the preview and uses the confirmation message as the idempotency key.
                return self._confirm(db, ["trade_record", args], detail)
            if action in {"作废", "更正"}:
                tool = "trade_void" if action == "作废" else "trade_correct"
                preview = self.call(tool + "_preview", args)
                args["preview_id"] = preview["preview_id"]
                info = dict(strategy=preview["strategy_id"], trade=args["trade_id"],
                            reason=args["reason"], changes=args.get("changes"),
                            before=preview["before"]["assets"], after=preview["after"]["assets"])
            else:
                tool = "pending_fill_receive" if action == "待归属" else "pending_fill_resolve"
                info = args
            return self._confirm(db, [tool, args], action + "预览 " + json.dumps(info, ensure_ascii=False))

        item = self._target(context)
        require(context.get("revision") == item["revision"], "指令已变化，请重新核对。")
        ident, revision = item["id"], item["revision_record"]
        fields = args
        args = dict(instruction_id=ident, expected_revision=item["revision"])
        summary = f"指令 #{ident} · 策略 {item['strategy_id']} · {item['symbol']} · 条款 v{revision['number']}"
        if action in {"停止", "备注"}:
            require(fields.keys() == {"reason"} and isinstance(fields["reason"], str) and fields["reason"].strip(),
                    "请提供原因或备注。")
            args.update(fields)
        if action == "停止":
            decision = "reject"
            if item["filled_quantity"]:
                decision = "complete" if item["filled_quantity"] >= revision["terms"]["quantity_min"] else "cancel"
            tool = "instruction_transition"
            args.update(action=decision)
            summary += " · " + {"reject":"拒绝", "complete":"完结", "cancel":"取消剩余"}[decision]
        elif action == "备注":
            tool = "instruction_note"
        elif action == "成交":
            fill = fields
            required = {"security", "side", "price", "quantity", "effective_at", "external_source", "external_trade_id"}
            require(required <= fill.keys() <= required | {"overrides", "note"},
                    "回单需含 security、side、price、quantity、effective_at、external_source、external_trade_id。")
            require(all(isinstance(fill[k], str) and fill[k].strip() for k in ("external_source", "external_trade_id")),
                    "请核对券商和成交编号。")
            price = _fill_price(fill)
            require(fill["side"] == item["side"] and fill["security"] in (item["symbol"], item["symbol"].split(".")[-1]),
                    "证券或方向与指令不符。")
            tool = "trade_record"
            args = dict(fill, strategy_id=item["strategy_id"], instruction_id=ident,
                        expected_instruction_revision=item["revision"])
        else:
            raise LedgerError("invalid_input", "不支持该操作。")
        if action == "成交":
            direction = "买入" if fill["side"] == "buy" else "卖出"
            detail = (f"{direction} {fill['quantity']}，成交价 {price}，{fill['effective_at']}\n"
                      f"券商 {fill['external_source']}，成交编号 {fill['external_trade_id']}")
            for name, label in (("overrides", "费用"), ("note", "备注")):
                if name in fields:
                    detail += f"\n{label} " + json.dumps(fields[name], ensure_ascii=False)
        else:
            detail = action + " · " + fields["reason"]
        description = summary + "\n" + detail
        return self._confirm(db, [tool, args], description)

    def _receipt(self, tool, args, result):
        if tool == "trade_record":
            if "instruction_id" not in args:
                return f"策略 {args['strategy_id']} 人工成交已记录，编号 {result['id']}。" + result.get("warning", "")
            result = self.call("instruction_query", {"instruction_id": args["instruction_id"]})
        if "instruction_id" in args:
            return (f"指令 #{args['instruction_id']} 已记录。已成交 {result['filled_quantity']}，"
                    f"剩余 {result['remaining_quantity']}，状态 {result['status']}。")
        return f"{tool} 已记录，编号 {args.get('trade_id') or args.get('fact_id') or result.get('id')}。"
