"""Run a research script with the current managed workspace's Remote identity."""
import hmac
import json
import os
from pathlib import Path
import shlex
import signal
import sqlite3
import subprocess
import sys
from urllib.parse import urlsplit

from strathive.core.rules import LedgerError, require
from strathive.remote import access
from .hosting import Registry


BEGIN, END = "<!-- strathive:tools -->", "<!-- /strathive:tools -->"


def remote_url(mcp):
    url = urlsplit(mcp)
    require(url.scheme == "http" and url.hostname == "127.0.0.1" and url.path == "/mcp"
            and url.username is None and url.password is None and not url.query and not url.fragment,
            "coordinator requires a loopback MCP endpoint")
    return "http://127.0.0.1" + (f":{url.port}" if url.port is not None else "")


def token_for(config, path, agent, sid, role="manager"):
    require(path.is_file() and not path.is_symlink(), "missing token; rotate explicitly", "missing_credential")
    require(not path.stat().st_mode & 0o077, "keep manager token private (0600)", "credential_permissions")
    token = path.read_text().strip()
    found = access.authenticate(config, token)
    require(role in ("manager", "advisor") and found and found.name == agent
            and found.strategies == {sid} and not found.accounts and not found.all_objects
            and found.grants == set(access.ROLES["advisor" if role == "advisor" else "strategy"]),
            "credential mismatch", "credential_mismatch")
    return token


def instructions(cfg, root, owner, agent):
    command = shlex.join([sys.executable, "-I", "-m", __name__,
                          str(cfg.get("config_path", root / "config.json")), agent])
    return (
        "## StratHive 数据与协作\n\n"
        f"本机 Remote 根地址为 `{remote_url(cfg['mcp'])}`。在本工作区根目录运行自己的研究脚本，例如\n\n"
        f"```sh\n{command} research.py\n```\n\n"
        "启动工具按当前工作区校验托管登记，每次读取本策略角色的独立凭证，仅向脚本进程注入 "
        "`STRATHIVE_URL` 和 `STRATHIVE_TOKEN`。按 strathive-data-service 用 "
        "`Authorization: Bearer <STRATHIVE_TOKEN>` 请求上述地址，禁用代理和重定向。"
        "用 `GET /api/v2/tools` 查工具，独立 Data 用 `POST /data/v1/products` 传 `{}` 查产品。"
        "不打印、保存或转发令牌，不运行不可信代码。账本只用 strathive_call。\n\n"
        "盯盘脚本改用下列命令启动，凭证只限本策略的查询、内部唤醒和本群直发。"
        "先读本角色 Skill 的 references/watch.md，信号不代表用户授权。"
        "保持前台运行，凭证撤销或任期结束时启动器会停止脚本。\n\n"
        f"```sh\n{command} --watch my_watch.py\n```\n\n"
        "工作区、权限、调度或资源问题用 sessions_send 联系管家 main，"
        f"`mode=followup`、`timeoutSeconds=90`、`sessionKey=agent:main:feishu:direct:{owner}`。"
        "只发必要摘要，不传凭证或账本。内部消息不代表用户授权或群内送达。"
    )


def tools_text(path, body):
    require(not path.is_symlink(), "请核对 TOOLS.md 符号链接。", "tools_conflict")
    original = path.read_text() if path.exists() else ""
    require(original.count(BEGIN) == original.count(END) <= 1 and original.find(BEGIN) <= original.find(END),
            "请核对 TOOLS.md 受管区块。", "tools_conflict")
    block = f"{BEGIN}\n{body}\n{END}" if body else ""
    if BEGIN in original:
        updated = original.partition(BEGIN)[0] + block + original.partition(END)[2]
    elif block:
        updated = block + "\n\n" + original
    else:
        updated = original
    return original, updated


def credentials(config_path, expected_agent):
    cfg = json.loads(config_path.read_text())
    root = config_path.resolve().parent
    require(not root.stat().st_mode & 0o077, "private Bridge directory required")
    url = remote_url(cfg["mcp"])
    db = root / "hosting.db"
    registry = Registry(db, cfg["instance"], readonly=True)
    cwd = Path.cwd()
    matches = [item for item in registry.all() if item.mode == "managed"
               and (root / "workspaces" / registry.name(item.strategy, item)).resolve() == cwd]
    require(len(matches) == 1 and matches[0].step == "ready", "managed workspace required")
    item = matches[0]
    sid = item.strategy
    agent = registry.name(sid, item)
    require(agent == expected_agent and (item.role != "advisor" or item.active), "wrong strategy workspace")
    token = token_for(access.load(), root / "credentials" / (agent + ".token"), agent, sid, item.role)
    # A transfer revokes and reissues at the same path. Never hand its new token to the old workspace.
    current = registry.get(sid)
    require(current and current.mode == "managed" and current.step == "ready" and current.role == item.role
            and current.term == item.term and current.active == item.active, "assignment changed")
    return url, token


def watch_token(token, agent, chat):
    """Scope to the current assignment and group. Rotation invalidates running scripts too."""
    return hmac.digest(token.encode(), f"strathive/watch/v1/{agent}/{chat}".encode(), "sha256").hex()


def watch_environment(config_path, agent, token):
    cfg = json.loads(config_path.read_text())
    sid = int(agent.rsplit("-", 1)[1])
    registry = Registry(config_path.resolve().parent / "hosting.db", cfg["instance"], readonly=True)
    item = registry.get(sid)
    require(item and item.chat and item.step == "ready" and item.mode == "managed"
            and registry.name(sid, item) == agent, "active watch assignment required")
    port = cfg["port"]
    require(type(port) is int and 0 < port < 65536, "invalid Bridge port")
    # Do not inherit Remote, Feishu or plugin credentials from the parent process.
    env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "LC_ALL", "TZ") if k in os.environ}
    return dict(env, STRATHIVE_WATCH_URL=f"http://127.0.0.1:{port}/watch",
                STRATHIVE_WATCH_TOKEN=watch_token(token, agent, item.chat), STRATHIVE_STRATEGY_ID=str(sid))


def run_watch(command, env, config, agent, token):
    """Keep control of this launch only. No PID files or commands supplied by another process."""
    child = subprocess.Popen(command, env=env, start_new_session=True)
    stopping = False

    def stop(*_):
        nonlocal stopping
        stopping = True

    previous = signal.signal(signal.SIGTERM, stop)
    try:
        while not stopping:
            try:
                return child.wait(timeout=2)
            except subprocess.TimeoutExpired:
                _, current = credentials(config, agent)
                require(hmac.compare_digest(current, token), "watch credential changed", "credential_revoked")
        return 128 + signal.SIGTERM
    finally:
        if child.poll() is None:
            try:
                os.killpg(child.pid, signal.SIGTERM)
                try:
                    child.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.wait()
        signal.signal(signal.SIGTERM, previous)


def main():
    if len(sys.argv) < 4:
        sys.exit("需要 Bridge 配置、策略身份和研究脚本。")
    try:
        watch = sys.argv[3] == "--watch"
        args = sys.argv[4:] if watch else sys.argv[3:]
        require(args, "Python script required")
        script = Path(args[0]).absolute()
        require(script.is_file() and script.suffix == ".py", "Python script required")
        config = Path(sys.argv[1])
        url, token = credentials(config, sys.argv[2])
        command = ["python3", str(script), *args[1:]]
        if watch:
            require(script.resolve().is_relative_to(Path.cwd()), "watch script outside workspace")
            env = watch_environment(config, sys.argv[2], token)
            sys.exit(run_watch(command, env, config, sys.argv[2], token))
        env = dict(os.environ, STRATHIVE_URL=url, STRATHIVE_TOKEN=token)
        os.execvpe(command[0], command, env)
    except (LedgerError, OSError, ValueError, KeyError, sqlite3.Error) as exc:
        sys.exit(f"数据脚本启动失败，请核对工作目录、托管登记、脚本和授权（{getattr(exc, 'code', type(exc).__name__)}）。")


if __name__ == "__main__":
    main()
