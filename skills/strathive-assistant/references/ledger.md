# 账本操作

1. 先确定与写入相关的账户、策略和证券 ID：`account_query`、`strategy_query`、`security_lookup`。
2. 选择流程：
   - **建账或启动**。按券商在截止时点的现金和持仓调用 `account_open`，持仓格式见[期初持仓](inputs.md#期初持仓)。全部期初持仓归该账户的存量承接策略，现金留在未分配余额。管家用 `strategy_create` 建草稿，经确认调用 `strategy_start` 绑定账户、分配现金。详情的 identity.revision 用于后续写入。
   - **运行中调资**。用户明确指定策略、方向及金额后，用 `strategy_cash_flow` 追加或抽回现金。先核对未结委托、待认领成交和可用余额，见[策略调资](inputs.md#策略调资)。回报策略余额及账户未分配余额。提醒经理重新核对资金与订单，勿把调资计作盈亏。
   - **暂停、恢复、清仓、结束或交接**。永久终止探索用 `strategy_liquidate`，不可恢复，清空核实后显式结束。核对返回的 cancelled_instruction_ids 和 suspended_instruction_ids，并提醒用户核对券商挂单。清仓中仅可减仓，因超量暂停的卖单须修订或撤回。其他情况确认目标策略和动作后调用 `strategy_set_state` 或 `strategy_close`。交接时确定同账户的草稿继任策略及其期初现金，见[结束与交接](inputs.md#结束与持仓交接)。用户明确要求时，结束策略可同时撤回未执行的指令（`cancel_open_instructions`），用户会收到撤回通知。向用户报告券商端订单是否已撤销时，以券商实际状态为准。
   - **对账与估值**。用户提供券商快照时用 `reconciliation_compare` 比对；需要留存证据时用 `reconciliation_record` 保存带时间的快照，格式见[券商快照](inputs.md#券商快照)。现金和数量差异与成本不可比项分开报告。估值见[自动取价与估值](inputs.md#自动取价与估值)。
   - **监督与复盘**。按需要使用 `strategy_query(view="monitoring")`、`daily_report`、`strategy_performance` 或 `review_save`，见[活动、监督与复盘](inputs.md#活动监督与复盘)。报告状态时附上依据和估值覆盖，绩效时间线中标出版本切换点。
3. 写入结果未知时，用同一个 `request_id` 和完全相同的参数重试。带 `expected_revision` 的工具使用用户看过的修订号；返回 `revision_conflict` 时重新读取对象及其当前状态，再请用户确认。

## 期间绩效与待核

管家根据用户明确委托，用 `assessment_record` 登记完整约定，用 `tenure_record` 分别登记决策、经理、执行或服务任期。留 `confirmation` 和当前 `expected_revision`，初次登记传 0。两者均从服务器登记时间生效。约定基准使用 `benchmark_record` 记录同口径收盘点位和来源。履约按 `service_record` 先记预期，再追加运行、静默或投递证据。未接入不得判断漏报。

收盘档案按账户用 `account_history` 核对，回填先 `archive_preview`，再持原签名和请求号 `archive_apply`，每批最多 20 个交易日。明确授权的价格订正用 `archive_correct`。需要跨策略比较时只取 `performance_compare` 报出的共同区间，并列排除原因。

`performance_period` 读出材料，传原样 `window` 和 `expected_signature` 给 `review_save`。复查冲突时先重读。更正须新请求号、最新 `previous_id` 和 `content.correction_reason`。跟进项放 `content.followups`，每项用稳定 id、question、owner、condition，完成附 state=done、result、evidence。修订历史不自动重发。

按原始凭据逐行登记 `asset_adjustment_record`，回单引用必须唯一，金额和变化数量均为正数。分红以登记日持仓归属、收付日入账。补税引用原分红。送转拆合按真实增减量办理。错误回单依权限用 `asset_adjustment_void` 保留作废记录。无法重放时用 `issue_record` 留凭据，不得模拟成交调平。用 `issue_query` 查待核，核清后用 `issue_resolve` 附证据解除。本人未聘助理时，可协助本人通过受信入口管理假设和非交易决定。

考核约定不得填综合权重。只有 Remote 已启用 `assessment` 且分项有完整证据时才可引用达标结果。约定变化查 `assessment.segments`，盘中切换无估值时保留整期事实。核实目标覆盖和已登记履约任务范围，未知不计作达标或违规。旧仓估值冲突或交接价格失效时核对凭据，不能用原收盘价调平。

## 期间、参照与权限

先通过 `performance_period` 读实际资产边界，核对首个开端是否为前一收盘。需要横向参照时由有行情和本策略研究权限的身份单独用 `benchmark_preview`，传策略号、完整 `benchmark` 及 `opening_date`、`ending_date`。把 `points` 原样用于 `performance_compare.reference` 或 `performance_period.supplement.reference`。缺点位、口径冲突或边界不齐不得按邻日补值。事后参照不得参与达标判定。

本人明确确认后才用 `assessment_record` 和 `tenure_record` 登记约定与相应职责。固定期间用 `terms.cycle=fixed` 及 `terms.fixed` 下的 `start_date`（含）、`end_exclusive`（不含）、`required_roles` 和 `fees`。在起始日前最后一个收盘前完成登记，区分自然季度、任意三个月及是否包含末日。约定手续费按账本用 `booked`，按全部实付用 `actual`。固定期间的 `min_net_profit` 用元，`min_return` 用小数，`min_excess_pp` 用百分点。现金计入净值，按调资分段，收盘回撤不能代替盘中风控。

确认基准代码、市场、价格或全收益口径、币种、来源和日历后，获授权再通过 `benchmark_record` 逐日留存点位，可将对应 `points` 项传给 `evidence`。核对当前修订和写入回执。跨任期、改约、真实费用不全或周期未完时说明缺口。附录、参考点位、登记约定和开启正式考核是不同操作，保持已授权的服务阶段和排程。
