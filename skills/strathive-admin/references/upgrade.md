# 升级旧版并接管现有策略

从格式 1000、1001 进入本版先按下文单策略账本升级办理。用户决策、任职和投递记录须同时按[用户决策与投资助理升级](#用户决策与投资助理升级)保全。

适用于已装 StratHive 0.4.x 或更早版本的机器。目标版本使用单策略账本（格式 1002），新版不会直接打开旧账本，也不会改动它。升级时先在副本上转换出一个新账本文件，核对无误后再切换过去。原账本保持原样，留作审计和回退。

先读[安装、升级与 OpenClaw 协作](install.md)开头的规则，用其中第 1 步确认这是一次升级。第 1 至 3 步用旧版命令完成。之后按[安装指南](install.md)第 2 步校验并安装新版，再从本文第 4 步继续。

## 1. 盘点（只读）

```sh
W="$HOME/strathive-upgrade/$(date +%Y%m%d-%H%M%S)"; install -d -m 700 "$W/inventory"
C="${XDG_CONFIG_HOME:-$HOME/.config}"
dpkg-query -W -f='${Version}\n' strathive > "$W/inventory/version.txt"
python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("ledger", "默认 ~/.local/share/strathive/ledger.sqlite3"))' \
  "$C/strathive/settings.json"
for cmd in "remote service status" "remote status" "remote agent list" "remote notify list" \
           "schedule status all" "data status" "data history status"; do
  echo "== strathive $cmd"; strathive $cmd
done > "$W/inventory/strathive.txt" 2>&1
systemctl --user list-units 'strathive*' --all --no-pager > "$W/inventory/units.txt" 2>&1
crontab -l 2>/dev/null | grep -n strathive > "$W/inventory/crontab.txt"
openclaw cron list --all --json > "$W/inventory/openclaw-cron.json" 2>&1
```

不要读取或复制 `settings.json` 中的银河密码，也不要读取 `remote.json` 中的密钥。向用户汇总以下内容：

- 已装版本、账本路径和账本大小。
- 业务服务的监听参数，取自 `~/.config/systemd/user/strathive-remote.service` 的 `ExecStart`。以及服务是否启用、正在运行。
- 授权：每个 Agent 的名称、授权组和对象范围。旧角色 `steward`，或者 `run_*` 授权，都需要换发。
- 推送订阅：名称、接收地址和所属 Agent。
- 定时任务：证券目录、历史同步、OpenClaw 定时任务、crontab 中涉及 StratHive 的条目。
- 还有哪些 Agent 或脚本持有令牌，例如 Hermes、Codex、WorkBuddy 或行情脚本。本机查不到的，请用户逐一列出。

然后请用户确认两件事：

1. 是否所有策略 Agent 都已停止提交，没有结果未知的写入。如有未知结果，先让原 Agent 用原 `request_id` 重试，核清后再继续。
2. 待执行的指令，是否已在券商端处理并记账，或者确定在切换后再处理。

## 2. 停止写入

向用户说明：停止后，策略 Agent 无法记账和查询行情，盘中停止会中断行情采集。取得同意后执行：

```sh
strathive remote service disable
strathive schedule disable all
pgrep -af 'strathive.*remote serve' || echo "服务已停止"
```

经用户同意，暂停其他会写入账本的任务。用 `openclaw cron disable ID` 暂停旧的 OpenClaw 定时任务，暂停 crontab 中的条目，并停止外部平台上的投资经理。在 `progress.md` 记下暂停了哪些任务，以便回退时恢复。

## 3. 备份

```sh
install -d -m 700 "$W/backup"
strathive db backup --file "$W/backup/ledger-before.sqlite3"
sha256sum "$W/backup/ledger-before.sqlite3" > "$W/backup/ledger-before.sha256"
cp -a "$C/strathive" "$W/backup/config-strathive"
install -d -m 700 "$W/backup/units"; cp -a "$C"/systemd/user/strathive-* "$W/backup/units/" 2>/dev/null
cp -a "$(openclaw config file)" "$W/backup/openclaw.json" 2>/dev/null
crontab -l > "$W/backup/crontab" 2>/dev/null
```

`config-strathive` 中有银河凭据、推送密钥和令牌哈希，只能留在这个权限 700 的目录中，不要打包外传。旧版安装包留作回退。用户手里没有时，可从 GitHub Release 下载同一版本，并校验 `SHA256SUMS`。项目会长期保留 v0.4.3。

然后按[安装指南](install.md)第 2 步下载、校验并安装新版。

## 4. 识别账本格式

```sh
strathive db inspect --file "$W/backup/ledger-before.sqlite3" --summary > "$W/inspect-before.json"
```

| `format` | 处理 |
|---|---|
| `legacy-0007` | 0.4.x 账本，进入第 5 步 |
| `legacy-older` | 0.4 以前的账本，先执行下面的"旧格式先升到 0007" |
| `strategy` | 之前已完成转换，跳到第 6 步，并用 `progress.md` 确认实际使用的新账本 |
| `unknown`、`empty`，或 `integrity` 不是 `ok` | 停止切换。保留全部文件，恢复旧版服务（见"回退"），报告给用户 |

**旧格式先升到 0007。** 用 v0.4.3 安装包在隔离目录中升级账本副本，不安装旧包，不影响系统：

```sh
install -d -m 700 "$W/v043"; cd "$W/v043"
curl -fLO https://github.com/huguozhen/strat-hive/releases/download/v0.4.3/strathive_0.4.3_amd64.deb
curl -fLO https://github.com/huguozhen/strat-hive/releases/download/v0.4.3/SHA256SUMS
sha256sum -c --ignore-missing SHA256SUMS && dpkg-deb -x strathive_0.4.3_amd64.deb root
cp "$W/backup/ledger-before.sqlite3" "$W/ledger-0007.sqlite3"
env XDG_CONFIG_HOME="$W/v043/home/config" XDG_DATA_HOME="$W/v043/home/data" XDG_CACHE_HOME="$W/v043/home/cache" \
  "$W/v043/root/opt/strathive/python/bin/python3.14" -I -m strathive --db "$W/ledger-0007.sqlite3" db init
strathive db inspect --file "$W/ledger-0007.sqlite3"
```

结果应为 `legacy-0007`。之后第 5 步用 `$W/ledger-0007.sqlite3` 作为转换源。

## 5. 预演和转换

转换源是第 3 步的备份，或上一步升级后的副本，不要用正在使用的账本文件。目标文件必须不存在。

```sh
SRC="$W/backup/ledger-before.sqlite3"          # 或 $W/ledger-0007.sqlite3
NEW="$HOME/.local/share/strathive/ledger-strategy.sqlite3"
strathive db convert-strategies --source "$SRC" --target "$NEW" --dry-run > "$W/convert-dry-run.json"
```

`ok` 为 `false` 时停止。`migration_conflict` 说明旧账中有无法自动解释的数据，例如草稿带有资产。把消息原文报告给用户，不要修改旧账来强行通过。

向用户展示预演结果：

- `mapping`：每条旧运行或旧档案对应的新策略编号和名称。旧编号不能直接当作新编号使用。
- `pending_deliveries`：尚未确认送达的推送，在第 8 步逐条处理。
- `unpublished_sources`：旧档案中有未采用的方法编辑，原文只保留在备份中。
- `detached_reviews`：因策略拆分而与新策略脱离关联的复盘。

用户确认后正式转换。正式转换会重复预演中的全部检查：

```sh
strathive db convert-strategies --source "$SRC" --target "$NEW" > "$W/convert.json"
strathive db inspect --file "$NEW" --summary > "$W/inspect-after.json"
```

比对 `inspect-before.json` 和 `inspect-after.json`：

- 每个账户的现金和持仓应完全一致。
- 旧版的每条 `runs` 应在新版 `strategies` 中有同号策略，状态一致。
- 没有运行记录的旧档案会成为新编号的草稿。
- `last_event_id` 不变。

`NEW` 已存在时，不要删除或覆盖它。转换只在全部成功后才生成目标文件，所以它是一次已完成的转换。用 `db inspect` 确认后从第 6 步继续。

## 6. 切换账本

```sh
strathive setup --ledger "$NEW" --source keep
strathive db inspect
```

`--source keep` 保留原数据源和银河连接，不需要重新输入密码。

## 7. 恢复服务和定时任务

按盘点得到的原监听参数，重新注册业务服务。服务单元里记录了账本路径，必须重新注册：

```sh
strathive remote service register --listen 127.0.0.1:8765    # 与原参数一致，可重复 --listen/--allow-network
strathive schedule register all
```

此时先不要启用服务。完成第 8 步后再启用，避免旧凭证和旧订阅出现在新服务上。

## 8. 换发凭证与推送

```sh
strathive remote agent migration-plan --report "$W/convert.json" > "$W/grant-plan.json"
```

向用户逐条说明 `reissue` 中的建议，并取得决定：

- 旧 `steward` 拆分为管家（assistant）和指令中台（instruction）两份凭证。
- 旧的策略凭证按映射换成新策略编号，每份凭证只管一条策略。覆盖多条策略的旧凭证要拆开。
- `decision_needed` 为 `true` 的条目，必须由用户决定交给谁，或者直接撤销。

按决定执行。令牌只写入文件。同名重新授权会自动换发新令牌，旧令牌立即失效。

```sh
strathive remote agent grant NAME --role strategy --strategy 新编号 --token-file 路径
strathive remote agent revoke 不再使用的名称
```

本机 Agent 的令牌直接写到其配置引用的路径。外部平台的令牌请用户转交，在报告中登记为"待外部更新"，不要声称已经更新。

推送订阅保留原名称，账本中的推送进度按名称保存。`action` 为 `repoint` 的订阅，用同名重新添加，指向新的指令中台：

```sh
strathive remote notify add 原订阅名 --agent desk --url http://127.0.0.1:8644/webhooks/strathive --secret-file "$HOME/.config/strathive-bridge/webhook.secret"
```

`convert.json` 的 `pending_deliveries` 中，只要一个订阅还有未处理的旧投递，这个订阅就会整体暂停。逐条与用户核对接收方是否已收到、指令是否仍有效：

```sh
strathive db resolve-delivery 投递号 skip     # 已送达，或已经失效
strathive db resolve-delivery 投递号 retry    # 确认未送达且仍然有效，按原事件号重新签名发送
```

不确定时选 `skip`，并请用户按指令编号人工跟进。不要为了清空列表而选择 `retry`。

然后启用业务服务和原先启用的定时任务：

```sh
strathive remote service enable
strathive schedule enable security-sync      # 只启用盘点时已启用的任务
strathive remote status
```

## 9. OpenClaw 与旧任务

先按[飞书回复与插件升级](install.md#飞书回复与插件升级)核对当前选中的飞书插件、兼容副本和回退路径。显式加载的插件须单独跟进升级。重载后检查 `openclaw.feishu_replies`。

按[安装指南](install.md)第 4 步配置管家、指令中台和投资经理。升级时还要处理以下事项：

- 盘点中与 StratHive 相关的旧 OpenClaw 定时任务、crontab 条目和旧接收脚本，逐一请用户决定删除或保留，并确保同一策略只有一个调度来源。`strathive-bridge check` 的 `openclaw.cron` 会列出残留任务。
- 删除各 Agent 工作区中的旧通用 Skill `strathive`，改用按角色拆分的 Skill。查找方法：`find ~ -maxdepth 6 -type d -path '*skills/strathive'`。删除前请用户确认。
- 映射中每条未结束的策略，由用户选择托管、外部或暂不安排。外部投资经理需要更新三处：新令牌、新策略编号，以及 `/usr/share/strathive/skills/strathive-manager` 中的 Skill。
- **与 Hermes 等其他 Agent 共存时，只清理 StratHive 的部分。** 可以撤销或归档它持有的 StratHive 令牌，删除旧通用 Skill、StratHive 推送订阅和指向 StratHive 的 MCP 配置。如果 Hermes 还承载其他业务，不要停 `hermes-gateway.service`，也不要改它的飞书配置；需要停的只是指向 StratHive 的推送路由。Hermes 的推送接收默认也用 8644 端口，与协调进程冲突时，改协调进程的 `port` 和推送地址，不要停 Hermes。拿不准某个服务是否只为 StratHive 服务时，先问用户。
- 旧群或旧消息中的指令没有消息映射。回复旧指令时，在指令中台群写明指令编号。

## 10. 验收与报告

执行[安装指南](install.md)第 5 步的检查，并核对以下内容：

| 项目 | 方法 | 通过条件 |
|---|---|---|
| 资产 | `inspect-before.json` 与 `inspect-after.json` | 各账户现金、持仓一致 |
| 策略归属 | `convert.json` 的 `mapping` | 每条旧运行都有新策略，名称和状态一致 |
| 历史记录 | `inspect` 的 `records` 与 `last_event_id` | 成交、指令和事件数不少于旧账，事件高水位不变 |
| 权限 | `remote agent list`、`check` 的 `mcp.*` | 无旧角色。管家不能记成交，中台不能管生命周期 |
| 服务 | `remote status`、`check` | 业务服务和协调进程各运行一个 |
| 通知 | `notify list`、`notify test`、`check` 的 `notify.*` | 只有一个接收端，测试消息已到达指令中台群 |
| 定时任务 | `schedule status all`、`check` 的 `openclaw.cron` | 没有旧版遗留的任务，同一策略没有两个调度来源 |

报告格式如下。报告中不包含令牌、密钥或账户明细，只写路径和数量：

```text
StratHive 升级报告
版本：旧 → 新；账本：旧文件（保留） → 新文件
结果：通过 / 未通过（失败位置：第 N 步，error.code，原文）
资产与归属：账户 N 个一致；策略 N 条（托管 N，外部 N，未安排 N）
权限：换发 N，撤销 N，待外部更新：…
通知：订阅 …，旧投递 skip N / retry N
定时任务：新建 N，删除旧任务 N
需要用户继续处理：…
回退：可直接回退 / 不可直接回退（原因：已有新写入或外部投递）
文件：工作目录 $W，备份、转换报告、预演报告
```

## 中断后重试

1. 读取 `progress.md`，确认最后完成的步骤，再用第 1 步的命令和 `strathive db inspect` 核对现场。
2. 各步骤都可以安全重做。下载会重新校验。目标版本已安装时，`apt install` 不会再做改动。转换目标已存在时，直接用 `inspect` 确认，不要重转。同名授权不带 `--rotate` 时不会换发令牌。同名订阅和 OpenClaw 安装重复执行时，结果不变。策略登记只补缺失的步骤。
3. 停在第 2 至 5 步之间时，旧账本没有任何变化。要回到旧版，按下一节执行。

## 回退

回退的边界取决于新版是否已经产生过写入或外部投递。

**新服务启用之前**，即第 8 步之前，可以直接回退：

```sh
strathive remote service disable 2>/dev/null; systemctl --user disable --now strathive-bridge 2>/dev/null
sudo apt install --allow-downgrades "$W/旧版安装包.deb"
rm -rf "$C/strathive"; cp -a "$W/backup/config-strathive" "$C/strathive"
cp -a "$W/backup/units/." "$C/systemd/user/"; systemctl --user daemon-reload
strathive remote service enable
```

然后恢复第 2 步暂停的任务。OpenClaw 配置改动过的，用 `$W/backup/openclaw.json` 或 `$D/backups/` 中的备份恢复，再重启网关。旧账本从未被修改过。

**新服务启用之后**，不能直接切回旧库。新账本可能已有成交、补价或指令，外部可能已收到推送。正确做法是：

1. 停写。
2. 分别备份新旧两侧。
3. 逐项核对切换后新增的成交、补价、指令和投递。
4. 优先在新版上修复，向前恢复。

不得用旧库覆盖新库，也不得重复发送推送。旧令牌已经失效，旧 Agent 即使回到旧版也需要重新授权。

## 单策略账本升级（从格式 1000、1001 升至 1002）

单策略账本沿用原有令牌。先按下文协作升级清单核实在途确认、任务、投递和挂单。停写后对现有的 hosting.db、desk.db、owner.db、watch.db 分别做 SQLite 一致备份，保留插件和角色文件，在禁用上游和外发的隔离副本上演练升级、中断恢复及原报告回读。验证资产、认领、任职和回执一致。历史档案回填单独按账户预览，不能混进结构升级。Remote 启动后日终任务可能立即产生首笔新写入。

**分阶段启用投资记录。** 在隔离副本验证旧仓、日终归档、历史调资、交接重放、手工订正和原报告。逐账户及策略对照现金、数量、成本、边界估值和原回执。保留原有监听、来源网段和主机参数，注册服务时明确带上 `--performance-stage`。默认 `archive` 和 `review` 均支持期间复盘、收益比较和本地保存，`delivery` 还支持已授权订阅的投递。升级沿用已授权阶段，不自动提升或开启正式考核。恢复投递前模拟中断和重复请求。阶段变更按原维护窗口重载服务，运行 `strathive remote status` 核对 `performance_stage`。

**核对复盘入口**　在隔离副本以各角色真实权限范围抽查。管家和指令中台可以跨账户、跨策略查询。托管经理、外部经理和投资助理的业务凭证仅能读写任职策略，已有凭证、脚本和定时任务同样适用。公共行情照常可用。纯行情、运维和内部签名凭证不会因此取得账本读取能力。核对中台工具清单含 strathive_call，抽查经理与助理只见任职策略，管家和中台可跨策略查阅，均不能越权写入。刷新工具清单，确认旧客户端已停止调用复盘 HTML 导出和人工履约登记。核对旧报告回读、订正后过期标记及未传 `view` 的兼容性。核对实际加载目录中的角色参考和 `python3 scripts/review.py --help`（管家、经理、投资助理），外部经理另行更新。脚本处理私有文件，不能以升级为由开放账本权限或扩展工具执行范围。

**升级前核对助理排程。** 记录仍有效的订阅、上次出队状态及未送达的报告编号。安排停送窗口，防止旧排程在仅归档阶段继续提交。恢复后按任职用 `advisor_schedule` 的 `pending`、`receipt` 核对仍在有效期内的队列。旧版有效待送稿需本人受信 `retry` 逐项确认，旧请求号冲突时查原稿，禁止换号补发。不得自动补投结果未知、已失效、已到期或按约静默的任务。

1. 盘点：记录已装版本、`strathive db inspect --summary` 的结果，以及 `strathive-bridge check` 的结果。
2. 经用户同意，停止协调进程和业务服务：`systemctl --user stop strathive-bridge`，`strathive remote service disable`。
3. 备份账本：`strathive db backup --file "$W/backup/ledger-before.sqlite3"`。备份 `~/.config/strathive-bridge` 时保持目录权限 700。
4. 按[安装指南](install.md)第 2 步下载、校验，请用户用 `sudo apt install` 安装新版。停写期间使用新版执行 `strathive db init`，核对 revision 为 1002。格式 1000 和 1001 会在原文件旁另存 migration_backup 后升级，保留这个备份。
5. 重新生成服务单元并启动：`strathive remote service register` 使用原监听参数及本次选定的运行阶段，然后 `strathive remote service enable`；`strathive-bridge register-service --config ~/.config/strathive-bridge/config.json`，再执行 `systemctl --user daemon-reload`。保持 Bridge 停止，避免安装时锁冲突。
6. 已装的 Skill 不会自动更新。执行 `strathive-bridge install --config ~/.config/strathive-bridge/config.json --dry-run`，把变更展示给用户，确认后去掉 `--dry-run` 执行。从 0.5.0 或 0.5.1 升级时，这一步还会补上 `agents.ownership` 和群绑定的飞书账号，经理群在协调进程下一轮同步时修正。已托管的经理在下一轮同步时恢复完整能力，StratHive 原先替它们建的检查和汇报任务会被删除。请提醒用户：需要定时检查或汇报的，直接告诉对应经理自己安排。
7. 核对 agents.entries.instruction 的 model、runtime、identity。若旧版清掉了设置，检查预演的 desk_backup 路径和字段，确认属于同一工作区且确需恢复，再给第 6 步命令加 `--restore-desk --dry-run` 预览。确认后仅去掉 `--dry-run` 执行。恢复只补缺失字段。没有合适备份时请用户核定模型并手动配置。先执行 `openclaw gateway restart` 加载新插件，再执行 `systemctl --user enable --now strathive-bridge`，待经理工作区同步后，实测中台对话和经理自建会话，核对当天 market_calendar 的来源和覆盖；数据不足请报告未知。
8. 用 `strathive db inspect --summary` 与第 1 步的结果比对资产和策略，执行 `strathive-bridge check`，按安装指南第 5 步输出验收报告。

旧版不能读取 1002。若尚无新写入，停服保留现场，用旧版和升级前备份恢复到新路径，核对资产和服务单元后切换。有新写入时先停写备份，核对调资、成交、指令、补价和投递记录，在新版上修复。禁止直接回填格式号或覆盖账本。


## 用户决策与投资助理升级

本次在原有策略活动中保存决策归属、任职与用户确认记录。投资记录与复盘需要格式 1002。既有策略默认保留原行为，不按名称、成交方式或监督模式修改归属。升级程序不会自动聘请助理或为业务策略开通盯盘。

1. **盘点。** 确认实际运行代码、OpenClaw profile、Bridge 配置路径、Remote 授权、现有策略群、未结指令、在途委托、通知位置和定时计划。检查当前会话、工具调用、关联父任务和待投递结果，等待交易与业务空闲窗口。记录已有告警。不要在业务群发送测试通知。
2. **备份和演练。** 将账本、Remote 配置、Bridge 私有目录、OpenClaw 配置、插件、系统 Skill、各 Agent 工作区加载副本及个性化文件保存在权限 700 的回退目录。若已存在 `hosting.db`、`desk.db`、`owner.db` 和 `watch.db`，分别做 SQLite 一致副本。检查完整性，隔离副本演练启动和读取，使用模拟飞书及行情，不能沿用真实投递或上游连接。
3. **切换。** 在已授权窗口内暂停可能写入的任务，停 Bridge、再停 Remote，复核切换前最后的账本事实、主卡映射与游标。替换实际运行代码、插件和 Skill，保留模型、任职、群、个性化内容和已有凭证。按[安装指南](install.md#投资助理)配置独立用户确认授权。先查看 `strathive-bridge install --config "$D/config.json" --dry-run` 的变更，确认安装范围后执行正式安装。避免覆盖中台工作区自行维护的内容。启动 Remote，核实健康和业务工具。重载 Gateway，核实插件、飞书连接和消息读取权限，再启动 Bridge。独立 Data 无需重装或重启。
4. **验收。** 使用 `strathive-bridge check --config "$D/config.json"` 和 `status` 检查 `mcp.owner`、`hosting.access`、各角色及调度。确认原策略编号、开始时间、状态、资产和指令均未变化，原投递与游标未回拨。下一轮同步后检查工作区 Skill 与 `TOOLS.md`。文件写入、会话实际加载、真实消息送达分别登记。新增角色只在隔离库验证或用户明确增聘后核实，外部平台单独安装。恢复先前暂停的计划前核查失效期和重复风险。
5. **回退。** 先停新增写入及对外投递并保全切换后状态。确认没有新决策、任职、指令、成交、活动、确认或消息投递且格式兼容时，撤销本次新增的独立授权，按清单恢复旧程序、插件、配置和角色文件，核实授权与通知位置后再启动。旧程序无法执行用户决策和任职限制。出现新增事实、待核回执或情况不明时，保留两侧副本，逐项核对后优先在新版修复。不要用旧库覆盖新事实、将用户策略交给旧经理、重播确认或重发盯盘事件。

### 托管经理接入与权限升级

仅升级接入能力时，无需迁移账本。先检查在途任务，在授权窗口备份配置、插件、程序、登记库、Skill 和实际工作区文件。保留工作区符号链接。停 Bridge 后按安装指南更新插件、系统和管家 Skill，先重载 Gateway 再启动 Bridge。禁止让旧插件处理经理发给管家的新路由。

Bridge 逐个同步已有托管经理，维护 TOOLS.md 受管区块和经理 Skill，修正发送名单为 main 和已绑定的 data。原 ID、群、模型、个人笔记、调度与迎新状态保持不变。核对 `hosting.access` 和第二轮同步，不重新登记或签发。按 TOOLS.md 在实际工作区用可信脚本只读查工具目录。外部经理由所属平台维护。回退时停 Bridge，先撤回新路由，恢复受管文件、插件和程序，重载 Gateway 后再启动 Bridge。保留新增业务和投递记录。

### 升级指令中台

确认业务服务与 Bridge 都已升级并重启。检查 `strathive-bridge check` 的 `mcp.instruction` 和 `openclaw.desk_tools`，旧业务服务无法识别成交核对参数。保留整个 Bridge 目录，包含 desk.db 及投递映射。原生表单已移除，不恢复未提交的表单。升级前已生成的预览不会自动写入。补录前先查成交，使用[飞书指令卡和文字记账](install.md#飞书指令卡和文字记账)核对新工具与指令引用。

托管经理升级后检查模型、认证及 Gateway 加载状态，见[新聘与更换模型](install.md#新聘托管经理或更换模型)。现有经理保留内部 ID、会话和自定义名称。
