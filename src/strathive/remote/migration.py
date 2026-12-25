"""Read-only plan for reissuing pre-1000 credentials after a ledger conversion.

Old run and profile numbers are never reused as strategy IDs: every scope goes through the conversion mapping."""
from strathive.core.rules import require

MARKET = {"market_read", "market_watch"}
STEWARD = {"run_record", "trade_change", "account_write", "deployment"}
STRATEGY = {"run_decide", "strategy"}


def _mapping(report):
    report = report.get("data", report)
    require(isinstance(report.get("mapping"), list) and "source_sha256" in report,
            "expected the JSON output of db convert-strategies", "invalid_input")
    runs, profiles = {}, {}
    for row in report["mapping"]:
        if row.get("run_id") is not None:
            runs[row["run_id"]] = row["strategy_id"]
        profiles.setdefault(row["legacy_strategy_id"], []).append(row["strategy_id"])
    return runs, profiles, report


def _command(name, role, strategy=None):
    scope = f"--strategy {strategy}" if strategy else "--all-objects"
    return f"strathive remote agent grant {name} --role {role} {scope} --token-file <私有目录>/{name}.token"


def plan(config, report):
    runs, profiles, report = _mapping(report)
    agents = config.get("agents", {})
    result = {"source_sha256": report["source_sha256"], "keep": [], "reissue": [], "subscriptions": []}
    desk = {}
    for name, entry in sorted(agents.items()):
        grants = set(entry.get("grants", ()))
        if entry.get("format_version") == 2 or grants <= MARKET:
            result["keep"].append({"agent": name, "grants": sorted(grants)})
            continue
        item = {"agent": name, "legacy_grants": sorted(grants), "legacy_scope": {
            key: entry[key] for key in ("runs", "strategies", "accounts", "all_objects") if entry.get(key)},
            "proposals": [], "decision_needed": False, "notes": []}
        if grants & STEWARD:
            item["proposals"] = [{"agent": name, "role": "assistant", "all_objects": True},
                                 {"agent": name + "-desk", "role": "instruction", "all_objects": True}]
            item["notes"].append("旧 steward 拆为管家与指令中台两份凭证，由用户确认各自交给哪个 Agent。")
            item["decision_needed"] = True
            if not entry.get("all_objects"):
                item["notes"].append("旧授权限定了对象，管家和指令中台的新凭证将覆盖全部对象，须经用户确认。")
            desk[name] = name + "-desk"
        elif grants & STRATEGY:
            targets = {runs[r] for r in entry.get("runs", ()) if r in runs}
            missing = [r for r in entry.get("runs", ()) if r not in runs]
            # A run scope says which strategy the agent operated; a profile scope only let it edit the method.
            shared = {sid for old in entry.get("strategies", ()) for sid in profiles.get(old, ())}
            if not entry.get("runs"):
                targets = shared
            elif shared - targets:
                item["notes"].append(f"旧档案编辑权限不再延伸到同档案转换出的其他策略 {sorted(shared - targets)}。")
            if missing:
                item["notes"].append(f"转换报告中找不到旧运行 {missing}，这些范围不再授予。")
            if entry.get("all_objects") or entry.get("accounts"):
                item["notes"].append("投资经理凭证只能管理一条策略，旧的全部对象或账户范围不再授予。")
                item["decision_needed"] = True
            if len(targets) == 1:
                item["proposals"] = [{"agent": name, "role": "strategy", "strategy": targets.pop()}]
            else:
                item["proposals"] = [{"agent": f"{name}-{sid}", "role": "strategy", "strategy": sid}
                                     for sid in sorted(targets)]
                item["decision_needed"] = True
                item["notes"].append("没有可映射的策略，建议撤销。" if not targets else
                                     "旧凭证覆盖多条策略，须拆成每条策略一份凭证，由用户确认分别交给谁。")
        else:
            item["decision_needed"] = True
            item["notes"].append("旧授权无法等价换成新角色，须用户说明用途后重新授权或撤销。")
        for proposal in item["proposals"]:
            proposal["command"] = _command(proposal["agent"], proposal["role"], proposal.get("strategy"))
        result["reissue"].append(item)
    for name, entry in sorted(config.get("notify", {}).items()):
        agent = entry["agent"]
        current = agents.get(agent, {})
        valid = current.get("format_version") == 2 and "instruction_read" in current.get("grants", ())
        row = {"subscription": name, "agent": agent, "url": entry["url"], "keep_name": True}
        if valid:
            row["action"] = "keep"
        else:
            row["action"] = "repoint"
            row["suggested_agent"] = desk.get(agent)
            row["note"] = ("保留订阅名以沿用账本中的游标；改为指令中台凭证后用 notify add 同名替换，--secret-file 指向接收方现用的密钥文件。")
        result["subscriptions"].append(row)
    return result
