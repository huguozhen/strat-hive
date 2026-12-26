# 账本操作

1. 先确定与写入相关的账户、策略和证券 ID：`account_query`、`strategy_query`、`security_lookup`。
2. 选择流程：
   - **建账或启动**。按券商在截止时点的现金和持仓调用 `account_open`，持仓格式见[期初持仓](inputs.md#期初持仓)。全部期初持仓归该账户的存量承接策略，现金留在未分配余额。管家用 `strategy_create` 建草稿，经确认调用 `strategy_start` 绑定账户、分配现金。详情的 identity.revision 用于后续写入。
   - **运行中调资**。用户明确指定策略、方向及金额后，用 `strategy_cash_flow` 追加或抽回现金。先核对未结委托、待认领成交和可用余额，见[策略调资](inputs.md#策略调资)。回报策略余额及账户未分配余额。提醒经理重新核对资金与订单，勿把调资计作盈亏。
   - **暂停、恢复、清仓、结束或交接**。永久终止探索用 `strategy_liquidate`，不可恢复，清空核实后显式结束。核对返回的 cancelled_instruction_ids 和 suspended_instruction_ids，并提醒用户核对券商挂单。清仓中仅可减仓，因超量暂停的卖单须修订或撤回。其他情况确认目标策略和动作后调用 `strategy_set_state` 或 `strategy_close`。交接时确定同账户的草稿继任策略及其期初现金，见[结束与交接](inputs.md#结束与持仓交接)。用户明确要求时，结束策略可同时撤回未执行的指令（`cancel_open_instructions`），用户会收到撤回通知。向用户报告券商端订单是否已撤销时，以券商实际状态为准。
   - **对账与估值**。用户提供券商快照时用 `reconciliation_compare` 比对；需要留存证据时用 `reconciliation_record` 保存带时间的快照，格式见[券商快照](inputs.md#券商快照)。现金和数量差异与成本不可比项分开报告。估值见[自动取价与估值](inputs.md#自动取价与估值)。
   - **监督与复盘**。用 `strategy_query(view="monitoring")`、`daily_report` 核实工作状态，监督参数见[活动、监督与复盘](inputs.md#活动监督与复盘)。收益分析见下文。
3. 写入结果未知时，用同一个 `request_id` 和完全相同的参数重试。带 `expected_revision` 的工具使用用户看过的修订号；返回 `revision_conflict` 时重新读取对象及其当前状态，再请用户确认。

## 期间绩效与待核

管家在 `daily` 权限下用业务工具完成比较。没有执行脚本的权限就只报告已核实的账本事实，说明未试算的情景，不为复盘提权。

1. **确定比较范围**　用户问多条策略时，用 `performance_compare(view="summary")` 传 `strategy_ids` 和 `start_date`、`end_date`。先核对 `common`、实际估值边界 `boundaries` 和 `included`、`excluded`，报告共同收盘区间及排除原因。无完整共同区间时分别说明覆盖，不强排高低。比较净收益、收益率与回撤时说明本金、调资和风险差异，不把各策略收益率相加当账户回报。
2. **解释主要差异**　按实际区间用 `performance_period(view="summary")` 看每条策略，按需查[持仓、执行、决定和方法](inputs.md#投资记录和期间复盘)。核对期初持仓、当期交易、现金与费用。交接、换版或更正要注明时点，查不到事前判断时向本策略经理或本人核实。只向获授权用户汇总，不能把别的策略材料转发给经理。
3. **按需加参照**　先核实实际期初估值日（可能是前一收盘）和期末日。从获授行情取得这两天同源、同一指数、相同口径的点位，按 `tools/list` 结构用 `performance_compare` 的 `reference` 传入两条记录，各含相同 `spec`、对应 `session`、`point`、`retrieved_at` 和 `version`。价格指数和全收益指数分开。缺点位、错日或口径不符就说明无法比较，不拿邻日补值。事后参照只供解释，不追认考核约定或打分。
4. **按需归档**　一般问答直接给结论、证据、缺口和下一验证点。需要留稿时按策略重读省略 `view` 的 `performance_period`，核对 `blocked` 和实际窗口。待核时说明限制，核清后重读。把原 `window` 和 `signature` 作为 `window` 和 `expected_signature` 传给 `review_save`，附 `strategy_id`、稳定的 `request_id` 和 `content`，不另传起止时间。冲突先重读。更正须新请求号、最新 `previous_id` 和 `content.correction_reason`，不自动重发。本人决策策略已订阅的报告由助理办理，不重复投递。

## 用户明确委托评价时

先用 `assessment_query` 核对既有约定和任期。本人明确确认后才用 `assessment_record` 登记完整约定、`tenure_record` 分职责登记任期。首版 `expected_revision=0`，以后引用当前修订，保留 `confirmation`。约定从登记起生效，任期不授予工具权限。约定基准用 `benchmark_record` 登记同源点位，保留来源、时点和修订依据。不得追认观察期、替用户选考核目标或自行切换运行阶段。

查完整稿的 `assessment` 时，只有正式阶段且对应分项有覆盖依据才引用达标结论。其余只报观察和缺口。区分决策人、成交时经理和执行人。记录质量看各类缺口，履约先核调度、静默约定和投递回执，未知不定责。调整委托由用户决定。

## 账务与收盘档案

用 `account_history` 查账户日档、未分配余额与缺口。仅在明确授权后回填或订正。回填先 `archive_preview`，再持原签名和请求号 `archive_apply`，每批最多 20 个交易日。价格订正用 `archive_correct`。旧仓估值冲突或交接价格失效时核对凭据，不能用原收盘价调平。

按原始凭据逐行登记 `asset_adjustment_record`，回单引用必须唯一，金额和变化数量均为正数。分红以登记日持仓归属、收付日入账。补税引用原分红。送转拆合按真实增减量办理。错误回单依权限用 `asset_adjustment_void` 保留作废记录。无法重放时用 `issue_record` 留凭据，不得模拟成交调平。用 `issue_query` 查待核，核清后用 `issue_resolve` 附证据解除。本人未聘助理时，可协助本人通过受信入口管理假设和非交易决定。
