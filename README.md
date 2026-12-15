# 策略蜂巢（StratHive）

一个策略从草稿到结束始终使用同一个编号。启动时绑定一个券商账户并分配现金，独立记录资产、决策和绩效。正式修改方法时版本立即生效。用 `strategy_fork` 复制方法到独立草稿，用交接转移真实持仓。决定终止探索时可进入不可逆的清仓阶段，清空核对后显式结束。详见 [F005](docs/F005-strategy/README.md)。

StratHive 装在一台服务机上，提供两种入口：

- **业务 MCP 服务**：策略 Agent 通过它记账、查询、复盘和看行情。Agent 可以在服务机本机，也可以在同一局域网的其他机器上，用法相同。
- **运维 CLI**：在服务机上管理账本、数据源、历史组件、定时任务、MCP 服务和 Agent 令牌，通常由装了运维 Skill 的 Agent 代为执行。

从 v0.3.0 起，业务操作只能通过 MCP 完成，原有的业务命令（`account`、`run`、`trade`、`instruction` 等）已移除，执行时会提示对应的 MCP 工具。旧命令与工具的对照见 [旧业务命令对照](docs/F003-remote-services/旧业务命令对照.md)。

## Ubuntu 24.04 x86-64 安装

从 [GitHub Releases](https://github.com/huguozhen/strat-hive/releases) 下载 `.deb` 和校验和。在下载目录运行以下命令，将 `<版本>` 替换为下载的版本号。

```sh
sha256sum -c SHA256SUMS
sudo apt install ./strathive_<版本>_amd64.deb
strathive setup
```

向导可打开已有 StratHive 账本，或在默认目录 `~/.local/share/strathive/` 及自选目录新建账本。账本文件保存账户、成交和策略等业务记录，建议定期备份到另一块磁盘或其他存储介质。证券目录另存到 `~/.cache/strathive/reference/`，可以重新同步。

推荐使用银河星耀数智。请先联系中国银河证券客户经理申请账号和密码，向导会安装 SDK 并测试连接。暂时没有账号时可选择公开证券目录。首次同步后，两种来源都按北京时间 09:15 每日刷新。没有 systemd 用户会话时，向导会给出手动启用和 cron 配置提示。

向导完成后会给出两段说明：

- 一段提示词，复制给服务机上负责运维的 Agent（例如 Hermes、OpenClaw、Codex 或 WorkBuddy），让它安装运维 Skill **`strathive-admin`**。
- 策略 Agent 的接入方式：由运维 Agent 启动 MCP 服务并签发令牌，再为策略 Agent 安装策略 Skill **`strathive`**。

两个 Skill 都提供与当前版本匹配的 GitHub 目录，安装包内也有备用副本，位于 `/usr/share/strathive/skills/`。

## 从源码运行

在仓库根目录使用 `uv` 安装锁定依赖。项目固定使用 CPython 3.14。

```sh
uv sync --locked
export PATH="$PWD/.venv/bin:$PATH"
strathive --help
```

把 `skills/strathive-admin` 复制到运维 Agent 的 Skill 目录（例如 Codex 项目的 `.agents/skills/`），并让该会话继承上述 `PATH`。策略 Agent 使用 `skills/strathive`，并按下文接入 MCP 服务。

## 业务 MCP 服务

服务机持有账本、行情会话和可选历史组件，在 `http://<地址>:<端口>/mcp` 提供服务。策略 Agent 只需要这个地址和自己的访问令牌，不必安装 StratHive 或银河 SDK，也不必挂载服务机目录。

供脚本调用的普通 HTTP 接口在同一地址上：`POST /api/v2/tools/<工具名>`，请求体为 JSON 参数，`GET /api/v2/tools` 列出可用工具。工具、参数、结果、授权和错误码与 MCP 完全一致。HTTP 开放行情、观察清单、账本只读查询、事件流和策略的指令决定（提交、修改、撤回）；录入成交、记录用户答复和管理只走 MCP。轮询时，盘口用 `changed_since`/`epoch` 只取有变化的证券，分钟线用 `after`/`next_after` 只取新收的 K 线。每个 Agent 每分钟最多调用 600 次（MCP 与 HTTP 合计），可在 `agents.json` 的 `market.rate_per_minute` 调整。

**服务机**为每个 Agent 签发令牌，并启动服务。令牌写入 `--token-file` 指定的文件（权限 600），不在终端显示；服务机只保存令牌的哈希。`--rotate` 换发新令牌；`revoke` 撤销令牌，立即生效，无需重启服务。

```sh
strathive remote agent grants                       # 查看授权组、工具和角色预设
strathive remote agent grant hermes --role steward --all-objects --token-file ~/hermes.token
strathive remote agent grant grid-etf --role strategy --strategy 2 --token-file ~/grid-etf.token
strathive remote notify add hermes --agent hermes \
    --url http://127.0.0.1:8644/webhooks/strathive --secret-file ~/hermes-webhook.secret
strathive remote serve --listen 127.0.0.1:8765                            # 只供本机 Agent
strathive remote serve --listen 127.0.0.1:8765 --listen 192.168.1.20:8765 \
    --allow-network 192.168.1.0/24                                        # 本机与局域网 Agent
```

只提供行情、不涉及账本的部署，用 `--no-ledger` 启动，不需要账本文件。一个服务进程可以同时监听多个地址，所有地址共用同一账本、行情缓存和采集。服务是账本唯一的业务写入者：运行期间，`db init` 和安装向导会拒绝执行，`db backup` 仍可使用。常驻运行时，用 `remote service register` 注册 systemd 用户服务，参数与 `serve` 相同，再用 `remote service enable` 启用；停止时，进行中的调用会先完成。`remote status` 查看运行中服务的地址、各 Agent 的调用次数、最近错误和行情会话状态。没有图形登录时，用 `loginctl enable-linger` 让用户服务开机运行。

Agent 分两种角色：

- **管家**（`--role steward`）：用户的统一入口，录入成交和用户的答复，负责对账、复盘和服务管理，建档和分配资金；不提交指令，不修改或发布策略。
- **策略 Agent**（`--role strategy`）：每个策略一个令牌，负责开发和运行策略、提交和撤回指令；不录入成交。管家派生或委托的子 Agent 也用所属策略的令牌。

指令提交即生效，不需要批准。服务把需要用户处理的指令事件（新指令、修改、即将到期、到期、撤回、策略暂停或恢复）签名推送给管家，由管家通知用户，用户发回单或说“不做”后再由管家记账；策略 Agent 用 `event_feed` 按游标读取结果。Hermes 的接收配置见运维 Skill 的[指令推送](skills/strathive-admin/references/service.md#指令推送)。[设计说明](docs/F004-instruction-notify/README.md)

也可以用 `--grant` 逐项授权：`market_read`、`market_watch`（行情）；`strategy_read`（查询与事件流）、`strategy_decide`（策略的指令决定）、`strategy_record`（管家记账）；`trade_change`（作废或更正成交）；`strategy_edit`（修改策略方法）；`account_read`、`account_write`、`deployment`（账户与部署）。

行情工具除盘口、分钟和历史外，还提供 `market_bars`：把截至上一交易日的历史与今日盘中一根接成一条日、周、月、季线或 1m/5m 序列，除权日按交易所昨收统一复权口径。证券查询结果带板块（主板、创业板、科创板）和 ST 标记。指数只作参考行情：盘中覆盖上证指数、深证成指、创业板指、科创 50、上证 50、沪深 300、中证 500 和中证 1000，历史覆盖 ETF 跟踪的指数。

Agent 只能发现和调用获授权的工具，也只能访问授权范围内的对象。同机 Agent 也要携带令牌，以便按 Agent 授权和审计。`--allow-network` 限定来源网段，本机回环地址始终允许。服务通过校验 Host 头防范 DNS 重绑定；通过域名访问时，用 `--allow-host hive.lan:8765` 追加。需要 TLS 时由网关终止。盘中行情读取 `strathive setup` 中配置的银河连接；未配置时，行情工具会说明数据源不可用，账本工具照常可用。

**策略 Agent** 把服务配置为 Streamable HTTP MCP，地址为 `http://<服务地址>/mcp`，请求头带 `Authorization: Bearer <令牌>`。同机时地址用 `127.0.0.1:8765`，令牌直接取自 `--token-file` 写出的文件；跨机时，由用户把令牌文件转交到策略机。建议用环境变量传递令牌，不要把令牌写进可能提交到版本库的配置文件。

```sh
export STRATHIVE_TOKEN="$(cat ~/hermes.token)"

# Codex
codex mcp add strathive --url http://192.168.1.20:8765/mcp --bearer-token-env-var STRATHIVE_TOKEN

# Claude Code
claude mcp add --transport http strathive http://192.168.1.20:8765/mcp \
    --header "Authorization: Bearer $STRATHIVE_TOKEN"
```

Codex 每次启动时从环境变量读取令牌；Claude Code 会把展开后的令牌保存在本机用户配置中，换发令牌后需要重新添加。其他支持 Streamable HTTP 的客户端，按各自的配置格式填写同样的地址和请求头，例如：

```json
{"mcpServers": {"strathive": {"type": "http", "url": "http://192.168.1.20:8765/mcp",
  "headers": {"Authorization": "Bearer <令牌>"}}}}
```

本期只提供 HTTP 传输。只支持 stdio 的客户端暂不能接入。

可以先让策略 Agent 在测试账本上体验：

> 使用 $strathive，建立一个只有 10,000 元现金的券商账户，股票佣金费率 0.03%，建账截止时间为 2026-11-01 09:00。创建一个人工策略，并在 2026-11-02 09:00 启动该策略，分配 2,000 元期初现金。

业务写入都带 `request_id`，超时后用相同编号和参数重试，会返回原结果，且只入账一次。作废成交和改动账目的更正，要先调用对应的 `*_preview`，再携带返回的 `preview_id` 应用。参数结构随 `tools/list` 发布；期初持仓、券商快照等原来以文件提交的内容，现在作为结构化参数提交，券商 CSV 可以原文放进 `csv_text`。工作流见 [MCP 用法](skills/strathive/references/mcp.md) 和 [结构化参数](skills/strathive/references/inputs.md)。

## 运维 CLI

运维 CLI 在服务机上运行，返回 JSON，不经过 MCP，服务停止时也能使用。默认使用向导选定的账本，全局 `--db PATH` 可以指定单次操作的账本。

- `strathive db backup --file backup.sqlite3` 创建一致性备份。`strathive --db recovered.sqlite3 db restore --file backup.sqlite3` 恢复到新账本，恢复后可通过 `strathive setup` 选用这个文件。旧账本须先按下文执行离线转换。
- `strathive security sync` 手动刷新证券目录，`security sync-status` 查看最近一次尝试和成功时间，`security import --file securities.csv` 把 CSV 导入独立的证券目录库。`security lookup` 用于核对证券。
- `strathive schedule register|enable|disable|status <任务|all>` 管理证券目录和历史同步定时器。register 安装或更新定义，并保留原有的启停状态；disable 停止后续触发，正在执行的同步会正常结束。
- `strathive data status|doctor|configure|quote|bars` 管理数据源并核对行情，历史组件命令见下节。

## 可选历史数据组件

历史数据能力可在 `strathive setup` 中选择安装，也可随时单独操作：

```sh
strathive data history install
strathive data history status
strathive data history uninstall
```

主包包含账本、MCP 服务、运维 CLI 和 Python 运行时。历史组件启用时再下载锁定的 CNEquity 0.25.0 及其依赖，安装到独立环境；用户无需另装 Python、uv、Git 或编译工具。首次安装需要网络，约数百 MB 下载及约 0.8GB 安装空间；DuckDB 扩展准备后复用缓存。主包不包含这些重依赖。

安装只准备软件、检查临时离线样本并初始化历史库，不自动采集全市场或启用历史定时器。需要行情时再指定证券、日期和周期：

```sh
strathive data history backfill --start 2026-11-09 --end 2026-11-23
strathive data bars --security SH.510300 --start 2026-11-09 --end 2026-11-23
```

卸载会停止历史任务、移除由 StratHive 管理的组件环境及下载缓存，保留历史行情、分钟清单和投资账本；重新安装后继续使用保留的数据。用户自备的 Python 环境、主包 Python 和共享 DuckDB 扩展缓存保留。安装失败可重试，修复使用 `strathive data history install --repair`，原环境和配置在新环境检查通过前保持有效。

正式发布的 `.deb` 内含与该版本对应的制品地址和 SHA-256。离线时可从同一 Release 下载独立的 `strathive-history-*.tar.gz`，用 `data history install --bundle FILE` 安装；首次准备扩展仍需要网络或已有扩展缓存。源码开发或未发布构建须先生成制品及清单，并传入 `--manifest FILE --bundle FILE`，不会自动安装未经锁定的最新版。

从 v0.3.0 起 Skill 分为两个：运维 Agent 使用 **`strathive-admin`**，管理服务、令牌、数据源、历史组件和定时任务；策略 Agent 使用 **`strathive`**，只通过 MCP 工作。安装向导提供与版本对应的链接和本机副本。此前的 `strathive` Skill 描述的是已移除的业务命令，需要按向导更新。

## 升级与回滚

单策略账本格式为 1000。新建账本直接用 `setup`。升级 v0.4.3 的 0007 账本时，请停服、停脚本，核清未知结果和待发通知，用旧版备份账本与配置。更早的账本先在副本上用旧版升至 0007。新版不直接打开旧库。

```sh
strathive db convert-strategies --source old.sqlite3 --target new.sqlite3 --dry-run
strathive db convert-strategies --source old.sqlite3 --target new.sqlite3
```

目标须为新文件。预演和正式转换都校验外键并逐账户重放比对资产。保留原库及输出的编号、版本映射，核对旧档案未采用的编辑、复盘和通知。旧回执号禁止重用。按新编号重签业务令牌，重做尚未提交的更正预览，同步更新两个 Skill、脚本和 webhook 接收器。HTTP 改用 `/api/v2/tools`，事件携带 `schema_version=2` 和 `data.strategy_id`。通过 `setup` 选择新文件并检查服务配置中的账本路径，确认后再启动。详见[转换与切换](docs/F005-strategy/04-cutover.md)。

转换报告的 `pending_deliveries` 列出未确认的投递号。只要订阅有一条未处理的旧投递，整个订阅就暂停，不影响其他订阅。逐条核对旧账、接收方记录及指令有效性。已送达或已失效时执行 `strathive --db new.sqlite3 db resolve-delivery ID skip`。仅在确认未送达且仍有效时选择 `retry`，服务将沿用原事件号并按新版内容重新签名。核对前不要删除订阅或改名。

回退仅适用于尚无新写入或外部投递时。否则先停写备份并核清新增事实，勿用旧库覆盖新库。

## 本地开发

使用 `uv run strathive` 调用 CLI，使用 `uv run pytest` 验证。

离线证券目录记录来源和获取日期。深交所接口不可用时，深圳条目采用东方财富目录。可运行 `uv run python scripts/update-securities.py` 更新源码中的离线目录。

普通 PR 的 CI 运行 `uv run --locked pytest -q`，不构建安装包或启动 Docker。维护者用 `uv run --locked python scripts/history/build.py` 生成独立历史制品及清单，再运行 `./scripts/build-deb.sh` 在本机构建 `.deb` 和 `SHA256SUMS`。

推送与 `pyproject.toml` 版本一致的 `vX.Y.Z` 标签后，Linux release 工作流运行测试、构建安装包、验证 Ubuntu 安装和干净容器中的包内运行时，再创建 Release 草稿供维护者核对发布。也可在 GitHub Actions 中手动运行该工作流，提前验证并下载构建产物；手动运行不创建或更新 Release 草稿。 [实施计划](docs/mvp/银河数据源与Linux发布实施计划.md)

发布验证还在已安装的独立历史环境中运行临时离线样本，覆盖参考资料刷新、日线同步及真实存储。正式 Release 发布后自动仅保留最近 3 个已发布正式版本；更早的 Release 及下载附件删除，Git 标签和源码历史保留。草稿及预发布版本不参与这项清理。

## 盘中参考估值

目录和行情可分别选择来源。已有银河连接时，可用以下命令选用银河行情；该命令只保存选择，不代表连接已验证。`doctor --online` 验证日历，盘中用 `quote --refresh` 验证实际报价。没有 SDK、账号或权限时，相关功能返回不可用或降级为旧价，账本操作仍可使用。策略 Agent 通过 MCP 的 `reference_quote` 和 `valuation_query` 获取同一套报价和参考市值。

```sh
strathive data configure --provider galaxy
strathive data status
strathive data doctor --online
strathive data quote --security SH.600000 --security SZ.159915 --refresh
```

默认报价缓存约 60 秒，`--refresh` 跳过短缓存，`--offline` 禁止联网。结果保留价格时间、来源和降级说明；`age_seconds` 给出距离行情时刻的秒数（无精确时刻时为空），`stale_days` 给出距 `session_date` 的自然日数。完整缺价的持仓不会按零值或成本计入总资产。

银河同账号的取价、日历、收盘价、目录同步和盘中订阅共享会话。远程服务运行时，本机运维 CLI 和同步任务自动转发到服务持有的 SDK 会话；服务未运行时，短请求由账号锁串行执行。账号被占用但共享入口不可达时返回 `source_busy`，连接配置变化时返回 `source_configuration_changed`，需要重启服务。会话共享限于同一服务机和系统用户；不要在其他机器上同时登录同一个银河账号。

银河目录保留源端返回的沪深主板、创业板、科创板股票和 ETF。`data status`、`data doctor` 与 MCP 的 `data_capabilities.catalog` 公布本地板块条目数及目录同步状态；目录缺少某板块只能说明本地未覆盖，不能据此判断账号没有行情或交易权限。`market_snapshot` 和 `reference_quote` 的混合批次会返回已识别证券的数据，并在 `unsupported` 中逐项列出未知输入；全部未知时仍返回 `not_found`。

银河明确返回 `-95` 时，查询结果按证券报告 `market_permission_denied`，保留 `vendor_code=-95`：盘口和分钟线见各证券的 `errors`，参考价和收盘价见 `errors_by_symbol`。空数据（SDK `-76`）仍表示没有数据，通用失败（如 `-100`）仍是 `source_failed`，均不会猜成无权限。只有已知的订阅拒绝会阻止新登记；查询结果不会授予、撤销或清除订阅状态。首次登记的 `pending_first_frame` 仅表示清单已保存，之后用 `market_watch_status` 检查每种数据的 `permission_denied`、`source_error` 或 `ready`。订阅拒绝在重新订阅成功或收到正常推送后清除，不会仅因等待超时变回待首帧。真实权限调整后可重启远程服务重新验证。[脱敏实测与故障注入结果](docs/F003-remote-services/Issue33银河权限实测.json)

停止服务时，先停止接收本机 SDK 请求，等待已接收的同步请求和当前采集批次完成，再注销会话。systemd 的停止预算为 210 秒；已有用户服务需用 `remote service register` 按原监听参数更新单元后生效。

带持仓建账、持仓交接会按生效日期自动获取收盘价并回显；行情不可用时仍可入账，返回的 `valuation_warning` 会列出缺价标的、估值交易日（日历不可用时为空）和已知错误。此时相关收益暂不可用，请勿重复记账。

启用账本的远程服务启动时会扫描已有账本，此后每轮结束 15 分钟后重试。服务按原生效日期补齐缺价并重算账户和策略，保留已保存的价格（包括手工交接价）。也可通过 MCP 的 `valuation_complete` 立即尝试补齐。用 `strategy_query` 查看最新状态，重复提交原请求只会返回当时的回执。期初及交接价格随账本备份，不依赖行情缓存恢复。

清仓时以报价返回后的决定时刻为界，拒绝未来报价。盘中缺价仅在决定后 30 分钟内自动重试，只采纳同交易日、决定时刻及此前 5 分钟内的有效缓存报价。超时后可用 `valuation_complete` 手动重查。无法核实的阶段盈亏保持空值。盘后决定仍可按当日收盘价补齐。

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
  --review-at 17:50 --factors-at 18:10 --minute-at 18:15 --indices-at 18:40 \
  --retry-at 20:00 --preopen-at 08:45 --maintain-at 04:00
strathive data history run snapshot
strathive data history run minute
strathive data history run factors
strathive data history run indices
strathive data history run maintain
```

`run indices` 收集最新交易所基金目录中 ETF 跟踪的指数及主流指数的日线点位，首次从 2016 年起回补。交易所代码（如 `SH.000300`）取自 BaoStock，中证、国证独有的指数分别写作 `CSI.931151`、`CNI.980017`，取自两家指数公司官网。早年只有收盘点位的行开高低留空，标记 `close_only`。恒生、海外、债券和商品指数没有来源，在 `uncovered` 中列出。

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
