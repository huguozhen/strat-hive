"""Keep standalone skill bundles usable without relative links outside the bundle."""
from pathlib import Path

root = Path(__file__).resolve().parents[2]
chapters = Path(__file__).with_name("inputs.md").read_text().split("\n## ")
for role, topics in {
    "assistant": {"策略调资", "佣金费率", "期初持仓", "调资与收益", "活动、监督与复盘", "结束与持仓交接", "券商快照", "自动取价与估值"},
    # The instruction agent has its own structured OpenClaw tools, not the raw MCP inputs.
    "manager": {"策略定义", "交易指令", "调资与收益", "活动、监督与复盘"},
}.items():
    selected = [part for part in chapters[1:] if part.splitlines()[0] in topics]
    assert len(selected) == len(topics)
    target = root / f"skills/strathive-{role}/references/inputs.md"
    target.write_text("\n## ".join([chapters[0], *selected]).rstrip() + "\n")
