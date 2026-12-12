# 策略蜂巢（StratHive）

在本机记录券商账户、策略运行、成交和资产交接，并与券商账面数据对账。一次策略运行归属一个策略和一个资金账户，独立记录资金、持仓和绩效。策略版本可以在运行内切换，资金归属由建账、启动、结束和交接操作管理。

## Ubuntu 24.04 x86-64 安装

从 [GitHub Releases](https://github.com/huguozhen/strat-hive/releases) 下载 `.deb` 和校验和。在下载目录运行以下命令，将 `<版本>` 替换为下载的版本号。

```sh
sha256sum -c SHA256SUMS
sudo apt install ./strathive_<版本>_amd64.deb
strathive setup
```

向导可打开已有 StratHive 账本，或在默认目录 `~/.local/share/strathive/` 及自选目录新建账本。账本文件保存账户、成交和策略运行等业务记录，建议定期备份到另一块磁盘或其他存储介质。证券目录另存到 `~/.cache/strathive/reference/`，可以重新同步。

推荐使用银河星耀数智。请先联系中国银河证券客户经理申请账号和密码，向导会安装 SDK 并测试连接。暂时没有账号时可选择公开证券目录。首次同步后，两种来源都按北京时间 09:15 每日刷新。没有 systemd 用户会话时，向导会给出手动启用和 cron 配置提示。

向导完成后，把终端显示的提示词复制给你常用的本机 Agent，例如 Hermes、OpenClaw、Codex 或 WorkBuddy。提示词包含与当前安装版本匹配的 GitHub Skill 目录，也提供安装包内的备用路径 `/usr/share/strathive/skills/strathive`。

## 从源码运行与接入 Agent

在仓库根目录使用 `uv` 安装锁定依赖。项目固定使用 CPython 3.14。

```sh
uv sync --locked
export PATH="$PWD/.venv/bin:$PATH"
strathive --help
```

将仓库中的 `skills/strathive` 复制到项目的 `.agents/skills/strathive`，并让 Codex 会话继承上述 `PATH`。启动新会话后，使用 `$strathive` 操作账本。

## 用 Agent 操作 StratHive

可以先用独立账本体验，告诉 Agent：

> 使用 $strathive，在 demo.sqlite3 建一个示例账本。建立一个只有 10,000 元现金的券商账户，佣金费率 0.03%，建账截止时间为 2026-11-01 09:00。创建一个人工策略，并在 2026-11-02 09:00 启动一次运行，分配 2,000 元期初现金。

随后可以让 Agent 记录实际成交、查询运行持仓、导入券商快照对账，或查询行情与管理可选历史组件。结束运行时，先告知 Agent 剩余证券是已经卖出，还是要交给同一账户的新运行。关键写入由 Agent 确认所需输入并依据 CLI 结果反馈。

建账或修改账户时可分别提供股票、ETF 佣金费率，例如股票 0.03%、ETF 0.01%。CLI 使用 `--stock-commission-rate 0.0003 --etf-commission-rate 0.0001`，也可在 `account edit` 中单独修改其中一类。

## CLI 契约与排障

CLI 面向 Agent 和自动化调用。业务命令默认返回 JSON，命令参数用 `--help` 查看。CLI 默认使用向导选定的账本，全局 `--db PATH` 可覆盖单次操作。下列接口和 [结构化输入示例](skills/strathive/references/inputs.md) 描述本版设计，排障时以安装版本的帮助为准。

- `account open --opening FILE` 按券商快照建账。全部期初持仓归该账户的存量承接运行，现金默认留在未分配余额。建账后再为正式运行分配资金。
- `strategy create` 创建无版本策略，可附 Markdown 正文或 JSON 定义。`strategy version enable` 发布首版，`strategy version create` 发布后续快照。`run version apply` 在同一运行中登记版本切换。
- `instruction submit`、`instruction accept` 管理交易指令。`trade add` 可直接记成交，也可通过 `--instruction-id` 关联指令。用 `trade audit` 查询更正和撤销。
- `reconciliation record` 保存指定时点的券商对账证据。`run monitoring status` 查看运行状态、执行健康和账本可信度。`run performance` 查询累计收益及版本时间线，`run review create` 保存复盘，`report daily` 提取日报数据。
- `run show ID` 返回运行资产、版本历史和监督状态。关键写入可用同一个请求 ID 与原输入恢复已提交结果。
- `strathive db backup --file backup.sqlite3` 创建一致性备份。`strathive --db recovered.sqlite3 db restore --file backup.sqlite3` 恢复到新账本。恢复后可通过 `strathive setup` 选用这个文件。打开旧版账本时，向导会在迁移前生成备份。
- `strathive security sync` 手动刷新目录，`strathive security sync-status` 查看最后一次尝试和成功时间。`strathive security import --file securities.csv` 把 CSV 导入独立的证券目录库。

## 远程业务服务（MCP）

一台服务机持有账本、行情会话和可选历史组件，在内网提供 `http://<内网 IP>:<端口>/mcp`。策略机上的 Agent 只需这个地址和自己的访问令牌，不必安装 StratHive、银河 SDK 或挂载服务机目录。

**服务机**为每个 Agent 签发令牌并启动服务。令牌只显示一次，服务机仅保存其哈希；`--rotate` 换发新令牌，`revoke` 立即生效，无需重启。

```sh
strathive remote agent grants                       # 查看授权组及其包含的工具
strathive remote agent grant hermes-etf --grant market_read --grant market_watch \
    --grant run_read --grant run_write --run 3
strathive remote serve --host 192.168.1.20 --port 8765
```

授权组按任务划分：`market_read`、`market_watch` 只涉及行情，`run_read`、`run_write` 限于 `--run` 指定的实践，`instruction_approve` 和 `trade_change` 分别批准指令、作废或更正成交，`account_read`、`account_write`、`strategy`、`deployment` 面向账户和部署管理员。Agent 只能发现和调用获授权的工具，且只能访问授权范围内的对象。服务以 Host 头校验防 DNS 重绑定；通过域名访问时用 `--allow-host hive.lan:8765` 追加。需要 TLS 时由网关终止。

常驻运行可写一个 systemd 用户单元，`ExecStart` 指向上面的 `remote serve` 命令，`Restart=on-failure`。盘中行情服务读取 `strathive setup` 中配置的银河连接；未配置时，行情工具会说明数据源不可用，账本工具照常使用。

**策略机**把服务配置为 Streamable HTTP MCP，并在请求头携带令牌：

```json
{"mcpServers": {"strathive": {"type": "http", "url": "http://192.168.1.20:8765/mcp",
  "headers": {"Authorization": "Bearer <令牌>"}}}}
```

业务写入都带 `request_id`，超时后用相同编号和参数重试，返回原结果且只入账一次。作废和改动账目的成交更正先调用对应的 `*_preview`，再携带返回的 `preview_id` 应用。盘中工作流见 [远程 MCP 用法](skills/strathive/references/remote.md)。

**本机管理入口**继续是 CLI，不经过 MCP，服务停止时也可使用。`strathive schedule register|enable|disable|status <任务|all>` 管理证券目录和历史同步定时器：register 安装或更新定义并保留启停状态，disable 停止后续触发、让正在执行的同步正常结束。原有业务 CLI 在兼容期内照常可用，执行时在 stderr 提示对应的 MCP 工具。

## 可选历史数据组件

历史数据能力可在 `strathive setup` 中选择安装，也可随时单独操作：

```sh
strathive data history install
strathive data history status
strathive data history uninstall
```

主包包含账本、CLI 和 Python 运行时。历史组件启用时再下载锁定的 CNEquity 0.25.0 及其依赖，安装到独立环境；用户无需另装 Python、uv、Git 或编译工具。首次安装需要网络，约数百 MB 下载及约 0.8GB 安装空间；DuckDB 扩展准备后复用缓存。主包不包含这些重依赖。

安装只准备软件、检查临时离线样本并初始化历史库，不自动采集全市场或启用历史定时器。需要行情时再指定证券、日期和周期：

```sh
strathive data history backfill --start 2026-11-09 --end 2026-11-23
strathive data bars --security SH.510300 --start 2026-11-09 --end 2026-11-23
```

卸载会停止历史任务、移除由 StratHive 管理的组件环境及下载缓存，保留历史行情、分钟清单和投资账本；重新安装后继续使用保留的数据。用户自备的 Python 环境、主包 Python 和共享 DuckDB 扩展缓存保留。安装失败可重试，修复使用 `strathive data history install --repair`，原环境和配置在新环境检查通过前保持有效。

正式发布的 `.deb` 内含与该版本对应的制品地址和 SHA-256。离线时可从同一 Release 下载独立的 `strathive-history-*.tar.gz`，用 `data history install --bundle FILE` 安装；首次准备扩展仍需要网络或已有扩展缓存。源码开发或未发布构建须先生成制品及清单，并传入 `--manifest FILE --bundle FILE`，不会自动安装未经锁定的最新版。

新版本 Skill 名为 **`strathive`**，包含账本、行情和组件管理三个流程；安装向导提供对应版本链接及本机副本。此前已安装的 `strathive-ledger` 仍可使用原账本命令，需要新能力时按向导更新为 `strathive`。

## 升级与回滚

升级前执行 `systemctl --user stop strathive-security-sync.timer strathive-security-sync.service` 并备份账本。安装新版后运行 `strathive setup`，打开现有账本并重新启用每日同步。回滚时用 `sudo apt install --allow-downgrades ./strathive_<旧版本>_amd64.deb`，如需恢复迁移前状态，使用相应备份恢复到新文件。

## 本地开发

使用 `uv run strathive` 调用 CLI，使用 `uv run pytest` 验证。

离线证券目录记录来源和获取日期。深交所接口不可用时，深圳条目采用东方财富目录。可运行 `uv run python scripts/update-securities.py` 更新源码中的离线目录。

普通 PR 的 CI 运行 `uv run --locked pytest -q`，不构建安装包或启动 Docker。维护者用 `uv run --locked python scripts/history/build.py` 生成独立历史制品及清单，再运行 `./scripts/build-deb.sh` 在本机构建 `.deb` 和 `SHA256SUMS`。

推送与 `pyproject.toml` 版本一致的 `vX.Y.Z` 标签后，Linux release 工作流运行测试、构建安装包、验证 Ubuntu 安装和干净容器中的包内运行时，再创建 Release 草稿供维护者核对发布。也可在 GitHub Actions 中手动运行该工作流，提前验证并下载构建产物；手动运行不创建或更新 Release 草稿。 [实施计划](docs/mvp/银河数据源与Linux发布实施计划.md)

发布验证还在已安装的独立历史环境中运行临时离线样本，覆盖参考资料刷新、日线同步及真实存储。正式 Release 发布后自动仅保留最近 3 个已发布正式版本；更早的 Release 及下载附件删除，Git 标签和源码历史保留。草稿及预发布版本不参与这项清理。

## 盘中参考估值

目录和行情可分别选择来源。已有银河连接可用以下命令选用银河行情；该命令保存选择，不代表已实连通过。`doctor --online` 验证日历，盘中 `quote --refresh` 验证实际报价。没有 SDK、账号或权限时，相关功能返回不可用或旧价降级，账本操作仍可使用。

```sh
strathive data configure --provider galaxy
strathive data status
strathive data doctor --online
strathive data quote --security SH.600000 --security SZ.159915 --refresh
strathive valuation account --account-id 1
strathive valuation run --run-id 1 --offline
```

默认报价缓存约 60 秒，`--refresh` 跳过短缓存，`--offline` 禁止联网。结果保留价格时间、来源和降级说明；完整缺价的持仓不会按零值或成本计入总资产。行情 SDK 只在有界子进程中运行，不需要行情守护进程。

带持仓建账、持仓交接会按生效日期自动获取收盘价并回显；行情不可用时事实仍可入账，市值标为待估值。配置恢复后可用 `strathive valuation complete --run-id 1` 补齐空缺计量，已保存价格保持原值。期初及交接价格随账本备份，不依赖行情缓存恢复。

历史数据的范围、复权、聚合和资源约定见 [F001 阶段 D](docs/F001-data-service/D阶段历史数据.md)。

首次全市场准备三年历史。已有库先预览和核对存量，执行回刷时补缺并保留已核实行情。按输出的同一计划 ID 续跑，日线之后补该范围的因子。

```sh
strathive data history backfill
strathive data history backfill --plan PLAN_ID --apply --max-batches 20
strathive data history run daily
strathive data history run review
strathive data history run retry
strathive data history run preopen
strathive data history doctor --probe
```

回刷计划按股票和 ETF 的核对回执计算 `dates_remaining`，包含旧版游标越过的失败日期。遇到 BaoStock 冷却时查看结果中的 `retry_at`，到期后用同一计划 ID 续跑。手动 `run retry --max-batches 100 --time-budget-minutes 45` 可同时增加批次和日线耗时预算。默认 12 批、8 分钟，分别可设至 100 批和 120 分钟。耗时预算到期后停止发起新的日线批次，已启动批次仍可完成。结果中的 `daily_work` 给出本轮工作量、BaoStock 请求次数、用时和停止原因。

历史库按交易日批量入库。每天先发布当天，再对账近五个交易日，只写新增和确认订正。当天行情可从报价链路读取，收盘快照标记交易日期和实际行情时间。开盘前检查上一交易日，数据未齐时查看分组和未完成原因。历史完整度和未核对日期可用 `data history report` 查看。

排班使用北京时间。首次默认时刻见下方示例，每项都可调整。每个定时器与同名 `data history run` 手动命令共用逻辑。已有配置的时刻会保留，已有定时器通过重新执行 `schedule` 更新。

```sh
strathive data history schedule --snapshot-at 15:35 --daily-at 17:40 \
  --review-at 17:50 --factors-at 18:10 --minute-at 18:15 \
  --retry-at 20:00 --preopen-at 08:45 --maintain-at 04:00
strathive data history run snapshot
strathive data history run minute
strathive data history run factors
strathive data history run maintain
```

`data sync --period 1d` 运行增量和复查，可用 `--without-factors` 拆分。日线和因子按交易日采集，不再支持逐证券的定向同步；需要回刷某段日期时用 `data history backfill --start --end`（先预览，再加 `--apply`）。`--security`、起止日期和 `--completed-only` 只用于 `--period 1m` 的分钟线。使用 `data history status` 查看历史取数源、最新日线、因子与剩余缺口。

同步发现缺行时，会在独立组件内按需查询股票历史交易状态和交易所基金报表，默认每次进程最多新增 100 组证据请求。确认全天停牌或当日无竞价 K 线的日期单独列出原因、来源和证据引用，不算数据缺口，也不会补造 K 线。其余缺口记录在 `daily_gap`，每类缺口自动重试 3 次后不再重试，保留最终原因（`source_absence_unconfirmed`、`source_conflict`、`conflicting_evidence`、`missing_bar`），查询仍返回 `complete=false`。来源失败、空响应及缺行本身都不能证明停牌。

查看日线历史的完整度和缺口：

```sh
strathive data history report                      # 默认近三年：应有格数、缺口分布、未核对区间、因子完整度
strathive data history gaps --summary             # 每类缺口的数量，区分仍在重试和已用尽重试（final）
strathive data history gaps --reason source_conflict --state final --limit 50
strathive data history gaps --reason source_conflict --state final --limit 50 --cursor <上一页的 next_cursor>
```

`gaps` 的每一行给出证券、日期、原因、已重试次数，以及两个来源各自的 OHLCV 值（旧记录只显示库内已有的一侧）。升级到 0.2.5 时会一次性清理旧版逐证券队列及其未完成回执，不影响已入库行情和已确认的停牌／无竞价记录；需要为三年历史重新生成缺口原因时，用 `data history backfill`。

`final` 表示该格子退出自动重试。正常批次拿到符合校验条件的行情时仍可补齐。计划只剩 `final` 缺口时，报告继续列出缺口，`continuation_needed` 为 `false`。

可以点名重试一个格子，或补录一根已经核对的未复权日线。

```sh
strathive data history retry-cell --security SH.600519 --session YYYY-MM-DD
strathive data history fill-cell --help
```

`fill-cell` 接受证券、交易日、开高低收、成交量（股或基金份额）、成交额（元）和来源。已有行情与输入不同会显示两侧数值，确认后用 `--replace` 更正。历史状态 JSON 移除了 `verified_through`。

从 0.2.8 起，TDX 与 BaoStock 的日线复核要求 OHLC 数值完全一致。TDX 的成交量已经换算为股或基金份额，仍只有整手粒度。成交量容差取一手与两源较大成交量的 0.5% 中较大的值，上限为 1,000 股或份。成交额容差取 1 元与两源较大成交额的 0.5% 中较大的值，上限为 2,500 元。容差内沿用库内行情。首次日线采集或执行回刷时会重新判定旧冲突（含 0.2.7 留下的冲突），仍可自动重试且证据不足的日期加入复核队列。

```sh
strathive data history configure --evidence-requests 50
strathive data history configure --no-evidence
```

`--no-evidence` 停止新增证据请求，查询仍使用已保存且校验通过的证据。未知／失败的观察缓存 24 小时，`--refresh` 可跳过缓存；确认的历史证据复用。`status` 显示批次尝试次数，`data bars` 显示缺口原因、重试状态及无需覆盖的日期。实际缺价仍不会用于账本估值，查询无需新增网络请求。

历史库保留最新快照的全部行情，旧快照另占磁盘。新排班的维护任务默认保留最近 7 天旧快照，过期文件再等待至少 24 小时后回收；查询中的快照暂不回收，因此空间不会立即下降。手动使用 `data history maintain --retain-days 7`；不带保留期仅清理遗留 staging，`--compact` 才合并小文件。组件卸载后仍可用 `data history clean-staging` 清理至少 24 小时未修改的暂存目录。回收旧快照会失去对应旧版本的查询能力，不按行情日期删除最新历史。[Issue #10 修复与验证](docs/F001-data-service/Issue10历史同步修复.md)

v0.2.2 修复了参考资料刷新时全空日期列与已存日期列类型不一致的问题；升级后可直接继续同步，保留原历史库和组件环境。[追加问题排查记录](docs/F001-data-service/Issue10空日期列修复.md)
