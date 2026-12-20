# 账本操作

1. 先确定与写入相关的账户、策略和证券 ID：`account_query`、`strategy_query`、`security_lookup`。
2. 选择流程：
   - **建账或启动**。按券商在截止时点的现金和持仓调用 `account_open`，持仓格式见[期初持仓](inputs.md#期初持仓)。全部期初持仓归该账户的存量承接策略，现金留在未分配余额。助理用 `strategy_create` 建草稿，经确认调用 `strategy_start` 绑定账户、分配现金。详情的 identity.revision 用于后续写入。
   - **运行中调资**。本人明确指定策略、方向及金额后，用 `strategy_cash_flow` 追加或抽回现金。先核对未结委托、待认领成交和可用余额，见[策略调资](inputs.md#策略调资)。回报策略余额及账户未分配余额。提醒经理重新核对资金与订单，勿把调资计作盈亏。
   - **暂停、恢复、清仓、结束或交接**。永久终止探索用 `strategy_liquidate`，不可恢复，清空核实后显式结束。核对返回的 cancelled_instruction_ids 和 suspended_instruction_ids，并提醒用户核对券商挂单。清仓中仅可减仓，因超量暂停的卖单须修订或撤回。其他情况确认目标策略和动作后调用 `strategy_set_state` 或 `strategy_close`。交接时确定同账户的草稿继任策略及其期初现金，见[结束与交接](inputs.md#结束与持仓交接)。用户明确要求时，结束策略可同时撤回未执行的指令（`cancel_open_instructions`），用户会收到撤回通知。向用户报告券商端订单是否已撤销时，以券商实际状态为准。
   - **对账与估值**。用户提供券商快照时用 `reconciliation_compare` 比对；需要留存证据时用 `reconciliation_record` 保存带时间的快照，格式见[券商快照](inputs.md#券商快照)。现金和数量差异与成本不可比项分开报告。估值见[自动取价与估值](inputs.md#自动取价与估值)。
   - **监督与复盘**。按需要使用 `strategy_query(view="monitoring")`、`daily_report`、`strategy_performance` 或 `review_save`，见[活动、监督与复盘](inputs.md#活动监督与复盘)。报告状态时附上依据和估值覆盖，绩效时间线中标出版本切换点。
3. 写入结果未知时，用同一个 `request_id` 和完全相同的参数重试。带 `expected_revision` 的工具使用用户看过的修订号；返回 `revision_conflict` 时重新读取对象及其当前状态，再请用户确认。
