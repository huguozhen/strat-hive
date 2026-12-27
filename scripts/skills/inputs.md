# 结构化参数

各工具的完整参数结构见 `tools/list` 的 inputSchema。未知字段会以 `invalid_input` 拒绝，并给出字段路径，例如 `terms.valid_until`。金额、价格和费率用十进制字符串，如 `"10.25"`（传数字也会按原文转换）。数量是整数，股票为股，ETF 为份。时间用 ISO 8601，不带时区时按北京时间处理。用户提供的文件由你读取后作为参数提交，服务机看不到你的文件。

## 佣金费率

`account_open` 必须提供 `stock_rate`，例如 `"0.0003"`；`etf_rate` 省略时与股票相同。`account_update` 可只修改其中一类。成交按证券品种自动选用费率并保存；之后修改账户费率，更正原成交价量时仍使用原成交费率。跨品种更正证券时，使用账户当前对应品种的费率。

## 期初持仓

`account_open` 的 `positions` 记录券商截止时点的持仓，`position_date` 可省略。全部期初持仓归存量承接策略；结果中返回承接策略 ID、期初估值和未分配现金。

```json
{"title": "券商", "cash": "10000", "stock_rate": "0.0003", "as_of": "2026-11-01T09:00:00+08:00",
 "request_id": "open-1",
 "positions": [{"security": "SH.600000", "quantity": 100, "unit_cost": "10.25"}]}
```

纯现金账户省略 `positions`。建账后用 `strategy_create` 和 `strategy_start` 启动正式策略。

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

## 活动、监督与复盘

`strategy_monitoring_configure` 用 `expected_policy_revision` 校验监督修订号（初始 0），用 `configuration` 设置预期活动、超时和对账时效，时间单位为秒；人工确认周期可省略。外部执行的开始、结束和失败事件用同一个 `execution_id` 配对。

```json
{"mode": "external", "interval_seconds": 3600, "grace_seconds": 300, "timeout_seconds": 900,
 "reconciliation_seconds": 86400}
```

期间报告的保存和更正见[期间绩效与待核](ledger.md#期间绩效与待核)。不带窗口的旧调用只给累计绩效。

## 待归属成交回单

建账后无法直接归属到策略的真实成交，用 `pending_fill_receive` 保留原始事实，确定归属后用 `pending_fill_resolve` 入账。这两个工具需要账户权限。

```json
{"security": "SH.600000", "side": "sell", "count": 100, "price": "10.25", "effective_at": "2026-12-07T10:30:00+08:00"}
```

## 结束与持仓交接

清仓用 `strategy_liquidate`，不可逆。核清成交和挂单后，空仓用 `strategy_close` 归还现金并结束。若决定将持仓直接交给另一个策略，在进入清仓前使用 `strategy_close` 的 `handoff` 参数。提供目标草稿编号、修订号和拨款金额，可选手工估值。两端共用交接时点。

```json
{"handoff":{"strategy_id":57,"expected_revision":1,"cash":"0","valuations":[{"security":"SH.600000","price":"12.00","source":"用户提供的交接时点收盘价"}]}}
```

## 成交更正

`trade_correct_preview` 的 `changes` 只填写要改的字段，可选 `security`、`side`、`quantity`、`price`、`effective_at`、`overrides`、`instruction_id`、`reason`、`note`。`overrides` 可包含 `commission`、`stamp_duty` 和 `transfer_fee`；`{"overrides": {"commission": null}}` 表示佣金恢复自动计算。把预览中的前后差异交给用户确认后，再带返回的 `preview_id` 调用 `trade_correct`。作废用 `trade_void_preview` 和 `trade_void`。只改 `note` 时可以不预览，直接提交。

## 券商快照

`reconciliation_compare` 和 `reconciliation_record` 接受两种写法：`cash` 加 `positions`，或者把券商导出的 UTF-8 CSV 原文放进 `csv_text`。现金取券商账面现金，数量取账户持仓总量；缺少成本时，`unit_cost` 可以留空。

```csv
type,cash,security,quantity,unit_cost
cash,1000.00,,,
position,,SH.600000,100,10.25
```

确认券商与账本的成本口径一致时，传 `cost_basis="moving_average_v1"`。

## 自动取价与估值

建账和交接时，只需提供真实的数量、成本和生效时间，系统会自动取价并在结果中回显。盘前用上一已完成交易日的收盘价，盘后用当日收盘价；对应日历或价格不可用时显示待估值，不拿其他日期的价格代替。

参考市值用 `valuation_query` 查询，可指定账户或策略，`offline=true` 时只读缓存。向用户说明价格日期、来源和降级情况。缺价时总资产为空不代表资产为零；开户或交接返回 `valuation_warning` 表示记账成功，向用户说明缺价标的、估值日期、已知错误和收益暂不可用，不要重复记账。服务启动时及之后每轮结束 15 分钟后会尝试回补，用 `strategy_query` 查看最新状态。`valuation_complete` 按原生效日期补齐空缺市值；已采用的价格不会因补齐或行情刷新而改变。

## 策略调资

对 active 或 paused 策略，管家用 strategy_cash_flow 提交以下参数，allocate 从同账户未分配余额追加，release 抽回现金。金额为正数，最多两位小数。按服务当前时间生效，核对券商挂单和待认领成交后操作，不能自动卖出或绕过未结买单。示例中的修订号取自 strategy_query 的 identity.revision。

```json
{"strategy_id":5,"kind":"allocate","amount":"2000.00","expected_revision":3,"reason":"用户追加预算","request_id":"fund-5-01"}
```

缺价时先查回执的 flow.missing。记账已成功就不要重提，可用 valuation_complete 尝试补价。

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
