# 安装、验收与回退

[设计](README.md) · [飞书联调](01-feishu-probe.md)

家庭局域网内，持有效账本业务凭证的用户和 Agent 可查询全部账户、持仓、成交、策略研究和复盘，包括已签发给外部经理的凭证。策略编号和账户范围约束写入。纯行情、运维和内部签名凭证不会因此取得账本读取能力。

只使用外部投资经理时，在服务机上授予单策略凭证，安装 `strathive-manager` 和本实例提供的 `strathive-data-service`。以下步骤用于希望同时使用 OpenClaw 和飞书的部署。默认用管家私聊处理账户与生命周期，指令中台群处理用户回单，每条托管策略一个群。由用户决策的策略可选择单独聘请[投资助理](#advisor)，沿用指令中台及授权交易员的独立成交录入路径。

## 准备

1. 先用测试账本和独立 OpenClaw profile 演练。协调进程、StratHive 服务和 OpenClaw CLI 在同一 Linux 用户下运行。协调进程必须使用与服务一致的 XDG 配置目录。它通过本机 MCP 访问业务，通过本机授权文件管理策略凭证，不直接读写账本。
2. 使用已配好模型的专用 OpenClaw profile。开发机验收基线为 2026.12.11。使用标准 JSON 配置，显式声明 agents.entries.main 和绝对 workspace、plugins.allow、tools、bindings。为主 Agent 配好系统代理和模型继承。使用最小工具集，禁用任意命令、任意文件、通用发信和新建子 Agent。禁止向模型开放协调进程主目录或业务令牌。只在单一信任边界下复用操作系统用户。
3. 飞书用一个自建机器人，启用消息长连接、收取用户私聊和群 @ 事件、读取单条消息、发送消息、建群的权限。预建指令中台私有群并邀请机器人。群成员可见群内指令，成员变化不影响投递。只有指定用户可以作出业务答复。禁止保留旧版管家或自动建群插件的授权。
4. 使用独立的 OpenClaw 命令包装文件，固定该 profile、配置路径、状态目录和网关端口。CLI 需支持 `sessions --agent`、`gateway call sessions.create`、`cron list/add/disable/rm`。启用网关配置热加载。以下为已有配置上的必需项，合并时保留现有模型和鉴权字段。

```json
{
  "agents": {
    "ownership": "explicit",
    "defaults": {"systemAgent":{"agentId":"main"}, "authInheritance":{"agentId":"main"}},
    "entries": {"main":{"workspace":"/srv/openclaw/main"}}
  },
  "talk": {"agentId":"main"},
  "plugins": {"allow":["feishu","openai","codex"]},
  "tools": {"profile":"minimal"},
  "bindings": [{"agentId":"main","match":{"channel":"feishu","accountId":"*"}}],
  "session": {"dmScope":"per-channel-peer"},
  "channels": {"feishu":{
    "enabled":true, "connectionMode":"websocket", "configWrites":false,
    "appId":"${FEISHU_APP_ID}", "appSecret":"${FEISHU_APP_SECRET}",
    "allowFrom":["ou_OWNER"], "groupSenderAllowFrom":["ou_OWNER"],
    "dmPolicy":"allowlist", "groupPolicy":"open", "requireMention":true
  }}
}
```

## 初次安装

以下在仓库根目录执行。示例目录替换为实际的绝对路径。安装包用户可用 `/opt/strathive/python/bin/python3.14 -I -m strathive.coordination` 替换 `uv run --locked python -m strathive.coordination`，Skill 路径为 `/usr/share/strathive/skills`。

```sh
umask 077
D="$HOME/.config/strathive-bridge"
mkdir -p "$D"
chmod 700 "$D"
uv run --locked strathive remote agent grant assistant --role assistant --all-objects --token-file "$D/assistant.token"
uv run --locked strathive remote agent grant desk --role instruction --all-objects --token-file "$D/desk.token"
uv run --locked strathive remote notify add desk --agent desk --url http://127.0.0.1:8644/webhooks/strathive --secret-file "$D/webhook.secret"
```

在 `$D/config.json` 写入配置。实例名应固定，每个实例独占目录、profile、端口和订阅密钥。示例不包含密钥值。

```json
{
  "instance":"demo", "subscription":"desk", "port":8644,
  "mcp":"http://127.0.0.1:8765/mcp",
  "owner":"ou_OWNER", "desk":"oc_DESK",
  "assistant_token":"/home/USER/.config/strathive-bridge/assistant.token",
  "instruction_token":"/home/USER/.config/strathive-bridge/desk.token",
  "webhook_secret":"/home/USER/.config/strathive-bridge/webhook.secret",
  "openclaw":"/home/USER/.local/bin/openclaw-strathive",
  "openclaw_config":"/home/USER/.openclaw-strathive/openclaw.json",
  "skills":"/srv/strat-hive/skills",
  "admin_skill":true, "issue_credentials":true
}
```

启动前通过私有环境文件向协调进程提供同一机器人的 FEISHU_APP_ID 和 FEISHU_APP_SECRET。禁止把文件放入工作区。先核查[飞书回复与插件升级](../../skills/strathive-admin/references/install.md#飞书回复与插件升级)，用 `install --dry-run` 预演。显式加载的飞书兼容副本需要单独升级。备份 OpenClaw 配置后执行以下命令。

```sh
uv run --locked python -m strathive.coordination install --config "$D/config.json"
openclaw-strathive config validate
uv run --locked python -m strathive.coordination serve --config "$D/config.json"
```

安装会复制 Skill、注册插件、配置会话路由，并开通管家与托管策略 Agent 的双向通信。关闭运维共用时设置 `admin_skill=false`，移走管家原工作区中的运维 Skill，另行撤销运维工具。安装 Skill 本身不授予系统权限。关闭自动签发时设置 `issue_credentials=false`，由运维按登记的 Agent 名和角色签发单策略令牌并放在 `$D/credentials/<agent>.token`。不要让多个进程并发修改授权和网关配置。

生产值守时把最后一条命令交给 systemd 用户服务，指定绝对解释器路径和配置路径，使用 `UMask=0077`、`Restart=on-failure`、私有 `EnvironmentFile` 和与服务相同的用户。只启动一个协调进程。协调服务监听回环地址，内部桥接另校验随机凭证。不要反向代理内部接口。网关进程需要读桥接凭证，同机任意代码执行权限足以跨越该边界。

## 日常操作与验收

- 在隔离账本和专用测试群执行 `strathive remote notify test desk`。检查飞书收到测试原文，测试消息不可用于操作指令。收不到消息先检查应用权限、发送人和群路由、订阅密钥和游标。生产环境仅核查已有回执和授权，不在业务群试发或加急。
- 管家先按[聘请流程](../../skills/strathive-assistant/references/hiring.md)核对名称、描述、运行时、模型和推理强度。建档后调用 `strathive_host`，例如 `{"op":"register","strategy":42,"mode":"managed","runtime":"codex","thinking":"high","model":"openai/demo","display_name":"研究经理"}`。将示例模型替换为实例已配置的完整模型名。Claude Code 的运行时为 `claude-cli`。原生运行时为 `openclaw`。填写 `thinking` 后核对群会话的 `effective_thinking`。
- Bridge 安装 `strathive-manager-openclaw`，优先复用共享的 `strathive-data-service`。登记时核对实际会话和两项 Skill，首次自动触发经理入职。核对经理能查本策略、在群里问好、方向确定后能自主唤醒。登记工具不接收检查间隔和汇报时间。经理自己管理计划，Bridge 在同步时核对下一次计划和实际运行记录。
- 通过 list 或 `uv run --locked python -m strathive.coordination status --config "$D/config.json"` 查看登记及失败步骤。管家写生命周期后立即通知同步，后台每轮完成后最多等待 60 秒。策略身份和绑定按群路由，常规入职不改飞书通道。使用 `groupPolicy=open`，移除通道及所选账号的 `groupAllowFrom`，保留仅本人可用的 `groupSenderAllowFrom` 和私聊限制。其他人即使 @ 经理也会被忽略。若 Gateway 尚未识别身份，Bridge 显示正在接入，迎新线程会自动续办。免 @ 属于显式通道设置，变更后另核对加载情况。看业务活动与监控超期用 strategy_query，查唤醒和投递用 `openclaw-strathive cron runs --id JOB_ID`。收到消息不表示策略已经执行交易。
- 在中台群引用通知并 @ 机器人，或写明指令编号，例如「#42 这笔算了，行情不对」。说「刚买了五百，三块二左右」时应追问精确价格、实际时间和券商回单等缺项。缺项可直接 @ 补充。图片识别取决于通道和模型，不能识别就补文字。
- 明确的实成直接录入。依赖原指令剩余量时核对所见执行版本，变化时说明差异。用户回复和回单会进入中台模型，请核对模型及数据保留配置。
- 更正、作废、待归属和认领单独发起。确认结果未知时先查询账本，不能换请求号重做。收到真实回单优先核对成交时间和当时条款。升级时重新运行安装步骤同步插件、工作区和工具权限并重启网关及协调进程。
- 外部接入使用 `{"op":"register","strategy":42,"mode":"external"}`。经可信通道交付登记凭证到外部经理。在外部平台安装经理与数据消费 Skill，使用同一策略 ID 连接业务服务。无托管委派、建群和调度。数据需求按[转交流程](../../skills/strathive-manager/references/data.md)办理。转移时先停止旧调度和协调服务，交接活动摘要、游标和方法，再执行 `uv run --locked python -m strathive.coordination transfer --config "$D/config.json" --strategy 42 --mode external`。迁回使用 managed，再启服务并配置完整计划。人工绑定已有群使用 bind 加 `--strategy 42 --mode managed --chat oc_GROUP`。群内消息对群成员可见。转移前后核对旧令牌失效。
- 失败时保留 hosting.db、desk.db、配置及凭证备份。若建群响应未知，检查实际群，确认后用 bind 恢复。若投递超时，先查 delivery 表中 message 为空的记录，核对飞书实际消息与原事件。停服务并备份后，仅在确认已投递时补录消息 ID，确认未发时才清除对应占位并重试。不要清空数据库。

<a id="advisor"></a>

### 用户决策与投资助理

1. **单独授权确认通道。** `issue_credentials=true` 时正式执行 `install` 会签发或复用 `$D/owner.token`，也可在配置中用 `owner_token` 指定私有绝对路径。仅 Bridge 持有这份 `owner_bridge` 授权，用于办理本人明确要求、可选摘要、核实确认和记录任职。管家、投资助理、中台和策略脚本都不能拿到该凭证。手动签发见[安装指南](../../skills/strathive-admin/references/install.md#投资助理)。用 `strathive-bridge check --config "$D/config.json"` 核对 `mcp.owner`。
2. **本人授权。** 本人明确要求办理且条件齐全时，管家或本策略助理通过 `owner_execute` 一次办理。身份来自平台，讨论、转述、定时任务和盯盘信号不能代替本人授权。用户希望先审阅才发确认单。验证可选确认单时需能向指定用户私聊和策略群发送文字，按消息 ID 读取原文。未传消息 ID 时还要能读取该会话的近期消息列表。使用隔离会话验证发送回执含消息和会话标识，用户原文含发送人 open_id、会话、创建时间、文本和引用关系。缺能力时保留待确认状态，不接受 Agent 转述。验收时区分平台接受、用户确认、Remote 办理结果和交易员实际执行。
3. **决策归属。** 新建用户决策策略传 `decision_owner=user`。本人明确增聘时直接按原编号登记。无冲突的旧人工策略和存量承接策略随任职记录用户决策归属，单独认领才用 `claim`。有旧经理或权限冲突时另行交接。未结指令、待认领成交和券商在途在接手时核对，已运行或暂停的策略不用再次启动。
4. **核验实际任职。** 用户决策策略可不聘助理。聘请时管家调用 `strathive_host`，传 `{"op":"register","strategy":42,"mode":"managed","role":"advisor"}`。核对单策略 `advisor` 授权、`strathive-advisor` 与 `strathive-data-service`、`step=ready`、`active=true`、账本 `identity.advisor` 和群会话。投资助理没有自主提交权限。正式提交、改撤均由 Bridge 核验用户对该版摘要的确认。没有指令的真实成交仍可由交易员或用户另行录入。
5. **按策略运行。** 盯盘按本策略工作区 `TOOLS.md` 的 `--watch` 命令启动。查询、内部唤醒和群直发由回环 `/watch` 核实当前身份。跟踪事件时分别核对两个动作和各自回执。未接通的数据写明覆盖缺口。投资助理按约定复盘，用户未回复不代表助理失职。
6. **解聘和重聘。** 管家先用 `list` 核实当前 Agent ID，再调用 `{"op":"dismiss","strategy":42,"expected_agent":"当前助理ID"}`。未完成时保持 `dismissing`，复查失败原因并按原身份续办。完成后核对 `dismissed`、凭证回收、旧路由解绑、原生定时任务停用和旧盯盘程序退出。其他自管进程和外部调度需逐一停用。旧指令与券商挂单另查。重新增聘沿用原策略群，生成新身份和工作区，交接前任 `strategy/` 目录下的资料，跳过符号链接。启动新计划前重新核对范围、未结事项和进度。

升级涉及 Remote、Bridge、插件、Skill 和授权，操作与回退见[用户决策升级](../../skills/strathive-admin/references/upgrade.md#用户决策与投资助理升级)。保留 `hosting.db`、`desk.db`、`owner.db` 和 `watch.db` 的一致副本，禁止用旧库覆盖新的确认、任职或投递记录。

### 托管经理数据与通信升级

1. 在授权窗口检查在途任务、通知和写入。备份 OpenClaw 配置、Bridge 程序和插件、登记库、系统和实际加载的 Skill，以及工作区的 AGENTS.md、TOOLS.md。工作区可能是符号链接，保留实际目录和链接关系。
2. 停 Bridge，更新程序、插件与 Skill，先预览再执行 `strathive-bridge install`。先让 Gateway 加载新版插件，再启动新版 Bridge。旧插件缺少用户身份来源校验，不能与新增的反向通信权限混用。无需为这项改动迁移账本、重签令牌或重启 Data。
3. 已登记的托管经理随后台同步补齐 TOOLS.md 的受管区块、经理 Skill、管家路由和发送许可。保留自定义笔记、原群、模型、WAKE.json、任务和欢迎状态。无需重新登记。经理只可主动联系 main 及已绑定的 data，不能横向联系其他经理或指令中台。转出或结束时撤销授权，移走受管接入说明。外部经理沿用独立平台配置。
4. 运行 `strathive-bridge check --config "$D/config.json"`，检查 `hosting.access`。核对两轮同步无重复变更，确认网关加载、原群和用户私聊会话存在。在经理工作区根目录按 TOOLS.md 启动可信脚本，只读检查工具目录和可用的数据产品。内部消息仅供协作，真实消息送达另行验收。回退先停 Bridge，撤回新增权限并恢复配置、受管文件、插件与程序，再重载网关和启动 Bridge。若已有新业务写入或投递，保全现场，避免用旧库覆盖新记录。

启动工具仅给脚本进程及其子进程提供本经理的 Remote 地址和 Bearer。令牌还具有本策略的业务权限，账本仍须通过 strathive_call 访问。共享操作系统账号只适用于同一信任域，工作目录校验无法隔离恶意本机代码。不要向不受信任的脚本注入凭证。

### 入职投递与巡检

- `step=ready` 表示登记就绪，欢迎投递单独看 `welcome`。既有经理标记 existing，外部经理不触发。新聘从 pending 到 sending，收到成功回执才记 sent。结果未知、部分投递或中断时记 unknown。核实原任务结束且群里没有消息后，管家可用 `{"op":"retry_welcome","strategy":42}`。每次仅向已核验的原群投递，不重复建群或建任务。
- 工作区的 `WAKE.json` 按托管经理 Skill 报备。Bridge 核对本经理启用的 Cron ID、执行错误、下次运行时间或长任务报备时间，过期容差 5 分钟。活动依据来自账本监督策略。未配置活动阈值时不推断业绩或履职情况。只有经理创建实际调度。
- Bridge 将程序化检查结果保存到 `review`，正常、异常和恢复时都不会为此唤醒管家或写入私聊。按需使用 `strathive_host` 的 `list` 或 Bridge 的 `status` 查看。旧登记的 `notice`、`notice_at`、`notice_result` 仅为历史记录，不再更新或补发。首次迎新和人工核实后的重试仍只投递到对应经理群。
- 插件只在自身工具上检查身份。OpenClaw 的 Code Mode 外层 `exec` 可能不带发送人信息，插件不对其设置全局拦截。原生命令和其他工具由 OpenClaw 配置控制，内部消息不得视为用户授权。
- 从 `scripts/skills/manager.md`、`manager-data.md` 和外部包的公共参考生成独立包，修改后运行 `python3 scripts/skills/generate.py`。已安装的外部经理由其平台自行更新。

### 人工执行和加急

- 每个策略按北京时间自然日统计新建指令。达到或超过建议量时先核实交易员负荷。10 条是建议量，撤回和重试不会增加统计，已提交再撤回仍占原来的 1 条。
- 经理使用 `trader_watch_request` 申请，可在时段结束前随时办理，向用户发送预约编号、策略、北京时间起止及理由。超过 20 分钟仅提醒。由本人向管家确认或拒绝具体申请，管家使用 `trader_watch_decide` 留痕。经理通过 `trader_watch_query` 查询。三项记录复用策略活动，普通活动接口不能写入预约决定。预约不创建交易指令。
- 指令的 `terms.watch_id` 关联同策略已确认的时段，生效区间须在时段内。程序只能校验显式关联的预约。条件单字段 `terms.trigger_condition` 提醒交易员手动设置，平台不连接券商执行。卡片及文本理由显示前 100 字，保留完整账本记录。
- 重大异动时对新建或修订的有效指令标记 `terms.urgent=true`。Bridge 保存原通知的投递回执后，核对指令版本、可执行状态，再用飞书 [应用内加急接口](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1/message/urgent_app) 提醒固定交易员。需要 `im:message.urgent` 及群内加急权限。普通通知、过期指令和重复事件不触发加急。加急失败或超时保留原消息并写日志，不重复投递，不使用短信或电话。加急接口接受请求不能证明交易员已读或下单。

## 切换与回退

旧版本先停调度并停止新写入，备份账本、remote.json、订阅游标、未结指令和 OpenClaw 配置。复用原订阅名称与已核对的游标，将订阅 agent 切到新中台。先在副本测试，旧群缺失消息映射时只用明确编号。确认唯一接收端后撤销旧 steward 及其他宽授权，移除旧通用 Skill，再开放新入口。

回退时停协调进程和新建 Cron，撤销新增凭证，恢复原程序、受信任的 profile 与原授权配置。按真实业务回执和投递记录核对切换期间的事件，保留已发生成交，不能直接覆盖账本。旧环境必须重新对齐游标后才可恢复发送。

## 验收记录与边界

| 环境 | 已核对 |
|---|---|
| 临时账本 + 真实飞书测试群 | 三条模拟通知、原文回读、重放去重、用户引用第二条的消息与修订定位。正式读取函数也对同一条入站消息做过只读复核 |
| 隔离 OpenClaw 2026.12.11 | 插件加载、创建群会话、两次同步复用同一检查任务、移除检查任务。该 profile 禁用真实渠道 |
| 临时账本 + 本机 MCP 服务 + 模拟平台 | 角色越权、跨策略、旧 Cron 会话、汇报只读、签名推送和用户拒绝。覆盖工作区登记恢复、托管迁移、闭环、清仓和结束撤权 |
| 构建 | Python 回归、Node 钩子测试、四套 Skill 校验、Debian 包内资源检查 |

完整流程在隔离环境验证。正式部署前仍须按目标账户、机器人、监控频率演练。未在真实账本上执行任何指令。中台由 Agent 理解反馈、程序核验用户的确认信息。卡片仅测试内部事件接口，未启用飞书按钮或自动下单。计划由 OpenClaw Cron 运行，同一任务由调度器管理，不承诺跨机器同时运行时只执行一次。外部经理必须自行停止旧计划。

<a id="data-agent"></a>

## 可选的数据中台 Agent

在已接通管家、指令中台和飞书的个人 Hub 执行。先准备单独的 Data Git 克隆和 GitHub 推送权限，核对管家模型认证、机器人建群权限、用户白名单。备份 OpenClaw 配置与各工作区 AGENTS.md。下列命令从包含[接入模块](../../src/strathive/coordination/data_agent.py)的项目根目录执行，默认克隆路径为 `~/.local/share/strathive-data-agent/workspace`。

```bash
skill="$PWD/skills/strathive-data-agent/SKILL.md"
uv run --locked python -m strathive.coordination.data_agent plan --skill "$skill"
uv run --locked python -m strathive.coordination.data_agent install --skill "$skill"
uv run --locked python -m strathive.coordination.data_agent session
```

plan 不建群。install 首次建私有群并绑定，后续按 `~/.config/strathive-bridge/data.group` 复用。标记为 pending 时先核实建群结果，避免重复邀请。session 在网关加载后登记群会话。核查绑定、模型认证、有效工具、允许的消息方向与网关健康。新版本 Bridge 在绑定和解除策略时更新协作路由。

使用旧版 Bridge 的实例在新增或解除托管策略、重装后，可用独立入口重同步。将项目接入模块和数据中台完整 Skill 的内容放到下方 admin 目录（包括 scripts 和 references），并核对[共享工具部署](03-shared-tools.md)。先检查配置差异和回退点，确认已有群标记有效。无需重启账本服务。

```bash
admin="$HOME/.local/share/strathive-data-agent/admin"
python_bin=/opt/strathive/python/bin/python3.14
"$python_bin" -IB "$admin/data_agent.py" plan --skill "$admin/SKILL.md"
"$python_bin" -IB "$admin/data_agent.py" install --skill "$admin/SKILL.md"
strathive-data-agent --check
```

权限和版本回退见[第四轮运维记录](../F001-data-service/第四轮实施与运维.md#4c-维护与发布)。
