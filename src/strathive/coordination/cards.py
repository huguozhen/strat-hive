from strathive.core.events import local, STOP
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


def button(title, op, primary=False, submit=False):
    return dict(
        tag="button",
        text=text(title),
        type="primary" if primary else "default",
        width="fill",
        behaviors=[dict(type="callback", value=dict(strathive=op))],
        **(dict(name="submit", form_action_type="submit") if submit else {}),
    )


def field(k, t, h, v=""):
    return dict(
        tag="input",
        name=k,
        label=text(t),
        label_position="top",
        placeholder=text(h),
        required=True,
        **({"default_value": v} if v else {}),
    )


def select(k, t, pairs, val=None):
    return dict(
        tag="select_static",
        name=k,
        placeholder=text(t),
        options=[dict(text=text(n), value=x) for n, x in pairs],
        width="fill",
        required=True,
        **({"initial_option": val} if val else {}),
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


def order(d, notice=""):
    terms = d["terms"]
    low, high = terms["quantity_min"], terms["quantity_max"]
    lo, hi = terms["price_min"], terms["price_max"]
    price = f"{lo} – {hi}" if lo and hi else f"≤ {hi}" if hi else f"≥ {lo}" if lo else "不限价"
    quantity = f"{high:,}" if low == high else f"{low:,} – {high:,}"
    filled = d["filled_quantity"]
    active = d["status"] in ("pending", "executing")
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
    elements = [pair("指令价格（元）", price, "计划数量（份）", quantity)]
    if hi:
        elements.append(
            pair(
                "金额上限（元）",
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
                    "剩余",
                    f"{d['remaining_quantity']:,} 份",
                ),
            ]
        )
        if d.get("amount") is not None:
            amount = Decimal(d["amount"])
            elements.append(md(f"成交金额 **{amount:,.2f} 元**　·　均价 **{amount / filled:.4f}**"))
    reason = plain(d.get("reason", ""))
    if reason:
        elements.extend([hr, md("**依据**　" + reason[:30] + ("…" if len(reason) > 30 else ""))])
    if notice and notice != "新指令":
        elements.append(md(plain(notice)))
    if active:
        elements.extend(
            [
                row(
                    button("继续成交" if filled else "记录成交", "fill", True),
                    button("结束剩余" if filled else "不执行", "stop"),
                ),
                row(button("添加备注", "note"), button("查看详情", "detail")),
            ]
        )
    elif d["status"] in ("expired", "suspended", "cancelled"):
        elements.append(md(STOP))
    return card(
        f"{direction(d['side'])}　{d['security_name']} · {d['code']}",
        f"{d['strategy_name']}　/　指令 #{d['instruction_id']}　/　{status}",
        theme,
        elements,
    )


def form(d, mode, values, strategies=(), error=""):
    manual = mode == "manual"
    title = {
        "fill": "记录成交",
        "manual": "人工成交",
        "stop": "结束剩余" if d and d["filled_quantity"] else "不执行",
        "note": "添加备注",
    }[mode]
    fields = []
    if manual:
        choices = [(f"{v['id']} · {v['name']}", str(v["id"])) for v in strategies]
        default = choices[0][1] if len(choices) == 1 else None
        fields.extend(
            [
                select(
                    "strategy_id",
                    "选择所属策略",
                    choices,
                    values.get("strategy_id", default),
                ),
                field("security", "证券代码", "例如 158041", values.get("security")),
                select(
                    "side",
                    "请选择买入或卖出",
                    [("买入", "buy"), ("卖出", "sell")],
                    values.get("side"),
                ),
            ]
        )
    if mode in ("fill", "manual"):
        default = (
            "" if manual or d["terms"]["quantity_min"] != d["terms"]["quantity_max"] else str(d["remaining_quantity"])
        )
        fields.extend(
            [
                field(
                    "quantity",
                    "成交数量（份）",
                    "实际数量",
                    values.get("quantity", default),
                ),
                field("price", "成交价格（元）", "实际成交价", values.get("price")),
            ]
        )
    if mode == "stop":
        reasons = ["价格不合适", "行情变化", "仓位考虑", "资金不足", "暂不操作", "其他"]
        fields.append(select("reason", "选择原因", [(v, v) for v in reasons], values.get("reason")))
    elif mode != "fill":
        fields.append(
            field(
                "reason",
                "交易理由" if manual else "备注",
                "请填写",
                values.get("reason"),
            )
        )
    if mode in ("fill", "manual"):
        fields.append(
            dict(
                field(
                    "effective_at",
                    "成交时间（选填）",
                    "默认现在，或填 2026-12-16 10:51",
                    values.get("effective_at"),
                ),
                required=False,
            )
        )
    fields.append(
        button(
            "确认记账" if mode in ("manual", "fill") else "确认" + title,
            "submit",
            True,
            True,
        )
    )
    els = []
    if d:
        els.append(md(f"{direction(d['side'])} **{d['symbol']}**　·　剩余 **{d['remaining_quantity']} 份**"))
    if error:
        els.append(md("<font color='red'>" + plain(error) + "</font>"))
    els.append(dict(tag="form", name="receipt", elements=fields))
    if not manual:
        els.append(button("返回指令", "back"))
    return card(
        title,
        ("仅记录已成交交易" if manual else f"{d['strategy_name']}　/　指令 #{d['instruction_id']}"),
        "blue",
        els,
    )


def warning(description):
    return card(
        "请核对实际成交",
        "尚未写入　/　10 分钟内有效",
        "orange",
        [
            md("\n".join(plain(x) for x in description.splitlines()[1:-1])),
            row(button("按实际成交记账", "accept", True), button("返回修改", "edit")),
        ],
    )


def receipt(result):
    return card(
        "已记账",
        "人工成交",
        "green",
        [
            md("\n".join(plain(x) for x in result.splitlines())),
            button("再记一笔", "again", True),
        ],
    )
