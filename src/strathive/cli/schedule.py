"""Register, enable, disable and inspect StratHive timers on this machine."""

import subprocess

import typer

from strathive.core.rules import LedgerError, require

TASK_HELP = "任务名：security-sync、history-snapshot、history-daily 等，或 all。"


def install(root, output):
    schedule = typer.Typer(help="管理本机定时任务；不依赖 MCP 服务。", no_args_is_help=True)
    root.add_typer(schedule, name="schedule")

    def selected(name):
        from strathive.schedule import tasks
        known = tasks()
        if name == "all":
            return list(known.values())
        require(name in known, f"unknown task; choose one of: {', '.join(known)} or all")
        return [known[name]]

    def guarded(action):
        try:
            return action()
        except (OSError, subprocess.SubprocessError) as exc:
            raise LedgerError("schedule_unavailable", "无法操作 systemd 用户定时器，请检查用户会话后重试。") from exc

    def each(action, units):
        guarded(lambda: [action(unit) for unit in units])

    @schedule.command("register", help="安装或更新任务定义，保留现有启停状态。")
    def register(task: str = typer.Argument(..., help=TASK_HELP)):
        from strathive.schedule import status, systemctl, write_units
        units = selected(task)
        each(write_units, units)
        guarded(lambda: systemctl("daemon-reload"))
        output(guarded(lambda: [status(unit) for unit in units]))

    @schedule.command("enable", help="启用定时触发。")
    def enable(task: str = typer.Argument(..., help=TASK_HELP)):
        from strathive.schedule import registered, status, systemctl
        units = selected(task)
        missing = [unit for unit in units if not registered(unit)]
        require(not missing, f"register first: {', '.join(missing)}", "not_found")
        each(lambda unit: systemctl("enable", "--now", f"{unit}.timer"), units)
        output(guarded(lambda: [status(unit) for unit in units]))

    @schedule.command("disable", help="停止后续触发并保留排班；正在执行的同步会正常结束。")
    def disable(task: str = typer.Argument(..., help=TASK_HELP)):
        from strathive.schedule import registered, status, systemctl
        units = [unit for unit in selected(task) if registered(unit)]
        each(lambda unit: systemctl("disable", "--now", f"{unit}.timer"), units)
        output(guarded(lambda: [status(unit) for unit in selected(task)]))

    @schedule.command("status", help="显示定时器状态、下次触发时间和作业状态。")
    def status_command(task: str = typer.Argument("all", help=TASK_HELP)):
        from strathive.schedule import status
        output(guarded(lambda: [status(unit) for unit in selected(task)]))
