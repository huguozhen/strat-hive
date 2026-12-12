"""Server-side management of the business MCP service and its agent tokens."""

import typer

from strathive.core.rules import require


def install(root, output):
    remote = typer.Typer(help="运行内网业务 MCP 服务并管理 Agent 访问令牌。", no_args_is_help=True)
    agent = typer.Typer(help="签发、调整和撤销 Agent 授权。", no_args_is_help=True)
    root.add_typer(remote, name="remote")
    remote.add_typer(agent, name="agent")

    @remote.command("serve", help="在指定内网地址提供 http://<host>:<port>/mcp。")
    def serve(ctx: typer.Context, host: str = typer.Option(..., help="绑定的内网 IP。"),
              port: int = typer.Option(8765, help="监听端口。"),
              allow_host: list[str] = typer.Option([], help="额外允许的 Host 头，如 hive.lan:8765。")):
        from strathive.remote.server import serve as run

        require(0 < port < 65536, "port must be 1-65535")
        require(ctx.obj.store.path.is_file(), "initialize the ledger with db init", "not_initialized")
        run(ctx.obj.ledger, host=host, port=port, allowed_hosts=allow_host)

    @agent.command("grant", help="创建 Agent 或替换其授权；首次创建或 --rotate 时输出一次令牌。")
    def grant(name: str = typer.Argument(..., help="Agent 名称，用于审计。"),
              grants: list[str] = typer.Option(..., "--grant", help="授权组，可重复。"),
              run: list[int] = typer.Option([], "--run", help="可访问的实践 ID，可重复。"),
              account: list[int] = typer.Option([], "--account", help="可访问的账户 ID，可重复。"),
              all_objects: bool = typer.Option(False, help="授权本部署全部账户和实践。"),
              rotate: bool = typer.Option(False, help="签发新令牌，旧令牌立即失效。")):
        from strathive.remote import access

        config = access.load()
        token = access.grant(config, name, grants, runs=run, accounts=account, all_objects=all_objects, rotate=rotate)
        output({"agent": name, **_public(config["agents"][name]), "token": token})

    @agent.command("list", help="列出 Agent 及授权，不显示令牌。")
    def listing():
        from strathive.remote import access

        output([{"agent": name, **_public(entry)} for name, entry in sorted(access.load().get("agents", {}).items())])

    @agent.command("revoke", help="撤销 Agent，其令牌立即失效。")
    def revoke(name: str = typer.Argument(...)):
        from strathive.remote import access

        access.revoke(access.load(), name)
        output({"agent": name, "revoked": True})

    @agent.command("grants", help="列出授权组及其包含的业务工具。")
    def grants_help():
        from strathive.remote.access import GRANTS

        output({name: sorted(tools) for name, tools in GRANTS.items()})


def _public(entry):
    return {key: entry[key] for key in ("grants", "runs", "accounts", "all_objects")}
