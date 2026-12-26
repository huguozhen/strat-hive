"""Read-only, plain-text rendering of the signed owner ticket. Never truncate terms."""
from datetime import datetime, timedelta
import json
import re

from strathive.core.rules import SHANGHAI, require, timestamp
from strathive.remote.ownership import TITLES


_DECISIONS = dict(accept="决定采用", defer="暂缓", decline="放弃", withdraw="撤回决定", exception="仅批准例外")
_CHECKS = dict(cash="账面现金", quantity="持仓数量", max_position_weight="仓位上限", invalidation="失效条件",
               valuation="估值", review_items="人工复核项", method="策略方法", assets="策略资产")
_RESULTS = {"conflict": "冲突", "invalid_configuration": "配置无效", "unknown": "待核实",
            "provided": "已提供", "pass": "通过", "not_applicable": "不适用"}
_ORDER_STATE = dict(pending="待反馈", executing="执行中", suspended="暂停", cancelled="已撤回",
                    completed="已完成", rejected="已拒绝", expired="过期")
_BROKER = dict(working="已挂单", cancelling="撤单中", cleared="已报无在途")
_METHOD = {
    (): dict(body="正文", parameters="参数", resources="引用资料"),
    ("resources",): dict(purpose="用途", uri="位置", revision="修订", digest="摘要"),
    ("parameters",): dict(advisory="复核规则"),
    ("parameters", "advisory"): dict(max_position_weight="仓位占比上限", check_cash="核对现金",
                                      require_invalidation="要求失效条件", review_items="人工复核项"),
}
_LITERALS = {"true": "是", "false": "否", "null": "空值", "{}": "空对象", "[]": "空列表"}
_VERIFICATION = dict(pending="待验证", met="达到", missed="未达到", insufficient="证据不足")
_TRACKING = dict(tracking="跟踪中", paused="暂停跟踪", stopped="停止跟踪")


def _quote(value):
    # Keep user-supplied content visibly quoted on one line, including nested method keys.
    # Plain Feishu text also interprets <at ...> and formatting tags.
    text = json.dumps(value, ensure_ascii=False, allow_nan=False)
    text = re.sub(r"<(?=[A-Za-z/!])", r"\\u003c", text)
    return "".join(c if c.isprintable() else ascii(c)[1:-1] for c in text)


def _time(value, delta=timedelta()):
    local = (datetime.fromisoformat(timestamp(value)) + delta).astimezone(SHANGHAI)
    return local.replace(tzinfo=None).isoformat(" ")


def _method_rows(name, value, indent="", path=()):
    """Preserve arbitrary parameters, including nested lists, strings, and empty values."""
    if isinstance(value, dict) and value:
        yield indent + name
        labels = _METHOD.get(path, {})
        for key, item in sorted(value.items()):
            label = labels[key] if key in labels else _quote(key)
            yield from _method_rows(label, item, indent + "　", path + (key,))
    elif isinstance(value, list) and value:
        yield indent + name
        for i, item in enumerate(value, 1):
            yield from _method_rows(f"第 {i} 项", item, indent + "　", path)
    else:
        raw = _quote(value)
        yield f"{indent}{name}　{_LITERALS.get(raw, raw)}"


def _direction(item):
    return {"buy": "买入", "sell": "卖出"}[item["side"]] + " " + item["symbol"]


def _research_rows(research):
    for ref in research.get("hypotheses", []):
        require(ref.get("tracking") in _TRACKING and ref.get("result") in _VERIFICATION
                and ref.get("due_at") and ref.get("original_due_at"), "假设版本信息不完整，请重新准备确认单")
        yield (f"假设 H{ref['hypothesis_id']} 第 {ref['revision']} 版　"
               f"{_TRACKING[ref['tracking']]} · 验证结果　{_VERIFICATION[ref['result']]}")
        yield f"本版复查时间　{_time(ref['due_at'])}　原最迟复查时间　{_time(ref['original_due_at'])}"
    yield from _method_rows("引用版本原文", research)


def _order_rows(number, order):
    line = f"指令 #{number} · {_direction(order)}"
    if "status" in order:
        line += " · " + _ORDER_STATE[order["status"]]
    if "revision" in order:
        line += f" · 记录修订 {order['revision']} · 已成 {order['filled_quantity']} 股/份"
    yield line + f" · 计划差额 {order['remaining_quantity']} 股/份 · 指令状态标识 {order['execution_ref']}"
    broker = order["broker"]
    if broker:
        yield (f"上次反馈 {_time(broker['reported_at'])} · 条款第 {broker['version']} 版 · "
               f"当时已成 {broker['filled_quantity']} 股/份 · {_BROKER[broker['status']]}，"
               f"在途 {broker['outstanding']} 股/份")
    else:
        yield "未收到券商委托状态反馈。"
    if order["check_orders"]:
        yield "请先核对在途委托，计划差额不能直接当作新增数量。"


def _checks(intent):
    yield f"账本时点　{_time(intent['ledger_as_of'])}（券商实际可用量仍需核实）"
    checks = intent["checks"]
    require(checks.keys() <= _CHECKS.keys() and set(checks.values()) <= _RESULTS.keys(), "未知复核结果，请核对版本")
    for status, label in _RESULTS.items():
        names = [_CHECKS[k] for k in _CHECKS if checks.get(k) == status]
        if names:
            yield f"{label}　{'、'.join(names)}"


def _terms(terms):
    require(terms.keys() <= {"quantity_min", "quantity_max", "price_min", "price_max", "valid_from",
                             "valid_until", "urgent", "trigger_condition", "watch_id"}, "未知指令条款，请核对版本")
    low, high = terms["quantity_min"], terms["quantity_max"]
    amount = str(high) if low == high else f"{low} 至 {high}"
    yield f"累计计划　{amount} 股/份"
    yield f"价格（元）　下限 {terms.get('price_min') or '不限'}　上限 {terms.get('price_max') or '不限'}"
    yield f"有效期　{_time(terms['valid_from'])} 至 {_time(terms['valid_until'])}（不含结束时刻）"
    yield "加急通知" if terms.get("urgent") else "普通通知"
    if "trigger_condition" in terms:
        yield "触发条件　" + _quote(terms["trigger_condition"])
    if "watch_id" in terms:
        yield f"盯盘预约　#{terms['watch_id']}"


def proposal_text(ticket, code):
    action, data, facts = ticket["action"], ticket["data"], ticket["facts"]
    require(data.keys() <= {"definition", "reason", "intent_id", "revision", "decision", "exception", "valid_until",
                            "trade_id", "expected_link_id", "terms", "instruction_id", "record", "operation", "adoption"}, "未知确认内容，请核对版本")
    title = TITLES[action]
    if action == "link":
        require((data["intent_id"] is None) == (data["revision"] is None),
                "关联成交须同时指定复核编号和版本，解除时两项均留空。")
        if data["intent_id"] is None:
            title = "解除成交关联（不删除成交）"
    rows = [f"【待你确认 · {title}】", "本单尚未办理。请核对下列内容，10 分钟内在原会话确认。时间均为北京时间。",
            "", f"策略 #{ticket['strategy_id']}　{_quote(facts['name'])}"]
    if action == "decision":
        rows.extend(_method_rows("本人非交易决定", data["decision"]))
    if action == "hypothesis":
        rows.extend(_method_rows("假设操作", data))
    if data.get("adoption"):
        rows.extend(_method_rows("本次明确采纳的依据", data["adoption"]))
    if facts.get("research"):
        rows.extend(_research_rows(facts["research"]))
    if action == "claim":
        rows.append("沿用原资产与历史，不自动启停。请先核对原授权、待认领成交和券商在途。")
    if action == "publish":
        rows.extend(_method_rows("拟发布方法（完整替换）", data["definition"]))
        rows.extend(_method_rows("原方法", facts["previous_method"]))
    if action == "link":
        trade = facts["trade"]
        rows.append(f"成交 #{data['trade_id']} · {_direction(trade)} {trade['quantity']} 股/份，成交价 {trade['price']} 元")
        if data.get("expected_link_id") is not None:
            rows.append(f"原关联记录　#{data['expected_link_id']}")
    if action == "respond":
        rows.append(_DECISIONS[data["decision"]])
        if data.get("valid_until"):
            rows.append("表态有效至　" + _time(data["valid_until"]))
        else:
            rows.append("表态有效期沿用该版复核。")
    current = data.get("instruction_id")
    orders = {x["id"]: x for x in facts.get("open_instructions", [])}
    if current is not None:
        rows.extend(_order_rows(current, {**orders.pop(current, {}), **facts["current_order"]}))
    if data.get("intent_id") is not None:
        rows.append(f"复核 D{data['intent_id']} 第 {data['revision']} 版")
    if "intent" in facts:
        intent = facts["intent"]
        rows.append(f"{_direction(intent)} {intent['quantity']} 股/份，试算价 {intent['price']} 元")
        rows.extend(_checks(intent))
    if data.get("exception"):
        rows.append("本次例外　" + _quote(data["exception"]))
    if "terms" in data:
        rows.append("")
        rows.extend(_terms(data["terms"]))
    if data.get("reason"):
        rows.append("理由　" + _quote(data["reason"]))

    if orders:
        rows.extend(["", "相关未结指令和在途委托"])
        for number, order in orders.items():
            rows.extend(_order_rows(number, order))

    deadline = _time(ticket["issued"], timedelta(minutes=10))
    rows.extend(["", f"请在 {deadline} 前回复「确认 {code}」，或直接引用本单回复「确认」。未确认不办理。"])
    if ticket["agent"] != "main":
        rows.append("群内请按要求 @ 机器人。")
    text = "\n".join(rows)
    require(len(text.encode()) < 19000, "确认内容过长，请拆分或精简")
    return text
