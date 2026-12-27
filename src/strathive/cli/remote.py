"""Server-side management of the business MCP service, its systemd unit and agent tokens."""
import json
import os
from pathlib import Path
import subprocess

import typer

from strathive.application.assessment import PerformanceStage
from strathive.core.rules import LedgerError, require

Listen = typer.Option(..., "--listen", help="监听地址 IP:端口，可重复，如 127.0.0.1:8765 与 192.168.1.20:8765。")
AllowHost = typer.Option([], help="额外允许的 Host 头，如 hive.lan:8765。")
AllowNetwork = typer.Option([], help="只接受这些来源网段（本机回环始终允许），如 192.168.1.0/24，可重复。")
Stage = typer.Option(PerformanceStage.ARCHIVE, "--performance-stage", help="依次启用日档、期间复盘、授权投递、分项考核。")
NoLedger = typer.Option(False, "--no-ledger", help="只提供行情工具，不打开账本。")


def serve_arguments(listen, allow_host, allow_network, no_ledger=False):
    from strathive.remote.runtime import networks, parse_listen

    for value in listen:
        parse_listen(value)
    networks(allow_network)
    return ([arg for value in listen for arg in ("--listen", value)]
            + [arg for value in allow_host for arg in ("--allow-host", value)]
            + [arg for value in allow_network for arg in ("--allow-network", value)]
            + (["--no-ledger"] if no_ledger else []))


def write_token(path, token, *, replace):
    """Owner-only file; a new agent never overwrites an existing file, a rotation replaces it atomically."""
    path = Path(path).expanduser()
    require(path.parent.is_dir(), f"directory does not exist: {path.parent}", "not_found")
    require(replace or not path.exists(), f"token file already exists: {path}", "already_exists")
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        stream.write(token + "\n")
    os.replace(temporary, path)
    return str(path)


def install(root, output):
    remote = typer.Typer(help="运行业务 MCP 服务并管理 Agent 访问令牌。", no_args_is_help=True)
    agent = typer.Typer(help="签发、调整和撤销 Agent 授权。", no_args_is_help=True)
    service = typer.Typer(help="把 MCP 服务注册为 systemd 用户服务。", no_args_is_help=True)
    notify = typer.Typer(help="通过 webhook 将需要用户处理的指令事件推送给指令中台。", no_args_is_help=True)
    root.add_typer(remote, name="remote")
    remote.add_typer(agent, name="agent")
    remote.add_typer(service, name="service")
    remote.add_typer(notify, name="notify")

    @notify.command("add", help="添加或替换推送订阅。--secret-file 不存在时生成 whsec_ 密钥写入该文件（权限 600），"
                                "把同一密钥配置到接收方；服务运行中改动在下一轮生效。")
    def notify_add(name: str = typer.Argument(..., help="订阅名称。"),
                   agent_name: str = typer.Option(..., "--agent", help="接收推送的 Agent 名称，通常为指令中台。不会推送该 Agent 自己的操作，"
                                                                      "推送范围按它的授权过滤。"),
                   url: str = typer.Option(..., "--url", help="接收地址，只允许本机或内网，例如 http://127.0.0.1:8644/webhooks/strathive。"),
                   secret_file: Path = typer.Option(..., "--secret-file", help="签名密钥文件。"),
                   events: list[str] = typer.Option([], "--events", help="推送的事件名，可重复；默认推送需要用户处理的事件。"),
                   profile: str = typer.Option("standard-webhooks", "--profile", help="投递档位。")):
        from strathive.remote import access, notify as push

        config = access.load()
        # Check what can be checked before a new secret file is written, so a refused call leaves nothing behind.
        require(agent_name in config.get("agents", {}), f"unknown agent {agent_name}; grant it first", "not_found")
        push.check_url(url)
        created = not secret_file.exists()
        if created:
            write_token(secret_file, push.new_secret(), replace=False)
        secret = secret_file.read_text(encoding="utf-8").strip()
        result = push.add(config, name, agent=agent_name, url=url, secret=secret, events_=events, profile=profile)
        output({**result, "secret_file": str(secret_file), "secret_created": created})

    @notify.command("list", help="列出推送订阅，不显示密钥。")
    def notify_list():
        from strathive.remote import access, notify as push

        output([push.public(name, entry) for name, entry in sorted(push.subscriptions(access.load()).items())])

    @notify.command("remove", help="删除推送订阅。")
    def notify_remove(name: str = typer.Argument(...)):
        from strathive.remote import access, notify as push

        push.remove(access.load(), name)
        output({"name": name, "removed": True})

    @notify.command("test", help="向订阅发送一条签名的测试消息，用于核对接收方的签名和投递配置。")
    def notify_test(name: str = typer.Argument(...)):
        from strathive.remote import access, notify as push

        output(push.test(access.load(), name))

    @remote.command("serve", help="在给定地址提供 http://<地址>/mcp；同一进程服务全部地址，是账本唯一的业务写入者。")
    def serve(ctx: typer.Context, listen: list[str] = Listen, allow_host: list[str] = AllowHost,
              allow_network: list[str] = AllowNetwork, no_ledger: bool = NoLedger,
              performance_stage: PerformanceStage = Stage):
        from strathive.remote.server import serve as run

        serve_arguments(listen, allow_host, allow_network)
        require(no_ledger or ctx.obj.store.path.is_file(), "initialize the ledger with db init, or use --no-ledger",
                "not_initialized")
        ctx.obj.ledger.performance_stage = performance_stage
        run(ctx.obj.ledger, listen=listen, allowed_hosts=allow_host, networks=allow_network, ledger=not no_ledger)

    @remote.command("status", help="查看运行中服务的地址、Agent 调用、最近错误与行情会话；不显示令牌。")
    def status():
        import httpx
        from strathive.remote import runtime

        record = runtime.current()
        if record is None:
            output({"running": False})
            return
        public = {k: v for k, v in record.items() if k != "admin_secret"}
        host, port = runtime.parse_listen(record["listen"][0])
        base = f"http://[{host}]:{port}" if ":" in host else f"http://{host}:{port}"
        try:
            response = httpx.get(f"{base}/admin/status", timeout=5,
                                 headers={"X-StratHive-Admin": record["admin_secret"]})
            response.raise_for_status()
        except httpx.HTTPError as exc:
            output({"running": True, **public, "reachable": False, "error": type(exc).__name__})
            return
        output({"running": True, "reachable": True, **response.json()})

    @service.command("register", help="安装或更新服务单元，记录监听参数；保留原有的启用状态。")
    def register(ctx: typer.Context, listen: list[str] = Listen, allow_host: list[str] = AllowHost,
                 allow_network: list[str] = AllowNetwork, no_ledger: bool = NoLedger,
                 performance_stage: PerformanceStage = Stage):
        from strathive import schedule

        arguments = serve_arguments(listen, allow_host, allow_network, no_ledger)
        if not no_ledger and performance_stage != PerformanceStage.ARCHIVE:
            arguments.extend(["--performance-stage", performance_stage.value])
        require(no_ledger or ctx.obj.store.path.is_file(), "initialize the ledger with db init, or use --no-ledger",
                "not_initialized")
        _systemd(lambda: schedule.write_service(ctx.obj.store.path.resolve(), arguments))
        output(_systemd(schedule.service_status))

    @service.command("enable", help="启用并立即启动服务，登录后自动运行。")
    def enable():
        from strathive import schedule

        require(schedule.service_status()["registered"], "register the service first", "not_registered")
        _systemd(lambda: schedule.systemctl("enable", "--now", f"{schedule.SERVICE}.service", timeout=60))
        output(_systemd(schedule.service_status))

    @service.command("disable", help="停止服务并取消自动运行；进行中的调用先完成。")
    def disable():
        from strathive import schedule

        require(schedule.service_status()["registered"], "register the service first", "not_registered")
        _systemd(lambda: schedule.systemctl("disable", "--now", f"{schedule.SERVICE}.service", timeout=60))
        output(_systemd(schedule.service_status))

    @service.command("status", help="查看服务单元的注册、启用与运行状态。")
    def service_status():
        from strathive import schedule

        output(_systemd(schedule.service_status))

    @agent.command("grant", help="创建 Agent 或替换其授权；签发令牌（新 Agent 或 --rotate）时写入 --token-file，不在终端显示。")
    def grant(name: str = typer.Argument(..., help="Agent 名称，用于审计。"),
              grants: list[str] = typer.Option([], "--grant", help="授权组，可重复。"),
              role: list[str] = typer.Option([], "--role", help="可选的角色预设有 assistant（管家）、instruction（指令中台）、strategy（单策略投资经理）和 advisor（用户决策策略的投资助理）。"),
              account: list[int] = typer.Option([], "--account", help="写入范围内的账户 ID，可重复。业务查询共享。"),
              strategy: list[int] = typer.Option([], "--strategy", help="写入范围内的策略 ID，可重复。业务查询共享。"),
              all_objects: bool = typer.Option(False, help="写入范围覆盖本部署全部账户和策略。"),
              rotate: bool = typer.Option(False, help="签发新令牌，旧令牌立即失效。"),
              token_file: Path | None = typer.Option(None, help="写入新令牌的文件，权限 600。")):
        from strathive.remote import access

        config = access.load()
        issuing = rotate or config.get("agents", {}).get(name, {}).get("format_version") != 2
        require(not issuing or token_file is not None, "issuing a token needs --token-file PATH")
        written = {}
        deliver = (lambda token: written.update(token_file=write_token(token_file, token, replace=rotate))) \
            if issuing else None
        access.grant(config, name, grants, accounts=account, strategies=strategy, all_objects=all_objects,
                     rotate=rotate, roles=role,
                     deliver=deliver)
        output({"agent": name, **_public(config["agents"][name]), "token_issued": issuing, **written})

    @agent.command("list", help="列出 Agent 及授权，不显示令牌。")
    def listing():
        from strathive.remote import access

        output([{"agent": name, **_public(entry)} for name, entry in sorted(access.load().get("agents", {}).items())])

    @agent.command("revoke", help="撤销 Agent，其令牌立即失效。")
    def revoke(name: str = typer.Argument(...)):
        from strathive.remote import access

        access.revoke(access.load(), name)
        output({"agent": name, "revoked": True})

    @agent.command("migration-plan", help="只读：按 db convert-strategies 的报告，列出旧凭证的换发建议与推送订阅的处理方式。")
    def migration_plan(report: Path = typer.Option(..., help="保存的转换报告 JSON。")):
        from strathive.remote import access, migration

        output(migration.plan(access.load(), json.loads(report.read_text(encoding="utf-8"))))

    @agent.command("grants", help="列出授权组及其包含的业务工具。")
    def grants_help():
        from strathive.remote.access import GRANTS, ROLES, READ_TOOLS

        output({"shared_reads": sorted(READ_TOOLS), "grants": {name: sorted(tools) for name, tools in GRANTS.items()},
                "roles": {name: list(grants) for name, grants in ROLES.items()}})


def _systemd(call):
    try:
        return call()
    except (OSError, subprocess.SubprocessError) as exc:
        raise LedgerError("systemd_unavailable", f"systemd 用户会话不可用或命令失败：{type(exc).__name__}") from exc


def _public(entry):
    return {"strategies": [], **{key: entry[key] for key in ("grants", "accounts", "strategies", "all_objects")
                                 if key in entry}}
