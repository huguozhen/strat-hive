"""安装当前用户的证券目录刷新任务。"""

import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

from platformdirs import user_config_path

TASK = "strathive-security-sync"
RESOURCES = Path(__file__).with_name("resources")
XDG = ("XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME")
HISTORY_TASKS = ('snapshot', 'daily', 'review', 'minute', 'factors', 'indices', 'retry', 'preopen', 'maintain')


def history_options(**values):
    from strathive import settings
    from strathive.core.rules import require
    defaults = dict(snapshot_at='15:35', daily_at='17:40', review_at='17:50', minute_at='18:15',
                    factors_at='18:10', indices_at='18:40', retry_at='20:00', preopen_at='08:45', maintain_at='04:00',
                    timeout_hours=24, max_batches=500, retain_days=7)
    result = {**defaults, **settings.settings().get('history', {}).get('schedule', {}),
              **{k: v for k, v in values.items() if v is not None}}
    for name in HISTORY_TASKS:
        require(bool(re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', result[f'{name}_at'])), '排班时间须为北京时间 HH:MM。')
    for name in ('timeout_hours', 'max_batches', 'retain_days'):
        require(type(result[name]) is int and result[name] > 0, f'{name} 须为正整数。')
    return result


def command():
    if Path(sys.base_prefix) == Path("/opt/strathive/python"):
        return ["/usr/bin/strathive"]
    return [sys.executable, "-I", "-m", "strathive"]


def systemd_quote(value, *, command_arg=False):
    value = value.replace("%", "%%")
    if command_arg:
        value = value.replace("$", "$$")
    return json.dumps(value, ensure_ascii=False)


def tasks():
    """Every timer StratHive installs, by its short name for `strathive schedule`."""
    return {"security-sync": TASK, **{f"history-{name}": f"strathive-history-{name}" for name in HISTORY_TASKS}}


def unit_directory():
    return user_config_path("systemd") / "user"


def write_units(task, options=None):
    """Install or update a task's service and timer definitions; does not change whether it is enabled."""
    if task.startswith('strathive-history-'):
        options = history_options(**(options or {}))
    directory = unit_directory()
    directory.mkdir(parents=True, exist_ok=True)
    for extension in ("service", "timer"):
        filename = f"{task}.{extension}"
        content = (RESOURCES / filename).read_text(encoding="utf-8")
        if options is not None:
            name = task.removeprefix('strathive-history-')
            content = (content.replace('@AT@', options[f'{name}_at'])
                       .replace('@TIMEOUT@', str(options['timeout_hours'] * 3600))
                       .replace('@MAX_BATCHES@', str(options['max_batches']))
                       .replace('@RETAIN_DAYS@', str(options['retain_days'])))
        if extension == "service":
            content = content.replace("@COMMAND@", " ".join(systemd_quote(arg, command_arg=True) for arg in command()))
            for name in XDG:
                if name in os.environ:
                    content += f"Environment={systemd_quote(f'{name}={os.environ[name]}')}\n"
        (directory / filename).write_text(content, encoding="utf-8")


def systemctl(*args, timeout=15):
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, check=True, timeout=timeout)


def enable(task=TASK, *, options=None):
    try:
        write_units(task, options)
        systemctl("daemon-reload")
        systemctl("enable", "--now", f"{task}.timer")
    except (OSError, subprocess.SubprocessError):
        return False
    return True


def registered(task):
    return all((unit_directory() / f"{task}.{ext}").exists() for ext in ("service", "timer"))


def status(task):
    """Timer and job state as systemd reports them; works whether or not the MCP service runs."""
    result = {"task": task, "registered": registered(task)}
    if not result["registered"]:
        return result
    fields = "UnitFileState,ActiveState,NextElapseUSecRealtime,LastTriggerUSec"
    timer = dict(line.split("=", 1) for line in
                 systemctl("show", f"{task}.timer", "-p", fields).stdout.splitlines() if "=" in line)
    job = dict(line.split("=", 1) for line in
               systemctl("show", f"{task}.service", "-p", "ActiveState,Result,ExecMainExitTimestamp").stdout.splitlines()
               if "=" in line)
    result.update(enabled=timer.get("UnitFileState") == "enabled", timer_state=timer.get("ActiveState"),
                  next_run=timer.get("NextElapseUSecRealtime") or None, last_trigger=timer.get("LastTriggerUSec") or None,
                  job_state=job.get("ActiveState"), last_result=job.get("Result"),
                  last_finished=job.get("ExecMainExitTimestamp") or None)
    return result


SERVICE = "strathive-remote"


def write_service(ledger, arguments):
    """Install or update the MCP service unit; keeps whether it is enabled."""
    directory = unit_directory()
    directory.mkdir(parents=True, exist_ok=True)
    content = (RESOURCES / f"{SERVICE}.service").read_text(encoding="utf-8")
    content = (content.replace("@COMMAND@", " ".join(systemd_quote(arg, command_arg=True) for arg in command()))
               .replace("@LEDGER@", systemd_quote(str(ledger), command_arg=True))
               .replace("@ARGS@", " ".join(systemd_quote(arg, command_arg=True) for arg in arguments)))
    for name in XDG:
        if name in os.environ:
            content = content.replace("[Install]", f"Environment={systemd_quote(f'{name}={os.environ[name]}')}\n\n[Install]")
    (directory / f"{SERVICE}.service").write_text(content, encoding="utf-8")
    systemctl("daemon-reload")


def service_status():
    unit = unit_directory() / f"{SERVICE}.service"
    result = {"unit": SERVICE, "registered": unit.exists()}
    if not result["registered"]:
        return result
    state = dict(line.split("=", 1) for line in systemctl(
        "show", f"{SERVICE}.service", "-p", "UnitFileState,ActiveState,SubState,MainPID,NRestarts,Result"
    ).stdout.splitlines() if "=" in line)
    result.update(enabled=state.get("UnitFileState") == "enabled", active_state=state.get("ActiveState"),
                  sub_state=state.get("SubState"), main_pid=int(state.get("MainPID") or 0) or None,
                  restarts=int(state.get("NRestarts") or 0), last_result=state.get("Result"))
    return result


def cron_command():
    variables = [f"{key}={shlex.quote(os.environ[key])}" for key in XDG if key in os.environ]
    invocation = shlex.join([*command(), "security", "sync", "--if-stale"])
    # Ubuntu cron 在系统时区触发，使用 UTC 时可直接采用此时刻。
    return " ".join(["15 1 * * *", *variables, invocation]).replace("%", "\\%")


def disable_history():
    """Stop only our history units before removing an optional environment."""
    from strathive.core.rules import LedgerError
    directory = user_config_path("systemd") / "user"
    tasks = [f"strathive-history-{name}" for name in HISTORY_TASKS]
    existing = [task for task in tasks if any((directory / f"{task}.{ext}").exists() for ext in ("service", "timer"))]
    if not existing:
        return
    try:
        timers = [f"{task}.timer" for task in existing]
        services = [f"{task}.service" for task in existing]
        for arguments in (["disable", "--now", *timers], ["stop", *services]):
            subprocess.run(["systemctl", "--user", *arguments], capture_output=True, check=True, timeout=30)
        for task in existing:
            for extension in ("service", "timer"):
                (directory / f"{task}.{extension}").unlink(missing_ok=True)
        subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True, check=True, timeout=15)
    except (OSError, subprocess.SubprocessError) as exc:
        raise LedgerError("history_schedule_stop_failed", "无法停止历史任务，组件环境已保留；请检查 systemd 用户会话后重试。") from exc
