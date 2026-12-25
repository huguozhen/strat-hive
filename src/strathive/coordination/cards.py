from strathive.core.events import brief_reason, local
from decimal import Decimal
import re


def text(v):
    return dict(tag="plain_text", content=v)


def md(s):
    return dict(tag="markdown", content=s)


def row(*xs):
    return dict(
        tag="column_set",
        flex_mode="none",
        horizontal_spacing="8px",
        columns=[dict(tag="column", width="weighted", weight=1, elements=[x]) for x in xs],
    )


def button(title, intent, primary=False):
    return dict(
        tag="button",
        text=text(title),
        type="primary" if primary else "default",
        width="fill",
        behaviors=[dict(type="callback", value=intent)],
    )


def card(title, subtitle, theme, els):
    return {
        "schema": "2.0",
        "config": dict(update_multi=True, wide_screen_mode=True),
        "header": dict(title=text(title), subtitle=text(subtitle), template=theme),
        "body": dict(vertical_spacing="12px", elements=els),
    }


def pair(a, b, c, d):
    return row(
        md(f"<font color='grey'>{a}</font>\n**{b}**"),
        md(f"<font color='grey'>{c}</font>\n**{d}**"),
    )


hr = dict(tag="hr")


def plain(value):
    return re.sub(r"[<>*_~\[\]`]", "", " ".join(str(value).split()))


def direction(side):
    return "买入" if side == "buy" else "卖出"


def order(d, notice="", intents=None):
    terms = d["terms"]
    low, high = terms["quantity_min"], terms["quantity_max"]
    lo, hi = terms["price_min"], terms["price_max"]
    price = f"{lo} – {hi}" if lo and hi else f"≤ {hi}" if hi else f"≥ {lo}" if lo else "不限价"
    quantity = f"{high:,}" if low == high else f"{low:,} – {high:,}"
    filled = d["filled_quantity"]
    opened = d["status"] in ("pending", "executing")
    active = opened and d.get("authorized", True) and d["remaining_quantity"] > 0
    theme = ("red" if d["side"] == "buy" else "green") if active else "grey"
    status = {
        "pending": "待反馈",
        "executing": "部分成交",
        "completed": "已完成",
        "expired": "已过期",
        "suspended": "已暂停",
        "cancelled": "已撤回",
        "rejected": "未执行",
    }.get(d["status"], d["status"])
    if d.get("completion_needs_review"):
        status = "已结束 · 成交更正待复核"
    elif d.get("progress") == "overfilled":
        status += " · 已超量"
    elif opened and not active:
        status = "暂勿新增 · 已达上限" if not d["remaining_quantity"] else "暂勿执行 · 暂停或未生效"
    elif d["status"] in ("cancelled", "rejected") and filled:
        status = "已成交 · 余量已撤回" if d["status"] == "cancelled" else "已拒绝 · 有成交待核"
    elif active and d.get("check_orders"):
        status = "先核旧委托 · 暂勿新增"
    elif active and filled >= low:
        status = "已达下限 · 可结束"
    elements = []
    if not active:
        elements.append(md("**停止新增委托**　已挂单请核实券商结果。真实成交仍可引用补报。"))
    elif d.get("check_orders"):
        elements.append(md("**暂勿新增**　请核实挂单、条件单及未回报成交。"))
    if notice:
        elements.append(dict(tag="div", text=text(notice)))
    elements.append(pair("指令价格（元）", price, "累计计划（份）", quantity))
    if hi:
        elements.append(
            pair(
                "按限价估算全量（元）",
                f"{Decimal(hi) * high:,.2f}",
                "有效期",
                local(terms["valid_from"]) + " 至 " + local(terms["valid_until"]),
            )
        )
    if not hi:
        elements.append(md("有效期　" + local(terms["valid_from"]) + " 至 " + local(terms["valid_until"])))
    if filled:
        elements.extend(
            [
                hr,
                pair(
                    "累计成交",
                    f"{filled:,} 份",
                    "计划差额" if active else "计划未执行",
                    f"{d['remaining_quantity']:,} 份",
                ),
            ]
        )
        if d.get("amount") is not None:
            amount = Decimal(d["amount"])
            elements.append(md(f"成交金额 **{amount:,.2f} 元**　·　均价 **{amount / filled:.4f}**"))
    if d.get("deviations"):
        elements.append(md("**成交偏差**　" + "、".join(d["deviations"])))
    broker = d.get("broker")
    if broker:
        label = {"working":"已报挂单", "cancelling":"撤单中", "cleared":"已确认无在途"}[broker["status"]]
        elements.append(md(f"上次反馈 {local(broker['reported_at'])}　{label} · 未成交 {broker['outstanding']:,} 份"))
    if active:
        room = d.get("new_quantity_max")
        if room is None:
            elements.append(md("在途待核，计划差额不能直接当作新增量。"))
        else:
            elements.append(md(f"按已报在途计算，最多新增 **{room:,} 份**。"))
        if d.get("expiring"):
            elements.append(md("**即将到期**"))
    if active and terms.get("trigger_condition"):
        elements.append(dict(tag="div", text=text("触发条件（请在券商端手动设置）　" + terms["trigger_condition"])))
    if terms.get("watch_id"):
        elements.append(md(f"盯盘预约 #{terms['watch_id']}"))
    reason = brief_reason(d.get("reason") or "")
    if reason:
        elements.extend([hr, dict(tag="div", text=text("依据　" + reason))])
    # Feishu's quoted-message summary includes the subtitle but can omit the entire body.
    reference = "　·　核对码 " + d["execution_ref"] if d.get("execution_ref") else ""
    if active:
        if intents:
            elements.append(
                row(
                    button("补报成交" if d.get("check_orders") else "继续成交" if filled else "记录成交", intents["fill"], True),
                    button("结束剩余" if filled else "不执行", intents["stop"]),
                )
            )
        elements.append(md("引用此卡片回复实际成交数量和价格即可记账。"))

    return card(
        ("【紧急】" if active and terms.get("urgent") else "") + f"指令 #{d['instruction_id']} · {direction(d['side'])}　{d['security_name']} · {d['code']}",
        f"{d['strategy_name']}　/　第 {d['revision']} 版　/　{status}{reference}",
        theme,
        elements,
    )


def receipt(trade, *, corrected=False):
    if trade.get("deleted"):
        return card("已作废", f"成交 #{trade['id']}", "grey", [md("这笔成交已从账本移除。")])
    status = "已更正" if corrected else "已记账"
    buy = trade["side"] == "buy"
    elements = [
        pair("成交数量", f"{trade['quantity']:,} 份", "成交价", trade["price"]),
        pair("成交金额", trade["gross"] + " 元", "成交时间", local(trade["effective_at"])),
    ]
    if trade.get("reason"):
        elements.append(md("**理由**　" + plain(trade["reason"])[:80]))
    if trade.get("intent_link"):
        linked = trade["intent_link"]
        elements.append(md(f"关联复核 D{linked['intent_id']} 第 {linked['revision']} 版"))
    if trade.get("warning"):
        elements.append(md("**请核对**　" + plain(trade["warning"])))
    return card(
        f"成交 #{trade['id']} · {status} · {direction(trade['side'])} {trade['security_name']}",
        f"{trade['symbol']}　/　策略 {trade['strategy_id']}",
        "red" if buy else "green",
        elements,
    )
