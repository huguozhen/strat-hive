# 03　操作契约与授权

[返回总览](README.md) · 以下接口均为目标设计，示例不能直接用于 v0.4.3。

## 工具变化

统一使用 `strategy_id`。除创建、派生结果和列表外，用编号指定策略，工具不接受“唯一运行”“最新运行”或按名称猜测。所有写入必填 `request_id`，下表略去共用参数。金额以十进制字符串传递，时间带时区。

| 旧入口 | 目标入口及关键输入 | 结果与限制 |
|---|---|---|
| strategy_create、run_create | `strategy_create(title, description?)` | 建一个草稿。拒绝 definition、account_id、cash 和版本。彻底移除 run_create |
| 无 | `strategy_fork(source_strategy_id, title, from_version? 或 from_revision?, description?)` | 二选一，冻结来源并返回新草稿、v1、来源摘要。只允许读取获授权的方法 |
| strategy_query、run_query | `strategy_query(strategy_id?, view?, version?, as_of?, offline?)` | 无编号列可见摘要；有编号默认 detail，可选 definition、versions、activities、monitoring、history。version 只用于 versions；as_of、offline 仅用于支持的视图 |
| strategy_update | `strategy_update(strategy_id, expected_revision, title?, description?, definition?, restore_version?, reason?, review_id?)` | definition 整份替换，restore_version 复制历史定义，二者互斥且须附理由。实质变更自动生成并启用新版本，返回版本号、生效时间、新修订和回退来源。仅改资料不换版 |
| strategy_publish、run_apply_version | 删除 | 没有独立保存、发布、审批、应用或回填动作。正式更新由策略 Agent 一次提交 |
| run_start | `strategy_start(strategy_id, account_id, cash, effective_at, expected_revision)` | 启动沿用当前方法，不另选版本。回显余额、版本和状态 |
| 无 | `strategy_liquidate(strategy_id, expected_revision, reason)` | 管家确认用户决定后发起。返回 liquidating、决定时间、资产快照、缺价、撤回和待核对指令。明确提示不可恢复，需核对外部委托 |
| run_set_state | `strategy_set_state(strategy_id, status, expected_revision, reason)` | 只允许 paused 与 active 互转 |
| run_close | `strategy_close(strategy_id, effective_at, expected_revision, cancel_open_instructions?, handoff?)` | handoff 含目标 strategy_id、expected_revision、cash 和可选 valuations。无目标不得提供移交参数。清仓中只接受无目标且已清空并核对的显式结束 |
| run_activity_add、run_monitoring_configure、run_performance | `strategy_activity_add`、`strategy_monitoring_configure`、`strategy_performance` | 其他业务字段沿用。监控传 expected_policy_revision，绩效返回连续起点、版本时间线和可用的探索、退出、全程盈亏 |
| account_open、account_query | 同名 | 支持 opening_cash；返回 carryover_strategy_id、opening_valuations、valuation_warning 及 current.strategies，纯现金无承接策略 |
| trade_record、trade_query、instruction_submit、instruction_query、event_feed | 同名 | 原 run_id 入参换 strategy_id。按成交或指令编号查询仍从归属策略鉴权 |
| pending_fill_receive、pending_fill_resolve、pending_fill_query | 同名 | candidate_strategy_id 与认领 strategy_id 均应在该账户范围 |
| valuation_query、valuation_complete、review_save、review_query、daily_report | 同名 | 估值选择账户或策略；回补按策略；报告字段、原因、时间线、汇总按策略输出 |
| trade_void_preview、trade_void、trade_correct_preview、trade_correct | 同名 | 预览和更正结果带 strategy_id，核对后续交接影响，禁止借关联指令跨策略 |
| account_update、account_cash_flow | 同名 | 仅维护账户资料及账户出入金，不直接调整策略资产 |
| instruction_revise、instruction_note、instruction_transition | 同名 | 从 instruction_id 查所属策略及动作范围。修订固定决策版本 |
| reconciliation_compare、reconciliation_record、reconciliation_query | 同名 | 账户维度不变，明细里的策略归属统一转换 |

所有嵌套结构、预览、错误、事件卡片和审计视图同步转换。行情及历史数据任务不变。

策略列表返回 id、名称、状态、权限允许的账户标识、当前版本和修订。详情分区为 identity、method、assets、monitoring、origin。method 展示当前生效版本、方法摘要与生效时点；正文按权限在 definition 或 versions 读取。草稿的 assets 为空，清仓中展示退出快照和剩余持仓，已结束策略可读 closing 与历史退出快照。时间线按事件列出生效版本与状态，历史查询不可混入未来事件。草稿绩效返回 unavailable 及 strategy_not_started；缺价保留 missing_opening_valuation 等原因。详情不内嵌全部成交或完整账户。

## 一条可测试的调用链

下列 JSON 每项代表一次工具调用。假设账户 7 可用现金充足，创建返回 id 42、revision 1。调用由拥有相应职责的不同身份完成，每次从上一步读取实际修订，示例中的编号仅用于说明。

```json
[
  {"strategy_create":{"title":"WorkBuddy","description":"委托 WorkBuddy 自主探索","request_id":"s1"}},
  {"strategy_start":{"strategy_id":42,"account_id":7,"cash":"1000.00","effective_at":"2026-12-14T09:00:00+08:00","expected_revision":1,"request_id":"s2"}},
  {"strategy_update":{"strategy_id":42,"definition":{"body":"策略 Agent 提交的首版","parameters":{},"resources":[]},"reason":"首次确定方法","expected_revision":2,"request_id":"s3"}},
  {"strategy_fork":{"source_strategy_id":42,"from_version":1,"title":"独立试验","request_id":"s4"}}
]
```

s2 后策略 42 的现金为 1000，版本为空。s3 后 v1 已生效，修订号为 3。s4 后只有 42 有原资金，新策略 57 是采用本地 v1 的草稿。若用户只要草稿，即使提到了预计预算也停在 s1，说明预算尚未划拨。

以下为两条互斥的后续路径，假设源策略此后已有持仓，主体修订仍为 3。

**路径 A，结束探索并逐步清仓。** 管家说明不可恢复，确认后调用

```json
{"strategy_liquidate":{"strategy_id":42,"expected_revision":3,"reason":"用户决定终止探索","request_id":"exit-1"}}
```

仍在 42 记录后续减仓指令和真实成交。清空持仓、核清待办后重新查询修订号。假设此时为 4，实际结束时点如下。

```json
{"strategy_close":{"strategy_id":42,"expected_revision":4,"effective_at":"2026-12-16T16:00:00+08:00","request_id":"exit-2"}}
```

**路径 B，直接交接。** 若用户选择由 57 接管，42 尚未进入清仓，直接执行

```json
{"strategy_close":{"strategy_id":42,"expected_revision":3,"effective_at":"2026-12-14T16:00:00+08:00","handoff":{"strategy_id":57,"expected_revision":1,"cash":"600.00"},"request_id":"handoff-1"}}
```

交接须具备 [领域规则](01-domain.md) 中的全部条件。仅派生时不发送上述终止命令。缺价告警表示已记账，不得改请求号重做。

## 角色与范围

操作能力和对象范围同时满足才可调用。默认角色分配如下，授权仍由运维在服务机签发。

| 能力组 | 管家 | 策略 Agent | 额外检查 |
|---|---|---|---|
| strategy_read | 是 | 是 | 按策略范围列示；只读本策略的相关事实和方法 |
| deployment | 是 | 否 | 全局建档、派生、开户与日报；派生另需源方法读取权 |
| strategy_edit | 否 | 是 | 正式更新方法或回退并立即生效。仅显式获授的策略 |
| account_read、account_write | 是 | 否 | 启动、决定清仓、结束、交接、监督、补价、对账需相应账户及目标策略权限 |
| strategy_decide | 否 | 是 | 提交、修订、撤回己方指令和活动记录；清仓中仅允许减仓决策，改派 Agent 也受此限 |
| strategy_record、trade_change | 是 | 否 | 暂停恢复、记录成交、用户答复、复盘及更正；权限检查覆盖关联对象 |
| market_read、market_watch | 是 | 是 | 保持原行情范围 |

- 删除 `--run` 和授权中的 runs。`--strategy 42` 在草稿和启动后始终有效。旧 run_read、run_decide、run_record 分别迁到 strategy_read、strategy_decide、strategy_record；旧 strategy 组拆为读和编辑，不能借编辑权建档。账户写入权不授予方法编辑权。清仓与结束都不授予自动下单能力。
- 全局管家可操作草稿。账户范围仅覆盖已绑定该账户的策略账务，不隐式授予方法编辑、其他策略或未绑定草稿。非全局启动须有显式草稿范围和目标账户权限；交接再查源、目标及同账户。派生不自动授权给源 Agent。
- 只有策略范围时，隐藏账户余额、其他持仓、对账详情、兄弟策略、未经授权的来源名称和链接。允许在策略自身看到派生方法及摘要。ID 缺失和越界对受限用户统一返回 forbidden。工具列表、HTTP、事件过滤、按关联 ID 查询和重试回执必须使用同一套判定。
- 账户约束与方法参数不得互相覆盖。管家提供中性委托，策略 Agent 负责方向、方法与迭代。用户明确的限制需要保留原意；现有结构不支持的约束提示只能人工核查，不能声称已经自动执行。

## 协议切换、幂等与事件

1. MCP 更新工具描述与参数模型，拒绝旧字段及混合输入。脚本接口切换至 `/api/v2/tools` 及同前缀调用路径。HTTP 只开放原范围内的行情、读操作及策略决策，管家记账、版本和生命周期写入仍仅 MCP。旧业务路由停用，脚本与服务同批升级。
2. 以调用身份、request_id 为键，对协议代际、操作和规范化业务输入做指纹。同键同参返回原回执，先重新检查当前授权；同键异参返回 request_conflict。重复调用先查回执再检查可变状态和修订。超时重试沿用原键；修订冲突须重读、确认意图后用新键。更正预览沿用只读语义，生成 preview_id 后回滚试算，不占用写入请求号。
3. 使用 invalid_input 表示旧字段、坏时间或歧义选择，ledger_conflict 表示非法状态、跨账户交接或不可重放，revision_conflict 表示过期修订及预览，busy 表示账本并发变化。仅取价缺失时返回成功和警告，不伪造失败。
4. 清仓时按原协议通知指令撤回或暂停，状态事件另记清仓决定。保留 instruction.* 名称、相同事务发事件、事件编号、投递签名、游标、重试及排除订阅方自身事件的规则。新信封标明 schema_version=2，data.strategy_id 为唯一主体编号。摘要中旧 strategy_name 与 run_name 合为事发时策略名。事件源、过滤 SQL、通知卡、投递查询、日志和管理端统计一起切换。禁止再次推送已成功事件。迁移中的未决投递见[切换方案](04-cutover.md)。
5. 两份 Skill、角色说明、脚本示例和运维命令同步改。保留 `data history run`、执行记录 execution_id 及进程运行状态，它们从未表示策略身份。
