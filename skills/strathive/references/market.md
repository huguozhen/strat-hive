# 行情与历史数据

用 `strathive data status` 查看来源和历史组件状态。证券标识带市场，例如 `SH.510300` 或 `SZ.159915`；仅有简称或代码时先用 `security lookup` 解析。查询行情、组件和同步命令不需要初始化账本。

## 盘中报价和估值

`data quote --security SYMBOL` 支持重复证券、`--refresh` 或 `--offline`，两者互斥。报价与参考市值须说明价格时间、来源、缺价及降级情况。账户／运行估值参照 [账本流程](ledger.md)。

## 历史查询

使用 `data bars --security SYMBOL --start YYYY-MM-DD --end YYYY-MM-DD`，证券可重复。日期为北京时间交易日期，范围含首尾；用户未给定必需的证券和日期时先补齐这些信息。

- `--period`：`1d`、`1w`、`1mo`、`1q`、`1m`、`5m`、`15m`、`30m`、`60m`。
- `--adjustment`：`none`、`qfq`、`hfq`。实际持仓估值使用未复权价格；研究查询按用户指定口径，缺因子须报告不完整。
- `--output FILE.jsonl` 或 `FILE.csv`：完整导出并生成 manifest。超过 10000 根而未指定文件时，按 `history_export_required` 改用导出，使用新文件名，不静默缩小查询范围。

回显证券、日期、周期、价格口径、行数、快照及覆盖。`not_expected` 中的 `suspended` 是有独立证据的全天停牌，`no_print` 是有基金报表证据的无竞价 K 线，两者不算缺口；注明原因、来源和证据引用，不补造价格。`complete=false`、缺因子、缺分钟和未完成自然周期均保留其含义；未知缺数据不解释为停牌，不以原价冒充已复权，也不把 ETF 净值替代市场 K 线。查询只读，使用同一快照的行情与证据。

## 同步与维护

历史组件未安装时按 [组件流程](components.md) 处理。同步前采用用户已指定的范围；缺少会扩大采集规模的范围时先说明需要证券清单、周期或日期。明确要求全市场日线才省略证券执行 `data sync --period 1d`。

`data sync` 支持重复 `--security`、`--period 1d|1m|factors|all` 和日期。`1d`／`1m` 默认连带采复权因子；`--without-factors` 只采基础 K 线，随后 `--period factors` 可独立补因子。默认日线窗口三年，分钟窗口 60 个交易日；分钟默认清单为空。显式证券配合 `all` 会同时采该证券的分钟线，因此只要求日线时使用 `1d`。周／月／季度及其他分钟周期由查询聚合，无须同步多份。

首次回填用 `--max-batches N` 限制单次证券／数据集任务数；按 `continuation_needed` 续跑同一命令，`complete=false` 不等于进程失败。仍有回补队列时优先续跑，避免先刷新已完成证券。盘中指定今日上限时加 `--completed-only`，结果以 `effective_end` 为实际截止日；该开关仍只采已完成交易日。

`data sync --retry-only` 补 pending／running／failed／partial，不重新执行常规回看；`--retry-status failed` 仅补真正失败批次。同步按需补查独立证据，确认无需 K 线的日期排除补跑；未知缺口默认重查 3 次后标为 deferred，保留缺口和 `complete=false`。`missing_bar` 表示确认有交易而缺行情，`conflicting_evidence` 表示证据冲突，这两类保持可补跑，不受未知缺口上限关闭。来源失败或空响应不代表无交易。用户要求再次检查暂缓范围时使用 `--retry-only --retry-status deferred`。`status` 的 attempts 是批次尝试数，`data bars` 的 gap_retry_state 是缺失日期的成功重查次数与是否仍自动重试。

旧缺口用 `data history classify-gaps --max-batches N` 按批次重新评估；支持证券、起止日期和 `--refresh`，包括 deferred，但不重抓行情，也不增加行情重试次数。先从用户指定范围开始；用户明确要求全库重评估时才省略证券。限量未完成可重复执行，未知项会移至队尾；`--refresh` 可更新已确认的旧证据并重新打开对应缺口。新成交证据会撤销跨日线／分钟／因子的整日豁免。

证据请求默认每个历史进程最多 100 组，股票按证券日期段查询，深圳基金报表按日期共享。`history configure --evidence-requests N` 调整预算，`--no-evidence` 停止新增证据请求但保留已有证据，`--evidence` 恢复。未知／失败结果缓存 24 小时，`--refresh` 可跳过；有证据的日期不保证覆盖全部历史范围，不将查询无结果解释为停牌。状态观察和报文引用独立于行情保存，证据归档随历史库保留。

`data history schedule` 保存北京时间排班，可用 `--daily-at`、`--minute-at`、`--factors-at`、`--retry-at`、`--maintain-at`、`--timeout-hours`、`--max-batches`、`--retain-days` 调整。重叠任务等锁，超时含排队时间。日线、分钟、因子分开执行，默认各次最多 500 个证券／数据集任务，完整回补可能跨多次；已有定时器须重跑 schedule 更新。该命令默认同时启用 7 天旧快照保留及至少 24 小时文件回收等待期，应向用户说明旧版本查询将过期，最新快照中的全部历史行情保留。

用 `data history status` 查任务，`inspect` 查库中数据和修订。维护：`maintain --retain-days N` 回收过期快照及超过等待期的文件；不带该参数仅清理遗留 staging，`--compact` 显式合并小文件。快照回收暂时跳过正在查询的版本，空间释放可能延后；合并小文件可能先增加磁盘占用。卸载后可用 `clean-staging` 清理至少 24 小时未修改的暂存目录。启用定时器、变更分钟清单和维护策略均按用户要求执行；清空清单和卸载组件保留行情。
