"""Separate Bridge-only MCP surface for an authenticated user's explicit actions."""
from datetime import datetime
from decimal import Decimal
import hashlib
import hmac
import json
import re
from typing import Literal

from strathive.core import ownership, research
from strathive.core.instructions import instruction_terms
from strathive.core.rules import SHANGHAI, require, timestamp
from strathive.core.strategies import method_digest
from . import access
from .schemas import InstructionTerms, StrategyDefinition, arguments
from .research_inputs import Adoption, Decision, HypothesisOperation, HypothesisRecord


# Parameter-only callables share the MCP argument validator and JSON schema generator.
def _claim():
    pass


def _publish(definition: StrategyDefinition, reason: str):
    pass


def _respond(intent_id: int, revision: int, decision: Literal["accept", "defer", "decline", "withdraw", "exception"],
             reason: str = "", exception: str = "", valid_until: str | None = None, adoption: Adoption | None = None):
    pass


def _link(trade_id: int, intent_id: int | None, revision: int | None, expected_link_id: int | None = None):
    pass


def _submit(intent_id: int, revision: int, terms: InstructionTerms, reason: str, exception: str = "",
            adoption: Adoption | None = None):
    pass


def _revise(instruction_id: int, intent_id: int, revision: int, terms: InstructionTerms, reason: str, exception: str = "",
            adoption: Adoption | None = None):
    pass


def _decision(decision: Decision):
    pass


def _hypothesis(operation: HypothesisOperation, record: HypothesisRecord):
    pass


def _cancel(instruction_id: int, reason: str):
    pass


ACTIONS = dict(decision=_decision, hypothesis=_hypothesis, claim=_claim, publish=_publish, respond=_respond, link=_link,
               submit=_submit, revise=_revise, cancel=_cancel)
TITLES = dict(decision="记录本人决定（不发指令）", hypothesis="记录投资假设（不代表采纳或授权交易）",
              claim="认领原策略，由用户决策", publish="发布新方法", respond="记录用户表态（不发指令）",
              link="关联原成交（不记新成交）", submit="提交可执行指令", revise="修订可执行指令", cancel="撤回剩余指令（仍需核实券商撤单）")


def _check_conflicts(sid):
    for entry in access.load().get("agents", {}).values():
        if sid in entry.get("strategies", []) and {"strategy_decide", "strategy_edit"}.intersection(entry["grants"]):
            require(False, "请先处理本策略的经理授权", "ledger_conflict")


def _facts(app, tx, sid, agent, action, data):
    """Everything material to the displayed action is checked again at commit time."""
    row = tx.get("strategy", sid)
    require(row["status"] != "closed", "strategy closed", "ledger_conflict")
    owner = ownership.decision_owner(tx, sid)
    advisor = ownership.incumbent(tx, sid)
    require(agent == "main" or advisor == agent, "inactive advisor", "forbidden")
    previous = ownership.latest(tx, sid, "owner_action")
    facts = dict(name=row["name"], status=row["status"], purpose=row["purpose"], revision=row["revision"],
                 owner=owner, advisor=advisor, last_action=previous["id"] if previous else None)
    if action == "claim":
        require(agent == "main" and owner == "legacy" and not advisor, "not an unassigned legacy strategy", "forbidden")
        _check_conflicts(sid)
        from strathive.core.advisory import open_orders
        facts["open_instructions"] = open_orders(app, tx, tx.find("instruction", strategy_id=sid), app.now())
        return facts
    require(owner == "user", "strategy is not user-managed", "forbidden")
    if action in {"decision", "respond"}:
        require(row["status"] != "paused" or data.get("decision") == "withdraw", "strategy paused", "ledger_conflict")
    if action in {"decision", "hypothesis"} or data.get("adoption"):
        facts["research"] = research.approval_facts(tx, sid, action, data)
    if action == "publish":
        from strathive.core.advisory import validate_rules
        require(row["status"] in {"draft", "active", "paused"}, "method frozen")
        validate_rules(data["definition"])
        facts["previous_method"] = row["definition"]
    if action in ("revise", "cancel"):
        order = app.instructions(data["instruction_id"])
        require(order["strategy_id"] == sid and order["status"] in {"pending", "executing", "suspended"},
                "not an open instruction for this strategy", "ledger_conflict")
        facts["current_order"] = {k: order[k] for k in ("symbol", "side", "revision", "execution_ref", "broker",
                                                        "filled_quantity", "remaining_quantity", "check_orders")}
    if action == "link":
        trade = tx.get("trade", data["trade_id"])
        require(trade["strategy_id"] == sid, "foreign trade", "forbidden")
        facts["trade"] = {k: trade[k] for k in ("symbol", "side", "quantity", "price")}
    if action in ("submit", "revise", "respond") and data.get("decision", "accept") in ("accept", "exception"):
        from strathive.core.advisory import checked
        intent = checked(tx, sid, data["intent_id"], data["revision"], app.now())
        facts["intent"] = {k: intent[k] for k in ("symbol", "side", "quantity", "price", "checks", "ledger_as_of")}
    if action in ("submit", "revise"):
        from strathive.core.advisory import open_orders
        outstanding = open_orders(app, tx, tx.find("instruction", strategy_id=sid), app.now())
        facts["open_instructions"] = outstanding
        for other in outstanding:
            broker = other["broker"] or {}
            require(not (other["symbol"] == intent["symbol"] and other["check_orders"]
                         and broker.get("status") in ("working", "cancelling")),
                    f"请先核实指令 #{other['id']} 的券商在途委托", "ledger_conflict")
        terms = instruction_terms(data["terms"])
        require(terms["valid_until"] > app.now(), "instruction expired")
        require(not intent["valid_until"] or terms["valid_until"] <= intent["valid_until"],
                "instruction exceeds checked validity")
        require("conflict" not in intent["checks"].values() or data.get("exception", "").strip(),
                "请明确说明本次例外或调整冲突条款")
        require(row["status"] == "active" or (row["status"] == "liquidating" and intent["side"] == "sell"),
                "strategy cannot execute this trade", "ledger_conflict")
        filled = 0
        if action == "revise":
            require(order["symbol"] == intent["symbol"] and order["side"] == intent["side"], "different order")
            filled = order["filled_quantity"]
        require(terms["quantity_max"] == filled + intent["quantity"], "recheck the remaining quantity")
        limit = terms["price_max" if intent["side"] == "buy" else "price_min"]
        if limit is not None:
            require(Decimal(limit) == Decimal(str(intent["price"])), "recheck at the execution limit")
        for record in tx.find("strategy_activity", strategy_id=sid, kind="owner_action"):
            ev = record["evidence"]
            require((ev.get("order_id") is None or
                     (ev.get("intent_id"), ev.get("revision")) != (data["intent_id"], data["revision"])),
                    "this intent revision has already been delegated", "request_conflict")
    return facts


def _direct_action(text, at):
    """Unambiguous single-message subset. Never derive an order from an LLM paraphrase."""
    compact = re.sub(r"[ ，,]+", " ", text.strip().rstrip("。"))
    plan = r"D([1-9][0-9]*)[.第]([1-9][0-9]*)版? "
    parsed = re.fullmatch(plan + r"(我决定采用|暂缓|放弃|撤回决定)", compact)
    if parsed:
        intent_id, revision, response = parsed.groups()
        return "respond", dict(intent_id=int(intent_id), revision=int(revision),
                               decision={"我决定采用": "accept", "暂缓": "defer", "放弃": "decline",
                                         "撤回决定": "withdraw"}[response]), None
    parsed = re.fullmatch(plan + r"(买入|卖出) ((?:SH|SZ|BJ)\.[0-9]{6}) ([1-9][0-9]*)[股份] "
                          r"限价([0-9]+(?:\.[0-9]+)?)元 今天收盘前有效 (?:发指令|发到中台)", compact)
    require(parsed, "无法唯一核实原话和条款，请使用待确认摘要。")
    intent_id, revision, side, symbol, count, price = parsed.groups()
    side = "buy" if side == "买入" else "sell"
    end = datetime.fromisoformat(at).astimezone(SHANGHAI).replace(hour=15, minute=0, second=0, microsecond=0)
    terms = dict(quantity_min=int(count), quantity_max=int(count), valid_from=at, valid_until=end.isoformat())
    terms["price_max" if side == "buy" else "price_min"] = price
    return "submit", dict(intent_id=int(intent_id), revision=int(revision), terms=terms,
                          reason=f"用户明确交办 D{intent_id} 第 {revision} 版，限价，当日有效"), (symbol, side)


class OwnerTools:
    def owner_message(self, strategy_id: int, agent: str, text: str, message_ref: str, confirmed_at: str):
        """One explicit, verified message from the current advisor group. No extra model-supplied fields."""
        self.principal.edit_scope(strategy_id)
        require(re.fullmatch("[a-f0-9]{64}", message_ref) and len(text) < 256, "invalid message")
        at = timestamp(confirmed_at)
        action, data, target = _direct_action(text, at)
        proof = dict(message_ref=message_ref, confirmed_at=at)
        def apply(app, tx, prices):
            now = app.now()
            require(at <= now, "消息时间晚于当前时间，请核对时间。", "revision_conflict")
            require(agent == ownership.incumbent(tx, strategy_id), "advisor group required", "forbidden")
            for kind in ("advisor_assignment", "owner_action", "advisory_check"):
                recent = ownership.latest(tx, strategy_id, kind)
                require(not recent or recent["received_at"] < at, "请核实最新任职和复核版本。", "revision_conflict")
            facts = _facts(app, tx, strategy_id, agent, action, data)
            if target:
                intent = facts["intent"]
                require((intent["symbol"], intent["side"]) == target and
                        set(intent["checks"].values()) <= {"pass", "provided", "not_applicable"},
                        "请先核对标的、方向和未决事项。")
            result = self._owner_apply(app, tx, strategy_id, agent, action, data, facts, proof, prices)
            ownership.record(tx, strategy_id, now, agent, "owner_action", TITLES[action], action=action,
                             intent_id=data["intent_id"], revision=data["revision"],
                             order_id=result.get("id") if action == "submit" else None, **proof)
            return dict(action=action, strategy_id=strategy_id, result=result)
        inputs = dict(strategy_id=strategy_id, agent=agent, text=text, **proof)
        return self._write("owner.message", "owner-" + message_ref, inputs, apply,
                           lambda: self._research_prices(strategy_id, [target[0]] if target else []),
                           catalog=action == "submit")

    def owner_assignment(self, strategy_id: int, agent: str, active: bool, request_id: str, claim_legacy: bool = False):
        """Bind or retire an advisor term. Only the trusted Bridge holds this grant."""
        self.principal.edit_scope(strategy_id)
        require(re.fullmatch(r"sh-[a-f0-9]{12}-" + str(strategy_id), agent), "invalid advisor identity")
        def change(app, tx):
            if active:
                _check_conflicts(strategy_id)
            return ownership.assign(tx, strategy_id, app.now(), self.principal.name, agent, active,
                                    claim_legacy=claim_legacy)
        inputs = dict(strategy_id=strategy_id, agent=agent, active=active)
        if claim_legacy:  # Preserve existing assignment receipt fingerprints.
            inputs["claim_legacy"] = True
        return self._write("owner.assignment", request_id, inputs, change, catalog=False)

    def _sign_owner(self, ticket):
        value = json.dumps(ticket, ensure_ascii=False, sort_keys=True, allow_nan=False,
                           separators=(",", ":")).encode()
        return hmac.new(self.preview_key, b"owner-v1\0" + value, hashlib.sha256).hexdigest()

    def _owner_fields(self, strategy_id, action, data, reference):
        self.principal.edit_scope(strategy_id)
        require(action in ACTIONS and 1 <= len(reference) <= 128, "invalid action or reference")
        fields = arguments(ACTIONS[action], data)
        if "reason" in fields and action != "respond":
            require(fields["reason"].strip(), "reason required")
        return fields

    def owner_execute(self, strategy_id: int, agent: str, action: str, data: dict, reference: str):
        """Apply an explicit owner turn attested by Bridge. No proposal or extra message."""
        fields = self._owner_fields(strategy_id, action, data, reference)
        require(re.fullmatch("[a-f0-9]{64}", reference), "invalid owner reference")
        inputs = dict(strategy_id=strategy_id, agent=agent, action=action, data=fields, reference=reference)

        def prepare():
            if action not in {"submit", "revise", "respond", "decision"}:
                return dict(prices={})
            with self.app.store.transaction() as tx:
                facts = _facts(self._scoped(tx, {}), tx, strategy_id, agent, action, fields)
            symbol = fields["decision"]["symbol"] if action == "decision" else facts.get("intent", {}).get("symbol")
            return self._research_prices(strategy_id, [symbol] if symbol else [])

        def apply(app, tx, prices):
            facts = _facts(app, tx, strategy_id, agent, action, fields)
            proof = dict(message_ref=reference, confirmed_at=app.now(), authorization="owner_turn")
            return self._record_owner_action(app, tx, strategy_id, agent, action, fields, facts, proof, prices)

        return self._write("owner.execute", "turn-" + reference, inputs, apply, prepare,
                           catalog=action in {"submit", "revise"})

    def owner_preview(self, strategy_id: int, agent: str, action: str, data: dict, reference: str):
        """Optional exact proposal when the user wants to review before committing."""
        fields = self._owner_fields(strategy_id, action, data, reference)
        with self.app.store.transaction() as tx:
            app = self._scoped(tx, {})
            facts = _facts(app, tx, strategy_id, agent, action, fields)
            ticket = dict(strategy_id=strategy_id, agent=agent, action=action, data=fields,
                          facts=facts, issued=app.now(), reference=reference)
        return dict(ticket=ticket, signature=self._sign_owner(ticket))

    def owner_confirm(self, ticket: dict, signature: str, message_ref: str, confirmed_at: str):
        """Bridge passes a verified, immutable inbound message reference. Consume atomically."""
        require(hmac.compare_digest(self._sign_owner(ticket).encode(), signature.encode())
                and re.fullmatch("[a-f0-9]{64}", message_ref), "invalid confirmation", "forbidden")
        sid, agent, action, data = (ticket[k] for k in ("strategy_id", "agent", "action", "data"))
        self.principal.edit_scope(sid)
        proof = dict(message_ref=message_ref, confirmed_at=timestamp(confirmed_at), proposal=method_digest(ticket))
        def prepare():
            if action not in {"submit", "revise", "respond", "decision"}:
                return dict(prices={})
            symbol = data["decision"]["symbol"] if action == "decision" else ticket["facts"].get("intent", {}).get("symbol")
            return self._research_prices(sid, [symbol] if symbol else [])

        def apply(app, tx, prices):
            require(ticket["issued"] <= proof["confirmed_at"] <= app.now(),
                    "确认时间与原单不符，请核对原消息。", "revision_conflict")
            facts = _facts(app, tx, sid, agent, action, data)
            require(ticket["facts"] == facts, "条款、任职、决定或执行情况有变化，请重新核对", "revision_conflict")
            return self._record_owner_action(app, tx, sid, agent, action, data, facts, proof, prices)
        return self._write("owner.confirm", "owner-" + message_ref, dict(ticket=ticket, **proof), apply, prepare,
                           catalog=action in {"submit", "revise"})

    def _record_owner_action(self, app, tx, sid, agent, action, data, facts, proof, prices):
        result = self._owner_apply(app, tx, sid, agent, action, data, facts, proof, prices)
        ownership.record(tx, sid, app.now(), agent, "owner_action", TITLES[action], action=action,
                         intent_id=data.get("intent_id"), revision=data.get("revision"),
                         order_id=result.get("id") if action in {"submit", "revise"} else None, **proof)
        return dict(action=action, strategy_id=sid, result=result)

    def _owner_apply(self, app, tx, sid, agent, action, data, facts, proof, prices):
        if action == "claim":
            ownership.record(tx, sid, app.now(), agent, "decision_owner", TITLES[action], owner="user", **proof)
            return dict(decision_owner="user")
        if action == "publish":
            return app.edit_strategy(sid, expected_revision=facts["revision"], **data)
        if action == "hypothesis":
            return research.hypothesis(app, tx, sid, agent, proof=proof, **data)
        if action == "link":
            from strathive.core.advisory import link
            return link(app, tx, sid, agent, proof, **data)
        if action == "cancel":
            return app.change_instruction(data["instruction_id"], "cancel", expected_revision=facts["current_order"]["revision"],
                                          source=agent, reason=data["reason"])
        from strathive.core.advisory import respond
        env = research.environment(app, tx, tx.get("strategy", sid), app.now(), prices)
        if action == "decision":
            return research.user_decision(app, tx, sid, agent, data["decision"], proof, env=env)
        if action == "respond":
            return respond(app, tx, sid, agent, proof, environment=env, **data)
        intent = facts["intent"]
        args = dict(terms=data["terms"], reason=data["reason"], source=agent,
                    evidence={"user_decision": dict(proof, intent_id=data["intent_id"], revision=data["revision"])})
        if action == "submit":
            order = app.submit_instruction(sid, intent["symbol"], intent["side"], **args)
        else:
            order = app.change_instruction(data["instruction_id"], "revise",
                                           expected_revision=facts["current_order"]["revision"], **args)
        respond(app, tx, sid, agent, proof, intent_id=data["intent_id"], revision=data["revision"], decision="accept",
                reason=data["reason"], exception=data.get("exception", ""), instruction_id=order["id"],
                valid_until=data["terms"]["valid_until"], adoption=data.get("adoption"), environment=env)
        return order
