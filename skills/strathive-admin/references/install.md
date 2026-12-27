# 安装、升级与 OpenClaw 协作

本指南供服务机上的 Agent 使用。适用于 Ubuntu 24.04 x86-64 与 StratHive v0.5.0 及以后的正式版。用户只说"安装"或"升级到最新正式版"时，按本文从第 1 步开始。升级旧账本的停写、转换和切换见[升级](upgrade.md)。

## 规则

- 只执行用户授权的操作。下列步骤要先说明影响，取得同意后再执行：安装或替换软件包、停止或启动服务、改动 OpenClaw 配置、签发或撤销凭证、切换账本、删除定时任务。
- 需要 `sudo`、飞书后台操作、银河账号密码或业务判断时，停下来请用户处理或回答。不要猜测。
- 不在对话、报告或命令行参数中输出令牌、密钥、银河密码和飞书 App Secret。只引用文件路径。令牌和密钥文件权限为 600，目录为 700。
- 每完成一步，在工作目录的 `progress.md` 记一行，写明步骤、时间、结果和产生的文件。中断后从这份记录继续。
- 所有 `strathive` 命令返回 JSON。`ok` 为 `false` 时，按 `error.code` 处理，不要绕过检查。

## 1. 识别环境

```sh
uname -m; . /etc/os-release; echo "$ID $VERSION_ID"
dpkg-query -W -f='${Version}\n' strathive 2>/dev/null || echo "未安装"
command -v strathive openclaw
openclaw --version 2>/dev/null
ls -la "${XDG_CONFIG_HOME:-$HOME/.config}/strathive" 2>/dev/null
```

要求 `x86_64` 和 `ubuntu 24.04`，否则停止并告知用户。

| 现场 | 结论 | 去向 |
|---|---|---|
| 没有安装包，也没有 `~/.config/strathive` | 新装 | 第 2 步，然后第 3、4 步 |
| `strathive db inspect` 的 revision 为 1000 或 1001 | 单策略账本升级 | 按[升级](upgrade.md)末尾“单策略账本升级”处理 |
| 在格式 1002 账本上增加用户决策、投资助理或策略盯盘 | 协作能力升级 | 按[用户决策与投资助理升级](upgrade.md#用户决策与投资助理升级)处理，保留原账本和策略 |
| 已装版本低于目标版本，或有配置目录但命令不存在 | 升级 | 先按[升级](upgrade.md)完成盘点、停写和备份，再回第 2 步 |
| 已装目标版本，`strathive db inspect` 的 `format` 为 `strategy` | 已升级 | 读取 `progress.md`，补完未完成的步骤，执行第 5 步验收 |
| `strathive` 来自源码目录或其他路径 | 无法判断 | 停止，询问用户 |

`strathive --version` 从 v0.5.0 起可用。旧版没有这个命令，以 `dpkg-query` 的结果为准。

## 2. 获取并校验安装包

工作目录统一放在 `~/strathive-upgrade/<日期时间>/`，权限 700。用户提供了已下载的发布目录时，直接使用该目录，跳过下载。

```sh
W="$HOME/strathive-upgrade/$(date +%Y%m%d-%H%M%S)"; install -d -m 700 "$W/release"; cd "$W/release"
TAG=$(curl -fsSL https://api.github.com/repos/huguozhen/strat-hive/releases/latest \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["tag_name"])')
curl -fLO "https://github.com/huguozhen/strat-hive/releases/download/$TAG/strathive_${TAG#v}_amd64.deb"
curl -fLO "https://github.com/huguozhen/strat-hive/releases/download/$TAG/SHA256SUMS"
sha256sum -c --ignore-missing SHA256SUMS
dpkg-deb -f "strathive_${TAG#v}_amd64.deb" Package Version Architecture
```

`sha256sum` 必须对 `.deb` 输出 `OK`。包名应为 `strathive`，架构 `amd64`，版本与标签一致。任一不符就删除下载的文件并停止。

安装前先读包内与该版本匹配的指南。若与你正在使用的这份不同，以包内为准：

```sh
dpkg-deb -x strathive_*_amd64.deb "$W/package"
ls "$W/package/usr/share/strathive/skills/strathive-admin/references/"
```

请用户授权安装。可以由用户在终端执行，也可以在用户批准后由你执行：

```sh
sudo apt install "$W/release/strathive_${TAG#v}_amd64.deb"
strathive --version
```

升级时，在用户授权前必须已完成[升级](upgrade.md)的第 1 至 3 步。

## 3. 新装：账本、数据源和服务

有银河星耀数智账号时，请用户在终端运行 `strathive setup`，自行输入账号密码。没有账号时，可用公开证券目录：

```sh
strathive setup --ledger "$HOME/.local/share/strathive/ledger.sqlite3" --new --source public
strathive db inspect
```

`--ledger` 打开已有的单策略账本，加 `--new` 则新建。`--source keep` 保留现有数据源。银河账号只能在交互向导中输入。历史组件可选，需要时另行执行 `strathive data history install`。

启动业务服务。只给本机 Agent 使用时只监听回环地址：

```sh
strathive remote service register --listen 127.0.0.1:8765
strathive remote service enable
strathive remote service status
```

`remote serve` 和 `remote service register` 默认启用 `--performance-stage archive`。该阶段留存日档，可比较和保存期间报告，默认不投递。切换顺序与原有订阅恢复见[升级说明](upgrade.md#单策略账本升级从格式-10001001-升至-1002)。用 `strathive remote status` 核实实际阶段。

没有图形登录的服务机需要 `loginctl enable-linger "$USER"`，用户服务才能开机运行。命令提示需要授权时，请用户执行。

只用外部投资经理、不用 OpenClaw 时，到此为止。为每条策略签发单策略凭证即可，见 [服务、授权与账本维护](service.md)。

## 4. OpenClaw 协作

### 前提，由用户完成

1. 已安装 OpenClaw，已完成 `openclaw onboard`，主 Agent 能正常对话。保留模型和鉴权，先核实[飞书回复与插件升级](#飞书回复与插件升级)。
2. 飞书自建应用已接入这个 OpenClaw，启用消息长连接。应用需要以下权限：收取用户私聊消息和群 @ 事件、读取单条消息、发送消息、创建群。若要在投资经理群里免 @ 对话，还需开通接收群内全部消息的权限（敏感权限，通常要管理员审批），默认不需要。指令加急需要开通并发布 `im:message.urgent`，并允许机器人在指令群加急自己发出的消息。仅使用应用内加急，目标固定为交易员。加急失败时保留普通通知和日志，禁止重发交易指令来测试。
3. 用户创建“指令中台”私有群，邀请机器人。群成员能看到指令，只有指定用户能作出业务答复。

4. 本机已有 Hermes 或其他接收推送的服务时，先确认端口：`ss -ltnp | grep -E ':8644\b'`。8644 被占用时，为协调进程另选一个空闲端口，下文的 `port` 和推送地址一起改。不要为了腾端口停掉别的服务。

由你查出两个编号，请用户确认：

```sh
openclaw directory self --channel feishu                 # 指定用户的 open_id，形如 ou_…
openclaw directory groups list --channel feishu          # 指令中台群 chat_id，形如 oc_…
```

查不到时，请用户从飞书开放平台或群设置中提供，不要猜测。

### 业务凭证与推送

```sh
D="$HOME/.config/strathive-bridge"; install -d -m 700 "$D"
strathive remote agent grant assistant --role assistant --all-objects --token-file "$D/assistant.token"
strathive remote agent grant desk --role instruction --all-objects --token-file "$D/desk.token"
strathive remote notify add desk --agent desk --url http://127.0.0.1:8644/webhooks/strathive --secret-file "$D/webhook.secret"
```

升级时，凭证和订阅名称按[升级](upgrade.md)第 8 步的换发计划确定。保留原订阅名，账本中的推送进度才能沿用。

### 协调进程配置

写入 `$D/config.json`。文件中只有路径和编号，没有密钥。

```json
{
  "instance": "home", "subscription": "desk", "port": 8644,
  "mcp": "http://127.0.0.1:8765/mcp",
  "owner": "ou_指定用户", "desk": "oc_指令中台群",
  "assistant_token": "/home/<用户>/.config/strathive-bridge/assistant.token",
  "instruction_token": "/home/<用户>/.config/strathive-bridge/desk.token",
  "webhook_secret": "/home/<用户>/.config/strathive-bridge/webhook.secret",
  "openclaw": "openclaw",
  "skills": "/usr/share/strathive/skills",
  "admin_skill": true, "issue_credentials": true
}
```

- `owner` 填已核实的指定用户的飞书 open_id。只有这位用户可以在私聊或指定群中发起获授权的操作。
- `instance` 由小写字母、数字和连字符组成。设定后不要更改，投资经理的 Agent ID 由它和策略 ID 派生。界面上显示为“投资经理 · 策略名（#ID）”，策略改名后自动更新。
- 使用默认 OpenClaw profile 时，不填 `openclaw_profile` 和 `openclaw_config`。使用独立 profile 时，填 `"openclaw_profile": "名称"`。
- 协调进程默认使用 OpenClaw 中已配置的飞书应用凭证，不需要再次提供。若 OpenClaw 用其他方式保存凭证，`check` 会报告 `feishu.credentials` 失败。此时请用户把 `FEISHU_APP_ID` 和 `FEISHU_APP_SECRET` 写入 `$D/feishu.env`，权限 600。不要让用户把密钥发到对话里。
- `admin_skill` 为 `false` 时，不给管家安装运维 Skill。`issue_credentials` 为 `false` 时，投资经理、投资助理和用户确认凭证均由运维手工签发。需要用户决策功能时先核对下文[投资助理](#投资助理)的独立授权。

### 安装到 OpenClaw

先预演，核对 `changes` 和 `feishu_replies`。飞书只允许指定用户私聊，默认群里需 @ 机器人，私聊按人分会话。安装新增指令中台 Agent、加载 StratHive 插件并检查飞书引用行为。只汇报脱敏变更，勿贴出完整配置或路由。

```sh
strathive-bridge install --config "$D/config.json" --dry-run
```

`feishu_shared` 表示飞书发送人授权中还有其他人。请用户决定：移除其他人，或者另建一个专用的 OpenClaw profile 和机器人。确认后安装并检查：

```sh
strathive-bridge install --config "$D/config.json"
openclaw config validate
strathive-bridge register-service --config "$D/config.json"
openclaw gateway restart
```

安装会准备飞书插件，将管家 Skill 和运维 Skill 复制到主 Agent 工作区，将指令中台 Skill 复制到中台工作区。OpenClaw 配置有变化时，写入前会把原配置备份到 `$D/backups/`。升级前另行备份各工作区的个性化内容。

### 飞书回复与插件升级

普通对话和引用留在原会话，用户已进入话题时可继续讨论。安装为当前账号关闭自动开话题和额外分块投递，保留流式卡片模式、原群、原会话及直接引用。旧群确认 `chat_mode=group`、`group_message_type=chat`。若有通配或逐群覆盖，先核对有效配置，勿强行改群模式或按话题切分策略会话。

部分官方飞书插件把普通引用的 `root_id` 当成话题标记，单关配置仍会开话题，见 [OpenClaw #193140](https://github.com/openclaw/openclaw/issues/193140)。Bridge 用同一 profile 的 `openclaw plugins inspect feishu --json` 核实来源。识别到受影响实现时，安装在 `$D/feishu-compat/` 下生成按内容区分的独立副本。仅将群聊判定改为有 `thread_id` 或话题群中有根消息。保留原安装包，使用 `plugins.load.paths` 选择副本。该插件作用于本 profile 的所有飞书账号。不要把它与其他业务共用。已识别的原生修复不需要改写。未知实现会停止安装，须核对新版本后更新适配，不要硬套旧补丁。

**单独维护飞书插件。** [OpenClaw 更新命令](https://docs.openclaw.ai/cli/plugins/uninstall-and-update)会跳过显式路径选中的插件。更新宿主前核对配套插件版本和安全更新。在隔离目录准备来源已核实、包含依赖的官方 `@openclaw/feishu` 完整安装目录，令 `FEISHU_SOURCE` 指向该目录。不要直接替换正在加载的副本。

```sh
strathive-bridge install --config "$D/config.json" --feishu-source "$FEISHU_SOURCE" --dry-run
```

预演核对版本、加载路径和其他变更。在授权空闲窗口做好配置、程序、Skill 和投递状态备份，停止 Bridge 后去掉 `--dry-run` 安装。执行 `openclaw config validate`，用同一 profile 的 `openclaw plugins inspect feishu --runtime --json` 核实选中的目录、版本、`loaded` 状态。确认 Gateway 重载并连上飞书，再启动 Bridge，运行 `strathive-bridge check`。CLI 检查不能证明运行中的 Gateway 已重载。隔离群验证普通引用不产生话题、已有话题能延续、模拟确认单直接引用可核验。不得在真实群试发。

回退时恢复原飞书加载路径及相关展示配置，保留其他变更，按上述流程重载并复验。保留旧副本和投递回执，不回拨游标。研究卡只允许托管经理在约定的本群直发，使用卡片 JSON 2.0，需飞书客户端 7.20 或更高版本。若还要退回旧 Bridge，先停用研究卡入口并核实 `watch.db` 中没有待投递、发送中或结果未知的研究卡，旧程序不能消费新格式。切勿将结果未知的卡片转换成文字补发。

### 安排策略

先确认策略由谁决策，再安排协作角色。

- **用户决策**时可不配助理，或通过 `managed` 模式及 `advisor` 角色增聘该策略的投资助理。没有助理也能启动用户决策策略。
- **经理托管（managed）**时由 OpenClaw 投资经理负责，自动建私有群并邀请用户，用户可自行邀请家人旁听。
- **外部（external）**：由其他平台的投资经理负责，只签发单策略凭证。凭证文件为 `$D/credentials/<Agent 名>.token`，由用户转交给该平台。
- **暂不安排**：不做任何操作。

在协调服务启动之前登记，或者先停止服务（`systemctl --user stop strathive-bridge`）再登记：

```sh
strathive-bridge register --config "$D/config.json" --strategy 5 --mode managed
strathive-bridge register --config "$D/config.json" --strategy 8 --mode external
strathive-bridge status --config "$D/config.json"
```

### 投资助理

先核实当前版本支持 `strathive remote agent grants` 中的 `advisor` 角色和 `owner_bridge` 授权。两者权限不同，不能与投资经理 `strategy`、管家 `assistant` 或中台 `instruction` 合并使用。

**独立用户确认。** 安装时 `issue_credentials=true` 会创建或复用 `$D/owner.token`，配置中的 `owner_token` 可改用其他私有绝对路径。`--dry-run` 不签发。仅由 Bridge 持有这份凭证。目录权限 700、文件权限 600，禁止放到工作区、Git、Agent 提示词、脚本参数或通用环境变量中。手动管理凭证时在启用用户决策前以服务账号签发一次，示例名称对应 `instance=home`。

```sh
strathive remote agent grant owner-home --grant owner_bridge --all-objects --token-file "$D/owner.token"
strathive-bridge check --config "$D/config.json"
```

核对 `mcp.owner`。若已有授权但文件缺失，先核查原路径和备份，不能靠重复签发或擅自轮换解决。启用前确认主机使用单一受信任的操作系统账号，工作目录校验不能隔离同账号下的不可信程序。

**本人办理。** 本人明确要求办理且条件齐全时，管家或本策略助理通过 `owner_execute` 一次办理。身份来自平台，讨论、转述、定时任务和盯盘信号不能代替本人授权。用户希望先审阅才发确认单。

**可选确认单的飞书消息核验。** 在专用测试环境验证机器人能向用户私聊和策略群发文字，按消息 ID 回读原文。启用插件的 `message_received` 钩子，确认时优先传用户回复的消息 ID。Bridge 可从本会话的入站记录唯一定位确认回复。两者都缺少时才依赖近期消息列表权限。带更新标记的消息须与首次入站的正文摘要、时间和引用一致，Bridge 重启后缺证据时请用户重新发送。核对返回的会话、消息 ID、用户 open_id、时间、文本和引用关系。消息读取失败时保留待确认状态，不得改为接受模型声明或跨群转发。投资助理群默认需要 @，免 @ 另核实接收群内全部消息权限。纯盯盘直发只使用本策略群的既有发送权限，不发加急。

**增聘。** 新建用户决策策略传 `decision_owner=user`。本人明确指定原策略增聘时，直接用 `strathive_host register`，传 `role=advisor`、`mode=managed`。无冲突的 `legacy` 策略随任职在同一事务中记录用户决策归属，单独认领才用 `claim`。其他经理及凭证冲突单独交接。持仓和在途在接手时核对，不重启、不重置业绩或方法。

服务运行时由管家执行 `strathive_host`，传 `{"op":"register","strategy":5,"role":"advisor","mode":"managed"}`。离线维护期间可在 Bridge 停止、Remote 和 Gateway 正常时用以下命令。命令会登记并配置真实群，只按已授权策略执行。

```sh
strathive-bridge register --config "$D/config.json" --strategy 5 --mode managed --role advisor
strathive-bridge status --config "$D/config.json"
```

手动签发时，登记停在 `credential` 并提示 `grant_required`。核对登记返回的 Agent ID，填写下方 `AGENT` 后签发本策略的受限凭证。再次同步沿用原登记。

```sh
install -d -m 700 "$D/credentials"
strathive remote agent grant "$AGENT" --role advisor --strategy 5 --token-file "$D/credentials/$AGENT.token"
```

确认 `step=ready`、`role=advisor`、`active=true`、策略查询 `identity.advisor` 和群会话一致。实际加载的两项 Skill 为 `strathive-advisor`、`strathive-data-service`，查看 `welcome` 核对首次接手清单投递。研究记录与交接资料放在本任期工作区 `strategy/`，盯盘用 `TOOLS.md` 中的 `--watch` 命令。用户确认记录、策略任职、盯盘投递分别检查 `$D/owner.db`、`$D/hosting.db`、`$D/watch.db` 和账本。只读检查不能触发真实群测试或代交。

**解聘。** 正常交接前由原助理核查 `market_watch_status`，用 `market_watch_set`、对应版本和 `items=[]` 释放不再需要的行情登记。紧急撤权后未释放的登记核查到期情况，勿恢复旧凭证。管家用 `list` 核实当前身份后，执行 `{"op":"dismiss","strategy":5,"expected_agent":"当前助理ID"}`。离线命令为 `strathive-bridge dismiss --config "$D/config.json" --strategy 5 --expected-agent "$AGENT"`。检查 `step=dismissed`、旧凭证撤销、原生 cron 停用、群路由解除及盯盘进程退出。在途券商委托、非 OpenClaw 任务、独立脚本另行核实和处理。重聘后沿用原策略和原群，新任职得到新身份与工作区，接手前任 `strategy/` 资料，不复制符号链接。先核实检查进度和漏看时段，再恢复计划。

### 投资经理

托管经理是功能完备的 Agent，在自己的工作目录 `$D/workspaces/<Agent 名>/` 中读写文件、执行命令、联网检索、使用 Skill，自己安排看盘和汇报的定时任务。方向明确后，经理主动安排并验证唤醒任务，管家按约定独立核查。登记成功不能证明这些任务已经运行。业务边界写在经理的 `AGENTS.md` 和 Skill 中：只操作本策略及其资金，账本只通过 `strathive_call` 读写。经理所用的 Agent 自带成熟的沙箱能力时，可以按需开启，没有不强求。

Bridge 将 `strathive-manager-openclaw` 复制到托管工作区。使用独立 Data 时，另从实例 Data 仓库的 `skills/strathive-data-service/` 安装完整消费 Skill 到当前 OpenClaw 配置的共享 Skill 目录，包含脚本。已有共享安装时直接复用，避免在工作区留下遮蔽共享更新的副本。用当前配置的 `openclaw skills list --agent <经理ID> --eligible` 和经理实际反馈核对两项名称。外部经理在自己的平台安装和更新 `strathive-manager` 与 `strathive-data-service`。不要授予数据维护 Skill 或上游凭证。

`register` 支持 `runtime`、`model`、`thinking` 和 `display_name`。经理专属设置写入该经理的 models 和 thinkingDefault。检查群会话是否覆盖默认值。Bridge 首次登记核对两项 Skill，优先复用共享消费 Skill。未安装时可从配置 data_skill 指定的完整目录或本实例 Data 工作区仓库复制。升级前备份工作区，旧版托管经理 Skill 自动移到 Bridge 的 backups。仅首次新聘的托管经理自动发送欢迎消息。

用 `list` 检查投递与唤醒情况。`step=ready` 表示登记就绪，欢迎消息以 `welcome=sent` 为准。若为 `unknown`，先核实原任务已结束且群里没有收到消息，再由管家调用 `retry_welcome`。查看 `review` 核对经理的下次唤醒安排和实际执行记录。Bridge 自动更新检查结果，不触发管家对话。

协调进程只维护经理条目中的工作目录、业务工具和默认显示名，以及 `AGENTS.md` 中 `strathive:begin` 到 `strathive:end` 之间的内容。用户为某个经理单独设置的模型、运行时（例如 `claude-cli`）、身份和自定义名称都会保留。

**经理使用 Claude Code（`claude-cli` 运行时）时**，OpenClaw 启动 `claude` 时不读取用户的 `~/.claude/settings.json`，那里的登录令牌不会生效，经理会报 `Not logged in`。需要为该经理登记 OpenClaw 的 Anthropic 认证：

1. 请用户停止网关：`openclaw gateway stop`。这条命令要求网关离线。
2. 请用户在自己的终端执行 `openclaw models auth paste-token --provider anthropic --agent <Agent 名> --profile-id anthropic:claude-oauth`，按提示粘贴令牌。令牌不要发到对话里。
3. 启动网关：`openclaw gateway start`。然后在该经理群里发一条消息，确认它能回复。

经理群默认需要 @ 机器人。用户要求免 @ 时执行 `strathive-bridge mention --config "$D/config.json" --strategy 5 --require-mention off`，恢复用 `on`；协调服务运行时会报 `busy`，改由管家在飞书私聊中用 `strathive_host` 的 `mention` 设置。`check` 的 `openclaw.agents` 会列出免 @ 的群。

重复执行不会重复建群或签发凭证，只补缺失的部分。`step` 停在 `group` 且报 `group_uncertain` 时，表示建群结果未知。请用户在飞书中查看是否已有这个群：有的话用 `bind --chat oc_…` 绑定，没有的话再重试。服务运行后，管家在飞书私聊中也可以用 `strathive_host` 登记。

### 启动

```sh
systemctl --user enable --now strathive-bridge
```

仅在隔离环境和专用测试群执行 `strathive remote notify test desk`，核实收到消息。测试消息不能用来回复指令。生产环境只读核对订阅、游标和既有回执。

## 5. 验收

```sh
strathive --version
strathive db inspect --summary
strathive remote status
strathive remote agent list
strathive remote notify list
strathive schedule status all
strathive-bridge check --config "$D/config.json"
```

`check` 返回的 `ok` 必须为 `true`。各项含义如下：

| 检查项 | 失败时 |
|---|---|
| `file.*` | 文件缺失或权限过宽。用 `chmod 600` 修正，不要查看文件内容 |
| `feishu.credentials` | 见上文 `feishu.env` 的说明 |
| `openclaw.feishu_replies` | 核实有效账号和群覆盖、选中的飞书插件、兼容副本完整性。见[飞书回复与插件升级](#飞书回复与插件升级) |
| `openclaw.validate`、`openclaw.plugin`、`openclaw.agents` | 重新执行 `install --dry-run` 查看差异。`stale_paths` 列出旧版本插件路径，需请用户确认后移除。`wrong_account` 列出没有指明飞书账号的群绑定，这些群的消息会被主 Agent 接走；`ownership` 表示多 Agent 配置缺少归属规则，OpenClaw 会拒绝加载。这两种情况重新执行 `install` 即可修正，经理群在下一轮同步时修正 |
| `mcp.assistant`、`mcp.instruction` | 业务服务未运行或凭证角色不对。用 `remote status`、`remote agent list` 核对 |
| `mcp.owner` | 核对用户确认凭证的路径、文件权限、独立授权和实际工具。未配置且没有投资助理时显示警告 |
| `hosting.access` | 核对托管策略工作区 TOOLS.md、角色 Skill、凭证权限和单策略范围、双向许可、用户私聊与策略群会话、数据中台路由和离任撤权。缺少私聊会话时请指定用户主动联系管家。不要显示凭证或完整会话键 |
| `notify.subscription`、`notify.single_receiver` | 指令推送必须有且只有一个接收端，地址为本机协调进程的端口 |
| `hosting.assignments` | `failing` 列出失败的策略和步骤，按上一节重试 |
| `openclaw.cron` | `leftovers` 列出 0.5.0、0.5.1 由 StratHive 建的检查和汇报任务。协调进程运行时会自动删除，仍有残留说明对应策略同步失败，见 `hosting.assignments` |
| `coordinator.single` | 协调进程未运行 |
| `coordinator.service`、`strathive.service` | 警告：服务未启用自动运行 |
| `openclaw.main_tools` | 警告：管家仍能执行本机命令，见下节 |

验收报告按[升级](upgrade.md)末尾的格式输出。

## 6. 权限边界

| 阶段 | 需要的权限 |
|---|---|
| 安装与升级 | 主 Agent 能执行本机命令。`openclaw onboard` 默认的 `tools.profile=full` 即可。`apt install` 和 `loginctl enable-linger` 由用户授权执行 |
| 日常 | 管家只用 `strathive_call`、`strathive_host` 和 `sessions_send`，不能执行命令、读写任意文件或给任意对象发消息。指令中台仅使用记账和查询专用工具。经理通过 `strathive_call` 只管理一条策略，可使用自身工作区工具，向管家 main 和已配置的数据中台发送内部消息 |

验收完成并输出报告后，询问用户是否收紧管家的权限。这是最后一步：执行后，当前会话可能立即失去执行命令的能力。

```sh
strathive-bridge permissions --config "$D/config.json" --level daily --dry-run
strathive-bridge permissions --config "$D/config.json" --level daily
```

以后需要维护时，由用户在终端执行 `strathive-bridge permissions --config ~/.config/strathive-bridge/config.json --level admin`，暂时恢复安装时的权限，完成后再改回 `daily`。安装运维 Skill 本身不授予任何系统权限。

## 飞书指令卡和文字记账

使用现有 OpenClaw 飞书自建应用，按绑定的群投递。确认机器人可以发送和更新自己的消息。引用卡片 @ 机器人说明实际成交数量和价格，也可直接发送人工成交。一条消息可以包含多笔，交易理由可后补。

如需使用按钮，在飞书开发者后台的“事件与回调”启用长连接回调，订阅卡片回传交互 `card.action.trigger` 并发布配置。复用 OpenClaw 飞书通道，无需另开长连接。点击“记录成交”后由中台询问实际成交。若按钮无响应，直接引用卡片 @ 机器人回复。

升级时先停 Bridge，按升级指南执行 `strathive-bridge install` 刷新插件、工具授权和中台工作区。先重启 OpenClaw Gateway 加载校验消息是否来自指定用户的新插件，再启动 Bridge 开放经理到管家的通信。用 `strathive-bridge check` 核对配置，实际查询一笔历史成交，核对中台可读取工具返回值。不要在生产账本提交虚构交易。

### 指令主卡升级与排查

先备份 desk.db、配置和工作区，在副本中用模拟飞书演练。按实例、目标群及指令核对旧 delivery 和 instruction_view。首次运行时最近的已知卡成为主卡，其他已知卡标为失效。旧文本及无视图消息保留引用，空回执需核对，勿按猜测补发。更新实际工作区的 SKILL.md 和中台 AGENTS.md 生成部分，保留个性化内容。同步升级 Remote、Bridge 和插件，不改业务账本格式。

Remote 的 delivered 只表示 Bridge 接收。核对 desk.db 中 main_card 的 state、error、due、failures，obsolete_card 的 done 和 card_notice 的 status。ready 表示有主卡回执，text 为降级提示，legacy 为无卡片视图的历史消息，closed 为首次发布前已结束。unknown 表示首次发送结果待核，先在原群核对，禁止重置游标或直接重发。已删除或超出编辑期限的卡需人工核对。回退时保留主卡映射、投递记录、成交及游标，禁止直接恢复旧发送路径重复投递。

### 新聘托管经理或更换模型

升级时更新 Bridge、OpenClaw 插件和管家 Skill，备份 OpenClaw 配置。用服务账号和相同 profile 操作。日常显示名与内部 ID 独立，保留原工作区和群会话。

1. 按经理选择 openclaw、codex 或 claude-cli，保留共享默认值。使用 codex 时通过 openclaw plugins list 检查插件，缺失时安装官方 @openclaw/codex 并启用 codex。按所选认证方式执行 openclaw models auth login --provider openai，或按插件配置核对 Codex 登录及 homeScope。使用 claude-cli 时检查服务 PATH 和上文 Anthropic 认证。不要把凭证发给管家。共享模型有其他使用者时先核对影响。
2. Bridge 在运行时优先用管家的 strathive_host register。用 CLI 时需先停协调进程，以 strathive-bridge register --config 配置路径 --strategy 5 --mode managed --model 提供商/模型 --runtime codex --thinking high --display-name 自由探索经理 登记。登记前只核对配置，Gateway 加载后核对实际会话。用 verification_warning 排查 Skill 可见性、会话元数据和推理档位。models status --agent 可能不识别原生 Codex 的登录，勿据此重置认证。核对实际运行、迎新和群投递结果，失败时按该身份排查插件、登录及投递权限。操作完成后恢复协调进程。
3. Bridge 仅按绑定路由，常规入职不改飞书通道。安装时移除群 ID 清单，飞书通道及所选账号使用 groupPolicy=open，groupSenderAllowFrom 和私聊仍只允许本人。升级时核对群级 allowFrom 没有另授他人。其他人 @ 经理不会触发回复，免 @ 也不改变授权。用户决定谁能旁听。群成员可见群内的资产信息、提醒和回复，成员变化不影响接入或投递。Gateway 延迟加载新成员时，`step=gateway` 且无错误表示正在自动续办。若持续未就绪，核对配置锁、热加载设置及 Gateway 日志。无需清理后台任务或重新聘请。用 openclaw gateway call agents.list --json 和 strathive-bridge status --config 配置路径 核对。Bridge 会复用现有群并续办。通过原群确认能回复和查询本策略。换模型后检查原会话的模型覆盖及运行时绑定，必要时另开会话验证，保留原历史。
