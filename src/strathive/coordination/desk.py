"""A deterministic instruction desk. Only authenticated human replies enter here.

Persist the exact MCP request *before* calling the ledger. The same message can
therefore recover a lost receipt even after the instruction has changed state.
"""

from contextlib import closing
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
import hashlib
import json
import logging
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
    except InvalidOperation, TypeError, ValueError:
        raise LedgerError("invalid_input", "请核对准确成交价和时间。") from None
    require(
        price.is_finite() and price > 0 and at.tzinfo and type(fill["quantity"]) is int and fill["quantity"] > 0,
        "请核对成交价、数量和带时区的时间。",
    )
    return price


_CLOCK = re.compile(r"(?<!\d)(上午|早上|下午|晚上|中午)?\s*(\d{1,2})[:：](\d{2})(?:[:：](\d{2}))?(?!\d)")
_DATE = re.compile(r"(?<!\d)(\d{4})[-年/](\d{1,2})[-月/](\d{1,2})日?(?!\d)|今天|今日|昨天|昨日|前天")


def _matches_time(raw, context, at):
    """Check the submitted instant against the owner's Beijing wall clock."""
    clocks = _CLOCK.findall(raw)
    if not clocks:
        return not context["supplied_time"] and all(m[0] in ("今天", "今日") for m in _DATE.finditer(raw))
    if len(clocks) != 1 or not context["supplied_time"]:
        return False
    period, hour, minute, second = clocks[0]
    hour = int(hour)
    if period and hour > 12:
        return False
    if period in ("下午", "晚上", "中午") and hour < 12:
        hour += 12
    sent = datetime.fromtimestamp(context["sent_at"], SHANGHAI)
    day = sent.date()
    for match in _DATE.finditer(raw):
        if match[1]:
            if tuple(map(int, match.groups())) != (at.year, at.month, at.day):
                return False
            day = at.date()
        else:
            day = sent.date() - timedelta(days={"昨天": 1, "昨日": 1, "前天": 2}.get(match[0], 0))
        if day != at.date():
            return False
    return at <= sent and day == at.date() and (hour, int(minute), int(second or 0), 0) == (
        at.hour, at.minute, at.second, at.microsecond
    )


def _explicit_report(context, args, item):
    """Only auto-post one unambiguous report with independently matching numbers."""
    if not context.get("text") or any(
        k in args for k in ("overrides", "external_source", "external_trade_id", "note")
    ):
        return False
    raw = context.get("original", "") + " " + context.get("text", "")
    if context.get("quoted") and not re.search("记账|记一笔|记录|录入|补录|成交|买了|卖了", context["text"]):
        return False
    if context.get("ambiguous_date"):
        return False
    if not _matches_time(raw, context, datetime.fromisoformat(args["effective_at"]).astimezone(SHANGHAI)):
        return False
    if args.get("finish_reason"):
        raw = re.split("剩下|剩余|余下", raw)[0]
    if re.search(
        r"如果|假如|假设|明天|上周|上月|上个|计划[买卖]|准备|打算|预计|考虑|设想|模拟|测试|举例|示例|比如|"
        r"委托|挂单|暂缓|撤销|取消|错了|更正|请问|是否|能否|建议|大约|左右|可能|应该|"
        r"想买|想卖|别记|别录|不要|不会|不买|不卖|不记|不录|未|没|[?？]|不曾|不想|不需要|别帮|不必|无需|还要|怎么|为何|吗",
        raw,
    ):
        return False
    if ("卖" if args["side"] == "buy" else "买") in raw:
        return False
    code = args["security"].split(".")[-1]
    if not re.fullmatch(r"\d{6}", code):
        return False
    qualified = re.findall(r"(?:SH|SZ)\.\d{6}", raw.upper())
    if qualified and any(value != args["security"].upper() for value in qualified):
        return False
    if (
        item
        and re.search(r"策略\s*[#＃]?\s*\d+", raw)
        and re.findall(r"策略\s*[#＃]?\s*(\d+)", raw) != [str(item["strategy_id"])]
    ):
        return False
    if not item:
        reason = re.sub(r"[，,。\s]", "", args["reason"])
        if not (
            re.search(r"(?<!\d)" + code + r"(?!\d)", raw)
            and ("买" if args["side"] == "buy" else "卖") in raw
            and reason
            and reason in re.sub(r"[，,。\s]", "", raw)
        ):
            return False
        if re.findall(r"策略\s*[#＃]?\s*(\d+)", raw) != [str(args["strategy_id"])]:
            return False
    if not re.search("记一笔|记账|录入|已成|成交|买了|卖了|成了|补录", raw) and not (
        not item and re.search("买入|卖出", raw) and "理由" in raw
    ):
        return False
    # Strategy and security IDs must never double as quantity or price.
    evidence = _CLOCK.sub(" ", _DATE.sub(" ", raw))
    if not item:
        evidence = re.sub(r"(理由|原因)[:：是 ]*" + re.escape(args["reason"].strip()), " ", evidence, count=1)
    evidence = re.sub(r"(?:策略\s*[#＃]?|[#＃])\s*\d+", " ", evidence)
    evidence = re.sub(r"(?<!\d)" + code + r"(?!\d)", " ", evidence)
    evidence = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", evidence)
    numbers = re.findall(r"[-+]?\d+(?:\.\d+)?", evidence)
    prices = re.findall(r"(?:成交价|价格|单价)[:：为是 ]*(\d+(?:\.\d+)?)", evidence)
    if any(Decimal(p) != Decimal(str(args["price"])) for p in prices):
        return False
    if str(args["quantity"]) not in numbers:
        return False
    quantities = re.findall(r"(\d+)\s*(?:份|股)", evidence)
    if quantities and quantities != [str(args["quantity"])]:
        return False
    numbers.remove(str(args["quantity"]))
    # Any unexplained additional value could be a second fill or a correction.
    return len(numbers) == 1 and Decimal(numbers[0]) == Decimal(str(args["price"]))


class Desk:
    def __init__(self, inbox: InstructionInbox, call, clock=time.time, *, read_original=None):
        self.read_original = read_original
        self.inbox, self.call, self.clock = inbox, call, clock
        self.manual = self.on_write = self.on_receipt = None
        with closing(sqlite3.connect(inbox.path)) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS answer (
                    id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, command TEXT, result TEXT);
                CREATE TABLE IF NOT EXISTS confirmation (
                    code TEXT PRIMARY KEY, scope TEXT NOT NULL, expires REAL NOT NULL,
                    command TEXT NOT NULL, claimed TEXT);
                CREATE TABLE IF NOT EXISTS receipt_ref (
                    scope TEXT, message TEXT, trade_id INTEGER, PRIMARY KEY(scope,message));
                CREATE TABLE IF NOT EXISTS proposal (
                    code TEXT PRIMARY KEY, description TEXT, target TEXT, parent TEXT);
                CREATE TABLE IF NOT EXISTS continuation (
                    scope TEXT PRIMARY KEY, context TEXT, expires REAL);
                CREATE TABLE IF NOT EXISTS desk_turn (
                    scope TEXT PRIMARY KEY, token TEXT UNIQUE, expires REAL, context TEXT, awaiting INTEGER);
            """)
        self.scope = _key(inbox.source, inbox.chat, inbox.owner)

    def reply(self, *, chat, sender, message, parent, text, sent_at=None):
        require(
            chat == self.inbox.chat and sender == self.inbox.owner and message and isinstance(text, str),
            "消息来源不匹配",
            "forbidden",
        )
        key = _key(self.scope, message)
        fingerprint = _key(parent, text)
        text = text.strip()
        with closing(sqlite3.connect(self.inbox.path)) as db:
            if db.execute("SELECT 1 FROM answer WHERE id=?", (_key("direct", key),)).fetchone():
                old = db.execute("SELECT fingerprint FROM answer WHERE id=?", (key,)).fetchone()
                require(old and old[0] == fingerprint, "消息发生变化，请重新发送。", "request_conflict")
                return self._commit(_key("direct", key), key, None)
        # Accept codes from pre-upgrade messages only. New prompts never expose tokens.
        legacy = re.fullmatch(r"确认\s+([a-f0-9]{12})", text)
        if legacy and not parent:
            return self._commit(key, fingerprint, legacy[1])
        confirm = re.fullmatch(
            r"(?:确认(?:吧|录入|记账|提交|人工提交的预览[，, ]*录入吧)?|是的|没问题[，, ]*录入吧|录入吧?|记账吧?|取消确认)(?:第?(\d+)笔)?[。！!]?",
            text,
        )
        if confirm:
            with closing(sqlite3.connect(self.inbox.path)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                def remember(response):
                    db.execute("INSERT INTO answer VALUES (?,?,NULL,?)",(key,fingerprint,response))
                    return response

                seen = db.execute("SELECT fingerprint,result FROM answer WHERE id=?", (key,)).fetchone()
                if seen:
                    require(seen[0] == fingerprint, "消息发生变化，请重新发送。", "request_conflict")
                    if seen[1]:
                        return seen[1]
                    code = None  # Recover an interrupted command by message ID.
                else:
                    rows = db.execute(
                        """SELECT c.code,p.rowid,p.description FROM confirmation c
                        JOIN proposal p ON p.code=c.code WHERE c.scope=? AND c.claimed IS NULL AND c.expires>?
                        AND (? IS NULL OR p.parent=?) AND (? IS NULL OR p.rowid=?)
                        ORDER BY p.rowid""",
                        (self.scope, self.clock(), parent, parent, confirm[1], confirm[1]),
                    ).fetchall()
                    if not rows:
                        raise LedgerError("invalid_input", "没有对应的待确认记录，可能已使用或已过期。")
                    if len(rows) > 1:
                        return remember("请选择要处理的记录，回复“确认第几笔”。\n" + "\n".join(
                            f"第{n}笔 {desc}" for _, n, desc in rows
                        ))
                    code = rows[0][0]
                    if text.startswith("取消确认"):
                        db.execute("DELETE FROM confirmation WHERE code=?", (code,))
                        return remember("已取消，本次未写入。")
            return self._commit(key, fingerprint, code)
        if re.match(r"^确认", text) and not parent:
            with closing(sqlite3.connect(self.inbox.path)) as db:
                if db.execute(
                    "SELECT 1 FROM confirmation WHERE scope=? AND expires>? AND claimed IS NULL",
                    (self.scope, self.clock()),
                ).fetchone():
                    return "待确认的记录已保留。请回复“确认”或“取消确认”，需要修改请说明具体字段。"
        original = None
        if parent and self.read_original and not self.inbox.resolve(chat=chat, sender=sender, parent_id=parent):
            with closing(sqlite3.connect(self.inbox.path)) as db:
                receipt = db.execute(
                    "SELECT 1 FROM receipt_ref WHERE scope=? AND message=?", (self.scope, parent)
                ).fetchone()
            if not receipt:
                require(re.fullmatch(r"om_[a-zA-Z0-9_-]+", parent), "请核对引用消息。")
                original = self.read_original(parent)
                require(not original["parent"] and original["text"], "请直接引用本人的文字成交记录。")
        return self._begin(key, fingerprint, parent, text, original=original, sent_at=sent_at)

    def card_event(self, *, chat, sender, event, notification=None, action=None, code=None):
        """Internal adapter seam only. The caller must verify the platform signature
        and resolve button data server-side. Never expose as a model tool or HTTP route.
        """
        require(chat == self.inbox.chat and sender == self.inbox.owner and event, "消息来源不匹配", "forbidden")
        key = _key(self.scope, "card", event)
        if code:
            return self._commit(key, _key(code), code)
        require(notification and action in {"停止", "成交", "备注"}, "请核对卡片操作。")
        return self._begin(key, _key(notification, action), notification, "", action)

    def _begin(self, key, fingerprint, parent, text, card_action=None, *, original=None, sent_at=None):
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
            if original:
                context.update(parent=None, original=original["text"], quoted=True, continuation=True)
            elif parent:
                linked = db.execute(
                    "SELECT trade_id FROM receipt_ref WHERE scope=? AND message=?", (self.scope, parent)
                ).fetchone()
                if linked and (
                    not self.inbox.resolve(chat=self.inbox.chat, sender=self.inbox.owner, parent_id=parent)
                    or re.search("改|错|更正|作废|撤销", text)
                ):
                    context.update(trade_id=linked[0], parent=None)
            if ids:
                context["ident"] = int(next(iter(ids)))
                context["ambiguous"] = len(ids) > 1
            elif not parent:
                previous = db.execute(
                    "SELECT context FROM continuation WHERE scope=? AND expires>?", (self.scope, self.clock())
                ).fetchone()
                if previous and not re.search(r"查询|几笔|多少|[？?]|^(?:记一笔|人工成交|策略)", text):
                    prior = json.loads(previous[0])
                    context = dict(
                        prior,
                        text=text,
                        continuation=True,
                        original=(prior.get("original", "") + " " + prior["text"]).strip(),
                    )
            db.execute("INSERT INTO answer(id,fingerprint) VALUES (?,?)", (key, fingerprint))
            previous_time = (original or context).get("sent_at")
            context["sent_at"] = sent_at or self.clock()
            if previous_time and datetime.fromtimestamp(previous_time, SHANGHAI).date() != datetime.fromtimestamp(
                context["sent_at"], SHANGHAI
            ).date():
                context["ambiguous_date"] = True
            context["message_key"] = key
            if parent and re.search("等等|取消确认|先暂停|先别", text):
                # Only an explicit pause cancels a preview for this instruction.
                db.execute(
                    """DELETE FROM confirmation WHERE scope=? AND claimed IS NULL
                           AND code IN (SELECT code FROM proposal WHERE parent=?)""",
                    (self.scope, parent),
                )
            db.execute(
                "INSERT OR REPLACE INTO desk_turn VALUES (?,?,?,?,0)",
                (self.scope, secrets.token_hex(12), self.clock() + 600, json.dumps(context)),
            )
            return {"dispatch": True}

    def propose(self, action, fields, turn=None):
        """Only explicit, verified fill reports are eligible for automatic entry."""
        require(isinstance(fields, dict), "参数必须为对象。")
        with closing(sqlite3.connect(self.inbox.path, timeout=10)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT token,context FROM desk_turn WHERE scope=? AND expires>?", (self.scope, self.clock())
            ).fetchone()
            require(row and (action == "inspect" or turn == row[0]), "对话已更新或过期，请重新引用通知。")
            token, raw = row
            context = json.loads(raw)
            if action == "inspect":
                result = dict(
                    turn=token,
                    text=context["text"],
                    card_action=context["card_action"],
                    continuation=context.get("continuation", False),
                    original=context.get("original"),
                )
                if context.get("trade_id"):
                    result["trade"] = self.call("trade_query", {"trade_id": context["trade_id"]})
                if context["parent"] or context.get("ident"):
                    item = self._target(context)
                    result["instruction"] = {
                        k: item[k]
                        for k in (
                            "id",
                            "revision",
                            "strategy_id",
                            "symbol",
                            "side",
                            "filled_quantity",
                            "remaining_quantity",
                            "status",
                            "revision_record",
                        )
                    }
                    context.setdefault("revision", item["revision"])
                    require(context["revision"] == item["revision"], "指令已变化，请重新引用。")
                    db.execute("UPDATE desk_turn SET context=? WHERE scope=?", (json.dumps(context), self.scope))
                return result
            if action == "查询成交":
                require(fields.keys() in ({"trade_id"}, {"strategy_id"}), "请提供策略或成交编号。")
                return {"trades": self.call("trade_query", fields)}
            if action == "人工表单":
                require(self.manual and not context["parent"] and not context.get("ident"), "请独立发起人工表单。")
                db.execute("DELETE FROM desk_turn WHERE scope=?", (self.scope,))
                db.commit()
                self.manual(fields, token)
                return {"sent": True}
            if action == "clarify":
                require("revision" in context or fields == {"action": "人工成交"}, "请引用原通知或带上 #编号。")
                db.execute(
                    "INSERT OR REPLACE INTO continuation VALUES (?,?,?)", (self.scope, raw, self.clock() + 1800)
                )
                return {"awaiting": True}
            require(context["card_action"] in (None, action), "卡片操作不一致，请重新引用原通知。")
            if context.get("trade_id"):
                require(
                    action in ("更正", "作废") and fields.get("trade_id") == context["trade_id"], "请核对引用的成交。"
                )
            preview = self._prepare(db, context, action, fields.copy())
            db.execute("DELETE FROM desk_turn WHERE scope=?", (self.scope,))
            if context.get("continuation"):
                db.execute("DELETE FROM continuation WHERE scope=?", (self.scope,))
        return self.finish(preview, context.get("message_key", token))

    def finish(self, preview, message):
        if preview.pop("direct", False):
            return {"receipt": self._commit(_key("direct", message), message, preview["code"])}
        return preview

    def _commit(self, key, fingerprint, code, *, card=None):
        with closing(sqlite3.connect(self.inbox.path, timeout=10)) as db:
            with db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("SELECT fingerprint,command,result FROM answer WHERE id=?", (key,)).fetchone()
                if row:
                    require(row[0] == fingerprint, "消息发生变化，请重新发送。", "request_conflict")
                    if row[2]:
                        return row[2]
                    require(row[1], "该消息已处理。")
                    command = json.loads(row[1])
                else:
                    pending = db.execute(
                        "UPDATE confirmation SET claimed=? WHERE code=? AND scope=? AND expires>? "
                        "AND claimed IS NULL RETURNING command",
                        (key, code, self.scope, self.clock()),
                    ).fetchone()
                    require(pending, "确认已使用或已过期，请核对记录。")
                    command = json.loads(pending[0])
                    db.execute("INSERT INTO answer VALUES (?,?,?,NULL)", (key, fingerprint, pending[0]))
            tool, args = command
            result = self.call(tool, dict(args, request_id=key))
            try:
                response = self._receipt(tool, args, result)
            except LedgerError:
                if tool != "trade_record":
                    raise
                response = f"成交 {result['id']} 已记账，指令状态暂不可用，请勿重复提交。"
            with db:
                db.execute("UPDATE answer SET result=? WHERE id=?", (response, key))
                if tool == "trade_record" and card:
                    db.execute("INSERT OR REPLACE INTO receipt_ref VALUES(?,?,?)", (self.scope, card, result["id"]))
            if self.on_receipt and not card and tool == "trade_record" and not args.get("instruction_id"):
                try:
                    self.on_receipt(key, result["id"], response)
                except Exception as exc:
                    logging.getLogger(__name__).warning("manual receipt card failed: %s", type(exc).__name__)
            if self.on_write and not card:
                affected = {args.get("instruction_id")}
                if tool in ("trade_correct", "trade_void"):
                    affected.update(i["id"] for i in result["after"]["instructions"])
                for ident in affected - {None}:
                    try:
                        self.on_write(ident)
                    except Exception as exc:
                        logging.getLogger(__name__).warning(
                            "receipt committed, card refresh failed: %s", type(exc).__name__
                        )
            return response

    def _confirm(self, db, command, description, context, direct=False):
        code = secrets.token_hex(16)
        db.execute(
            "INSERT INTO confirmation VALUES (?,?,?,?,NULL)",
            (code, self.scope, self.clock() + 600, json.dumps(command)),
        )
        target = context.get("parent")
        if not direct:
            number = db.execute(
                "INSERT INTO proposal VALUES (?,?,?,?)", (code, description, command[0], target)
            ).lastrowid
            description += f"\n尚未写入。10 分钟内回复“确认”或“确认第{number}笔”，放弃请回复“取消确认”。"
        return dict(code=code, preview=description, direct=direct)

    def _trade(self, db, context, args, description, item=None):
        warnings = []
        at = datetime.fromisoformat(args["effective_at"])
        price = Decimal(str(args["price"]))
        if item:
            terms = item["revision_record"]["terms"]
            if args["quantity"] > item["remaining_quantity"]:
                warnings.append(
                    f"剩余 {item['remaining_quantity']} 份，超出 {args['quantity'] - item['remaining_quantity']} 份"
                )
            for bound, label in (("price_min", "低于下限"), ("price_max", "超过上限")):
                value = terms[bound]
                if value and (price < Decimal(value) if bound == "price_min" else price > Decimal(value)):
                    warnings.append(f"成交价 {label} {value}")
            if not item["authorized"] or not (
                datetime.fromisoformat(terms["valid_from"]) <= at < datetime.fromisoformat(terms["valid_until"])
            ):
                warnings.append("指令已结束、暂停或成交时间在有效期外")
        for row in self.call("trade_query", {"strategy_id": args["strategy_id"]}):
            if (
                row["symbol"].split(".")[-1] == args["security"].split(".")[-1]
                and row["side"] == args["side"]
                and row["quantity"] == args["quantity"]
                and Decimal(row["price"]) == price
                and datetime.fromisoformat(row["effective_at"]).astimezone(SHANGHAI).date()
                == at.astimezone(SHANGHAI).date()
                and not (
                    args.get("external_trade_id")
                    and row.get("external_trade_id")
                    and args["external_trade_id"] != row["external_trade_id"]
                )
            ):
                warnings.append(f"疑似重复，已有成交 {row['id']}，请核对是否另一笔")
                break
        if args.get("finish_reason"):
            require(item and item["status"] in ("pending", "executing"), "指令已结束，请单独补录成交。")
        direct = not warnings and (context.get("submitted") or _explicit_report(context, args, item))
        if warnings:
            description = "请核对实际成交\n" + "；".join(warnings) + "\n" + description
        return self._confirm(db, ["trade_record", args], description, context, direct)

    def _target(self, context):
        require(not context.get("ambiguous"), "请一次只处理一条指令。")
        parent, ident = context["parent"], context.get("ident")
        ref = self.inbox.resolve(
            chat=self.inbox.chat, sender=self.inbox.owner, parent_id=parent, instruction_id=ident
        )
        require(ref or (not parent and ident), "请直接引用对应通知，或单独发送 #编号 和操作。引用与编号须一致。")
        ident = ref.instruction_id if ref else ident
        item = self.call("instruction_query", {"instruction_id": ident})
        revision = item["revision_record"]
        if ref:
            require(ref.strategy_id == item["strategy_id"], "策略不匹配，请核对。")
            require(ref.revision == revision["number"], "条款已变，请核对最新通知。历史回单先走待归属。")
        return item

    def _prepare(self, db, context, action, args):
        context["supplied_time"] = "effective_at" in args
        standalone = {
            "人工成交": (
                {"strategy_id", "security", "side", "quantity", "price", "reason"},
                {"effective_at", "external_source", "external_trade_id"},
            ),
            "更正": ({"trade_id", "reason", "changes"}, set()),
            "作废": ({"trade_id", "reason"}, set()),
            "待归属": ({"account_id", "source", "payload", "reason"}, {"external_trade_id", "candidate_strategy_id"}),
            "认领": ({"fact_id", "strategy_id"}, {"trade_id"}),
        }
        if action in standalone:
            require(not context["parent"] and not context.get("ident"), "请单独发起回单处理，不能引用其他指令。")
            required, optional = standalone[action]
            if action == "人工成交":
                names = {
                    "strategy_id": "策略",
                    "security": "证券",
                    "side": "方向",
                    "price": "成交价",
                    "quantity": "数量",
                    "reason": "交易理由",
                }
                missing = [label for k, label in names.items() if k not in args]
                require(not missing, "请补充" + "、".join(missing) + "。")
            require(required <= args.keys() <= required | optional, "请核对回单字段 " + ", ".join(sorted(required)))
            if action == "人工成交":
                require(
                    type(args["strategy_id"]) is int
                    and args["strategy_id"] > 0
                    and args["side"] in ("buy", "sell")
                    and all(isinstance(args[k], str) and args[k].strip() for k in ("security", "reason")),
                    "请核对策略、证券、方向和下单理由。",
                )
                args.setdefault(
                    "effective_at", datetime.fromtimestamp(self.clock(), SHANGHAI).isoformat(timespec="seconds")
                )
                price = _fill_price(args)
                direction = "买入" if args["side"] == "buy" else "卖出"
                detail = (
                    f"人工成交 · 策略 {args['strategy_id']}（无关联指令）\n"
                    f"{direction} {args['security']} × {args['quantity']}，成交价 {price}\n"
                    f"时间 {args['effective_at']}\n理由 {args['reason']}"
                )
                if "external_source" in args or "external_trade_id" in args:
                    require(
                        all(
                            isinstance(args.get(k), str) and args[k].strip()
                            for k in ("external_source", "external_trade_id")
                        ),
                        "券商和成交编号请一起提供或同时省略。",
                    )
                    detail += f"\n券商 {args['external_source']}，成交编号 {args['external_trade_id']}"
                # _commit persists the preview and uses the confirmation message as the idempotency key.
                return self._trade(db, context, args, detail)
            if action in {"作废", "更正"}:
                tool = "trade_void" if action == "作废" else "trade_correct"
                preview = self.call(tool + "_preview", args)
                args["preview_id"] = preview["preview_id"]
                info = dict(
                    strategy=preview["strategy_id"],
                    trade=args["trade_id"],
                    reason=args["reason"],
                    changes=args.get("changes"),
                    before=preview["before"]["assets"],
                    after=preview["after"]["assets"],
                )
            else:
                tool = "pending_fill_receive" if action == "待归属" else "pending_fill_resolve"
                info = args
            if action in ("更正", "作废"):
                old = self.call("trade_query", {"trade_id": args["trade_id"]})
                description = (
                    f"{action}成交 {args['trade_id']} · 策略 {preview['strategy_id']} · {old['symbol']}\n"
                    f"原记录 {old['quantity']} 份 × {old['price']} 元\n原因　{args['reason']}"
                )
                labels = {
                    "price": "成交价",
                    "quantity": "数量",
                    "effective_at": "成交时间",
                    "note": "备注",
                    "overrides": "费用",
                }
                for k, v in args.get("changes", {}).items():
                    description += f"\n{labels.get(k, k)}　{old.get(k, '—')} → {v}"
                for k, label in (("cash", "现金"), ("available_cash", "可用现金")):
                    if k in info["before"]:
                        description += f"\n{label}　{info['before'][k]} → {info['after'][k]}"
            else:
                description = action + "预览 " + json.dumps(info, ensure_ascii=False)
            return self._confirm(db, [tool, args], description, context)

        item = self._target(context)
        require(context.get("revision") == item["revision"], "指令已变化，请重新核对。")
        ident, revision = item["id"], item["revision_record"]
        fields = args
        args = dict(instruction_id=ident, expected_revision=item["revision"])
        summary = f"指令 #{ident} · 策略 {item['strategy_id']} · {item['symbol']} · 条款 v{revision['number']}"
        if action in {"停止", "备注"}:
            require(
                fields.keys() == {"reason"} and isinstance(fields["reason"], str) and fields["reason"].strip(),
                "请提供原因或备注。",
            )
            args.update(fields)
        if action == "停止":
            decision = "reject"
            if item["filled_quantity"]:
                decision = "complete" if item["filled_quantity"] >= revision["terms"]["quantity_min"] else "cancel"
            tool = "instruction_transition"
            args.update(action=decision)
            summary += " · " + {"reject": "拒绝", "complete": "完结", "cancel": "取消剩余"}[decision]
        elif action == "备注":
            tool = "instruction_note"
        elif action == "成交":
            fill = fields
            require(
                {"price", "quantity"}
                <= fill.keys()
                <= {
                    "price",
                    "quantity",
                    "security",
                    "side",
                    "effective_at",
                    "external_source",
                    "external_trade_id",
                    "note",
                    "overrides",
                },
                "请提供实际成交价和数量。",
            )
            if re.search(r"(?:剩下|剩余|余下).{0,5}(?:不做|不追|取消|撤掉|不要了)", context.get("text", "")):
                fill["finish_reason"] = "本人明确要求结束剩余"
            fill.setdefault("security", item["symbol"])
            fill.setdefault("side", item["side"])
            fill.setdefault(
                "effective_at", datetime.fromtimestamp(self.clock(), SHANGHAI).isoformat(timespec="seconds")
            )
            if "external_source" in fill or "external_trade_id" in fill:
                require(
                    all(
                        isinstance(fill.get(k), str) and fill[k].strip()
                        for k in ("external_source", "external_trade_id")
                    ),
                    "券商和成交编号请一起提供或同时省略。",
                )
            price = _fill_price(fill)
            require(
                fill["side"] == item["side"] and fill["security"] in (item["symbol"], item["symbol"].split(".")[-1]),
                "证券或方向与指令不符。",
            )
            tool = "trade_record"
            args = dict(
                fill,
                strategy_id=item["strategy_id"],
                instruction_id=ident,
                expected_instruction_revision=item["revision"],
            )
        else:
            raise LedgerError("invalid_input", "不支持该操作。")
        if action == "成交":
            direction = "买入" if fill["side"] == "buy" else "卖出"
            detail = f"{direction} {fill['quantity']}，成交价 {price}，{fill['effective_at']}"
            if "external_source" in fill:
                detail += f"\n券商 {fill['external_source']}，成交编号 {fill['external_trade_id']}"
            if "finish_reason" in fill:
                detail += "\n记账后结束剩余指令"
            for name, label in (("overrides", "费用"), ("note", "备注")):
                if name in fields:
                    detail += f"\n{label} " + json.dumps(fields[name], ensure_ascii=False)
        else:
            detail = action + " · " + fields["reason"]
        description = summary + "\n" + detail
        if action == "成交":
            return self._trade(db, context, args, description, item)
        text = context.get("text", "").strip()
        clear_note = action == "备注" and fields["reason"] == text
        clear_stop = action == "停止" and re.fullmatch(
            r"(?:不执行|不做了?|结束剩余|取消剩余|剩下不做了)[。！!]?", text
        )
        return self._confirm(
            db, [tool, args], description, context, bool(context.get("submitted") or clear_note or clear_stop)
        )

    def _receipt(self, tool, args, result):
        if tool == "trade_record":
            direction = "买入" if args["side"] == "buy" else "卖出"
            trade = (
                f"{direction} {args['security']}　{args['quantity']} 份 × {args['price']} 元"
                f"\n成交金额 {result['gross']} 元　费用 {result['total_fees']} 元　成交 {result['id']}\n"
            )
            if "instruction_id" not in args:
                return (
                    trade + f"策略 {args['strategy_id']} 人工成交已记录。\n{args['effective_at']}\n"
                    f"理由　{args['reason']}" + result.get("warning", "")
                )
            result = self.call("instruction_query", {"instruction_id": args["instruction_id"]})
        if "instruction_id" in args:
            return (trade if tool == "trade_record" else "") + (
                f"指令 #{args['instruction_id']} 已记录。已成交 {result['filled_quantity']}，"
                f"剩余 {result['remaining_quantity']}，状态 {result['status']}。"
            )
        if tool in ("trade_correct", "trade_void"):
            return f"成交 {args['trade_id']} 已" + ("更正。" if tool == "trade_correct" else "作废。")
        label = "待归属成交" if tool == "pending_fill_receive" else "认领"
        return f"{label}已记录，编号 {args.get('fact_id') or result.get('id')}。"
