# 账本操作

1. 先确定与写入相关的账户、策略和证券 ID：`account_query`、`strategy_query`、`security_lookup`。
2. 选择流程：
   - **建账或启动**。按券商在截止时点的现金和持仓调用 `account_open`，持仓格式见[期初持仓](inputs.md#期初持仓)。全部期初持仓归该账户的存量承接策略，现金留在未分配余额。管家用 `strategy_create` 建草稿，经确认调用 `strategy_start` 绑定账户、分配现金。详情的 identity.revision 用于后续写入。
   - **策略演进**。策略 Agent 用 `strategy_update` 提交完整[定义](inputs.md#策略定义)和 reason，变更立即生效。用 restore_version 回退会生成新版本。查看 versions 或 history。管家可用 `strategy_fork` 指定 source_strategy_id 和 from_version 或 from_revision，仅复制方法，不复制资产或授权。
   - **处理指令**。策略 Agent 用 `instruction_submit` 提交，条款见[交易指令](inputs.md#交易指令)。指令提交即生效，服务会通知用户，不需要批准。用户不做时，管家用 `instruction_transition(action="reject")` 记录；部分成交后停止，用 `complete` 或 `cancel`。复核意见用 `strategy_activity_add(kind="pre_trade_review")` 留痕。指令不等于券商成交。各角色的分工见[角色与指令闭环](roles.md)。
   - **记录或更正成交**。`trade_record` 录入券商回单上的实际数量、价格、时间和核实过的费用，已知时关联 `instruction_id`。没有关联指令的成交，`reason` 必须是用户本人说明的理由。作废和改动账目的更正先预览，确认后再应用，见[成交更正](inputs.md#成交更正)。建账后无法归属的回单走[待归属流程](inputs.md#待归属成交回单)。
   - **暂停、恢复、清仓、结束或交接**。永久终止探索用 `strategy_liquidate`，不可恢复，清空核实后显式结束。核对返回的 cancelled_instruction_ids 和 suspended_instruction_ids，并提醒用户核对券商挂单。清仓中仅可减仓，因超量暂停的卖单须修订或撤回。其他情况确认目标策略和动作后调用 `strategy_set_state` 或 `strategy_close`。交接时确定同账户的草稿继任策略及其期初现金，见[结束与交接](inputs.md#结束与持仓交接)。用户明确要求时，结束策略可同时撤回未执行的指令（`cancel_open_instructions`），用户会收到撤回通知。向用户报告券商端订单是否已撤销时，以券商实际状态为准。
   - **对账与估值**。用户提供券商快照时用 `reconciliation_compare` 比对；需要留存证据时用 `reconciliation_record` 保存带时间的快照，格式见[券商快照](inputs.md#券商快照)。现金和数量差异与成本不可比项分开报告。估值见[自动取价与估值](inputs.md#自动取价与估值)。
   - **监督与复盘**。按需要使用 `strategy_query(view="monitoring")`、`daily_report`、`strategy_performance` 或 `review_save`，见[活动、监督与复盘](inputs.md#活动监督与复盘)。报告状态时附上依据和估值覆盖，绩效时间线中标出版本切换点。
3. 写入结果未知时，用同一个 `request_id` 和完全相同的参数重试。带 `expected_revision` 的工具使用用户看过的修订号；返回 `revision_conflict` 时重新读取对象及其当前状态，再请用户确认。
