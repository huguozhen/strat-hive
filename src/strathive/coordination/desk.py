"""Structured ledger tools. OpenClaw owns the conversation and supplies a tool invocation ID."""

from contextlib import closing
from datetime import datetime
import hashlib
import json
import logging
import sqlite3
import threading
import time

from strathive.core.execution import check_execution
from strathive.core.rules import SHANGHAI, LedgerError, require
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
    def __init__(self, inbox: InstructionInbox, call, clock=time.time, *, lookup=None):
        self.inbox, self.call, self.clock = inbox, call, clock
        self.lookup = lookup or call
        self.on_write = self.on_receipt = self.on_change = None
        self.scope = _key(inbox.source, inbox.chat, inbox.owner)
        self.lock = threading.RLock()
        with closing(self.db()) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS desk_request (
                id TEXT PRIMARY KEY, fingerprint TEXT, command TEXT, result TEXT)""")

    def db(self):
        return sqlite3.connect(self.inbox.path, timeout=10)

    def execute(self, invocation, tool, fields):
        """Independent calls may have identical business fields. Only replay the same request."""
        require(isinstance(fields, dict), "请用对象传入工具参数。")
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
        if tool in ("instruction_query", "pending_fill_query", "trade_fee_preview"):
            return self.call(tool, fields)
        if tool == "trade_query":
            return self._trades(fields.copy())

        require(isinstance(invocation, str) and invocation, "缺少工具调用标识。")
        with self.lock, closing(self.db()) as db:
            if tool == "trade_record" and "trades" in fields:
                items = fields["trades"]
                require(
                    len(fields) == 1 and isinstance(items, list) and items,
                    "批量记录时只需传入非空的 trades 数组。",
                )
                results = [self._one(db, invocation, tool, item, index) for index, item in enumerate(items)]
                return {"results": results, "recorded": sum(r["status"] == "recorded" for r in results)}
            return self._one(db, invocation, tool, fields)

    def _trades(self, args):
        code, day = args.pop("security", None), args.pop("date", None)
        ident = args.pop("instruction_id", None)
        if ident is not None:
            item = self.call("instruction_query", {"instruction_id": ident})
            args.setdefault("strategy_id", item["strategy_id"])
        rows = self.call("trade_query", args)
        if not isinstance(rows, list):
            return rows
        return [
            r
            for r in rows
            if (ident is None or r.get("instruction_id") == ident)
            and (not code or r["symbol"].split(".")[-1] == code.split(".")[-1])
            and (not day or _time(r["effective_at"]).date().isoformat() == day)
        ]

    def _one(self, db, invocation, tool, fields, index=0):
        # Preserve generated times, revisions and preview IDs across transport retries.
        op = _key(self.scope, invocation, tool, index)
        fingerprint = _key(fields)
        try:
            require(isinstance(fields, dict) and "request_id" not in fields, "请提供单笔业务参数。")
            row = db.execute(
                "SELECT fingerprint,command,result FROM desk_request WHERE id=?", (op,)
            ).fetchone()
            if row:
                require(
                    row[0] == fingerprint, "同一工具调用的参数发生变化，请核对原操作。", "request_conflict"
                )
                if row[2]:
                    return json.loads(row[2])
                name, args = json.loads(row[1])
            else:
                prepared = self._prepare(tool, fields.copy())
                if isinstance(prepared, dict):
                    return prepared
                name, args = prepared
                with db:
                    db.execute(
                        "INSERT INTO desk_request VALUES (?,?,?,NULL)",
                        (op, fingerprint, json.dumps(prepared)),
                    )
            data = self.call(name, dict(args, request_id=op))
        except LedgerError as exc:
            result = _error(exc)
            if exc.code == "revision_conflict":
                with db:
                    db.execute("UPDATE desk_request SET result=? WHERE id=? AND result IS NULL",
                               (json.dumps(result), op))
            return result
        except Exception as exc:
            logging.getLogger(__name__).warning("desk operation unavailable: %s", type(exc).__name__)
            return dict(status="unknown", message="未取得回执。请先查账本核实结果，勿重复提交。")

        warning = data.get("status") == "warning"
        if warning:
            result = dict(
                data,
                effective_at=args["effective_at"],
                message="已有相同成交，本笔尚未写入。结合上下文核对，若确实另有一笔，只重提本笔，保留成交时间并传 distinct_fill=true。仍不确定时再询问用户。",
            )
        else:
            result = self._receipt(name, args, data)
        if not warning and name == "trade_record" and args.get("instruction_id"):
            try:
                item = self.call("instruction_query", {"instruction_id": args["instruction_id"]})
                result["instruction"] = {
                    k: item[k] for k in ("status", "filled_quantity", "remaining_quantity")
                }
            except Exception:
                result["warnings"].append("账本已记录，指令进度暂不可用。")
        with db:
            db.execute("UPDATE desk_request SET result=? WHERE id=?", (json.dumps(result), op))
        if not warning:
            self._publish(op, name, args, data)
        return result

    @staticmethod
    def _seen(item, args):
        # Only an untouched, currently valid first submission can safely omit its reference.
        if (not args.get("seen") and item["revision"] == 1 and item["authorized"]
                and not item["check_orders"]):
            args["seen"] = item["execution_ref"]
        check_execution(item, args.get("seen"))

    def _prepare(self, tool, args):
        if tool == "trade_record":
            if args.get("instruction_id") is not None:
                item = self.call("instruction_query", {"instruction_id": args["instruction_id"]})
                if "finish_reason" in args or args.get("use_remaining"):
                    self._seen(item, args)
                else:
                    # A quoted old card still identifies the order for an explicit actual fill.
                    args.pop("seen", None)
                if args.pop("use_remaining", False):
                    require(item["authorized"] and not item["check_orders"] and item["remaining_quantity"] > 0,
                            "请提供实际成交量，当前无法从计划推算。")
                    require("quantity" not in args, "请明确使用实际成交量或剩余量。")
                    args["quantity"] = item["remaining_quantity"]
                args["expected_instruction_revision"] = item["revision"]
                args.setdefault("strategy_id", item["strategy_id"])
                args.setdefault("side", item["side"])
                args.setdefault("security", item["symbol"])
            missing = [
                k
                for k in ("strategy_id", "security", "side", "quantity", "price")
                if args.get(k) in ("", None)
            ]
            if missing:
                return dict(status="needs_input", missing=missing, message="请只补充缺少的成交字段。")
            args["warn_on_duplicate"] = args.pop("distinct_fill", False) is not True
            args["price"] = str(args["price"])
            args["effective_at"] = (
                _time(args["effective_at"]).isoformat() if args.get("effective_at") else _local(self.clock())
            )
            return tool, args
        if tool == "instruction_feedback":
            action = args.pop("action", None)
            require(action in ("note", "stop", "working", "cancelling", "cleared"), "请选择有效反馈。")
            require("order_status" not in args, "请用 action 反馈委托状态。")
            item = self.call("instruction_query", {"instruction_id": args.get("instruction_id")})
            args["expected_revision"] = item["revision"]
            if action == "note":
                return "instruction_note", args
            self._seen(item, args)
            if action != "stop":
                args["order_status"] = action
                args.setdefault("reason", {"working":"用户报告挂单", "cancelling":"用户报告正在撤单",
                                            "cleared":"用户确认无在途委托"}[action])
                return "instruction_note", args
            filled = item["filled_quantity"]
            args["action"] = (
                "reject"
                if not filled
                else ("complete" if filled >= item["revision_record"]["terms"]["quantity_min"] else "cancel")
            )
            args.setdefault("reason", "用户决定不再执行")
            return "instruction_transition", args
        if tool in ("pending_fill_receive", "pending_fill_resolve"):
            return tool, args
        require(tool in ("trade_correct", "trade_void"), "未知操作。", "forbidden")
        args.setdefault("reason", "用户要求更正" if tool == "trade_correct" else "用户要求作废")
        # The ledger compares this snapshot inside its transaction to detect concurrent edits.
        preview = self.call(tool + "_preview", args)
        args["preview_id"] = preview["preview_id"]
        return tool, args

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
            if self.on_write:
                affected = {args.get("instruction_id")}
                if name in ("trade_correct", "trade_void"):
                    affected.update(i["id"] for i in data["after"]["instructions"])
                for ident in affected - {None}:
                    self.on_write(ident)
            if self.on_change and name in ("trade_correct", "trade_void"):
                self.on_change(data["result"])
        except Exception as exc:
            logging.getLogger(__name__).warning("ledger committed, card unavailable: %s", type(exc).__name__)
