"""Portable, script-free visualization of one immutable report. Never reprice saved data."""
from datetime import datetime
from decimal import Decimal
from html import escape

from strathive.core.rules import SHANGHAI


def text(value):
    return escape(str(value)) if value is not None else "—"


def amount(value):
    return f"{Decimal(value):,.2f}" if value is not None else "—"


def percent(value):
    return f"{Decimal(value):.2%}" if value is not None else "—"


def _chart(rows):
    if not rows or any(r.get("net_value") is None for r in rows):
        return "<p>净值序列不连续，暂不绘制曲线。</p>"
    values = [Decimal(1)] + [Decimal(r["net_value"]) for r in rows]
    low, high = min(values), max(values)
    spread = high-low or Decimal(1)
    def y(value):
        return 105 - 82 * (value-low) / spread
    points = " ".join(f"{760*i/(len(values)-1):.2f},{y(v):.2f}" for i, v in enumerate(values))
    return f"""<svg role="img" aria-label="收盘净值" viewBox="-2 0 764 122">
    <line x1="0" y1="{y(1)}" x2="760" y2="{y(1)}" stroke="#abbab6" stroke-dasharray="5 5"/>
    <polyline fill="none" stroke="#006954" stroke-width="3" points="{points}"/></svg>
    <div class="line"><span>期初 1.0000</span><span>最低 {low:.4f} · 最高 {high:.4f}</span>
    <span>期末 {values[-1]:.4f}</span></div>"""


def _contributions(rows):
    maximum = max([abs(Decimal(r["contribution"])) for r in rows if r["contribution"] is not None] or [0]) or 1
    output = []
    for row in rows:
        value = row["contribution"]
        profit = Decimal(value or 0)
        side = "gain" if profit >= 0 else "loss"
        width = abs(profit) * 50 / maximum
        output.append(f'<tr><td>{text(row["symbol"])}</td><td class="bar">'
                      f'<i class="{side}" style="width:{width:.3f}%"></i></td><td>{amount(value)}</td></tr>')
    return "".join(output)


def _instant(value):
    return datetime.fromisoformat(value).astimezone(SHANGHAI).strftime("%Y-%m-%d %H:%M:%S") if value else "—"


def _check_table(checks):
    labels = {"min_net_profit": "最低净收益 / 元", "min_return": "最低收益率", "min_excess_pp": "最低超额 / 百分点",
              "max_drawdown": "最大跌幅", "max_position_weight": "单券仓位上限",
              "max_deviations": "指令偏离笔数上限", "max_decision_overruns": "决策超量次数上限",
              "max_missing_evidence": "缺证次数上限", "min_service_rate": "最低履约率"}
    states = {"unknown": "待核", "met": "达标", "missed": "未达标"}
    if not checks:
        return "<p>本期没有可直接适用的考核指标。</p>"
    rows = []
    for key, check in checks.items():
        number = percent if key in {"min_return", "max_drawdown", "max_position_weight", "min_service_rate"} else text
        rows.append(f'<tr><td>{labels[key]}</td><td>{number(check["limit"])}</td>'
                    f'<td>{number(check["observed"])}</td><td>{states[check["status"]]}</td></tr>')
    return "<table><tr><th>指标</th><th>约定</th><th>实际</th><th>结论</th></tr>" + "".join(rows) + "</table>"


def _checks(saved):
    assessment = saved["assessment"]
    labels = {"calendar_gap": "日历不足以确认起止边界", "incomplete_tenure": "任期缺失或期间有变更",
              "missing_actual_fees": "尚有费用未按回单核实", "provisional": "有待核事实或估值缺口", "descriptive": "仅列事实，未启用正式考核",
              "partial_cycle": "考核期只覆盖部分存续时间", "outside_cycle": "与约定周期不一致",
              "missing_change_valuation": "切换时没有可靠估值", "changed": "考核约定已变更，分段列示"}
    def result(segment):
        note = labels.get(segment.get("coverage"))
        samples = segment.get("samples", {})
        detail = f"<p>{note}</p>" if note else ""
        if fixed := segment.get("fixed"):
            detail += (f'<p>约定从 {text(fixed["start_date"])} 起，至 {text(fixed["end_exclusive"])} 前。'
                       f'估值边界 {_instant(fixed.get("opening_at"))} 至 {_instant(fixed.get("ending_at"))}</p>')
        if samples.get("trades"):
            targets = samples["targets"]
            detail += (f'<p>可核目标 {targets["assessed"]}/{samples["trades"]} 笔 · 缺目标 {targets["missing_target"]} 笔'
                       f' · 未关联 {targets["unlinked"]} 笔 · 决策无效 {targets["invalid_decision"]} 笔'
                       f' · 关联待核 {targets["needs_review"]} 笔</p>')
        return detail + _check_table(segment["checks"])

    if not assessment.get("segments"):
        return result(assessment)
    return "".join(f'<h3>约定第 {part["revision"]} 版</h3><small>{_instant(part["start"])} 至 '
                   f'{_instant(part["end"])} · 净盈亏 {amount(part["profit"])} 元</small>{result(part)}'
                   for part in assessment["segments"])


def render(row):
    saved = row["snapshot"]
    assets = saved["assets"]
    metrics, daily = assets["period"], assets["daily"]
    status = "原稿 · 待复核或已有新稿" if row["stale"] else "已存原稿"
    state = {"complete": "完整", "partial": "部分可用", "unavailable": "不可用",
             "provisional": "待核", "stale": "待重算"}.get(assets["status"], "未知")
    cards = [("期间净盈亏 / 元", amount(metrics.get("profit"))),
             ("期间收益率", percent(metrics.get("return_rate"))),
             ("收盘最大回撤", percent((metrics.get("drawdown") or {}).get("maximum"))),
             ("累计净盈亏 / 元", amount(assets["since_start"].get("profit")))]
    tiles = "".join(f"<div><small>{label}</small><strong>{value}</strong></div>" for label, value in cards)
    table = "".join(f'<tr><td>{text(r["date"])}</td><td>{amount(r["ending_value"])}</td>'
                    f'<td>{amount(r["profit"])}</td><td>{percent(r["return_rate"])}</td></tr>' for r in daily)
    reason = " · ".join(text(r) for r in assets["reasons"] + saved["trust_flags"])
    counts = saved["research"]["totals"]
    tasks = "".join(f'<p>{text(task["owner"])} · {text(task["question"])}<br>'
                    f'<small>{text(task["condition"])}</small></p>' for task in saved["items"] if task["state"] == "open")
    tasks = f"<section><h2>下期跟进</h2>{tasks}</section>" if tasks else ""
    return f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<title>StratHive · 复盘 {row['id']}</title>
<style>
*{{box-sizing:border-box}}body{{background:#f2f5f3;color:#18332c;font:15px/1.6 system-ui,sans-serif;
font-variant-numeric:tabular-nums;margin:auto;padding:4vw;max-width:980px}}header,.line{{display:flex;
justify-content:space-between;gap:8px;flex-wrap:wrap}}header,small,.line{{color:#47665e;font-size:13px}}
section,article,details{{background:white;padding:20px;border:1px solid #dae4df;border-radius:12px;margin-top:16px}}
article{{display:grid;grid-template-columns:repeat(auto-fit,minmax(155px,1fr));gap:18px}}strong{{display:block;
font-size:23px}}h1{{font-size:30px;margin:24px 0 0}}h2{{font-size:17px;margin:0 0 10px}}p{{overflow-wrap:anywhere}}
svg,table{{width:100%}}td,th{{text-align:right;border-bottom:1px solid #edf1ef;padding:7px 0}}td:first-child,
th:first-child{{text-align:left}}.bar{{position:relative;width:47%}}i{{display:block;height:8px;position:absolute;
top:43%;border-radius:2px}}.gain{{background:#006954;left:50%}}.loss{{background:#b85230;right:50%}}
summary{{cursor:pointer}}@media print{{section,article{{break-inside:avoid}}}}</style>
<header><b>StratHive / 策略 #{row['strategy_id']}</b><span>复盘 #{row['id']} · {status}</span></header>
<h1>投资复盘</h1><div>估值区间 {_instant(assets.get("opening_at"))} 至 {_instant(assets.get("ending_at"))} 北京时间</div>
<small>覆盖情况 · {state}　{reason}</small><article>{tiles}</article>
<section><h2>收盘净值</h2>{_chart(daily)}</section>
<section><h2>证券贡献 / 元</h2><table>{_contributions(assets["positions"])}</table>
<small>独立现金净额 {amount(saved["attribution"]["independent_cash"])} 元</small></section>
<section><h2>分项考核</h2>{_checks(saved)}</section>
<section><h2>决策与执行</h2>首次处置 {counts['first_decisions']} 次 · 实成 {saved['execution']['trade_count']} 笔
 · 指令偏离 {len(saved['execution']['deviations'])} 笔 · 决策超量 {counts['decision_overruns']} 次
 · 缺证 {counts['missing_evidence']} 项 · 到期未核验 {counts['due']} 项
 · 完成待复核 {len(saved["execution"].get("completion_needs_review", []))} 笔
 · 未纳入事前验证样本 {counts.get("unscored_hypotheses", 0)} 项
<p>{text(row['content'].get('conclusion') or row['content'].get('observation') or '')}</p></section>
{tasks}<details><summary>每日明细</summary><table><tr><th>交易日</th><th>期末资产</th><th>净盈亏</th>
<th>收益率</th></tr>{table}</table></details>
<p><small>资料截止 {_instant(saved["known_at"])} 北京时间 · 静态存档，复核状态截至导出时</small></p></html>"""


def _table(columns, records):
    titles = "".join(f"<th>{text(c)}</th>" for c in columns)
    body = "".join("<tr>" + "".join(f"<td>{text(c)}</td>" for c in row) + "</tr>" for row in records)
    if not body:
        return "<p>无可列示样本</p>"
    return f"<div><table><thead><tr>{titles}</tr></thead><tbody>{body}</tbody></table></div>"


def render_supplement(report):
    """Standalone private appendix, never stitched onto a signed or scheduled report."""
    extra = report["supplement"]
    orders, proof = extra["orders"], extra["evidence"]
    materials, costs = extra["materials"], extra["costs"]
    methods = extra["methods"]
    versions = {r["version_id"]: f'第 {r["number"]} 版 {r["method_label"] or ""}' for r in methods["versions"]}
    status = dict(pending="待执行", executing="执行中", expired="过期", cancelled="撤销",
                  completed="完成", rejected="拒绝", suspended="暂停")
    progress = dict(within_target="区间内", partial="部分", none="无成交", overfilled="超量")
    def sample(r):
        return f'{r["count"]}/{r["total"]}' if r["total"] else "不适用"
    refs = extra["reference"]
    comparison = ""
    if refs:
        source = refs["points"][0]["spec"] if refs["points"] else {}
        comparison = (f'<p>事后参照 {text(source.get("code"))} · {text(source.get("source"))} · '
                      f'收益 {percent(refs["return_rate"])} · 超额 {text(refs["excess_pp"])} 个百分点</p>')
    parts = [
        ("指令与实际成交", ("编号", "证券", "来源", "终态", "数量", "区间", "本期", "累计", "最低缺口", "原因"),
         ((r["instruction_id"], r["symbol"], "新建" if r["created"] else "承接" if r["carry_in"] else "往期",
           status[r["status"]], progress[r["progress"]], f'{r["quantity_min"]}–{r["quantity_max"]}',
           r["window_quantity"], r["filled_quantity"], r["minimum_shortfall"], r["reason"]) for r in orders["items"])),
        ("方法分段", ("方法", "起点", "终点", "交易日", "净收益", "未归属原因"),
         ((versions.get(r["version_id"]), _instant(r["start"]), _instant(r["end"]), r["days"], r["profit"], r["reason"])
          for r in methods["segments"])),
        ("原仓不动情景 / 元", ("证券", "期初数量", "实际贡献", "原仓不动", "操作差额", "期末账面浮盈亏", "限制"),
         ((r["symbol"], r["opening_quantity"], r["actual"], r["static"], r["trading_effect"], r["floating_profit"],
           r["unavailable"]) for r in extra["holdings"]["items"])),
        ("成交费用及报送时延", ("成交", "证券", "费用", "来源", "成交时间", "接收时延 / 秒", "入账时延 / 秒"),
         ((r["trade_id"], r["symbol"], r["total"], {"actual":"实付","estimated":"估算","mixed":"混合"}[r["source"]],
           _instant(r["effective_at"]), r["receipt_seconds"], r["booking_seconds"]) for r in costs["items"])),
        ("相对决策参考价 · 正值为不利", ("决定", "修订", "证券", "本期成交量", "参考价", "成交均价", "偏离 / 基点"),
         ((r["decision_id"], r["revision"], r["symbol"], r["window_quantity"], r["reference"]["value"],
           r["vwap"], r["adverse_bps"]) for r in costs["prices"]["items"])),
        ("补充材料", ("活动", "类别", "发生时间", "接收时间", "摘要"),
         ((r["id"], r["kind"], _instant(r["occurred_at"]), _instant(r["received_at"]), r["summary"])
          for r in materials["activities"]))]
    sections = "".join(f"<section><h2>{title}</h2>{_table(columns, records)}</section>"
                       for title, columns, records in parts)
    return f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<title>StratHive · 私有复盘附录</title><style>
body{{margin:auto;max-width:1080px;padding:4vw;font:15px/1.65 system-ui;color:#17372e;background:#f3f6f4}}
section{{padding:20px;background:white;border:1px solid #dce6e0;border-radius:12px;margin:16px 0}}
h2{{font-size:18px;margin:0}}div{{overflow:auto}}table{{width:100%;font-variant-numeric:tabular-nums}}
td,th{{border-bottom:1px solid #e6efeb;text-align:right;white-space:nowrap;padding:8px}}
td:last-child{{white-space:normal;min-width:6em;overflow-wrap:anywhere}}th,small{{color:#47665e}}
@media print{{div{{overflow:visible}}table{{font-size:10px}}td,th{{padding:2px;white-space:normal}}}}</style>
<b>StratHive · 策略 #{report["strategy_id"]} · 私有材料 · 未存档</b>
<h1>复盘附录{' · 待核' if extra["blocked"] else ''}</h1>
<p>资产截止 {_instant(materials["asset_cutoff"])} · 材料截止 {_instant(materials["materials_until"])} 北京时间</p>
<section><h2>决定与证据覆盖</h2>新发指令首版关联 {sample(orders["first_decision"])}
<p>成交有指令 {sample(proof["instruction"])} · 有决定 {sample(proof["linked"])} · 事前有效 {sample(proof["prior"])}
 · 可核目标 {sample(proof["measurable"])} · 独立决定 {proof["distinct_decisions"]} 项</p>
费用实付 {costs["actual"]} 元 · 规则估算 {costs["estimated"]} 元 · 参考价未知 {len(costs["prices"]["unknown_trade_ids"])} 笔
{comparison}</section>{sections}
<small>情景差额不计入收益。空白或横线表示证据不足或不适用。资料已知时间 {_instant(report["known_at"])}
 · 基础报告签名 {text(report["signature"])}</small></html>"""
