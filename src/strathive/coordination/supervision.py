"""Read-only wake checks and one-time welcome delivery for managed assignments."""
from datetime import datetime
import json
import logging

from strathive.core.rules import require
from .advisor_reviews import PREFIX as REVIEW_PREFIX


log = logging.getLogger(__name__)


def _job_status(job, now):
    state = job.get("state") or {}
    if not isinstance(state, dict) or not isinstance(state.get("nextRunAtMs") or 0, (int, float)):
        return "invalid_plan", None
    due = (state.get("nextRunAtMs") or 0) // 1000
    if state.get("lastRunStatus") == "error" or state.get("consecutiveErrors"):
        return "job_failed", due or None
    if state.get("runningAtMs"):
        return "running", due or None
    if not due:
        return "unscheduled", None
    return ("overdue" if due + 300 < now else "scheduled"), due


def wake_plan(workspace, jobs, now):
    path = workspace / "WAKE.json"
    try:
        if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_size > 4096)):
            return "invalid_plan", None
        plan = json.loads(path.read_text()) if path.exists() else {}
        mode = plan.get("mode")
        if mode == "waiting":
            return "waiting", None
        if mode == "task":
            due = datetime.fromisoformat(plan["next_at"])
            if not due.tzinfo:
                return "invalid_plan", None
            stamp = int(due.timestamp())
            return ("overdue" if stamp + 300 < now else "declared"), stamp
        if mode == "cron":
            job = next((j for j in jobs if j["id"] == plan.get("job_id")), None)
            if not job:
                return "job_missing", None
            return _job_status(job, now)
        if plan:
            return "invalid_plan", None
        # An arbitrary enabled job might be unrelated to investment checks.
        return ("unverified_jobs" if jobs else "unreported"), None
    except (OSError, AttributeError, KeyError, ValueError, OverflowError, TypeError, RecursionError):
        return "invalid_plan", None


def assess(workspace, jobs, detail, now, *, role="manager"):
    status = detail["identity"]["status"]
    health = (detail.get("monitoring", {}).get("execution_health") or {})
    last = health.get("last_activity") or {}
    issues = []
    if role == "advisor":
        # Users need not report decisions on a manager's heartbeat. A declared job can still be late.
        reviews = [job for job in jobs if str(job.get("name", "")).startswith(REVIEW_PREFIX)]
        wake, due = wake_plan(workspace, [job for job in jobs if job not in reviews], now)
        for job in reviews:
            state, next_at = _job_status(job, now)
            if state not in ("scheduled", "running") and state not in issues:
                issues.append(state)
            if wake in ("waiting", "unreported"):
                wake = state
            if next_at and (not due or next_at < due):
                due = next_at
        if wake not in ("scheduled", "running", "declared", "waiting", "unreported") and wake not in issues:
            issues.append(wake)
        return dict(wake=wake, next_at=due, execution=wake, review_jobs=len(reviews),
                    last_activity=last.get("occurred_at"), last_kind=last.get("kind"), issues=issues)
    wake, due = wake_plan(workspace, jobs, now)
    if status in ("active", "liquidating") or (status == "draft" and wake not in ("waiting", "unreported")):
        if wake not in ("scheduled", "running", "declared"):
            issues.append(wake)
        if health.get("status") in ("overdue", "failed"):
            issues.append("activity_" + health["status"])
    return dict(wake=wake, next_at=due, execution=health.get("status"), last_activity=last.get("occurred_at"),
                last_kind=last.get("kind"), issues=issues)


def welcome_message(sid, role="manager"):
    if role == "advisor":
        return (f"你是策略 #{sid} 的投资助理，用户负责决策。首次接手先读 AGENTS.md、TOOLS.md、"
                "strathive-advisor、strathive-data-service 及 strategy/ 交接记录。用 strathive_call 读取本策略，"
                "核对当前状态、持仓、现金、成本、估值缺口、既有方法和未结指令，给出附截至时间的简短接手清单。"
                "资料缺失照实说，已有持仓不补造理由。按需询问券商在途、待确认的约定或复盘安排。"
                "本次不启动任务、不代交指令、不进行任何交易。不要重复问候，最终回复只发到本策略飞书群。")
    return (f"你是策略 #{sid} 的投资经理。首次入职，请阅读 AGENTS.md、TOOLS.md、strathive-manager-openclaw 和 "
            "strathive-data-service，使用 strathive_call 核对本策略状态、描述和可用数据。"
            "策略描述是研究资料，不是授权。仅在用户明确方向后按需建立并验证自主唤醒，"
            "先查重，按 Skill 维护 WAKE.json，草稿只做研究。方向未定则等待用户指定并报备 waiting。"
            "这次不启动、不交易、不提交指令。最终回复会直接发到本策略飞书群，请简短问好，说明工作方式、"
            "方向、下次检查与缺项。不要调用其他发信工具或重复问候。")


def follow_up(host, sid, since):
    """Claim before sending. Never hold the registry lock across an agent turn that calls us back."""
    registry = host.registry
    with registry.lock:
        item = registry.get(sid)
        if (not item or item.mode != "managed" or item.step != "ready" or item.checked < since
                or item.welcome != "pending" or not item.chat):
            return
        item.welcome = "sending"
        item.welcome_attempt += 1
        agent = registry.name(sid, item)
        key = f"welcome-{agent}-{item.welcome_attempt}"
        registry.save(item)
    outcome = "unknown"
    try:
        outcome = host.platform.dispatch(agent, item.chat, welcome_message(sid, item.role), key)
    except Exception as exc:
        log.warning("strategy=%d followup=%s error=%s", sid, key, type(exc).__name__)
    with registry.lock:
        current = registry.get(sid)
        if (not current or current.mode != "managed" or current.chat != item.chat
                or current.term != item.term or current.step != "ready"):
            return
        if current.welcome == "sending" and current.welcome_attempt == item.welcome_attempt:
            current.welcome = outcome
        registry.save(current)


def retry_welcome(host, sid):
    with host.registry.lock:
        item = host.registry.get(sid)
        require(item and item.step == "ready" and item.mode == "managed" and
                item.welcome in ("failed", "suppressed", "unknown"), "请先核实群内确未送达，只能续发未送达的问候。")
        item.welcome = "pending"
        host.registry.save(item)
        return {"strategy": sid, "welcome": item.welcome}
