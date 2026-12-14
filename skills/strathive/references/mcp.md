# MCP 用法

StratHive 业务 MCP 服务可能在本机（`127.0.0.1`），也可能在同一局域网的服务机上，两种情况下用法相同。只使用 `tools/list` 返回的工具；看不到的工具说明当前令牌未获授权，请用户联系运维人员。证券可传 `510300`、`SH.510300` 或准确名称，结果统一为 `SH.510300` 形式。价格和金额是人民币元的十进制字符串，股票数量为股、ETF 为份，时间带时区。

## 开始一个会话

1. 用 `data_capabilities` 确认可用来源、盘口深度、周期、证券数上限和历史组件。`evidence` 标明各能力是实盘验证过，还是只有手册依据。
2. 用 `strategy_query` 列出授权策略，再按 ID 取 `detail`、`activities`、`versions` 或 `monitoring`。
3. 用 `security_lookup` 解析用户提到的证券；有歧义时请用户选定。股票结果带 `board`（`main` 主板、`chinext` 创业板、`star` 科创板）、`risk_warning`（`ST`、`*ST`）和名义涨跌幅 `limit_ratio`；实际涨跌停价以 `market_snapshot` 的 `high_limit`/`low_limit` 为准。

## 指数

- 指数是参考行情，不能下单、持仓或估值；`reference_quote`、`market_close` 拒收指数。
- 裸代码优先解析为股票或 ETF：`000001` 是平安银行。上证指数要写 `SH.000001` 或 `上证指数`。
- 交易所发布的指数写作 `SH.000300`、`SZ.399006`。只有指数公司发布的写作 `CSI.931151`（中证）、`CNI.980017`（国证）。`security_lookup` 会给出 `realtime`、`history`、历史起止日期和跟踪该指数的 ETF。
- 盘中盘口和分钟只覆盖主流指数（`data_capabilities.indices.realtime`）。指数盘口没有买卖档，成交量单位随交易所不同（`volume_unit=source_native`）。
- 历史只有日线，以及由日线聚合的周、月、季线；点位不复权。早年部分指数只有收盘点位，这些行的 `close_only=true`，开高低为空，不要自行补齐。

## 读行情并判断数据质量

- `market_snapshot` 返回盘口。`availability` 为 `current` 时可用于决策；`market_paused` 表示午休或收盘后的最后状态；`stale` 或 `unavailable` 时 `snapshot` 为空，只能引用 `last_observation` 及其时间，向用户说明数据不足，不要当作实时价。`empty_book` 表示该侧确实无挂单。
- `intraday_bars` 默认返回最近 5 根已收完的 1m，可用 `period="5m"`、`last` 或 `start`/`end`（K 线起点 HH:MM）。`coverage.missing_starts` 列出缺失分钟，5m 的 `complete=false` 表示其中缺分钟；缺口如实报告，不要用相邻价格补齐。`outside_session_bars` 是部分 ETF 在 11:30、15:00 额外给出的边界 K 线。只有显式 `include_forming=true` 才返回形成中的 K 线（`is_closed=false`）。
- `history_bars` 查已发布历史，含缺口、停牌证据和快照号。结果有 `next_cursor` 时只带该游标继续翻页，直到为 null；所有页读取同一快照。翻页中断超过一小时会返回 `snapshot_expired`，需从头重新查询。需要完整文件时用 `history_export`，再用 `history_export_status` 查看进度；完成后，用同一令牌 GET 本服务上的 `download_path`，并用返回的 `sha256` 和 `row_count` 核对。导出保留 24 小时。
- `market_bars` 把历史与今日接成一条序列：截至上一交易日取自历史库，今日一根取自盘中数据，未收盘时 `forming=true`。周、月、季线把今日并入当前周期，标为 `layer="history+intraday"`；1m/5m 拼接历史分钟与今日分钟。复权时今日按交易所昨收（除权参考价）衔接：`qfq` 把整段历史重新锚定到今日价格，所以除权日历史行会整体变动；`hfq` 把因子延伸到今日。每只证券的 `today` 给出 `ex_rights`、`ratio`；缺少衔接依据时 `usable=false`，并在 `reason` 说明原因，今日行缺失，不会用猜测的价格补上。`history_coverage` 仍需检查。
- `reference_quote` 是估值用参考价，可能降级为旧价或收盘价，必须同时报告其时间和来源；`market_close` 给指定交易日收盘价，`market_calendar` 给交易日。

## 持续关注

需要连续看盘时，用 `market_watch_set` 登记一份自己的清单：`items` 每项给 `security` 和 `kinds`（`snapshot`、`1m`，5m 由 1m 聚合）。默认在当个交易日收盘到期；续期或修改要带 `expected_revision`，`items=[]` 释放。`quota_exceeded` 时旧清单保持有效，按返回的剩余名额缩减。用 `market_watch_status` 查看首帧时间和分钟覆盖。没登记的证券也能直接查询，只是首次会回源、较慢。

## 记录判断与成交

- 每次写入都生成新的 `request_id` 并保留；超时或断线后用同一编号和完全相同的参数重试。`request_conflict` 表示编号被不同参数用过，`revision_conflict` 表示对象已变化，需要重新读取。
- 无信号或判断依据用 `strategy_activity_add` 记录，`evidence` 里写明所用行情的 `as_of`、来源和覆盖。策略 Agent 用 `instruction_submit` 提交需要用户执行的交易，提交即生效，服务会通知用户；结果用 `event_feed` 读取。
- 只有拿到券商回单才调用 `trade_record`（管家），录入实际成交价、量和时间，可关联 `instruction_id`。不关联指令时必须填写用户说明的 `reason`。归属不明的回单交给有账户权限的人走待归属流程。
- 作废成交先 `trade_void_preview`，改动证券、方向、数量、价格、费用、时间或指令关联先 `trade_correct_preview`。把返回的前后差异给用户确认，再携带 `preview_id` 调用 `trade_void` 或 `trade_correct`。只改备注可直接提交。

## 剧本：盘中观察与收盘复盘

1. 开盘前：`strategy_query` 确认策略状态与版本；`market_watch_set` 登记计划跟踪的证券。
2. 盘中每轮：批量 `market_snapshot`（同一轮的证券放在一次请求里），在分钟边界后用 `intraday_bars` 取最近已收 K 线。数据为 `stale`、缺分钟或来源报错时记为"数据不足"，不据此下结论。
3. 有判断就记录：`strategy_activity_add`（无信号或观察）或 `instruction_submit`（计划），附行情时点。之后用 `event_feed` 读取成交、完结、不做或到期。
4. 收到回单后（管家）：`trade_record`，再用 `trade_query` 和 `strategy_query(view="monitoring")` 核对持仓与问题项。
5. 收盘后：`strategy_performance` 查看收益（`return_basis` 为自策略期初），`review_save` 保存复盘，`content.start` 设为本周起点，复盘会列出本周成交及其原计划与偏离。
