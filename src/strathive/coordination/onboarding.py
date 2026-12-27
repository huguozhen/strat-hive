"""Validate the proposed OpenClaw configuration. Check the real session after binding."""
import json

from strathive.core.rules import require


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


def preflight(platform, agent, model, runtime, thinking=None):
    agents = json.loads(platform.config_path.read_text())["agents"]
    entry = agents["entries"].get(agent, {})
    workspace = str(platform.root / "workspaces" / agent)
    require(not entry or entry.get("workspace") == workspace, "agent collision")
    defaults = agents.get("defaults", {})
    selected = model or primary(entry.get("model")) or primary(defaults.get("model"))
    set_model(entry, model, selected=selected, runtime=runtime, thinking=thinking)
    # models status can query a Gateway that hasn't loaded this identity and
    # cannot attest to a native runtime's login. Never gate registration on it.
    return selected if selected and "/" in selected else "", runtime or ""
