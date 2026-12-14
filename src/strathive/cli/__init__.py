"""Service-machine administration CLI with a machine-readable envelope; business work goes through MCP."""

import csv
import json
import sqlite3
import sys
from pathlib import Path
from typing import Annotated

import click
import typer
from alembic.util import CommandError
from sqlalchemy.exc import SQLAlchemyError

from strathive import settings
from strathive.adapters.files import catalog_file
from strathive.bootstrap import build
from strathive.core.rules import LedgerError, require
from strathive.sources.sync import SOURCE_NAMES, synchronize

app = typer.Typer(help="策略蜂巢服务机管理：账本维护、数据源、历史组件、定时任务与 MCP 服务。业务操作经 MCP 完成。",
                  no_args_is_help=True, add_completion=False)
GROUP_HELP = {
    "db": "初始化、备份和恢复账本。",
    "security": "查询、导入或同步证券目录。",
}
File = Annotated[Path, typer.Option("--file", "-f", help="输入文件路径。")]

groups = {}
for group_name, help_text in GROUP_HELP.items():
    groups[group_name] = typer.Typer(no_args_is_help=True, help=help_text)
    app.add_typer(groups[group_name], name=group_name)


class Session:
    def __init__(self, db):
        self.db = db
        self._built = None

    @property
    def ledger(self):
        if self._built is None:
            self._built = build(self.db)
        return self._built[0]

    @property
    def store(self):
        if self._built is None:
            self._built = build(self.db)
        return self._built[1]


def output(value):
    typer.echo(json.dumps({"ok": True, "data": value}, ensure_ascii=False))


@app.callback()
def root(ctx: typer.Context, db: Path | None = typer.Option(None, help="指定本地账本文件。"),
         json_output: bool = typer.Option(False, "--json", hidden=True)):
    ctx.obj = Session(db)


@app.command("setup", help="选择账本、配置数据源、可选组件和每日同步。")
def setup(ctx: typer.Context):
    from strathive.remote.runtime import current
    from .setup import run

    record = current()
    require(record is None, f"StratHive MCP 服务（进程 {record and record['pid']}）正在运行；先停止服务再运行向导。",
            "service_running")

    run(ctx.obj.store.catalog)


@groups["db"].command("init", help="初始化单策略账本。")
def init(ctx: typer.Context):
    from strathive.remote.runtime import refuse_maintenance

    refuse_maintenance(ctx.obj.store.path, "初始化或升级")
    output(ctx.obj.store.initialize())


@groups["db"].command("convert-strategies", help="离线核对并转换 0007 账本，目标必须是新文件。")
def convert_strategies(source: Annotated[Path, typer.Option("--source")],
                       target: Annotated[Path, typer.Option("--target")], dry_run: bool = False):
    from strathive.adapters.convert import convert
    from strathive.remote.runtime import refuse_maintenance

    refuse_maintenance(source, "转换策略账本")
    output(convert(source, target, dry_run=dry_run))


@groups["db"].command("resolve-delivery", help="核实旧版未决推送后，选择重新发送或跳过。")
def resolve_delivery(ctx: typer.Context, delivery_id: int, action: str):
    from strathive.core.strategies import utc_now
    require(action in {"retry", "skip"}, "choose retry or skip")
    with ctx.obj.store.transaction(write=True) as tx:
        row = tx.get("notification_delivery", delivery_id)
        require(row["status"] == "legacy_pending", "delivery is not awaiting migration review")
        result = tx.update("notification_delivery", delivery_id,
                           status="pending" if action == "retry" else "skipped", updated_at=utc_now().isoformat())
    output(result)


@groups["db"].command("backup", help="备份账本到新文件。")
def backup(ctx: typer.Context, destination: Annotated[Path, typer.Option("--file", "-f", help="备份文件路径。")]):
    output(ctx.obj.store.backup(destination))


@groups["db"].command("restore", help="从备份恢复到新账本。")
def restore(ctx: typer.Context, file: File):
    output(ctx.obj.store.restore(file))


@groups["security"].command("lookup", help="按代码或准确名称查找证券。")
def security(ctx: typer.Context, query: str):
    output(ctx.obj.ledger.instrument(query))


@groups["security"].command("import", help="导入证券目录 CSV。")
def import_security(ctx: typer.Context, file: File):
    catalog = ctx.obj.store.catalog
    with catalog.refresh_lock():
        output(catalog.update(catalog_file(file)))


@groups["security"].command("sync", help="从已配置的来源刷新独立证券目录。")
def sync_security(ctx: typer.Context, if_stale: bool = typer.Option(False, help="当天已成功时跳过。")):
    catalog = ctx.obj.store.catalog
    with catalog.refresh_lock():
        output(synchronize(catalog, settings.settings(), if_stale=if_stale))


@groups["security"].command("sync-status", help="查询当前来源的最近一次尝试和成功记录。")
def security_status(ctx: typer.Context):
    values = settings.settings()
    source = (values.get("selection", {}).get("reference") or [values.get("source")])[0]
    require(source in SOURCE_NAMES, "请先运行 strathive setup 配置数据源。", "source_not_configured")
    output(ctx.obj.store.catalog.status(source))


from .market import install
install(app, output)

from .remote import install as install_remote
install_remote(app, output)

from .schedule import install as install_schedule
install_schedule(app, output)


def retired_tool(args):
    """The MCP tool that replaced a retired business command named in args, if any."""
    from strathive.remote.coverage import RETIRED
    words = [token for token in args if not token.startswith("-")]
    for size in (3, 2, 1):
        for start in range(len(words) - size + 1):
            tool = RETIRED.get(" ".join(words[start:start + size]))
            if tool:
                return tool
    return None


def main():
    args = sys.argv[1:]
    # Machine mode applies to the full invocation, including parser errors.
    options_end = args.index("--") if "--" in args else len(args)
    if "--json" in args[:options_end]:
        args = ["--json", *(item for item in args[:options_end] if item != "--json"), *args[options_end:]]
    try:
        return app(args=args, standalone_mode=False) or 0
    except click.Abort:
        code, message, status = "cancelled", "操作已取消。", 1
    except click.ClickException as exc:
        code, message, status = "invalid_input", exc.format_message(), exc.exit_code
        tool = retired_tool(args) if isinstance(exc, click.UsageError) else None
        if tool:
            message = f"业务命令已移除，请通过 StratHive 业务 MCP 工具 {tool} 完成。{message}"
    except LedgerError as exc:
        code, message = exc.code, str(exc)
        status = {"invalid_input": 2, "not_found": 3, "busy": 4, "ledger_conflict": 5, "request_conflict": 6, "revision_conflict": 7}.get(code, 1)
    except (ValueError, TypeError, KeyError, OverflowError, csv.Error, FileNotFoundError) as exc:
        code, message, status = "invalid_input", str(exc), 2
    except (OSError, SQLAlchemyError, sqlite3.DatabaseError, CommandError) as exc:
        code, message, status = "storage_error", str(exc), 1
    typer.echo(json.dumps({"ok": False, "error": {"code": code, "message": message}}, ensure_ascii=False))
    return status
