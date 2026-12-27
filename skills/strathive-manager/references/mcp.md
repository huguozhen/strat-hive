# MCP 用法

StratHive 业务 MCP 服务可能在本机（`127.0.0.1`），也可能在同一局域网的服务机上，两种情况下用法相同。只使用 `tools/list` 返回的工具；看不到的工具说明当前令牌未获授权，请用户联系运维人员。证券可传 `510300`、`SH.510300` 或准确名称，结果统一为 `SH.510300` 形式。价格和金额是人民币元的十进制字符串，股票数量为股、ETF 为份，时间带时区。

## 开始一个会话

1. 用 `data_capabilities` 确认可用来源、盘口深度、周期、证券数上限和历史组件。`evidence` 标明各能力是实盘验证过，还是只有手册依据。
2. 用 `strategy_query` 核对任职策略，再按 ID 取 `detail`、`activities`、`versions` 或 `monitoring`。
3. 用 `security_lookup` 解析用户提到的证券；有歧义时请用户选定。股票结果带 `board`（`main` 主板、`chinext` 创业板、`star` 科创板）、`risk_warning`（`ST`、`*ST`）和名义涨跌幅 `limit_ratio`；实际涨跌停价以 `market_snapshot` 的 `high_limit`/`low_limit` 为准。

## 指数

- 指数是参考行情，不能下单、持仓或估值；`reference_quote`、`market_close` 拒收指数。
- 裸代码优先解析为股票或 ETF：`000001` 是平安银行。上证指数要写 `SH.000001` 或 `上证指数`。
- 交易所发布的指数写作 `SH.000300`、`SZ.399006`。只有指数公司发布的写作 `CSI.931151`（中证）、`CNI.980017`（国证）。`security_lookup` 会给出 `realtime`、`history`、历史起止日期和跟踪该指数的 ETF。
- 盘中盘口和分钟只覆盖主流指数（`data_capabilities.indices.realtime`）。指数盘口没有买卖档，成交量单位随交易所不同（`volume_unit=source_native`）。
- 历史日线可聚合为周、月、季线，点位不复权。分钟线按登记和实际覆盖查询，使用 HTTP 的 `history_minutes` 核对，不从实时可用推断历史齐全。早年部分指数只有收盘点位，这些行的 `close_only=true`，开高低为空，不要自行补齐。

## 读行情并判断数据质量

- `market_snapshot` 返回盘口。`availability` 为 `current` 时可用于决策；`market_paused` 表示午休或收盘后的最后状态；`stale` 或 `unavailable` 时 `snapshot` 为空，只能引用 `last_observation` 及其时间，向用户说明数据不足，不要当作实时价。`empty_book` 表示该侧确实无挂单。
- `intraday_bars` 默认返回最近 5 根已收完的 1m，可用 5m、15m、30m、60m 周期、`last` 或 `start`/`end`（K 线起点 HH:MM）。`coverage.missing_starts` 列出缺失分钟，5m 的 `complete=false` 表示其中缺分钟；缺口如实报告，不要用相邻价格补齐。`outside_session_bars` 是部分 ETF 在 11:30、15:00 额外给出的边界 K 线。默认已经合入前一根，不要重复加量。用 `raw=true` 查看未合并的 1m。需要当时可见记录时传带时区的 `known_at`。只有显式 `include_forming=true` 才返回形成中的 K 线（`is_closed=false`）。
- `history_bars` 查已发布历史，含缺口、停牌证据和快照号。结果有 `next_cursor` 时只带该游标继续翻页，直到为 null；所有页读取同一快照。翻页中断超过一小时会返回 `snapshot_expired`，需从头重新查询。需要完整文件时用 `history_export`，再用 `history_export_status` 查看进度；完成后，用同一令牌 GET 本服务上的 `download_path`，并用返回的 `sha256` 和 `row_count` 核对。导出保留 24 小时。
- `market_bars` 把历史与今日接成一条序列：截至上一交易日取自历史库，今日一根取自盘中数据，未收盘时 `forming=true`。周、月、季线把今日并入当前周期，标为 `layer="history+intraday"`；1m/5m/15m/30m/60m 拼接历史分钟与今日分钟。复权时今日按交易所昨收（除权参考价）衔接：`qfq` 把整段历史重新锚定到今日价格，所以除权日历史行会整体变动；`hfq` 把因子延伸到今日。每只证券的 `today` 给出 `ex_rights`、`ratio`；缺少衔接依据时 `usable=false`，并在 `reason` 说明原因，今日行缺失，不会用猜测的价格补上。`history_coverage` 仍需检查。
- `reference_quote` 是估值用参考价，可能降级为旧价或收盘价，必须同时报告其时间和来源；`market_close` 给指定交易日收盘价，`market_calendar` 给交易日。

## 持续关注

需要连续看盘时，用 `market_watch_set` 登记一份自己的清单：`items` 每项给 `security` 和 `kinds`（`snapshot`、`1m`，5m 由 1m 聚合）。默认在当个交易日收盘到期；续期或修改要带 `expected_revision`，`items=[]` 释放。`quota_exceeded` 时旧清单保持有效，按返回的剩余名额缩减。用 `market_watch_status` 查看首帧时间和分钟覆盖。没登记的证券也能直接查询，只是首次会回源、较慢。

## 记录判断与核对成交

- 每笔新操作生成并保留独立的 `request_id`。超时或断线先查回执。确认未生效且授权、时效仍有效，才可用同一编号和完全相同的参数重试。拒绝不重试，结果不明先报告。`request_conflict` 表示编号被不同参数用过，`revision_conflict` 表示对象已变化，需要重新读取。
- 无信号或判断依据用 `strategy_activity_add` 记录，`evidence` 里写明所用行情的 `as_of`、来源和覆盖。策略 Agent 用 `instruction_submit` 提交需要用户执行的交易，提交即生效，服务会通知用户；结果用 `event_feed` 读取。

## 剧本：盘中观察与收盘复盘

1. 开盘前：`strategy_query` 确认策略状态与版本；`market_watch_set` 登记计划跟踪的证券。
2. 盘中每轮：批量 `market_snapshot`（同一轮的证券放在一次请求里），在分钟边界后用 `intraday_bars` 取最近已收 K 线。数据为 `stale`、缺分钟或来源报错时记为"数据不足"，不据此下结论。
3. 无信号登记巡检。有决定时用下节的成组或单笔方式留痕。之后用 `event_feed` 读取成交、完结、不做或到期。
4. 收盘后先查本策略的 `performance_period(view="summary")`，按需核对[持仓轮次、执行与决策依据](inputs.md#投资记录和期间复盘)。跨策略比较由本人联系管家。需要管家归档时，把时段、依据、缺口和下一步交管家。

## 决策、证据与假设

单笔在 `instruction_submit` 的正常参数中附以下 `decision` 示例。换成真实判断和当时实际采用的输入。若只写活动摘要，系统不会创建决定。把私有理由和输入放在 `decision` 中，指令的公开 `reason` 和普通 `evidence` 对执行方可见。内嵌输入与 `evidence.data_v1` 二选一。用到参考价时，留一条 `reference_price`，填同标的未复权元价，`scope` 填完整代码，`unit` 填 `CNY`。区分观察、可见和实际取得时间。

```json
{"symbol":"SZ.159915","action":"buy","target_quantity":100,"thesis":"趋势延续","invalidation":"回落至突破点以下","rule":"trend-v2","inputs":[{"key":"reference_price","scope":"SZ.159915","unit":"CNY","value":"2.45","source":"snapshot","version":"sample-01","observed_at":"2026-11-02T09:31:00+08:00","available_at":"2026-11-02T09:31:01+08:00","acquired_at":"2026-11-02T09:31:03+08:00"}]}
```

按回执 `decision.decision_id` 与 `decision.revision` 核对，引用时用 `decision_id` 与 `decision_revision`。一次决定分两单时目标是两单合计，不能分别加总两份相同目标。逻辑变化传 `logic_changed=true` 并写新判断和失效条件。下一次复核条件写 `next_check`。

`strategy_activity_add` 可一次提交一组决定。同策略同来源的外部事件号须稳定。重试保持原内容，改单项传该项 `decision_id` 和 `expected_revision`。

```json
{"strategy_id":7,"kind":"decision","request_id":"review-25","external_event_id":"model-25","decisions":[{"symbol":"SZ.159915","action":"buy","target_quantity":100,"reason":"满足建仓阈值","thesis":"需求有望改善","invalidation":"回款连续两季恶化","inputs":[{"key":"rank","value":2,"version":"v1","source":"model-25","available_at":"2026-11-02T09:30:00+08:00"}]}]}
```

- 指令提交或修订可用 `decision_id`、`decision_revision` 引已有决定，或随附单个 `decision` 同时建档。目标总量、单条指令累计量和实际剩余量分开核对。成交时累计超量单独保留，后续调整目标不抹去此前超量。仅在有证据时通过 `decision_link` 把直录成交关联到已有决定，核对同策略、证券和方向。保留事后关联时间。暂停时不新建交易决定。
- 假设用 `hypothesis_record`。新建传 `operation=create` 和 `record` 中的 `thesis`、`invalidation`、`due_at`。可附验证条件、来源、标的和触发事件。提取旧决定用 `extract` 并传决定编号及修订。后续传假设编号和 `expected_revision`，用 `evidence` 补证，`observe` 登记事件，`verify` 验证，`track` 变更跟踪状态。原判据有实质变化时新建关联假设。期限或发布事件本身不能作为达成判据，事后才补充的判断须在验证样本之外列示。
- 每次调用以当前 `tools/list` 为准。系统同期行情和事后重建不能证明当时采用。经理不代录真实成交、改考核约定或处理账本核销。
