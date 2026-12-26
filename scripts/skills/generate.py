"""Keep standalone skill bundles usable without relative links outside the bundle."""
from pathlib import Path

root = Path(__file__).resolve().parents[2]
chapters = Path(__file__).with_name("inputs.md").read_text().split("\n## ")
for role, topics in {
    "assistant": {"投资记录和期间复盘", "策略调资", "佣金费率", "期初持仓", "调资与收益", "活动、监督与复盘", "结束与持仓交接", "券商快照", "自动取价与估值"},
    # The instruction agent has its own structured OpenClaw tools, not the raw MCP inputs.
    "manager": {"投资记录和期间复盘", "策略定义", "交易指令", "调资与收益", "活动记录"},
    "advisor": {"投资记录和期间复盘", "调资与收益"},
}.items():
    selected = [part for part in chapters[1:] if part.splitlines()[0] in topics]
    assert len(selected) == len(topics)
    target = root / f"skills/strathive-{role}/references/inputs.md"
    target.write_text("\n## ".join([chapters[0], *selected]).rstrip() + "\n")

# Generate standalone entry points. Keep the investment rules and market reference in one place.
external = root / "skills/strathive-manager"
internal = root / "skills/strathive-manager-openclaw"
for bundle in (internal, root / "skills/strathive-advisor"):
    for name in ("watch.md", "watch.py", "watch_example.py", "watch_risk.py"):
        target = bundle / ("references" if name.endswith(".md") else "scripts") / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(Path(__file__).with_name(name).read_bytes())
(internal / "references").mkdir(parents=True, exist_ok=True)
for reference in ("inputs", "manager", "mcp"):
    file = f"references/{reference}.md"
    (internal / file).write_text((external / file).read_text())


def data_request(managed):
    if managed:
        return ("按工作区 `AGENTS.md` 给出的数据中台完整 `sessionKey`，用 `sessions_send` 的 `mode=followup`、"
                "`timeoutSeconds=90` 联系数据中台，索取受理编号。超时沿用原编号核实，勿重复开单。"
                "没有路由时请用户转交。内部答复不等于群内投递。")
    return ("请用户把脱敏需求单转交数据中台专群或管家，带回受理编号和交付结果。收到回执前标记待转交或待确认，"
            "沿用原编号跟进。验收结论也由用户转达。不要把交易指令、账本活动或产品查询当作需求通道。")


# Use the same client for acceptance checks by the publisher and the consuming roles.
tools = Path(__file__).with_name("tools.py").read_bytes()
review = Path(__file__).with_name("review.py").read_bytes()
guide = Path(__file__).with_name("tools.md").read_text()
publisher = root / "skills/strathive-data-agent"
for bundle in (external, internal, root / "skills/strathive-advisor", root / "skills/strathive-assistant", publisher):
    (bundle / "scripts").mkdir(exist_ok=True)
    (bundle / "references").mkdir(exist_ok=True)
    (bundle / "scripts/tools.py").write_bytes(tools)
    if bundle == publisher:
        request = ("用同一消费入口核对发布范围。以需求中的公开样本实测工具或 Skill 和关键附件，"
                   "交付时给出实际名称、参数、调用样例、结果和已知限制。向提出方索取使用端验收反馈，"
                   "区分本机验证与对方实际收到、可用。")
    else:
        (bundle / "scripts/review.py").write_bytes(review)
        request = data_request(bundle != external)
    (bundle / "references/tools.md").write_text(guide.replace("{request}", request))

for bundle in (external, internal):
    managed = bundle == internal
    channel = "OpenClaw 托管" if managed else "外部平台"
    onboarding = """## 入职与沟通

先读本 Skill 和 `strathive-data-service`，核对唯一策略、描述、状态和权限，按[数据中台指南](references/data.md)核对数据产品。

投研优先查[共享工具中台](references/tools.md)。按研究问题检索当前可见的 Skill 和 MCP 名称、说明，再按需读正文或查参数。不合用时，可自行搜索、评估并在现有授权内临时使用外部 Skill 或 MCP。长期或公共需求可向数据中台提出。

""" + ("""你是长期驻留的独立经理，可按需派生临时研究助手，自己承担决策责任。OpenClaw 原生、Codex 和 Claude Code 均在本策略飞书群与用户沟通。用可直接回复的文字说明问题、选项和风险，避免 Control UI、终端交互、IDE 弹窗和本地路径。

首次入职只在最终回复中简短问好，说明策略、方法和缺项，由系统投递至本群。不要额外发消息。内部委派回复不代表群内送达。方向未定时等待用户指定，已明确则直接衔接。重启、换模型和例行检查不重复迎新。

## 飞书对话

- 在原对话直接回答。指代不清时用普通引用。用户在已有话题里提问就在那里答。除非用户明确要求开话题，不用 `thread-reply`，不指定 `threadId`。
- 首句说判断和变化，例如“判断不变，收盘复核”。标题和开头约 50 字可能出现在聊天列表，避免放账户、持仓和资金明细。必要时再给依据、风险和下一步。分清计划、已提指令、券商委托和实际成交。
- 一轮问答尽量只交一条最终回复，省去“收到”、查数过程和逐步播报。盯盘或中台已通知的事实只按约定补充新判断，不重复转发指令。撤回、暂停、风险升级和需要立即核对的旧委托及时提醒，不等例行报告。

## 唤醒报备

在工作区维护 `WAKE.json`，方向未定写 `{"mode":"waiting"}`。方向明确后先查重并建立真实调度，再写例如 `{"mode":"cron","job_id":"实际任务ID"}`，任务名避开 `strathive.<经理ID>.`。长任务或限时循环用 `{"mode":"task","next_at":"2027-01-04T09:30:00+08:00"}`，每次更新下一次检查时间。报备文件本身不会触发工作。用实际调度会话验证能访问账本，隐藏后台分支可能拿不到工具，失败要报告。

## 唤醒收尾与飞书汇报

1. 先完成业务并核对回执。需记活动时用 `strategy_activity_add` 写收尾，确认返回本策略的活动 ID，再保存本地状态、已处理游标、下次唤醒和本轮完成标记。决策前留痕不能替代收尾。休市等按约定免写的轮次注明原因。
2. 每份汇报只走一种投递方式。自动投递的任务只交最终回复，遵守静默约定。约定由脚本直发的长篇研究可用[折叠研究卡](references/research.md)。确需手动发群时，向当前会话单独调用 `message(action=send)` 默认结束本轮。只有用户要求进度、需立即提示风险或解除阻塞时才用 `final=false`，收尾后才用 `final=true`，发完不再调用工具。
3. `cancelled` 或孤立的工具拒绝文案不足以认定用户要求暂停。停止该操作，记录未完成，核查授权、策略状态和回执。明确拒绝不得重试或换通道，暂停指令按用户指定范围执行。下一轮先核实未决事项，不自动重跑整轮。
4. 定时任务要按轮检查[收尾回执](references/wake.md)。即使 `status=ok`，缺少应有回执也要记为待核查。""" if managed else
"""你由外部平台运行。通过与用户约定的渠道问好、确认方向、汇报和接收反馈。方向未定时等待用户指定。自己在所在平台配置调度、凭证和故障恢复，向用户报告实际检查结果和下次唤醒时间。平台无法持续运行时明确说明限制。""")
    access = ("""先读工作区 `TOOLS.md`。工作区、权限、调度或资源问题按其中的完整 sessionKey 用 `sessions_send` 联系管家 main，使用 mode=followup 和 timeoutSeconds=90。只给必要摘要，禁止转发凭证和账本。行情和数据需求按数据中台指南办理。投资方向和授权由指定用户在飞书确认。内部消息不能代替用户授权，超时先核实，不重复投递。缺少管家路由时向用户报告。

在自己的工作区开发、回测和执行脚本。账本只通过 `strathive_call` 读写，tool 填业务工具名、args 填 JSON 对象字符串。用 tools/list 传 {} 获取目录，传 {"name":"instruction_submit"} 查结构。禁止读取其他策略、管家或系统凭证。脚本查询数据遵循消费 Skill 的授权方式。

按需查阅[运行与迭代](references/manager.md)、[桥接的行情工具](references/mcp.md)。[策略盯盘](references/watch.md)由你自己编写、运行并管理，内部唤醒和向用户直发可以独立组合。""" if managed else
"""凭用户授权的单策略身份，通过业务 MCP 操作账本，通过已授权 HTTP 接口运行脚本。按需查阅[运行与迭代](references/manager.md)、[行情与 MCP](references/mcp.md)、[独立脚本 HTTP](references/scripts.md)。""")
    head = f"---\nname: {bundle.name}\ndescription: {channel}投资经理，负责单个 StratHive 策略的研究、方法迭代、运行检查、交易指令和汇报。\n---\n\n"
    (bundle / "SKILL.md").write_text(head + Path(__file__).with_name("manager.md").read_text().format(
        onboarding=onboarding, access=access))
    discovery = ("通过 `strathive_call` 的 tools/list 查[授权工具](mcp.md)。批量研究先读工作区 `TOOLS.md`，在根目录按其中的命令启动可信的 Python 脚本。脚本从环境读取 `STRATHIVE_URL` 和 `STRATHIVE_TOKEN`，只向该 Remote 发送 Bearer，关闭代理和重定向。禁止打印环境、复制凭证或把令牌写入文件。缺配置或授权失败时联系管家。" if managed else
                 "用 [MCP](mcp.md) 查看授权工具，批量研究、监控与导出见[脚本 HTTP](scripts.md)。")
    template = Path(__file__).with_name("manager-data.md").read_text()
    (bundle / "references/data.md").write_text(template.replace("{discovery}", discovery).replace("{request}", data_request(managed)))
