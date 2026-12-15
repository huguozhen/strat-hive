"""A deterministic instruction desk. Only authenticated human replies enter here.

Persist the exact MCP request *before* calling the ledger. The same message can
therefore recover a lost receipt even after the instruction has changed state.
"""
from contextlib import closing
import hashlib
import json
import re
import secrets
import sqlite3
import time

from strathive.core.rules import LedgerError, require
from strathive.remote.instruction_inbox import InstructionInbox


def _key(*parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()


def _fields(text):
    try:
        value = json.loads(text)
    except ValueError:
        raise LedgerError("invalid_input", "请提供完整的 JSON 对象。") from None
    require(isinstance(value, dict), "请提供一份回单。")
    return value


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
            """)

    def reply(self, *, chat, sender, message, parent, text):
        require(chat == self.inbox.chat and sender == self.inbox.owner and message and isinstance(text, str),
                "消息来源不匹配", "forbidden")
        scope = _key(self.inbox.source, chat, sender)
        key = _key(scope, message)
        fingerprint = _key(parent, text)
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
                    command = self._prepare(db, scope, key, parent, text.strip())
                    answer = command if isinstance(command, str) else None
                    db.execute("INSERT INTO answer VALUES (?,?,?,?)", (key, fingerprint, json.dumps(command), answer))
                    if answer:
                        return answer
            tool, args = command
            result = self.call(tool, dict(args, request_id=key))
            response = self._receipt(tool, args, result)
            with db:
                db.execute("UPDATE answer SET result=? WHERE id=?", (response, key))
            return response

    def _confirm(self, db, scope, command, description):
        code = secrets.token_hex(6)
        db.execute("INSERT INTO confirmation VALUES (?,?,?,?,NULL)",
                   (code, scope, self.clock()+600, json.dumps(command)))
        return f"{description}\n尚未写入。核对后在本群单独发送「确认 {code}」，10 分钟内有效。"

    def _prepare(self, db, scope, key, parent, text):
        action, _, detail = text.partition(" ")
        if action == "确认":
            require(not parent, "请单独发送确认码。")
            row = db.execute("UPDATE confirmation SET claimed=? WHERE code=? AND scope=? AND expires>? "
                             "AND claimed IS NULL RETURNING command", (key, detail.strip(), scope, self.clock())).fetchone()
            require(row, "确认码无效、已使用或已过期。")
            return json.loads(row[0])
        if action in {"更正", "作废", "待归属", "认领"}:
            require(not parent, "请单独发起回单处理，不能引用其他指令。")
            args = _fields(detail)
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
            return self._confirm(db, scope, [tool, args], action + "预览 " + json.dumps(info, ensure_ascii=False))

        explicit = re.match(r"^#([1-9][0-9]{0,17})\s+(.+)$", text, re.S)
        ident = int(explicit[1]) if explicit else None
        if explicit:
            action, _, detail = explicit[2].partition(" ")
        ref = self.inbox.resolve(chat=self.inbox.chat, sender=self.inbox.owner, parent_id=parent, instruction_id=ident)
        require(ref or (not parent and ident), "请直接引用对应通知，或单独发送 #编号 和操作。引用与编号须一致。")
        ident = ref.instruction_id if ref else ident
        item = self.call("instruction_query", {"instruction_id": ident})
        revision = item["revision_record"]
        if ref:
            require(ref.strategy_id == item["strategy_id"], "策略不匹配，请核对。")
            require(ref.revision == revision["number"], "条款已变，请核对最新通知。历史回单先走待归属。")
        args = dict(instruction_id=ident, expected_revision=item["revision"])
        summary = f"指令 #{ident} · 策略 {item['strategy_id']} · {item['symbol']} · 条款 v{revision['number']}"
        if action in {"不做", "停止"}:
            decision = "reject"
            if item["filled_quantity"]:
                decision = "complete" if item["filled_quantity"] >= revision["terms"]["quantity_min"] else "cancel"
            tool = "instruction_transition"
            args.update(action=decision, reason=detail.strip() or action)
        elif action in {"备注", "还在等"}:
            tool = "instruction_note"
            args["reason"] = detail.strip() or action
        elif action in {"成交", "已成交"}:
            require(detail, "请提供证券、方向、实际数量、价格、成交时间、券商来源及成交编号。")
            fill = _fields(detail)
            required = {"security", "side", "price", "quantity", "effective_at", "external_source", "external_trade_id"}
            require(required <= fill.keys() <= required | {"overrides", "note"},
                    "回单需含 security、side、price、quantity、effective_at、external_source、external_trade_id。")
            require(all(isinstance(fill[k], str) and fill[k].strip() for k in ("external_source", "external_trade_id")),
                    "请核对券商和成交编号。")
            require(fill["side"] == item["side"] and fill["security"] in (item["symbol"], item["symbol"].split(".")[-1]),
                    "证券或方向与指令不符。")
            tool = "trade_record"
            args = dict(fill, strategy_id=item["strategy_id"], instruction_id=ident,
                        expected_instruction_revision=item["revision"])
        else:
            return summary + "。请回复「不做 原因」「备注 内容」「停止」或「成交 回单JSON」。"
        command = [tool, args]
        if not ref or tool == "trade_record":
            return self._confirm(db, scope, command, summary + "\n" + text)
        return command

    def _receipt(self, tool, args, result):
        if tool == "trade_record":
            result = self.call("instruction_query", {"instruction_id": args["instruction_id"]})
        if "instruction_id" in args:
            return (f"指令 #{args['instruction_id']} 已记录。已成交 {result['filled_quantity']}，"
                    f"剩余 {result['remaining_quantity']}，状态 {result['status']}。")
        return f"{tool} 已记录，编号 {args.get('trade_id') or args.get('fact_id') or result.get('id')}。"
