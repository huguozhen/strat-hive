# Issue #10：历史同步运行修复

记录日期：2026-12-01。对应 [issue #10](https://github.com/huguozhen/strat-hive/issues/10)。保持主包版本 0.2.0、历史组件 CNEquity 0.25.0 / `dd6881ad…`，本次不打标签、不创建或发布新版 Release。

2026-12-02 追加了独立证据分类：有明确证据的全天停牌／无竞价 K 线不再算缺口；确认交易却缺行、证据冲突保持待补；未知缺口继续适用暂缓上限。`classify-gaps` 可重评估旧任务。后续行为与来源实测以 [停牌证据接入记录](停牌证据接入记录.md) 为准，下面保留第一轮修复的原因和验证记录。

## 修复行为

| 反馈 | 原因及修复 |
|---|---|
| 分钟、补跑撞锁秒退 | 定时同步和维护等写锁，手动同步仍即时报告 busy。日线、分钟、因子独立服务；新增因子和维护 timer。 |
| 首次回补被 6 小时限制打断 | 新默认进程上限 24 小时，schedule 同时配置 systemd 和工作进程上限；`configure --timeout-hours` 可独立调整进程超时。`--max-batches` 按证券／数据集限制本次任务数，保留剩余队列；续跑先完成旧队列，不为完成证券不断生成刷新任务。 |
| 源端持续缺行无限补跑 | journal 为批次增加 attempts，为缺失日期增加 gap_attempts。成功返回仍缺数据累计达到默认 3 次后暂缓，状态 deferred；缺口和覆盖不完整继续显示。失败不消耗此缺口上限，可单独补跑 failed；deferred 允许主动重查。 |
| 每次重查重写历史分区 | 入库比较排除单纯变化的 fetched_at；不变行情不生成新快照。内容、来源或数据版本变化仍发布修订。因子获取只构建请求日期范围内的行，避免每次刷新送入全历史。 |
| 旧快照和文件无限累积 | `maintain --retain-days N` 按时间回收旧快照，再按至少 24 小时等待期清理旧文件；保留最新快照及其中全部历史行情。查询整次持有快照锁，回收跳过在读版本。空间低于写入阈值时仍可回收；小文件合并仅 `--compact` 显式执行。 |
| 盘中显式请求今日被拒绝 | `--completed-only` 自动收窄到最近已完成交易日，输出 effective_end；纯当日且未完成的请求返回空范围跳过，不伪造盘中收盘。 |
| 错误提示内含不可用的 cne 命令 | TDX 异常保留原因，替换为可执行的 StratHive doctor 和 failed 补跑命令。 |
| 组件卸载后 staging 遗留 | Core 的 `history clean-staging` 不依赖组件环境，只清理至少 24 小时未修改的暂存子目录，持写锁并跳过符号链接。 |

因子还未等到基础 K 线时保留 pending，不把尚未采集的范围计作源端缺口。后来新补齐基础日期，会重新开放对应因子缺口；常规刷新不会不断重置因子缺口计数。

## 已有安装接入方式

这是代码修复记录，以下命令适用于包含本次修改的 CLI；已发布的 v0.2.0 尚不具备新增选项。升级时保留历史库，journal 自动增加字段，不重建行情或账本。仅更新代码不会自行启用定时器或执行回收。

```sh
# 回补拆阶段，并限制一次处理的证券／数据集任务数；重复执行续跑。
strathive data sync --period 1d --without-factors --max-batches 500
strathive data sync --period factors --max-batches 500
strathive data sync --retry-only --retry-status failed --max-batches 500

# 原有 timer 需要重新安装配置；时间均为北京时间。
strathive data history schedule --daily-at 18:00 --minute-at 18:15 \
  --factors-at 18:30 --retry-at 20:00 --maintain-at 04:00 \
  --timeout-hours 24 --max-batches 500 --retain-days 7

strathive data history status
strathive data history inspect
strathive data history clean-staging
```

默认排班每次最多执行 500 个证券／数据集任务，全市场需要多次运行；可按机器和实测耗时提高上限。手动省略 `--max-batches` 可处理全部范围。超时包括等锁时间，不能承诺任意来源规模下都能在固定时长内完成。

schedule 保存自定义配置，再次无参数调用复用，不覆写用户的 systemd drop-in；新增维护任务默认按 7 天旧版本保留期回收。旧快照一旦过期，对应旧版本不可查询，开启前应备份；最新历史行情不受日期淘汰。文件刚进入待删队列不会立即释放空间，在读快照也可能延后回收。该过程遵循 DuckLake 的 [快照过期](https://ducklake.select/docs/stable/duckdb/maintenance/expire_snapshots) 和 [过期文件清理](https://ducklake.select/docs/stable/duckdb/maintenance/cleanup_of_files) 两步机制，实际调用经过固定版本环境验证。

## 验证记录

- 修复前执行 `uv run --locked pytest -q tests/test_history.py -k 'persistent_source_gaps or schedule_accepts'`：2 项失败，分别捕获第 4 次仍自动抓取和 schedule 缺少时间参数。
- 修复前扩充 `scripts/history/verify.py` 后，隔离 CNEquity 环境实际存储验证捕获“仅获取时间变化也发布新快照”的断言失败。
- `uv run --locked pytest -q`：106 项通过；仅有原有 Typer／Click 的 2 项弃用提示。覆盖锁等待、限量推进、失败单独补跑、缺口上限及重开、老 journal 兼容、规划中断后的总任务预算、盘中截止日、错误提示和卸载后暂存清理。
- `PYTHONPATH=src /tmp/strathive-cne-env/bin/python scripts/history/verify.py`：18 项实际存储检查通过，CNEquity 0.25.0 / 固定提交，临时合成离线夹具。包含不变抓取无新文件、因子日期范围、基础行情等待、在读快照保留、低空间回收、过期文件实际删除及删除后当前历史查询。删除测试仅在一次性夹具内用零等待调用底层清理 API；产品入口坚持至少 24 小时。
- 临时 XDG 路径生成五组 unit，`systemd-analyze --user verify`：10 个文件通过，退出码 0、无错误输出；未安装或启动真实用户 timer。
- 本地构建 wheel，确认新增因子／维护 unit 及清理模块均入包；版本保持 0.2.0。skill validator 通过，Core 未增加历史重依赖。

未重新采集全市场行情、未对现有生产库执行维护，未测量生产规模的连续多晚吞吐和回收后磁盘增长。因此不把离线测试当作全市场耗时、空间或覆盖达到 100% 的保证。
