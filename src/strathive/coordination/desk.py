"""Authenticated Feishu conversations. The agent interprets intent, the ledger owns facts."""

from contextlib import closing
from datetime import datetime
from decimal import Decimal
import hashlib
import json
import logging
import re
import sqlite3
import threading
import time

from strathive.core.rules import SHANGHAI, LedgerError, decimal, quantity, require
from strathive.remote.instruction_inbox import InstructionInbox


def _key(*parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _local(seconds):
    return datetime.fromtimestamp(seconds, SHANGHAI).isoformat(timespec="seconds")


def _time(value):
    try:
        at = datetime.fromisoformat(value)
    except ValueError, TypeError:
        raise LedgerError(
            "invalid_input", "请提供完整成交日期和时间，例如 2026-12-16T09:43:00+08:00。"
        ) from None
    require(":" in value, "只有日期，请补充实际成交时间。")
    return (at if at.tzinfo else at.replace(tzinfo=SHANGHAI)).astimezone(SHANGHAI)


def _error(exc):
    hint = {
        "revision_conflict": "记录已变化，请重新查询并核对。",
        "not_found": "请核对策略、证券或记录编号。",
        "ledger_conflict": "请核对成交时间、资金、持仓和遗漏的交易。",
        "forbidden": "当前会话无权执行该操作。",
    }.get(exc.code, "请核对相关字段，只补充缺失或有冲突的信息。")
    return dict(status="rejected", error=exc.code, message=str(exc), suggestion=hint)


class Desk:
    def __init__(self, inbox: InstructionInbox, call, clock=time.time, *, read_original=None, lookup=None):
        self.inbox, self.call, self.clock = inbox, call, clock
        self.read_original = read_original
        self.lookup = lookup or call
        self.on_write = self.on_receipt = self.on_change = None
        self.scope = _key(inbox.source, inbox.chat, inbox.owner)
        self.lock = threading.RLock()
        with closing(self.db()) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS desk_message (
                    id TEXT PRIMARY KEY, scope TEXT, received REAL, context TEXT, run TEXT UNIQUE);
                CREATE TABLE IF NOT EXISTS desk_operation (
                    id TEXT PRIMARY KEY, message TEXT, command TEXT, result TEXT);
                CREATE INDEX IF NOT EXISTS desk_operations_by_message ON desk_operation(message);
                CREATE TABLE IF NOT EXISTS desk_review (
                    scope TEXT, target TEXT, origin TEXT, expires REAL, command TEXT,
                    PRIMARY KEY(scope,target));
                CREATE TABLE IF NOT EXISTS receipt_ref (
                    scope TEXT, message TEXT, trade_id INTEGER, PRIMARY KEY(scope,message));
            """)

    def db(self):
        return sqlite3.connect(self.inbox.path, timeout=10)

    def reply(self, *, chat, sender, message, parent, text, sent_at=None, button=None):
        require(
            chat == self.inbox.chat and sender == self.inbox.owner and message and isinstance(text, str),
            "消息来源不匹配。",
            "forbidden",
        )
        key = _key(self.scope, message)
        with self.lock, closing(self.db()) as db, db:
            old = db.execute("SELECT context FROM desk_message WHERE id=?", (key,)).fetchone()
            if old:
                saved = json.loads(old[0])
                require(
                    saved["text"] == text and saved["parent"] == parent,
                    "消息已变更，请重新发送。",
                    "request_conflict",
                )
                results = self._results(db, key)
                return {"duplicate": True, "operations": results}
            context = dict(text=text, parent=parent, sent_at=_local(sent_at or self.clock()))
            if button:
                context["button"] = button
            if parent:
                ref = self.inbox.resolve(chat=chat, sender=sender, parent_id=parent)
                receipt = db.execute(
                    "SELECT trade_id FROM receipt_ref WHERE scope=? AND message=?", (self.scope, parent)
                ).fetchone()
                if ref:
                    context.update(instruction_id=ref.instruction_id, revision=ref.revision)
                elif receipt:
                    context["trade_id"] = receipt[0]
                else:
                    require(
                        not button and self.read_original and re.fullmatch(r"om_[a-zA-Z0-9_-]+", parent),
                        "无法核实引用，请引用本人消息或指令。",
                    )
                    original = self.read_original(parent)
                    context["original"] = original["text"]
                    if original.get("sent_at"):
                        context["original_at"] = _local(original["sent_at"])
            db.execute(
                "INSERT INTO desk_message VALUES (?,?,?,?,NULL)",
                (key, self.scope, self.clock(), json.dumps(context)),
            )
            return {"dispatch": True}

    @staticmethod
    def _results(db, key):
        return [
            json.loads(row[0]) if row[0] else {"status": "unknown", "message": "请按原参数重试以恢复回执。"}
            for row in db.execute("SELECT result FROM desk_operation WHERE message=? ORDER BY rowid", (key,))
        ]

    def _instruction(self, context, ident):
        require(type(ident) is int and ident > 0, "请提供指令编号。")
        item = self.call("instruction_query", {"instruction_id": ident})
        if context.get("instruction_id") == ident:
            require(item["revision_record"]["number"] == context["revision"], "条款已变，请引用最新指令。")
        return item

    def _bind(self, db, run, source_text):
        """OpenClaw loads dispatch hooks and tool factories in independent plugin instances."""
        token = _key(self.scope, "run", run)
        with db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT id FROM desk_message WHERE run=?", (token,)).fetchone()
            if row:
                return row[0]
            rows = db.execute(
                """SELECT id,context FROM desk_message WHERE scope=? AND received>? AND run IS NULL
                                 ORDER BY rowid""",
                (self.scope, self.clock() - 180),
            ).fetchall()
            require(rows, "没有本次对话的已核验消息，请从指令中台发起。", "forbidden")
            if len(rows) > 1:
                # Avoid assigning a previous unanswered message to a later run.
                rows = [r for r in rows if source_text and json.loads(r[1])["text"] == source_text]
                require(
                    rows,
                    "有多条未关联的消息，请调用 desk_context，source_text 填本人本轮原文（去掉 @）。",
                    "request_conflict",
                )
            db.execute("UPDATE desk_message SET run=? WHERE id=?", (token, rows[0][0]))
            return rows[0][0]

    def execute(self, message, tool, fields, *, run=None):
        require((message or run) and isinstance(fields, dict), "请从指令中台发起操作。")
        with self.lock, closing(self.db()) as db:
            key = (
                self._bind(db, run, fields.get("source_text") if tool == "desk_context" else None)
                if run
                else _key(self.scope, message)
            )
            row = db.execute(
                "SELECT context FROM desk_message WHERE id=? AND received>?", (key, self.clock() - 1800)
            ).fetchone()
            require(row, "找不到本次已核验的消息或会话已过期，请重新发送。", "forbidden")
            context = json.loads(row[0])
            if tool == "desk_context":
                context["operations"] = self._results(db, key)
                reviews = db.execute(
                    "SELECT command FROM desk_review WHERE scope=? AND expires>? AND origin!=?",
                    (self.scope, self.clock(), key),
                )
                context["pending_reviews"] = [
                    {k: v for k, v in json.loads(command).items() if k != "preview_id"}
                    for (command,) in reviews
                ]
                if "instruction_id" in context:
                    context["instruction"] = self._instruction(context, context["instruction_id"])
                if "trade_id" in context:
                    context["trade"] = self.call("trade_query", {"trade_id": context["trade_id"]})
                return context
            if tool in ("strategy_query", "position_query"):
                ident = fields.get("strategy_id")
                if tool == "position_query":
                    require(ident, "请指定策略编号。")
                if not ident:
                    return self.lookup("strategy_query", {})
                item = self.lookup("strategy_query", {"strategy_id": ident})
                return item["assets"] if tool == "position_query" else item["identity"]
            if tool == "security_lookup":
                return self.lookup(tool, {"query": fields.get("query")})
            if tool in ("trade_query", "instruction_query", "pending_fill_query"):
                args = fields.copy()
                code, day = args.pop("security", None), args.pop("date", None)
                ident = args.pop("instruction_id", None) if tool == "trade_query" else None
                if ident is not None:
                    item = self._instruction(context, ident)
                    require(not args, "按指令查询时只需指令编号。")
                    args = {"strategy_id": item["strategy_id"]}
                rows = self.call(tool, args)
                if ident is not None:
                    rows = [row for row in rows if row.get("instruction_id") == ident]
                if isinstance(rows, list) and (code or day):
                    rows = [
                        r
                        for r in rows
                        if (not code or r["symbol"].split(".")[-1] == code.split(".")[-1])
                        and (not day or _time(r["effective_at"]).date().isoformat() == day)
                    ]
                return rows
            if context.get("button"):
                require(
                    context["button"] == "stop"
                    and tool == "instruction_feedback"
                    and fields.get("instruction_id") == context["instruction_id"]
                    and fields.get("action") == "stop",
                    "这个按钮只用于开始对话，请等待本人提供实际成交。",
                    "forbidden",
                )
            if tool == "trade_record" and "trades" in fields:
                items = fields["trades"]
                require(
                    len(fields) == 1 and isinstance(items, list) and 1 <= len(items) <= 50,
                    "请一次提交 1 至 50 笔成交。",
                )
                results, occurrences = [], {}
                for f in items:
                    signature = _key(f)
                    n = occurrences.get(signature, 0)
                    occurrences[signature] = n + 1
                    results.append(self._one(db, key, dict(context, batch=len(items) > 1), tool, f, n))
                return {"results": results, "recorded": sum(r["status"] == "recorded" for r in results)}
            return self._one(db, key, context, tool, fields)

    def _one(self, db, key, context, tool, fields, occurrence=0):
        """Persist the exact command before I/O. Retries must reuse even the original revision and preview."""
        op = _key(key, tool, fields, occurrence)
        try:
            require(isinstance(fields, dict) and "request_id" not in fields, "请提供单笔业务参数。")
            row = db.execute("SELECT command,result FROM desk_operation WHERE id=?", (op,)).fetchone()
            if row and row[1]:
                return json.loads(row[1])
            if row:
                name, args = json.loads(row[0])
            else:
                prepared = self._prepare(db, key, context, tool, fields.copy())
                if isinstance(prepared, dict):
                    return prepared
                name, args = prepared
                with db:
                    db.execute(
                        "INSERT INTO desk_operation VALUES (?,?,?,NULL)", (op, key, json.dumps(prepared))
                    )
            data = self.call(name, dict(args, request_id=op))
            result = self._receipt(name, args, data)
            if name == "trade_record" and args.get("instruction_id"):
                try:
                    item = self.call("instruction_query", {"instruction_id": args["instruction_id"]})
                    result["instruction"] = {
                        k: item[k] for k in ("status", "filled_quantity", "remaining_quantity")
                    }
                except Exception:
                    result["warnings"].append("账本已记录，指令进度暂不可用。")
            with db:
                db.execute("UPDATE desk_operation SET result=? WHERE id=?", (json.dumps(result), op))
                if name in ("trade_correct", "trade_void"):
                    db.executemany(
                        "DELETE FROM desk_review WHERE scope=? AND target=?",
                        [
                            (self.scope, _key(action, args["trade_id"]))
                            for action in ("trade_correct", "trade_void")
                        ],
                    )
            self._publish(op, name, args, data)
            return result
        except LedgerError as exc:
            # A definitive refusal can be corrected and retried. An unknown
            # outcome must keep the original persisted command for recovery.
            with db:
                db.execute("DELETE FROM desk_operation WHERE id=? AND result IS NULL", (op,))
            return _error(exc)
        except TypeError, ValueError, KeyError, AttributeError:
            return dict(
                status="rejected", error="invalid_input", message="请核对编号、金额、数量和时间格式。"
            )
        except Exception as exc:
            logging.getLogger(__name__).warning("desk operation unavailable: %s", type(exc).__name__)
            return dict(status="unknown", message="未取得回执。先查成交，按原参数重试，勿另起一笔。")

    def _prepare(self, db, key, context, tool, args):
        if tool == "trade_record":
            return self._fill(context, args)
        if tool == "instruction_feedback":
            ident = args.get("instruction_id")
            require(context.get("instruction_id", ident) == ident, "指令编号与所引用的指令不一致，请核对。")
            item = self._instruction(context, ident)
            action = args.pop("action", None)
            require(
                action in ("note", "stop") and args.keys() <= {"instruction_id", "reason"},
                "请选择备注或结束指令。",
            )
            args["expected_revision"] = item["revision"]
            if action == "note":
                require(args.get("reason"), "请提供备注内容。")
                return "instruction_note", args
            filled = item["filled_quantity"]
            args["action"] = (
                "reject"
                if not filled
                else ("complete" if filled >= item["revision_record"]["terms"]["quantity_min"] else "cancel")
            )
            args.setdefault("reason", "本人决定不再执行")
            return "instruction_transition", args
        if tool in ("pending_fill_receive", "pending_fill_resolve"):
            return tool, args
        require(tool in ("trade_correct", "trade_void"), "未知操作。", "forbidden")
        ident = args.get("trade_id")
        require(type(ident) is int and context.get("trade_id", ident) == ident, "请核对要处理的成交编号。")
        target = _key(tool, ident)
        confirm = args.pop("confirm", False)
        require(type(confirm) is bool, "确认参数必须为布尔值。")
        if confirm:
            require(args.keys() == {"trade_id"}, "确认已有预览时不能更改内容。")
            review = db.execute(
                "SELECT origin,command FROM desk_review WHERE scope=? AND target=? AND expires>?",
                (self.scope, target, self.clock()),
            ).fetchone()
            later = (
                db.execute(
                    "SELECT 1 FROM desk_message a, desk_message b WHERE a.id=? AND b.id=? AND b.rowid>a.rowid",
                    (review[0], key),
                ).fetchone()
                if review
                else None
            )
            require(later, "尚无可确认的预览，请先预览，等本人下一条消息确认。")
            return tool, json.loads(review[1])
        changes = args.get("changes", {})
        require(
            args.keys() <= {"trade_id", "reason", "changes"}
            and isinstance(changes, dict)
            and changes.keys()
            <= {"price", "quantity", "side", "security", "reason", "effective_at", "note", "overrides"},
            "请只更正原成交字段，不能更改归属。",
        )
        args.setdefault("reason", "本人要求更正" if tool == "trade_correct" else "本人要求作废")
        preview = self.call(tool + "_preview", args)
        args["preview_id"] = preview["preview_id"]
        if (
            tool == "trade_void"
            or {"side", "security"} & changes.keys()
            or len(preview["after"]["affected_strategies"]) > 1
        ):
            with db:
                db.execute(
                    "INSERT OR REPLACE INTO desk_review VALUES (?,?,?,?,?)",
                    (self.scope, target, key, self.clock() + 600, json.dumps(args)),
                )
            return dict(
                status="needs_confirmation",
                trade_id=ident,
                before=preview["before"]["assets"],
                after=preview["after"]["assets"],
                message="请展示影响，等本人确认后再执行。",
            )
        return tool, args

    def _fill(self, context, args):
        require(
            args.keys()
            <= {
                "instruction_id",
                "strategy_id",
                "security",
                "side",
                "quantity",
                "price",
                "reason",
                "effective_at",
                "overrides",
                "note",
                "external_source",
                "external_trade_id",
                "another",
                "finish_reason",
            },
            "请只提供实际成交字段。",
        )
        ident = args.get("instruction_id")
        if ident is not None:
            require(
                context.get("batch") or context.get("instruction_id", ident) == ident,
                "指令编号与所引用的指令不一致，请核对。",
            )
            item = self._instruction(context, ident)
            args["expected_instruction_revision"] = item["revision"]
            for k, value in (
                ("strategy_id", item["strategy_id"]),
                ("side", item["side"]),
                ("security", item["symbol"]),
            ):
                if k == "security" and args.get(k) == value.split(".")[-1]:
                    args[k] = value
                require(args.setdefault(k, value) == value, "策略、证券或买卖方向与指令不符，请核对归属。")
        else:
            require(
                not context.get("instruction_id") or context.get("batch"),
                "引用指令时请提供对应的 instruction_id。",
            )
        missing = [
            k for k in ("strategy_id", "security", "side", "quantity", "price") if args.get(k) in ("", None)
        ]
        if missing:
            return dict(status="needs_input", missing=missing, message="请只补充缺少的成交字段。")
        require(
            type(args["strategy_id"]) is int
            and isinstance(args["security"], str)
            and args["side"] in ("buy", "sell"),
            "请核对策略、证券和方向。",
        )
        args["quantity"] = quantity(args["quantity"])
        price = decimal(str(args["price"]), "price", positive=True)
        args["price"] = str(price)
        at = _time(args.setdefault("effective_at", context["sent_at"]))
        args["effective_at"] = at.isoformat()
        another = args.pop("another", False)
        require(type(another) is bool, "请核对是否为另一笔成交。")
        if not another:
            for row in self.call("trade_query", {"strategy_id": args["strategy_id"]}):
                if (
                    args["security"].strip().split(".")[-1]
                    in (row["symbol"].split(".")[-1], row["security_name"])
                    and row["side"] == args["side"]
                    and row["quantity"] == args["quantity"]
                    and Decimal(row["price"]) == price
                    and _time(row["effective_at"]).date() == at.date()
                    and not (
                        args.get("external_trade_id")
                        and row.get("external_trade_id")
                        and args["external_trade_id"] != row["external_trade_id"]
                    )
                ):
                    return dict(
                        status="possible_duplicate",
                        trade_id=row["id"],
                        effective_at=row["effective_at"],
                        message="已有相同成交，请核实是否另有一笔。",
                    )
        return "trade_record", args

    @staticmethod
    def _receipt(name, args, data):
        if name == "trade_record":
            return dict(
                status="recorded",
                trade_id=data["id"],
                receipt=data,
                warnings=data.get("instruction_deviations", [])
                + ([data["warning"]] if data.get("warning") else []),
            )
        if name in ("trade_correct", "trade_void"):
            return dict(
                status="corrected" if name == "trade_correct" else "voided",
                trade_id=args["trade_id"],
                receipt=data["result"],
            )
        return dict(status="recorded", receipt=data)

    def _publish(self, op, name, args, data):
        try:
            if self.on_receipt and name == "trade_record" and not args.get("instruction_id"):
                self.on_receipt(op, data)
            if self.on_change and name in ("trade_correct", "trade_void"):
                self.on_change(data["result"])
            if self.on_write:
                affected = {args.get("instruction_id")}
                if name in ("trade_correct", "trade_void"):
                    affected.update(i["id"] for i in data["after"]["instructions"])
                for ident in affected - {None}:
                    self.on_write(ident)
        except Exception as exc:
            logging.getLogger(__name__).warning("ledger committed, card unavailable: %s", type(exc).__name__)
