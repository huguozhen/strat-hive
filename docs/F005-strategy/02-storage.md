# 02　数据结构与模块边界

[返回总览](README.md) · 目标采用 SQLite、SQLAlchemy 和 Alembic。下文是逻辑结构与约束，字段名供实施对齐。

## 事实与投影

| 记录 | 核心字段 | 约束与事实来源 |
|---|---|---|
| `strategy` | id、name、description、definition、purpose、status、account_id、started_at、closed_at、revision、created_at、updated_at | 一个主键。purpose 为 normal 或 carryover。definition 保存当前定义。状态为 draft、active、paused、liquidating 或 closed。普通草稿账户、起止均空，启动后账户不可变，closed 才有结束时间 |
| `strategy_origin` | strategy_id、source_strategy_id、source_version_id 或 source_revision、snapshot_digest、created_by、created_at | 子策略为主键，来源不可自指，只能为新策略写入。派生 v1 保存实际快照。来源版本须属于源；版本和当前定义修订二选一 |
| `strategy_version` | id、strategy_id、number、name、description、definition、reason、source、created_by、created_at、review_id、restored_from_version_id | 唯一 (strategy_id, number) 和 (strategy_id, id)。创建后只读，普通关联复盘须属本策略 |
| `strategy_version_event` | id、strategy_id、version_id、effective_at、recorded_at、source、reason、review_id | 复合外键约束版本归属。生效历史是已采用版本的唯一依据。无记录代表未指定 |
| `strategy_state_event` | id、strategy_id、status、effective_at、recorded_at、source、reason | 按时点和事件序号还原状态。每策略至多一条 liquidating 事件，后续仅允许 closed。主表状态与起止为同事务维护的当前值 |
| `strategy_exit_snapshot` | state_event_id、actor、cash、positions、prices、missing、ledger_revision、revision、recorded_at | 关联清仓事件，每次补价或历史更正追加修订，唯一 (state_event_id, revision)。保留初始快照与估值来源 |
| `account`、`instrument` | 保留账户、费率、开户时间、初始现金、ledger_revision 及证券快照 | account.current 只是可重建的投影。证券目录依旧独立 |
| `opening_position` | strategy_id、symbol、quantity、unit_cost、position_date、valuation_price、valuation_meta | 唯一 (strategy_id, symbol)，记录建账持仓。期初现金统一写 start，删除旧运行 opening_cash 这一重复来源 |
| `ledger_event` | id、account_id、strategy_id 可空、effective_at、kind、amount、details、successor_strategy_id 可空 | 账户出入金不带策略。start 金额为初始拨款。close 的金额为拨给目标的现金，估值在 details.valuations。目标改为可校验外键 |
| `trade`、`trade_audit`、`trade_fact` | 成交主键沿用事件 ID，归属 strategy_id；待认领用 candidate_strategy_id | 成交、事件、指令必须同策略。同账户外部成交去重不变。审计快照有格式版本 |
| `instruction`、`instruction_revision`、`instruction_event` | 指令归属 strategy_id，修订关联 decision_version_id | 按指令归属校验版本与成交。修订历史不可重写 |
| `strategy_activity`、`strategy_monitoring_policy`、`strategy_review` | 原活动、监督和复盘按 strategy_id 归档 | 保留外部活动去重、独立监督修订号、复盘前后关系、证据摘要和快照 |
| `reconciliation`、`write_request` | 对账仍按账户，回执按调用方与请求号 | 快照和回执带协议代际。业务写和成功回执同一事务 |
| `event_log`、`notification_cursor`、`notification_delivery` | 日志归属 strategy_id，投递以订阅者和事件号唯一 | 原有游标、递增序列、重试及签名语义保留 |

**结构检查。** 对 strategy 声明 (account_id, id) 唯一键，账本事件的源、目标用复合外键指向同一账户；约束 close 才有目标、源目标不同。条件唯一索引保证每个账户至多一项系统承接策略，每项策略至多一次普通 start、一次 close、一次作为交接目标。普通启动与交接启动之间的互斥由同一写事务校验。来源、活动、版本、监督和审计禁止级联删除历史。按账户和策略状态、策略时间线 (strategy_id, effective_at, id)、事件游标及缺价查询建立索引。旧账特殊情况在导入前检测，不能靠放松正常写入规则通过。

### 旧表去向

| 0007 结构 | 新结构 |
|---|---|
| `strategy` + `run` | 合为 `strategy`。删除 system_key、旧 strategy_id 父引用、预选 strategy_version_id 和独立运行名称。legacy_status 原值留在转换报告 |
| `strategy_version`、`run_version_event`、`run_state_event` | 版本按新身份拆分，后两者改为 `strategy_version_event`、`strategy_state_event` |
| `run_activity`、`run_monitoring_policy`、`run_review` | 分别改为 `strategy_activity`、`strategy_monitoring_policy`、`strategy_review` |
| 其他表 | 保留表名，按上表更新引用、唯一键、索引和嵌套结构。新增 `strategy_origin` 和 `strategy_exit_snapshot`。旧请求号拒绝索引可用 `write_request` 中单独的 retired 标记表达，无需保留旧业务模型 |

## 账本重放

沿用 [replay.py](../../src/strathive/core/replay.py) 的账户级重放粒度。按 UTC 保存，相同时点按事件号稳定排序，交易日仍按上海时间判定。

1. 从账户初始现金建账户余额与未分配余额。只纳入截至查询时点已启动的策略，草稿和未来才启动的策略不出现在历史投影。
2. 普通 start 从未分配余额拨款。建账承接在开户时点 start，同时载入 opening_position，账户和承接策略各记一次持仓。普通策略不得自带期初持仓。
3. trade 按历史成交价和已记录费用更新账户与策略，禁止在重放中查询行情或重算历史费率。账户存取款同步更新账户和未分配现金。
4. close 结算源，将现金归还，若有目标则用该事件直接初始化目标和转入持仓，目标不再写第二笔 start。源与目标各写状态记录，目标沿用既有方法，不因交接换版。历史移交时目标尚未存在于当时资产投影，需要先从主表加载其身份。
5. 输出 `current.strategies`，键为策略编号的字符串形式。字段包含 cash、positions、initial_cash、initial_capital、opening_unpriced、closing 和旧账可信度标记。已结束策略当前余额清空，期末快照独立保留。检查现金和数量守恒，任一不成立则回滚。

历史上存在 legacy_allocate / legacy_release 的账本只允许导入重放，不提供新增入口。保留原来的绩效不可算标记。不可据当前余额倒推期初本金。

## 一致性约定

- **对象修订。** 方法、名称、启停、清仓均比较并递增 strategy.revision，一条命令对每个受影响主体只递增一次。交接校验两端修订。指令、监督各自使用独立修订。资产事实写入和估值修复递增 account.ledger_revision。冲突返回 `revision_conflict`，不自动覆盖。
- **写事务。** 先验工具权限和对象范围，再核对回执。写事务内复核权限、状态、来源、余额与修订。统一写入事实、状态、事件、投影和回执，全部成功才提交。任何外部取价在事务外执行，回写比较原账本修订，冲突返回 `busy`。后台下轮重取。
- **自动换版。** 在同一写事务校验状态、权限和修订，比较规范化定义。变更时同步写当前定义、不可变版本与生效事件，返回同一时间戳和新修订。回退在新版本记录同主体的 restored_from_version_id。历史版本事件保留用于查询及导入，不开放独立应用命令。
- **清仓。** 决定时点可在盘中，取该时点有效且不晚于该时点的行情，按现金加逐项持仓市值计量。事务外取价，写入时复核策略、账本、持仓与指令，原子提交状态、快照、指令撤回和通知事件。并发提交或修订指令也须在写事务内重查状态与总量。清仓不动资产。决定后的正常成交不改变边界快照。
- **阶段补价。** 复用 #35 后台调度，单独扫描缺价退出快照。按原时间取可验证的历史价，禁止用此后的收盘价或现价代替盘中价格。缺少历史依据时保留缺价原因。更正影响边界前事实时按原时点重放并追加修订。已知价格不覆盖，更新受影响的阶段与复盘过期标记。
- **派生。** 在同一事务读取指定快照、验证可读和可复制、插入新主体、本地版本与来源。摘要对规范化方法 JSON 计算 SHA-256。禁止共享可变参数对象。派生不修改来源修订，不自动签发权限。
- **更正。** 保持预览后提交。预览绑定操作者、目标、账本修订、关联指令及待认领事实，并显示所有受影响的后续交接方。若更正导致下游持仓不足或历史交接无法重放，拒绝提交。历史补价会使旧预览失效。
- **复盘。** 快照签名覆盖策略状态、生效时间线、账户账本修订、指令、活动、监督、待认领和对账等依据。签名按复盘截止时点截取生效历史及清仓快照修订，单改资料或事后换版不改写过去的绩效。对签名材料使用稳定字段和格式版本，禁止直接以总 revision 代替生效历史。
- **缺价。** 复用 [#35 应用层](../../src/strathive/application/__init__.py) 的取价与回补路径，扫描策略投影中 opening_unpriced，按接收方处理交接。无新增有效价格不写账。原始回执保留当时警告，新查询展示当前结果。

## 代码职责

| 位置 | 重构要求 |
|---|---|
| [core/strategies.py](../../src/strathive/core/strategies.py) | 策略身份、当前定义、快照、来源、生效历史及状态转换规则。消除两次 create 和默认运行选择 |
| [core/ledger.py](../../src/strathive/core/ledger.py)、core/replay.py | 账户和资产事件，启动、结束与交接协调。与策略状态共用事务，纯状态切换不动余额 |
| core/instructions.py、events.py、monitoring.py、trade_facts.py | 通过策略定位事实，更新嵌入 SQL、去重键、文本摘要和可见性过滤 |
| application、reports.py、valuation.py | 组织边界取价、查询、绩效、日报、复盘和补价。区分未启动、无版本、缺价 |
| adapters/schema.py、sqlite.py、migrations | 新库基线、完整性校验、备份恢复、离线转换。移除当前库检查对 run 表的依赖 |
| remote、cli/remote.py、两个 Skill | 单一身份契约、工具发现、角色、通知、示例脚本。仅转换器理解旧业务模型 |

无需引入第二套仓储、双向适配器或额外事件总线。历史事实可按原有事务模式保存，账户投影可删除重建。
