# F003 业务 MCP、管理 CLI 与业务命令迁移

本地 main `4682100`、v0.2.9。按当前 Typer 注册树递归数到 **91 个叶命令**，含运行时生成的指令动作和实践状态命令。按用途梳理为 63 个业务命令和 28 个平台管理命令。业务命令映射到 MCP，管理命令是长期支持的 CLI 接口。下文是拟议的分工，供阶段 A 固定输入输出、阶段 D 验收迁移。服务机在选定的内网地址提供 `http://<内网主机>:<端口>/mcp`，策略机配置 URL 和本地签发的访问令牌即可。[现有 CLI 主入口](../../src/strathive/cli/__init__.py) · [动态注册的管理命令](../../src/strathive/cli/management.py)

## 一个策略 Agent 日常看到哪些工具

初始建议给负责盘中观察和成交记录的实践 Agent 配置下列 **12 个工具**，限于分配给它的实践。行情只读身份只发现获授权的查询工具。对账、策略定义和版本发布也是投资业务，按账户或实践授权。StratHive 平台维护由部署人员或调度器在服务机上调用 CLI。服务端按工具权限和对象范围裁剪 `tools/list`，并在 `tools/call` 重新校验。新增能力优先归入实际工作流。

| 任务 | 工具 | 输入与主要结果 |
| --- | --- | --- |
| 确认证券、数据和实践 | `security_lookup`、`data_capabilities`、`run_query` | 名称/代码 → 规范证券 ID；数据能力 → 可用市场、深度与时效；实践查询可列授权实践，或按 ID 取余额、持仓、监控摘要、活动或版本时间线。 |
| 看行情 | `market_snapshot`、`intraday_bars`、`history_bars` | 同一组证券可查当前盘口、当日已收分钟和历史窗口。各自的时效、缺口、复权契约见数据设计。 |
| 维护自己的观察清单 | `market_watch_set`、`market_watch_status` | 设置、续期或清空一份清单，另可只读查看是否已收到首帧；临时查行情可直接回源。 |
| 记决策或提计划 | `run_activity_add`、`instruction_submit` | 前者记录无信号、判断及证据；后者提交价量和有效期，返回待处理指令及版本。批准权单授。 |
| 依据回单入账、核查成交 | `trade_record`、`trade_query` | 指定实践、实成交价量与时间入账，返回成交 ID 和回执；查询可按实践筛选，或按成交 ID 查明细、审计。 |

例如，盘中无信号时，Agent 用 `intraday_bars` 取最近五根已收 1m，用 `market_snapshot` 取当前盘口，再用 `run_activity_add` 保存实践 ID、时间和依据。拿到已核实的成交回单才调用 `trade_record`；断线后以原业务请求编号重试。归属未定的回单交给有账户权限的回单认领流程。

## 现有能力逐项去向

下面两张表分别列出业务与管理命令。第一张表覆盖 63 个现有业务入口。每个目标工具都有固定输入输出 schema。查询通过 ID、过滤条件和有界的 `view` 合并列表与详情；变更用具名业务动作。有限枚举只合并同类操作，每个分支独立校验参数及权限。文件输入转结构化内容或授权制品 ID。

| v0.2.9 入口 | MCP v1 业务入口 | 合并时需保留的语义 |
| --- | --- | --- |
| `security lookup`；`data quote/bars` | `security_lookup`、`reference_quote`、`history_bars` | 原 quote 可用旧价或收盘价做估值，独立于要求新鲜度和深度的 `market_snapshot`。历史大结果固定快照分页或导出。日历与指定日收盘价另提供 `market_calendar`、`market_close`。 |
| `strategy list/show/create/edit`；`strategy version list/show/enable/create` | `strategy_query`（含版本）、`strategy_create`、`strategy_update`、`strategy_publish` | 发布一份不可变快照。旧 enable 带“必须首版”前置条件，兼容期仍校验；发布与实践采用该版本分别授权和记录。 |
| `account list/show/open/edit/deposit/withdraw` | `account_query`、`account_open`、`account_update`、`account_cash_flow` | 外部资金流显式指定方向和正金额。账户级权限独立于实践级记账。 |
| `run list/show/create/start/pause/resume/status/close`；`run version apply/list` | `run_query`、`run_create`、`run_start`、`run_set_state`、`run_close`、`run_apply_version` | set_state 仅允许暂停/恢复。旧 status 是写动作，归入 set_state；只读状态进 run_query。启动含期初资金，结束可含交接，二者各有 schema。 |
| `run activity add/list`；`run monitoring configure/status` | `run_activity_add`、`run_monitoring_configure`；活动列表与监督状态归 `run_query` | 查询保留 as_of、估值离线选项及三类状态。监督设置属于管理权限。 |
| `instruction list/show/submit/revise/accept/reject/cancel/complete/reconfirm/note` | `instruction_query`、`instruction_submit`、`instruction_revise`、`instruction_transition`、`instruction_note` | 状态流转用有限枚举，逐项检查批准等权限与旧版本。修订保留原条款和修订链，备注单独入账。 |
| `trade list/show/audit/add/edit/delete/void`；`trade fact receive/list/resolve` | `trade_query`、`trade_record`、`trade_correct_preview` / `trade_correct`、`trade_void_preview` / `trade_void`；`pending_fill_receive`、`pending_fill_query`、`pending_fill_resolve` | delete 与 void 调同一作废用例，MCP 统一走带原因的作废预览与应用。旧 delete 的确认参数及旧回执在兼容期处理。待归属事实与已入账成交保留独立 ID。 |
| `valuation account/run/complete`；`reconcile`；`reconciliation record/list/show` | `valuation_query`、`valuation_complete`；`reconciliation_compare`、`reconciliation_record`、`reconciliation_query` | 估值目标二选一；补齐边界价格会写账。即时对账只读，保存券商快照需独立写权限。 |
| `report daily`；`run performance`；`run review create/list/show` | `daily_report`、`run_performance`、`review_save`、`review_query` | performance 默认查询；旧 `--save` 映射到 review_save 的绩效快照类型。复盘支持内容及前序报告 ID。 |

**契约样例。** `trade_record(run_id, security, side, quantity, price, effective_at, request_id, …)` 只接受实际成交，以十进制字符串传单价、整数传股数/份数，返回稳定的成交 ID、实践 ID 与业务回执。`trade_void_preview(trade_id, reason)` 要求非空原因，返回差异与 `preview_id`；确认后调用 `trade_void(trade_id, reason, preview_id, request_id)`。涉及账目或指令关联的更正同样先调用 `trade_correct_preview`，再以原输入和标识调用 `trade_correct`；仅改备注可直接提交。`trade_query(trade_id, view="audit")` 返回更正和作废记录。所有跨对象读取均按实际所属实践鉴权；账本写入沿用原子回执和适用的版本检查。[回执与数据契约](接口与数据契约.md)

## 平台管理 CLI（长期支持）

这 28 个现有入口由部署人员、维护脚本和调度器在服务机调用。它们直接使用本地配置、存储和任务锁，在 MCP 服务停止时仍可独立工作。业务 MCP 的工具注册表只包含上节业务用例，以及 F003 新增的业务查询和观察清单工具。

| v0.2.9 管理入口 | 职责 |
| --- | --- |
| `setup`；`db init/backup/restore` | 部署、选库、迁移、备份与恢复。迁移或恢复按现有机制独占账本；备份文件由部署人员管理。 |
| `security import/sync/sync-status`；`data configure/status/doctor` | 维护证券目录、行情源路由、凭据配置和诊断。MCP 的 `data_capabilities` 只回答策略可查询哪些市场、周期和深度。 |
| `data sync`；`data history run/backfill/retry-cell/fill-cell` | 手动和定时同步、历史回刷、按格重试或补录。保留已有预算、计划 ID、续跑和退出码语义。 |
| `data history configure/clear-minute-list/schedule` | 管理历史采集清单、资源预算、定时任务排班及注册。策略通过 MCP 登记自己的盘中关注标的，两份清单独立管理。 |
| `data history install/uninstall/init/status/inspect/doctor/report/gaps/maintain/clean-staging` | 组件生命周期、全库健康与缺口诊断、快照维护及暂存清理。策略能从查询结果看到所请求窗口的缺口和来源，运维人员用 CLI 决定是否补采。 |

**定时任务怎么管。** v0.2.9 的 `strathive data history schedule` 已能保存排班、安装 8 组历史 service/timer 并立即启用。证券目录更新另有一组任务；它们分别调用 `strathive data history run <任务> --scheduled …` 和 `strathive security sync --if-stale`。保留这两个执行路径，已有部署可继续使用原有 unit。[排班实现](../../src/strathive/schedule.py) · [任务模板](../../src/strathive/resources)

F003 建议补齐本机统一管理命令 `strathive schedule register|enable|disable|status <任务>`（拟新增）。register 安装或更新定义并保留已有启停状态；enable 启用定时触发，disable 停止后续触发并保留排班，status 分别显示 timer 状态、下次触发时间和当前作业状态。停用定时器时允许正在写入的同步任务正常结束。旧的 `data history schedule` 继续保留批量配置并启用的语义，底层复用相同的调度实现。手动立即同步仍调用对应同步命令。

## 仅业务 CLI 分批退役

| 时点 | 迁移动作 | 退出条件 |
| --- | --- | --- |
| A–C，冻结旧业务接口 | 新增盘中能力和工作流只设计 MCP 接口。用当前命令树核对上表，标出业务命令的合并、替换和退役去向，并固定管理 CLI 清单。 | 当前 91 个入口都有去向；动态命令和 `--save` 等会改变副作用的选项有独立样例。 |
| D，逐域替换 | 应用层成为业务规则唯一实现。已迁移的业务 CLI 进入兼容期，服务模式下转调同一用例；旧 JSON、退出码、请求编号和原有写条件继续可测。弃用提示走 stderr，附目标工具名。优先标记 `run status`、`trade delete`、`strategy version enable` 等重叠入口。 | 样本账本按同一初始状态经两入口分别执行，业务结果、资产与指纹一致；新 Agent 在无 CLI 主机完成盘中到复盘全流程。 |
| E，切换策略入口 | 策略 Skill 和安装向导中的 Agent 接入说明切换至 MCP。README 分别给出策略机连接方式和服务机命令。打包与 CI 同时覆盖 MCP 业务烟测、CLI 安装备份和定时同步。 | 老安装升级后，8 个历史任务和 1 个目录同步任务继续使用 CLI；停掉 MCP 后仍能查看、启停排班及手动同步。 |
| 后续公布的移除版本 | 只对已迁移业务命令公告替代操作和兼容期，先移除重叠入口，再分组移除业务命令。28 个管理入口继续按正式接口维护。 | 已知业务脚本迁移完成，业务回归样例通过 MCP 验收；管理 CLI 的 JSON、退出码、已有 unit 和维护脚本通过升级回归。 |

升级验证覆盖既有 user systemd 单元、打包和发布烟测、安装向导、Skill 与脚本。[定时任务模板](../../src/strathive/resources) · [调度安装](../../src/strathive/schedule.py) · [安装包烟测](../../scripts/build-deb.sh) · [发布工作流](../../.github/workflows/linux-release.yml) · [安装向导](../../src/strathive/cli/setup.py)
