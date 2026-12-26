"""安装后的交互向导，选择账本、数据源与每日同步。"""

from importlib.metadata import version
from pathlib import Path

import click
import typer
from sqlalchemy.exc import SQLAlchemyError

from strathive import schedule, settings
from strathive.adapters.sqlite import SQLiteStore
from strathive.core.rules import LedgerError, require
from strathive.sources import sdk
from strathive.sources.sync import SOURCE_NAMES, request, synchronize

DEFAULT_HOST = "140.206.44.234"
DEFAULT_PORT = 8600
SKILL_NAME = "strathive"
SKILL_REPO = "https://github.com/huguozhen/strat-hive"


def choose_ledger(catalog):
    default = settings.ledger_path()
    while True:
        choice = typer.prompt("账本  1 打开已有文件 / 2 新建", type=click.IntRange(1, 2),
                              default=1 if default.is_file() else 2)
        if choice == 1:
            path = Path(typer.prompt("已有账本文件", default=str(default))).expanduser()
        else:
            directory = Path(typer.prompt("新建账本的存储目录", default=str(settings.data_dir()))).expanduser()
            path = directory / "ledger.sqlite3"
            if path.is_file():
                if not typer.confirm(f"{path} 已存在，打开这个账本？", default=True):
                    continue
                choice = 1
        legacy = legacy_message(path) if choice == 1 else None
        if legacy:
            typer.echo(legacy, err=True)
            continue
        try:
            result = SQLiteStore(path, catalog).initialize(upgrade=False, existing=choice == 1)
        except (LedgerError, OSError, SQLAlchemyError) as exc:
            typer.echo(f"无法打开或创建账本。{exc}", err=True)
            continue
        typer.echo(f"账本文件  {result['path']}")
        if result.get("migration_backup"):
            typer.echo(f"升级前的备份  {result['migration_backup']}")
        typer.echo("账本保存账户、策略和成交等业务记录。请定期将账本备份到另一块磁盘或其他存储介质。")
        typer.echo("使用 strathive db backup --file <备份文件路径> 生成备份。")
        return result["path"]


def legacy_message(path):
    """Explain an old ledger instead of failing on its schema; the wizard never converts in place."""
    from strathive.adapters.inspect import inspect
    if not path.is_file():
        return None
    found = inspect(path)
    if found["format"] == "strategy":
        return None
    return (f"{path} 不是当前格式的账本（{found['format']}，版本 {found['revision']}）。{found['next_step']}"
            "向导不会改动这个文件。升级步骤见运维 Skill 的升级指南。")


def install_sdk():
    manual = None
    while True:
        try:
            typer.echo("正在准备银河 SDK，首次下载安装可能需要几分钟。")
            sdk.install(manual=manual)
            return True
        except LedgerError as exc:
            typer.echo(str(exc), err=True)
            typer.echo(f"可在 {sdk.RELEASE} 的 v1.0.0 下载两个指定的 wheel 到同一目录。")
            choice = typer.prompt("1 重试自动下载 / 2 使用已下载的文件 / 3 返回",
                                  type=click.IntRange(1, 3), default=2)
            if choice == 3:
                return False
            manual = Path(typer.prompt("wheel 所在目录")).expanduser() if choice == 2 else None


def galaxy_config(previous):
    typer.echo("请联系中国银河证券客户经理申请星耀数智账号和密码。")
    if not install_sdk():
        return None
    old = previous.get("connection") or {}
    host, port = old.get("host", DEFAULT_HOST), old.get("port", DEFAULT_PORT)
    while True:
        if old and typer.confirm("沿用已保存的银河账号和密码？", default=True):
            username, password = old["username"], old["password"]
        else:
            username = typer.prompt("银河账号")
            password = typer.prompt("银河密码", hide_input=True)
        old = None
        while True:
            connection = {"host": host, "port": port, "username": username, "password": password}
            try:
                typer.echo("正在验证银河连接和证券数据权限。")
                request("galaxy", "check", connection, python=sdk.sdk_python(), timeout=80)
                return {"source": "galaxy", "connection": connection}
            except LedgerError as exc:
                typer.echo(str(exc), err=True)
                if exc.code == "endpoint_unreachable" and typer.confirm("指定其他服务器地址？", default=True):
                    host = typer.prompt("服务器 IP 或主机名", default=host)
                    port = typer.prompt("服务器端口", default=port, type=click.IntRange(1, 65535))
                    continue
                if exc.code == "login_failed" and typer.confirm("重新输入银河账号和密码？", default=True):
                    break
                return None


def show_agent_setup():
    """运维 Skill 装在服务机的运维 Agent 上；策略 Agent 经 MCP 接入，Skill 与发行版版本匹配。"""
    tag = f"v{version('strathive')}"
    admin, strategy = f"{SKILL_NAME}-admin", f"{SKILL_NAME}-manager"
    typer.echo("\n将下面这段提示词复制给本机负责运维的 Agent（如 OpenClaw、Hermes、Codex 或 WorkBuddy）。\n")
    typer.echo(f"我已经安装并配置了 StratHive {tag}。请按你自己的 Skill 安装方式，将 {admin} 安装到本机。\n"
               f"请使用与当前版本匹配的目录 {SKILL_REPO}/tree/{tag}/skills/{admin}\n"
               f"如果 GitHub 目录暂时无法访问，请使用本机安装包附带的目录 /usr/share/strathive/skills/{admin}\n"
               "请保留完整目录结构，包括 SKILL.md 和 references。安装后确认你能发现这个 Skill，"
               "运行 `strathive --help` 验证命令可用，并告诉我如何调用它。")
    typer.echo("管家默认安装 strathive-assistant 和 strathive-admin，指令中台独立安装 strathive-instruction。"
               f"配置 OpenClaw 管家、指令中台和投资经理时，按 {admin} 的安装指南 references/install.md 操作。")
    typer.echo("\n策略 Agent 不需要 StratHive 命令，通过业务 MCP 服务读写账本和行情，可在本机或同一局域网的其他机器上。"
               "请让运维 Agent 启动服务并为策略 Agent 签发令牌，再为策略 Agent 安装 "
               f"{strategy} Skill：{SKILL_REPO}/tree/{tag}/skills/{strategy}"
               f"（本机备用目录 /usr/share/strathive/skills/{strategy}）。")


def offer_history():
    """Installing optional software never starts a market-wide backfill or timer."""
    from strathive.data.history.provider import History
    from strathive.data.history.component import install
    status = History().status()
    if status['installed']:
        typer.echo("历史组件已安装。可用 data history status 查看，或 data history uninstall 卸载；卸载保留历史数据。")
        return
    typer.echo("历史数据是可选组件，可随时用 strathive data history install 安装，或 uninstall 卸载。")
    if not typer.confirm("现在安装历史组件？（首次需联网下载约数百 MB，安装后约 0.8GB；不自动采集行情）", default=False):
        return
    try:
        result = install(progress=typer.echo)
        typer.echo(f"历史组件已安装，数据目录 {result['data_root']}。使用 data sync 按需同步行情。")
    except LedgerError as exc:
        typer.echo(f"历史组件安装未完成：{exc} 账本和原配置保持可用，可稍后重试。", err=True)


def unattended(catalog, ledger, *, new=False, source="keep", history=False):
    """Non-interactive selection for agents. Credentials are never accepted as arguments."""
    from strathive.adapters.inspect import inspect
    path = Path(ledger).expanduser().resolve()
    if not new:
        require(path.is_file(), f"ledger file does not exist: {path}", "not_found")
        found = inspect(path)
        require(found["format"] == "strategy", legacy_message(path), "migration_required")
    result = {"ledger": SQLiteStore(path, catalog).initialize(upgrade=False, existing=not new)}
    with catalog.refresh_lock():
        values = settings.settings()
        values["ledger"] = result["ledger"]["path"]
        settings.save(values)
        if source != "keep":
            config = {"source": "public"}
            if source == "galaxy":
                connection = (values.get("connection") or {})
                require(connection.get("username"), "银河账号需由用户在终端运行 strathive setup 输入。", "source_not_configured")
                config = {"source": "galaxy", "connection": connection}
            synced = synchronize(catalog, config)
            from strathive.data.service import configuration
            updated = configuration({**values, **config})
            updated["providers"][config["source"]] = {"connection": config.get("connection", {})}
            updated["selection"]["reference"] = [config["source"]]
            settings.save(updated)
            result["source"] = {"source": config["source"], "count": synced["count"]}
            result["daily_sync"] = bool(schedule.enable())
    if history:
        from strathive.data.history.component import install
        result["history"] = install(progress=lambda _: None)
    result["source_configured"] = settings.settings().get("source")
    return result


def run(catalog):
    """切换数据源前先完成整次同步，失败时保留原先的来源。"""
    configured = False
    with catalog.refresh_lock():
        values = settings.settings()
        values["ledger"] = choose_ledger(catalog)
        settings.save(values)
        while True:
            choice = typer.prompt("数据源  1 银河星耀数智（推荐，需账号） / 2 公开证券目录 / 3 退出",
                                  default=1 if values.get("source") != "public" else 2, type=click.IntRange(1, 3))
            if choice == 3:
                if not values.get("source"):
                    typer.echo("账本已选定。可稍后运行 strathive setup 配置数据源。")
                break
            config = galaxy_config(values) if choice == 1 else {"source": "public"}
            if config is None:
                continue
            try:
                typer.echo(f"正在同步{SOURCE_NAMES[config['source']]}。")
                result = synchronize(catalog, config)
            except LedgerError as exc:
                typer.echo(str(exc), err=True)
                continue
            from strathive.data.service import configuration
            updated = configuration({**values, **config})
            updated["providers"][config["source"]] = {"connection": config.get("connection", {})}
            updated["selection"]["reference"] = [config["source"]]
            settings.save(updated)
            typer.echo("行情可另行配置：strathive data configure；查看状态：strathive data status。")
            typer.echo(f"同步完成，共更新 {result['count']} 条证券记录。")
            if result["conflicts"]:
                typer.echo(f"保留了 {len(result['conflicts'])} 条品种冲突记录的原值。")
            configured = True
            break
    if configured and schedule.enable():
        typer.echo("已启用每日同步，北京时间 09:15 运行。")
    elif configured:
        typer.echo("当前无法启动 systemd 用户任务。重新登录后可运行 "
                   "systemctl --user enable --now strathive-security-sync.timer。", err=True)
        typer.echo("也可配置 cron。以下示例适用于系统时区为 UTC 的机器：", err=True)
        typer.echo(schedule.cron_command(), err=True)
    offer_history()
    show_agent_setup()
