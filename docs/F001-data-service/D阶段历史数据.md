# F001 阶段 D：历史数据使用与实施记录

实现分支：`feature/f001-data-service`。本轮以用户确认的 D 阶段计划为准，固定 **CNEquity 0.25.0 / dd6881ad7a3e8fce4ed4314711c99f6251ec06f8**；此前 0.24.0 的候选调研保留作历史记录，不代表本轮安装版本。

## 已交付范围

- 独立 Python 3.14 环境及带哈希的依赖锁；CNEquity、DuckDB、Polars、Arrow、pandas、NumPy 不进入 Core 的 `pyproject.toml` 或 `uv.lock`。
- CNEquity 的 TDX 日线／1 分钟适配、Sina 后复权因子及交易所 ETF 目录，使用该版本随包的 `equitylake_core` 写入嵌入式 DuckLake。目录库为 SQLite，行情为 Parquet；不启动 HTTP 服务或数据库服务器。
- 默认日线覆盖当前沪深股票及交易所目录中的所有 ETF，首次窗口为向前推三个自然年；不把目录不在 TDX 中的 ETF 静默排除。分钟清单默认空，默认回填 60 个实际交易日。支持显式证券与日期。
- 周／月／季度由日线聚合，5／15／30／60 分钟由 1 分钟聚合；仅基础日线和 1 分钟线进行源端同步。
- 单写者锁、按证券／数据集的持久批次、部分缺口、规划失败和中断恢复；定时任务重叠时等锁串行。两个抓取线程，每批最多 100 个证券发布一次快照。`--max-batches` 限制单次证券／数据集任务数，已有回填队列优先于新回看任务。Issue #10 后补充的收敛与回收策略见 [修复记录](Issue10历史同步修复.md)。
- 未复权历史收盘可进入既有期初／交接取价路由；历史行不复制到报价缓存或账本。银河、历史后端缺失时均可继续使用原有账本命令。
- 不采集财报、新闻、信号、逐笔、盘口或完整历史证券池。未实现收益率曲线、逐日账本回放、总回报或完整回测。

## 安装与使用

历史能力是可选组件。正式发布包用户无需另外安装 Python、uv 或 Git，可在 `strathive setup` 中选择安装，或随时执行：

```bash
strathive data history install
strathive data history status
strathive data history doctor
strathive data history install --repair
strathive data history uninstall
```

安装使用主包自带的 Python 3.14 创建独立环境，按主包内发布清单下载经过 SHA-256 校验的 wheel 制品；CNEquity、依赖和仅有源码发行的依赖均在发布构建时准备好。客户端只安装 wheel，不依赖编译工具、源码构建或 Git。安装过程验证依赖闭包、DuckDB 两个扩展、临时离线存储与严格复权缺口，随后初始化或连接保留的历史库并保存配置；不采真实行情、不启动定时器。

失败时清理本次候选环境、保留当前配置与原环境，可重复执行安装。升级／修复使用新的版本目录，检查通过后切换；原环境保留供恢复。卸载停止并移除历史任务、删除组件管理的环境和下载缓存、解除收盘与日历路由，保留行情数据、配置、分钟清单和账本；外部 Python 环境、主包 Python 及共享扩展缓存不删除。重新安装会复用历史库。

主包只携带组件清单，独立的 `strathive-history-*.tar.gz` 随同版本 Release 分发，压缩制品的体积不等于环境安装后的占用。离线安装使用 `--bundle FILE`，但首次准备 DuckDB 扩展仍需网络或已有缓存。未发布构建的默认清单没有可下载制品，会返回 `history_artifact_unavailable`；源码开发者可构建并显式提供清单：

```bash
uv run --locked python scripts/history/build.py
strathive data history install --manifest dist/history-component.json --bundle dist/strathive-history-实际文件名.tar.gz
```

制品构建需要 uv／Git 与网络，发布 CI 运行该步骤，并把制品 SHA-256／下载地址嵌入 `.deb`；这些是构建环境依赖。`--source` 可指定固定提交的干净 CNEquity checkout，`--wheel-source` 可使用预下载依赖进行构建。Core 的 `pyproject.toml` 和 `uv.lock` 保持轻量。主包升级导致 Python 补丁版本变化时，执行安装／修复会准备并检查匹配的新环境，避免在运行中直接升级旧环境。

显式小样本与资源记录（独立新库，不混入离线合成夹具）：

```bash
uv run --locked python scripts/history/sample.py \
  --python ~/.local/share/strathive/history-env/bin/python \
  --root /tmp/strathive-history-live \
  --report /tmp/strathive-history-live-report.json
```

日常查询与同步不需要 Docker、Deno 或 Node.js：

```bash
# 全市场三年回刷。预览生成固定计划，apply 可多次续跑。
strathive data history backfill
strathive data history backfill --plan PLAN_ID --apply --max-batches 20
strathive data history run daily
strathive data history run review

# 分钟清单只能显式设置；不设置就不采全市场分钟。
strathive data history configure --minute-security SH.510300 --minute-security SZ.159915 --minute-days 60
strathive data sync --period 1m
strathive data history clear-minute-list

# 显式手动范围，独立于默认清单。
strathive data sync --security SH.600519 --security SZ.159915 \
  --period all --start 2026-11-09 --end 2026-11-23
strathive data sync --retry-only --max-batches 500
strathive data sync --retry-only --retry-status failed
strathive data sync --period 1d --without-factors --max-batches 500
strathive data sync --period factors --max-batches 500

strathive data bars --security SH.510300 --start 2026-11-09 --end 2026-11-23 --period 1d
strathive data bars --security SH.510300 --start 2026-11-09 --end 2026-11-23 \
  --period 60m --adjustment qfq --output /tmp/510300-60m.jsonl
strathive data history status
strathive data history inspect
strathive data history maintain --retain-days 7
strathive data history clean-staging
```

`maintain --retain-days N` 过期早于 N 天的旧快照，并清理已超过等待期的文件；最新快照及其全部历史行情保留。默认文件回收等待期至少 24 小时，正在查询的快照暂不回收。不带保留期时仅清理至少 24 小时未修改的遗留 staging，`--compact` 显式合并小文件，低空间时可只回收而不合并。组件已卸载也能运行 `clean-staging`，该命令只清理暂存目录。清空分钟清单保留已采集的数据。

托管环境位于 XDG 数据目录的 `strathive/components/history/environments/`，下载缓存单独保存。原来手工配置的 Python 仍可通过高级 configure 命令使用。配置存放于既有 XDG `settings.json` 的独立 `history` 项：`enabled`、`root`、`python`、`minute_symbols`、`minute_days`、`memory_limit`（默认 2GB）、`threads`（2）、`fetch_workers`（2）、`write_batch_size`（100）、`warn_gb`（20）、`pause_gb`（10）、`timeout_seconds`（86400）、`gap_retry_limit`（3）、`evidence_enabled`（true）、`evidence_requests`（100）和 `schedule`。`configure --timeout-hours N --gap-retry-limit N` 调整超时和缺口重查上限，既有配置的旧值保持不变，重新 schedule 时会同步设置其超时。`--evidence/--no-evidence` 控制新增取证，`--evidence-requests N` 设置每进程来源查询组数预算。路径与证券标识在入口规范化，解释器保留 venv 符号链接路径。少于 10GB 剩余空间时暂停新增历史写入，状态、查询与不做合并的回收仍可使用。HTTP 来源使用系统受信任 CA 验证 TLS，可使用标准 `SSL_CERT_FILE`，没有关闭证书校验。

## 数据与查询约定

每根基础 K 线输出 `symbol`（如 `SH.510300`）、`session_date`、`interval_start`／`interval_end`、OHLC、`volume`、`amount`，并携带 `source`、`retrieved_at`、`data_version`、`revision`、`adjustment`、币种及单位。分钟区间使用带 `+08:00` 的北京时间，原始分钟时间戳是区间结束时间：09:31–11:30、13:01–15:00，共 240 根；日线区间是交易日。

- 价和额按十进制文本保存和输出，十进制运算不引入新的二进制浮点运算，也不固定舍入到两位。CNEquity 源适配已经使用 Float64，保存的是其返回值可用的十进制表示；无法恢复上游未保留的原始文本精度。
- CNEquity 已将 TDX 日线“手”转换为股，本层不会重复乘 100。分钟量沿用源端股数；ETF 量语义为份（`volume_unit=units`），股票为股（`shares`）。`amount` 是源端人民币成交额，不用收盘价乘成交量替代。ETF 价格是市场成交价，不引入净值或 IOPV。
- 原始价格始终未复权。研究查询支持 `none`／`qfq`／`hfq`；复权先作用到每根基础 K 线，再进行聚合。量和成交额不复权。
- 仅保存累计后复权因子；前复权归一到同一个快照中该证券本地最新因子日。结果包含因子锚点日期、因子来源及快照。缺任何请求行的因子时，该证券的调整后行为空，`missing_factors` 列出缺口，`complete=false`，不会回退到原价或假定因子为 1。
- 查询固定并锁定整次读取的 DuckLake 快照，原始和因子不会读到不同发布时刻。相同行情仅获取时间变化时不发布新修订，最新行保留最近一次内容变化的获取时间；成功重查记在同步 journal。旧快照按显式维护或排班保留期回收，最新快照始终保有完整历史行情。
- 分钟桶不跨午休，缺分钟不造行，缺行或未结束的周期标记 `complete=false`。周／月／季度以自然周期边界和实际交易日判断完整性，只请求半周也会标记未完整。
- 覆盖按请求中的证券、交易日及分钟键核对。已确认的上市日前日期、独立证据确认的全天停牌和基金无竞价 K 线日期无需覆盖；`not_expected` 列出后两者的日期、原因、来源和归档引用。未知日期仍明确显示。原因未知的缺行默认累计成功重查 3 次后转 deferred，保持覆盖不完整；确认有成交但缺行（missing_bar）、证据冲突（conflicting_evidence）仍保持可补跑。`gap_retry_state` 说明日期重查次数和是否自动补跑；源端失败不受未知缺口上限影响。基金目录只说明当前证券身份，不构建历史证券池。
- 源端分钟窗口约 95 个交易日是能力说明；更长请求会采可达数据并报告未覆盖日期，已有本地旧数据继续参与覆盖与查询。三年／60 日均为补齐窗口，不是查询或保留上限。
- 返回不超过 10000 根可直接打印；超过时返回 `history_export_required`，须用 `--output`。JSONL／CSV 逐证券流式导出全部行，另附 `.manifest.json` 记录行数、请求、快照和缺口。导出不覆盖已有路径，中途失败不留下部分结果文件。

证据接入使用固定组件中已有适配，不增加 Core 依赖。来源无数据不代表无交易；可用 `data history classify-gaps --max-batches 100` 重评估旧缺口而不重抓行情，支持证券、日期及 `--refresh`。详见 [停牌证据接入记录](停牌证据接入记录.md)，包含实际来源样本及可得性限制。

## 调度与恢复

```bash
# 各项可单独调整。重新 schedule 应用到已安装的定时器。
strathive data history schedule --snapshot-at 15:35 --daily-at 17:40 \
  --review-at 17:50 --factors-at 18:10 --minute-at 18:15 \
  --retry-at 20:00 --preopen-at 08:45 --maintain-at 04:00
systemctl --user list-timers 'strathive-history-*'
```

默认时刻均为北京时间。使用 `data history run JOB` 手动触发同名任务，需要指定日期时加 `--session YYYY-MM-DD`。已有排班时间按用户配置保留。BaoStock 官方日 K 入库时间为 17:30，复权因子为 18:00。各时间是计划启动时刻。 [BaoStock 平台说明](https://www.baostock.com/mainContent?file=home.md#每日最新数据更新时间)

日线按股票与 ETF 两类从 BaoStock 批取当天并验证字段。复查任务比较最新五个交易日，复用当天采集的收据，复核此前四日。疑似同源修订待再次确认，跨源差异保留原值与缺口状态。收盘快照是报价链路的独立文件。历史库在次日开盘前核验上一交易日，并保留实际证实的截止日。因子按事件与可用锚点推进，缺少可验证因子时原始日线仍可查询。

20:00 补偿领取到期的失败日期、仍待核实的证券日和漏跑交易日，之后分片续跑已开始的回刷计划。手动重查暂缓项用 `data history run retry --include-deferred`。重试同一批可继续使用暂存响应，已提交行不重复落盘。BaoStock 访问按安装目录共用单连接，超时和短暂停机记录可续跑状态。定向任务可继续通过原有 `data sync` 与专项 `--retry-status` 处理。

`status` 的 `daily_sync` 显示来源、核验截止日、日期分组、因子、回刷及缺口。 `doctor --probe` 可用本机真实配置探测股票、ETF 与因子事件源。配置校验可用 `configure --fetch-workers`、`--threads` 和 `--write-batch-size`，其中 BaoStock 按日取数保持单连接。旧历史库和 Core 命令继续使用原数据格式。

## 验证与资源记录

普通 PR 运行 `uv run --locked pytest -q`，不安装历史重依赖，不采集真实全市场。独立存储验证使用：

```bash
PYTHONPATH=src /path/to/history-env/bin/python scripts/history/verify.py
```

该脚本使用临时、明确标记为 `offline_fixture` 的合成数据，实际走 CNEquity 0.25.0 的目录／Parquet 写读、幂等、保留修订、严格复权、聚合、导出及 TDX 量单位换算。其结果与真实采集记录分开。

实际安装、在线四证券样本、目录范围和资源测量见 [D 阶段验证记录](D阶段验证记录.md)。全市场三年生产回填没有在普通测试中启动；清洁环境、Docker 安装和正式 release 仍在发布前执行。
