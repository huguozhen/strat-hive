"""Read-only reports for manager groups. Only Bridge supplies the card structure."""
from strathive.core.events import local
from strathive.core.rules import require, timestamp

from .cards import text

LIMITS = {"conclusion": 300, "next": 300, "evidence": 1500, "risks": 1000}


def validate(event, role):
    require(role == "manager", "manager research reports only", "forbidden")
    require(event["purpose"] == "research" and "wake" not in event, "report requires research without wake")
    notify = event["notify"]
    require(notify.keys() == {"report"} and isinstance(notify["report"], dict)
            and notify["report"].keys() == LIMITS.keys(), "invalid research report fields")
    report = notify["report"]
    for key, limit in LIMITS.items():
        value = report[key]
        require(isinstance(value, str) and value.strip() and len(value) <= limit,
                f"expected nonempty {key} text, at most {limit} characters")
    return report


def _panel(title, content):
    return dict(
        tag="collapsible_panel", expanded=False,
        header=dict(title=text(title), icon=dict(tag="standard_icon", token="down-small-ccm_outlined")),
        elements=[dict(tag="div", text=text(content))],
    )


def render(sid, event, role):
    report = validate(event, role)
    at = local(timestamp(event["observed_at"]))
    return {
        "schema": "2.0",
        "config": dict(enable_forward=False, summary=dict(content=f"投资经理 · {at} 研究报告")),
        "header": dict(template="blue", title=text(f"策略 #{sid} · 投资经理研究报告"),
                       subtitle=text(f"截至北京时间 {at} · 非交易指令")),
        "body": dict(vertical_spacing="12px", elements=[
            dict(tag="div", text=dict(text(report["conclusion"]), text_size="heading")),
            dict(tag="div", text=text("下一步　" + report["next"])),
            _panel("判断依据与来源", report["evidence"]),
            _panel("风险与反证", report["risks"]),
            dict(tag="div", text=dict(text("事件号 " + event["event_id"]), text_size="notation")),
        ]),
    }
