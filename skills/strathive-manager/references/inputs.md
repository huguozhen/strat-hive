# 结构化参数

各工具的完整参数结构见 `tools/list` 的 inputSchema。未知字段会以 `invalid_input` 拒绝，并给出字段路径，例如 `terms.valid_until`。金额、价格和费率用十进制字符串，如 `"10.25"`（传数字也会按原文转换）。数量是整数，股票为股，ETF 为份。时间用 ISO 8601，不带时区时按北京时间处理。用户提供的文件由你读取后作为参数提交，服务机看不到你的文件。

## 策略定义

`strategy_update` 的 `definition` 可包含 `body`（Markdown 正文）、`parameters` 和 `resources`。`strategy_update` 提交的是完整定义；只改正文时，也要带上其余字段。

```json
{"body": "Agent 提出计划，我决定是否交易。对我自己提出的意图，Agent 只提供复核意见。",
 "parameters": {"signal": {"model": "signal-model"}, "pre_trade_review": {"model": "review-model"}},
 "resources": [{"purpose": "交易前复核", "uri": "file:review.md", "revision": "r1"}]}
```

## 交易指令

`instruction_submit` 的 `terms` 填写数量区间、可选价格上下限和有效期，有效期需覆盖预期的执行区间。

```json
{"quantity_min": 100, "quantity_max": 300, "price_max": "4.50",
 "valid_from": "2026-12-07T09:30:00+08:00", "valid_until": "2026-12-07T15:00:00+08:00"}
```

新指令回执的 `daily_count` 按北京时间自然日统计本策略新建指令，含已撤回的指令。超过 10 条时 `exceeds_suggested_count` 为真，仅作提醒。

提交和修改时，`reason` 先用 100 字以内的通俗中文说明依据、风险和时效。通知显示前 100 字，账本保留全文。以下选项先查工具目录，缺少时不能声称平台已预约、已加急或已挂单。

- 条件单用 `terms.trigger_condition` 写明人工设置的触发条件，例如“最新成交价回落至 4.45 元或以下”。实际设置和撤单由交易员在券商 App 中完成。
- 紧急指令用 `terms.urgent=true`，仅用于重大异动，必须有理由。飞书在原通知送达后，仅对当前有效且可执行的最新版本尝试应用内加急。未来才生效的条件单不会延迟补发加急。修订需完整重填条款，仍需加急才再次标记。
- 用 `trader_watch_request(strategy_id, start, end, reason, request_id)` 登记盯盘申请。时段结束前可申请和确认。将编号、时段和理由同时发给用户或交易员，登记本身不会发消息。请用户通过管家，按编号明确确认或拒绝。经理不能代批。查询 `trader_watch_query(strategy_id, watch_id)`，只有 confirmed 才可安排。依赖盯盘的指令必须传 `terms.watch_id`，有效期须完全落在已确认时段内。未提供预约工具时沿约定渠道取得用户明确确认并留存记录。

指令提交即生效，状态依次为 `pending`（待执行）、`executing`（已有成交）、`completed`（完结）；也可能结束于 `rejected`（用户不做）、`cancelled`（撤回）或 `expired`（到期）。策略暂停期间指令暂停执行，恢复后自动恢复有效，期间的成交会标为越权偏离。

- 调整价量或有效期用 `instruction_revise`，立即生效，用户会收到修改通知。
- 用 `trade_query` 核实已记成交。达到 `quantity_min` 不代表已完结。由指令中台核对真实回单和用户的完结反馈。经理只可用 `instruction_transition(action="cancel")` 撤回指令，并提醒用户核对券商挂单。
- 指令的每次变化都会写入事件流，用 `event_feed(after=...)` 按游标读取，消费成功后保存 next_after。

## 活动记录

用 `strategy_activity_add` 记录实际工作。外部执行的 `started` 与 `finished` 或 `failed` 用同一个 `execution_id` 配对。交易前复核用 `kind="pre_trade_review"` 留痕。主动决定见[决策、证据与假设](mcp.md#决策证据与假设)。

## 调资与收益

strategy_query 的 assets.cash_flows 提供本策略调资流水。用 event_feed 按游标订阅 strategy.cash_flow 后重新查询余额。交易成本由 strategy_fee_query 提供。strategy_performance 的 net_cash_flow 只统计中途净流入，profit 已剔除该部分。return_basis 为 time_weighted 时按每笔调资切段计算收益率。missing_cash_flow_valuation 表示中间缺价，capital_restarted 表示全部抽回后重新投入，此时按 return_periods 的 series 分段解读，不要把缺失收益率报成零。

## 投资记录和期间复盘

用 `performance_compare` 跨策略比较。查询列表包含其他策略，写入用任职或用户指定的编号，不能默认选第一条。

先查 `tools/list`。用 `performance_period(view="summary")` 读一条策略的期间与累计结果、覆盖和待核项。传 `strategy_id` 和首末交易日 `start_date`、`end_date`（含首尾），或传带时区的行为窗口 `start`、`as_of`。资产默认按已完成收盘计量，先核对实际起止，盘后材料不能改变收盘收益。`mode="exact"` 缺端点时不推算。旧版本没有 `view` 时省略它。未开放期间复盘时只报 `strategy_performance` 的累计值与限制。

先看 `assets.status`、`assets.reasons`、`blocked` 和 `trust_flags`。摘要中 `attribution.by_security` 正负贡献各至多列三项，余项合并在 `attribution.other_contribution`，缺价看 `attribution.missing_symbols`。结合 `outstanding` 找未完成的约定，再按问题取资料。

- **钱从哪来**　用 `position_history` 查日档，`position_cycles(view="summary")` 查轮次。按策略、首末交易日查询，可传完整 `symbol`，后续页把 `next_cursor` 传给 `cursor`。清仓后再买另起一轮。区间贡献 `period_profit` 与轮次累计 `cycle_profit` 分开，费用已入贡献。轮次明细的加减笔数不含开仓买入与清仓卖出，不能推断决定次数。`coverage=partial` 先核对缺日和原因，缺档不能当空仓。
- **决定怎样执行**　同一 `performance_period` 改传 `view="execution"`，核对 `orders`、`evidence`、`costs`。跨期承接、新发、有成交、终结可能重叠。对照最低缺口、已成数量和实际终态，上限余量不能当成有效授权。区分实付与估算、直录与指令成交。`evidence.gap_counts` 按本期决定版本统计，同一版本可缺多项。用 `evidence.gaps` 查明细，未定目标时不推算完成率。
- **当时知道什么**　用 `decision_query` 看原判断、依据及后补时间，`hypothesis_query(due_only=true)` 查到期假设。`performance_period` 传 `view="materials"` 核对盘后材料。按日期查时默认看到当天结束或现在，按时间查时需另传同日 `materials_until` 以延长资料截止。传 `view="methods"` 看换版及可核实的分段。证据不足就说明缺口，不能从盈亏倒推理由或强分版本贡献。账务疑点另用 `issue_record` 登记。
- **核对旧稿**　省略 `view` 读取完整期间结果，区分 `assets.period`、`assets.since_start` 和不同截止点的 `trust_by_cutoff`。已存稿用 `review_query` 查 `stale`，同系列传 `compare_id` 对照修订。列表用 `next_before_id` 续传 `before_id`。

### 可选情景试算

只在用户关心“原仓不动会怎样”或“成交相对参考价差多少”时使用。仅在已有执行权限时，在本 Skill 目录运行 `python3 scripts/review.py --help`。使用获授策略的私有 JSON，输入与结果留在受限工作区，不把原始材料发群。

- `python3 scripts/review.py hold REPORT HISTORY [--prices PRICES]`。REPORT 为省略 `view` 的完整期间结果。HISTORY 为同区间 `position_history` 不筛证券、合并全部分页的 `items` 数组。调资或交接期间不做静态对照。退出证券缺期末价时，PRICES 可补同日未复权收盘价数组，每项含 `symbol`、`session_date`、`price`、`provider`、`retrieved_at`、`kind="close"`、`adjustment="none"`、`currency="CNY"`。取得价格晚于 `known_at` 时重读原稿，不倒填时间。
- `python3 scripts/review.py price REPORT`。按原稿中的有效关联与决定当时实际采用的参考价核对成交。`adverse_bps` 为正表示不利，费用另列。无法核实的成交看 `unknown_trade_ids`，不拿限价、收盘价事后补造。

标明情景假设、资料截止和无法核实的部分。情景差额不能再计入实际收益或写回账本。
