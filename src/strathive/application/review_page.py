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
    labels = {"min_return": "最低收益率", "min_excess_pp": "最低超额 / 百分点",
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
    labels = {"provisional": "有待核事实或估值缺口", "descriptive": "仅列事实，未启用正式考核",
              "partial_cycle": "考核期只覆盖部分存续时间", "outside_cycle": "与约定周期不一致",
              "missing_change_valuation": "切换时没有可靠估值", "changed": "考核约定已变更，分段列示"}
    def result(segment):
        note = labels.get(segment.get("coverage"))
        samples = segment.get("samples", {})
        detail = f"<p>{note}</p>" if note else ""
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
