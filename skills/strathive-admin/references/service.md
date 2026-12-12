# 服务与授权

## 业务 MCP 服务

服务机上的 `strathive remote serve` 是账本的唯一业务入口。策略 Agent 无论在同一台机器还是同一局域网，都通过它读写，运维 CLI 不代办业务记录。启动前需要已初始化的账本（`db init`）。

- 只给同机 Agent 使用时，监听 `127.0.0.1`；局域网 Agent 使用时，监听服务机的内网 IP。通过域名访问时，用 `--allow-host` 追加允许的 Host 头。
- 用 `curl http://<地址>:<端口>/health` 确认服务存活。没有令牌的 `/mcp` 请求返回 401，属于正常现象。

## Agent 授权

`strathive remote agent grants` 列出授权组及其包含的工具。按 Agent 的任务选择最小授权：只看行情的给 `market_read`，需要登记关注清单的再加 `market_watch`；只管理指定实践的给 `run_read`、`run_write`，并用 `--run` 限定范围。批准指令（`instruction_approve`）、作废或更正成交（`trade_change`）、账户管理和部署级授权都要用户明确同意。

- 签发：`remote agent grant NAME --grant … [--run ID] [--account ID]`。令牌只显示一次，服务机只保存哈希。请用户亲自把令牌填进策略 Agent 的 MCP 配置，不要在对话中复述。
- 调整授权：用相同 NAME 重新执行 `grant`，令牌不变。
- 换发：加 `--rotate`，旧令牌立即失效。撤销：`remote agent revoke NAME`，立即生效，无需重启服务。
- 用 `remote agent list` 核对现有 Agent 和授权范围，结果不含令牌。

## 定时任务

`strathive schedule status [任务|all]` 查看证券目录和历史同步定时器：是否已注册、是否启用、下次和上次触发时间，以及最近一次执行结果。`register` 安装或更新定义，保留原有的启停状态；`enable` 和 `disable` 改变启停状态，`disable` 不会中断正在执行的同步。历史任务的时刻用 `data history schedule` 设置。

## 备份与恢复

`strathive db backup --file PATH` 生成一致性备份，服务运行时也可以执行。恢复用 `strathive --db NEW_PATH db restore --file BACKUP`，恢复到一个新文件；确认无误后用 `strathive setup` 选用这个文件，再重启服务。恢复会让备份之后的业务记录不出现在新账本中，执行前必须向用户说明这一点并取得确认。
