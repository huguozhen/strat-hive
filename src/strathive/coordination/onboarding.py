"""Check the proposed manager in the operator's OpenClaw profile without installing it."""
import json
import os
import shutil
import subprocess
import tempfile

from strathive.core.rules import LedgerError, require


def primary(model):
    return model.get("primary") if isinstance(model, dict) else model


RUNTIMES = ("openclaw", "codex", "claude-cli")
THINKING = ("off", "minimal", "low", "medium", "high", "xhigh", "adaptive", "max", "ultra", "persistent")


def set_model(entry, model, *, selected=None, runtime=None, thinking=None):
    if model:
        current = entry.get("model")
        entry["model"] = dict(current, primary=model) if isinstance(current, dict) else model
    if runtime:
        require(runtime in RUNTIMES and selected and "/" in selected, "需要可解析的模型与运行时。", "runtime_mismatch")
        entry.setdefault("models", {}).setdefault(selected, {})["agentRuntime"] = {"id": runtime}
    if thinking is not None:
        require(thinking in THINKING, "不支持的推理强度。", "invalid_thinking")
        entry["thinkingDefault"] = thinking


def model_status(command, config_path, cfg, agent):
    # The CLI must resolve the new model and agent's auth store, not the main agent's default.
    with tempfile.NamedTemporaryFile(dir=config_path.parent, suffix=".json", mode="w") as f:
        json.dump(cfg, f)
        f.flush()
        env = dict(os.environ, OPENCLAW_CONFIG_PATH=f.name)
        try:
            process = subprocess.run([*command, "models", "status", "--agent", agent, "--json"],
                                     env=env, capture_output=True, text=True, timeout=40, check=True)
            return json.loads(process.stdout)
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            raise LedgerError("model_status_failed", "请检查 OpenClaw 配置、配置锁及 models status --json。") from exc


def preflight(platform, command, agent, title, model, runtime, thinking=None):
    cfg = json.loads(platform.config_path.read_text())
    agents = cfg["agents"]
    entry = agents["entries"].setdefault(agent, {})
    workspace = str(platform.root / "workspaces" / agent)
    require(not entry or entry.get("workspace") == workspace, "agent collision")
    entry["workspace"] = workspace
    entry.setdefault("name", title)
    defaults = agents.get("defaults", {})
    selected = model or primary(entry.get("model")) or primary(defaults.get("model"))
    set_model(entry, model, selected=selected, runtime=runtime, thinking=thinking)
    status = model_status(command, platform.config_path, cfg, agent)
    resolved = status.get("resolvedDefault") or status.get("defaultModel")
    require(resolved and (not model or model in (resolved, status.get("defaultModel"))),
            "请配置并确认策略 Agent 使用的 provider/model。", "model_unresolved")
    provider, _, name = resolved.partition("/")
    auth = status.get("auth", {})
    routes = [r for r in auth.get("runtimeAuthRoutes", []) if r["provider"] == provider]
    policy = cfg.get("models", {}).get("providers", {}).get(provider, {}).get("agentRuntime", {})
    for scope in (defaults, entry):
        models = scope.get("models", {})
        for key in ("*", provider + "/*", selected, resolved):
            policy = (models.get(key) or {}).get("agentRuntime", policy)
    actual = policy.get("id") or (routes[0]["runtime"] if len(routes) == 1 else "openclaw")
    require(actual in RUNTIMES and (not runtime or runtime == actual), "请检查该模型支持的运行时。",
            "runtime_mismatch")
    route = next((r for r in routes if r["runtime"] == actual), None)
    if routes and route is None:
        raise LedgerError("runtime_mismatch", "请核对该模型的运行时认证路由。")
    if actual == "claude-cli":
        backend = defaults.get("cliBackends", {}).get(actual, {})
        require(shutil.which(backend.get("command", "claude")), "请安装 Claude Code 并检查服务 PATH。",
                "cli_missing")
    if actual == "codex":
        require(route and route.get("status") != "unavailable",
                "请安装并启用 @openclaw/codex，检查插件状态后重载 Gateway。", "runtime_unavailable")
    issues = {i.get("kind") for i in auth.get("modelRouteIssues", [])
              if i.get("provider") == provider and i.get("model") in (name, resolved)}
    require(not issues - {"indeterminate"}, "请检查模型与运行时的兼容性。", "model_route")
    require("indeterminate" not in issues and (not route or route.get("status") != "indeterminate"),
            "无法确认策略 Agent 认证状态，请在服务账号下核对 models status --agent 和运行时登录。", "auth_unconfirmed")
    if route:
        usable = route.get("status") == "usable"
    else:
        usable = provider not in auth.get("missingProvidersInUse", []) and any(
            p.get("provider") == provider and p.get("effective", {}).get("kind") not in (None, "missing")
            for p in auth.get("providers", []))
    require(usable, "请在服务账号下检查该策略 Agent 的 models status 并完成模型认证。", "auth_required")
    return resolved, actual
