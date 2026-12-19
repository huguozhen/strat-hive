# 行情来源、诊断与历史同步

用 `strathive data status` 查看来源和历史组件状态，`data doctor --online` 联网核对交易日历。证券标识带市场，例如 `SH.510300` 或 `SZ.159915`；仅有简称或代码时先用 `security lookup` 解析。这些命令不需要账本，也不需要 MCP 服务运行。

## 诊断查询

`data quote --security SYMBOL` 和 `data bars` 只用于运维核对：确认来源可用、同步结果与覆盖是否正确。它们与策略 Agent 经 MCP 得到的数据来自同一套来源和历史库。策略判断、记账和估值都由策略 Agent 通过 MCP 完成，运维 Agent 不代为执行。`data quote` 支持重复证券、`--refresh` 或 `--offline`，两者互斥；回显价格时间、来源和降级情况。

## 核对历史数据

使用 `data bars --security SYMBOL --start YYYY-MM-DD --end YYYY-MM-DD`，证券可重复。日期为北京时间交易日期，范围含首尾；用户未给定必需的证券和日期时先补齐这些信息。

- `--period`：`1d`、`1w`、`1mo`、`1q`、`1m`、`5m`、`15m`、`30m`、`60m`。
- `--adjustment`：`none`、`qfq`、`hfq`。实际持仓估值使用未复权价格；研究查询按用户指定口径，缺因子须报告不完整。
- `--output FILE.jsonl` 或 `FILE.csv`：完整导出并生成 manifest。超过 10000 根而未指定文件时，按 `history_export_required` 改用导出，使用新文件名，不静默缩小查询范围。

回显证券、日期、周期、价格口径、行数、快照及覆盖。`not_expected` 中的 `suspended` 是有独立证据的全天停牌，`no_print` 是有基金报表证据的无竞价 K 线，两者不算缺口；注明原因、来源和证据引用，不补造价格。`complete=false`、缺因子、缺分钟和未完成自然周期均保留其含义；未知缺数据不解释为停牌，不以原价冒充已复权，也不把 ETF 净值替代市场 K 线。查询只读，使用同一快照的行情与证据。

## 同步与维护

历史组件未安装时按 [组件流程](components.md) 处理。用 `data history status` 查看分组检查和因子结果，用 `data history report` 查看完整度、缺口数和未核对日期。需要判断服务端是否已出数时用 `data history doctor --probe`。已有回刷计划按计划 ID 续跑。

| 请求 | 手动命令 |
| --- | --- |
| 收盘快照 | `data history run snapshot` |
| 当天股票和 ETF 日线 | `data history run daily` |
| 最近五个交易日对账 | `data history run review` |
| 显式清单 1 分钟线 | `data history run minute` |
| 缺失或事件触发的因子 | `data history run factors` |
| 指数日线（ETF 跟踪的指数及主流指数） | `data history run indices` |
| 补偿和重试 | `data history run retry` |
| 核验上一交易日 | `data history run preopen` |
| 历史库维护 | `data history run maintain` |

命令使用同一套日历与数据校验。有指定交易日时用 `--session YYYY-MM-DD`，否则根据交易日历确定。收盘快照用返回的 `output` 文件，保留最近一期单独行情及其覆盖。策略需要完整横截面时先核对覆盖。

全市场三年回刷用 `data history backfill` 预览并生成 ID。明确要求执行后用 `data history backfill --plan PLAN_ID --apply --max-batches N`，按 `continuation_needed` 和缺口状态续跑。用户明确要逐日核对全部存量时，创建计划时加 `--full-review`。

日线和因子按交易日采集，`data sync` 不再接受逐证券的日线或因子同步；回刷某段日期用 `data history backfill --start --end`（先预览，再 `--apply`）。`--security`、日期和 `--completed-only` 只用于 `--period 1m`。新日期任务使用 `history run retry`，用户要求复核暂缓项时加 `--include-deferred`。已确认的停牌或无竞价成交按证据免除。其余缺口每类自动重试 3 次后保留最终原因，仍显示。

点名重试日线用 `data history retry-cell --security SYMBOL --session YYYY-MM-DD`，可处理 `final`。补录已有来源的未复权日线用 `data history fill-cell`，提供开高低收、量（股或份）、额（元）及来源。已有行情与输入不同时，向用户展示两侧值，明确确认后才使用 `--replace`。

查看完整度用 `data history report`（默认近三年）；按类别统计缺口用 `data history gaps --summary`；列出具体格子用 `data history gaps --reason R --state final --limit N`，翻页时传上一页的 `next_cursor`。`gaps` 给出证券、日期、原因、重试次数和两个来源的 OHLCV 值。新成交证据会撤销跨日线／分钟／因子的整日豁免。

证据请求默认每个历史进程最多 100 组，股票按证券日期段查询，深圳基金报表按日期共享。`history configure --evidence-requests N` 调整预算，`--no-evidence` 停止新增证据请求但保留已有证据，`--evidence` 恢复。未知／失败结果缓存 24 小时，`--refresh` 可跳过；有证据的日期不保证覆盖全部历史范围，不将查询无结果解释为停牌。状态观察和报文引用独立于行情保存，证据归档随历史库保留。

`data history schedule` 保存北京时间排班。每个任务有同名时间选项 `--snapshot-at`、`--daily-at`、`--review-at`、`--minute-at`、`--factors-at`、`--indices-at`、`--retry-at`、`--preopen-at`、`--maintain-at`。允许只传用户指定的时刻，其余使用保存的配置。重跑 `schedule` 更新既有定时器。维护任务使用排班保留期，执行前告知旧快照查询过期，最新历史可继续查询。

用 `data history status` 查任务，`inspect` 查库中数据和修订。维护：`maintain --retain-days N` 回收过期快照及超过等待期的文件；不带该参数仅清理遗留 staging，`--compact` 显式合并小文件。快照回收暂时跳过正在查询的版本，空间释放可能延后；合并小文件可能先增加磁盘占用。卸载后可用 `clean-staging` 清理至少 24 小时未修改的暂存目录。启用定时器、变更分钟清单和维护策略均按用户要求执行；清空清单和卸载组件保留行情。

## 存量修复与指数日线

先执行 `data history repair-preview`，必要时用 `--scope daily`、`--scope index` 或 `--security SH.000688` 限定。预览不发起取数。取得用户的修复授权并确认备份、范围和请求量后，用 `data history repair-apply 计划ID --maximum 1` 先处理一项，复查后用同一计划分批续跑。计划、候选和结果在历史根目录的 `repairs/计划ID` 下。不要为换源重刷或全量校验存量。策略读者用 `history_quality` 查询结果。冲突、保护记录、日期不明和未映射代码须保留。

`data history run indices` 按最新交易所基金目录收集 ETF 跟踪指数及主流指数，默认补近三年。交易所代码使用 BaoStock、受管银河网关和可用国证来源。国证独有代码走国证渠道，每轮最多 300 次请求，每次至少间隔 1 秒。中证官网路径已停用。没有已验证映射的 CSI 代码报告 `index_mapping_required`，保留已有值，禁止改用相似代码。海外等其他来源未覆盖的标识在 `uncovered` 中列出。定时任务默认北京时间 18:40 执行。

`data history index-sample` 对沪深指数抽查第 1、30、60 个交易日的分钟线，不入库。补查只通过运行中的 Remote 服务，不允许另开 SDK 登录。使用 `remote status` 确认最后需求消失后 30 秒开始释放会话。强制登出后先排除其他占用，避免争抢。

- **失败**：`failed` 列出本次没有取到的指数和错误码，例如超时为 `history_source_timeout`。`failure_details` 按来源列出每次失败的原因。失败不算最终结果，下次运行会从该指数最后一日续补。只要有指数失败，定时任务就以失败退出。
- **单行无效**：官网个别行情不合规（例如最低价高于开盘价）时，只跳过这几天，其余照常写入。跳过的日期列在 `invalid_rows` 中，按缺口处理，连续 3 次运行仍无效则转为最终缺口。
- **查看结果**：`data history status` 的 `index_sync` 给出最近一次完整运行的结果，包括成功、失败、按错误码统计和失败清单。`data history report` 的 `indices` 给出已补到报告截止日、落后和从未写入的指数。

## 历史目录与分钟登记

`data history configure --minute-security SH.600519 --minute-security SZ.159915 --minute-security SH.000300 --minute-days 60` 会替换整个登记清单。只在授权后执行，先合并要保留的代码。Remote 在启动时读取配置，按变更窗口重载。清单为空时定时分钟采集跳过，不会自动登记盘中订阅。已核实的沪深指数可走银河共享网关。股票和 ETF 保留原增量路径，登记范围内由银河补缺。银河分钟未收到 ETF 额外边界时，对应分钟留待补查。

用普通 HTTP 调用 `history_minutes` 查看每个登记代码的完整日数、豁免、缺分钟区间和来源。用 `history_directory` 传 `session_date` 和可选的带市场代码列表 `securities`，分页时保持首个 `snapshot`。用 `market_close_review` 传 `session_date` 和 `securities` 复查判定历史。三项均需 `market_read`。核对任务不会续期用户订阅。无复核记录、待核和已核定是三种不同情况。

### 按需向前扩展与增量主源

- 指定股票或 ETF 时用 `data history extend-preview 1d 起日 止日 --security SH.600519`，分钟用 1m。仅计划空白证券日，保留部分分钟和原登记。沿用修复授权、备份和进度核对，执行用 `data history repair-apply 计划ID --action extend --maximum 1`。HTTP 用 history_extend_preview、history_repair_apply 和 history_quality。
- 用 `data history routes` 或 HTTP history_routes 取全局版本和适用范围。用户确认后可以直接执行 `data history route all all galaxy 生效日 最新版本 --approved`，一次切换股票、ETF 的日线、登记分钟和因子，盘后快照跟随日线。生效日选尚未开盘的交易日，无需先试用或逐行比对。检查共享网关与因子依赖。指数独立管理。
- 回退用 `data history route all all legacy 生效日 最新版本`，也可单独指定数据集和品种。已写数据按回执单独核查。HTTP 变更用独立 history_route 权限的 history_route_change，不得给策略令牌追加权限。
