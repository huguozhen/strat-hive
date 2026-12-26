"""Keep ordinary Feishu quote chains out of topics (OpenClaw #193140).

Select a private, versioned copy through plugins.load.paths. Never edit a managed
npm install or the live copy. Remove this workaround once upstream ships a fix.
"""
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

from strathive.core.rules import LedgerError, require


OLD = 'const threadReply = Boolean(normalizedThreadId || normalizedRootId);'
FIXED = 'const threadReply = Boolean(normalizedThreadId || chatType === "topic_group" && normalizedRootId);'
ERROR = "feishu_compat"


def selected(host):
    """Use OpenClaw's resolver, including profile, npm generation and path overrides."""
    try:
        info = host.cli("plugins", "inspect", "feishu")["plugin"]
        require(info["id"] == "feishu" and info["enabled"] and info.get("status") != "error"
                and Path(info["rootDir"]).is_absolute(), "请先启用并核实实际飞书插件。", ERROR)
        return Path(info["rootDir"]).resolve()
    except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError):
        raise LedgerError(ERROR, "请用同一 profile 核对 openclaw plugins inspect feishu --json。") from None


def inspect(source):
    """Recognize the published JavaScript, not the chunk hash or a version range."""
    package = json.loads((source / "package.json").read_text())
    manifest = json.loads((source / "openclaw.plugin.json").read_text())
    require(package["name"] == "@openclaw/feishu" and manifest["id"] == "feishu"
            and (source / "dist/index.js").is_file(), "需要官方 @openclaw/feishu 安装目录。", ERROR)
    modules = list((source / "dist/.setup").glob("monitor.account-*.mjs"))
    require(len(modules) == 1 and not modules[0].is_symlink(), "飞书插件构建结构已变化，请先核实话题逻辑。", ERROR)
    module = modules[0]
    code = module.read_text()
    function = re.findall(r"^function resolveFeishuGroupSession\(params\) \{.*?^\}", code, re.M | re.S)
    require(len(function) == 1 and re.search(r"const \{[^}]*\bchatType\b[^}]*\} = params;", function[0])
            and "normalizedRootId = rootId?.trim();" in function[0]
            and "normalizedThreadId = threadId?.trim();" in function[0]
            and '=== "enabled" || threadReply;' in function[0]
            and function[0].count(OLD) + function[0].count(FIXED) == 1
            and code.count(OLD) + code.count(FIXED) == 1,
            "未识别的飞书话题实现，请核查上游是否已修复，不自动替换。", ERROR)
    return package["version"], module, OLD in function[0]


def fingerprint(source, patch=None, *, installed=False):
    """Hash the package and bundled dependencies, not the host SDK."""
    digest = hashlib.sha256()
    for path in sorted(source.rglob("*")):
        if path.is_symlink():
            require(not installed and path == source / "node_modules/openclaw" and (path / "package.json").is_file(),
                    "飞书插件含异常链接或宿主 SDK 已失效。", ERROR)
            continue
        elif path.is_dir():
            continue
        else:
            require(path.is_file(), "飞书插件目录含特殊文件。", ERROR)
            data = path.read_bytes()
            if path == patch:
                data = data.replace(OLD.encode(), FIXED.encode())
        digest.update(path.relative_to(source).as_posix().encode() + b"\0" + hashlib.sha256(data).digest())
    return digest.hexdigest()


def prepare(root, oc, source, *, dry_run, explicit=False):
    """Called under the installer lock, before the backed-up OpenClaw config switch."""
    base = root / "feishu-compat"
    paths = oc["plugins"]["load"]["paths"]
    try:
        source = source.resolve(strict=True)
        require(not base.is_symlink() and not base.is_relative_to(source), "飞书插件源目录和副本目录冲突。", ERROR)
        version, module, needed = inspect(source)
        managed = [p for p in paths if Path(p).parent == base]
        require(len(managed) <= 1, "发现多个飞书兼容副本，请先核对。", ERROR)
        if explicit:
            # Do not silently shadow an independently configured Feishu install.
            for path in paths:
                plugin = Path(path).expanduser().resolve()
                manifest = plugin / "openclaw.plugin.json"
                if path not in managed and plugin != source and manifest.is_file():
                    require(json.loads(manifest.read_text()).get("id") != "feishu",
                            "已有其他显式飞书路径，请先核对并移除冲突路径或从当前插件安装。", ERROR)
        if source.parent == base:
            require(not needed and managed == [str(source)] and source.name == fingerprint(source, installed=True),
                    "飞书兼容副本已变化，请从可信官方包重新生成。", ERROR)
            return {"version": version, "mode": "managed"}
        if not needed and not managed and not explicit:
            return {"version": version, "mode": "native"}
        sdk = source / "node_modules/openclaw"
        require(not sdk.exists() or sdk.is_symlink(), "飞书插件目录不应内嵌宿主程序。", ERROR)
        dependencies = json.loads((source / "package.json").read_text()).get("dependencies", {})
        require(all((source / "node_modules" / name / "package.json").is_file() for name in dependencies),
                "飞书插件未包含所有本地依赖，请核实安装。", ERROR)
        target = base / fingerprint(source, module if needed else None)
        if target.exists() or target.is_symlink():
            require(not target.is_symlink() and fingerprint(target, installed=True) == target.name,
                    "飞书兼容副本校验失败，请先隔离异常副本。", ERROR)
        elif not dry_run:
            base.mkdir(mode=0o700, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=base) as tmp:
                stage = Path(tmp) / "plugin"
                shutil.copytree(source, stage, symlinks=True)
                # Operator-managed plugins use the loading host's SDK. A copied
                # npm peer symlink could retain the old host after an upgrade.
                (stage / "node_modules/openclaw").unlink(missing_ok=True)
                if needed:
                    output = stage / module.relative_to(source)
                    output.write_bytes(output.read_bytes().replace(OLD.encode(), FIXED.encode()))
                require(not inspect(stage)[2] and fingerprint(stage, installed=True) == target.name, "飞书插件复制期间有变化。", ERROR)
                stage.rename(target)
        # An explicit path to the original package would compete with its copy.
        paths[:] = [str(target)] + [p for p in paths if p not in managed and Path(p).expanduser().resolve() != source]
        return {"version": version, "mode": "managed", "patch": needed}
    except (OSError, KeyError, ValueError, TypeError, shutil.Error):
        raise LedgerError(ERROR, "无法核实或生成飞书插件副本，请检查来源、权限与依赖。") from None


def configure(scopes):
    """Only the selected account should override settings on a multi-bot profile."""
    channel, account = scopes[0], scopes[-1]
    if len(channel.get("accounts") or {}) <= 1:
        channel["replyInThread"] = "disabled"
    if "replyInThread" in account or len(channel.get("accounts") or {}) > 1:
        account["replyInThread"] = "disabled"
    streaming = account.get("streaming", channel.get("streaming"))
    if isinstance(streaming, dict) and (streaming.get("block") or {}).get("enabled"):
        account["streaming"] = {**streaming, "block": {**streaming["block"], "enabled": False}}
    check_scopes(scopes)


def check_scopes(scopes):
    settings = {k: v for scope in scopes for k, v in scope.items()}
    groups = settings.get("groups") or {}
    for group in [settings, *groups.values()]:
        require(group.get("replyInThread", "disabled") == "disabled"
                and group.get("groupSessionScope", "group") == "group"
                and group.get("topicSessionMode", "disabled") != "enabled",
                "核对飞书通道、账号和群覆盖，关闭自动开话题，保留原群会话。", ERROR)
    streaming = settings.get("streaming")
    if isinstance(streaming, dict):
        require(not (streaming.get("block") or {}).get("enabled"),
                "关闭飞书分块投递，避免一轮回复拆成多条。", ERROR)


def check(host, oc):
    from .platform import feishu_scopes
    check_scopes(feishu_scopes(oc["channels"]["feishu"]))
    active = selected(host)
    require(not inspect(active)[2], "当前飞书插件会将普通引用误判为话题，请重新安装兼容副本。", ERROR)
    managed = [p for p in oc["plugins"]["load"]["paths"] if Path(p).parent == host.root / "feishu-compat"]
    require(not managed or managed == [str(active)], "实际选中的飞书插件与兼容副本不同。", ERROR)
    return True, prepare(host.root, oc, active, dry_run=True)
