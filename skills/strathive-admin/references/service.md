# 服务、授权与账本维护

## 安装与升级

全新安装后运行 `strathive setup`：选择或新建账本，配置数据源（推荐银河；没有账号时用公开证券目录），并决定是否安装历史组件。服务运行期间向导会拒绝执行，需要先停止服务。升级前先 `db backup`，安装新版后运行 `strathive setup` 打开现有账本；需要迁移时，向导会在迁移前另存一份备份。v0.3.0 起业务命令已移除；用户的旧脚本调用 `account`、`trade` 等命令时，指出[旧业务命令对照](https://github.com/huguozhen/strat-hive/blob/main/docs/F003-remote-services/旧业务命令对照.md)中对应的 MCP 工具，请策略 Agent 改用。

## 业务 MCP 服务

`strathive remote serve` 是账本唯一的业务入口。策略 Agent 无论与服务同机还是在同一局域网，都通过它读写；运维 CLI 不代办业务记录。启动前需要已初始化的账本；只提供行情的部署用 `--no-ledger`，不打开账本，账本工具不会出现在工具目录中。

- **选择监听地址**。只给同机 Agent 用时，用 `--listen 127.0.0.1:8765`；局域网 Agent 也要用时，再加 `--listen <服务机内网 IP>:8765`，并用 `--allow-network 192.168.1.0/24` 限定来源网段（本机回环始终允许）。只接受具体 IP，不监听 `0.0.0.0`。客户端通过域名访问时，用 `--allow-host hive.lan:8765` 追加允许的 Host 头。
- **常驻运行**。`remote service register` 使用与 `serve` 相同的参数，安装或更新 systemd 用户服务，并保留原有的启用状态。`remote service enable` 启用并立即启动服务，`disable` 停止服务并取消自动运行，进行中的调用会先完成。修改监听参数后，重新执行 `register`，再 `disable` 和 `enable` 使其生效。没有图形登录的服务机，需要执行一次 `loginctl enable-linger`，用户服务才会开机运行。
- **检查运行状况**。`remote service status` 查看 systemd 的启用状态、运行状态和重启次数。`remote status` 查看服务的监听地址、账本路径、各 Agent 的调用次数和最近错误码，以及行情会话、采集需求和缓存规模；结果不含令牌。`curl http://<地址>/health` 只确认进程存活；不带令牌访问 `/mcp` 返回 401 属于正常现象。
- **停止服务的影响**。停止服务前告诉用户：策略 Agent 在服务停止期间无法记账和看行情，盘中停止会中断关注清单的采集。服务恢复后，登记清单自动恢复；超时未确认的写入，由策略 Agent 用原 `request_id` 重试，不会重复入账。

## Agent 授权

`strathive remote agent grants` 列出授权组、包含的工具和角色预设。Agent 只有两种角色，用 `--role` 签发：

- **管家**：`--role steward`，一般再加 `--all-objects`。管家与用户对话，录入成交和用户的答复，负责对账、复盘和服务管理，可以新建策略档案和实践；不能提交指令，也不能修改或发布策略。展开为 `market_read`、`run_read`、`run_record`、`trade_change`、`account_read`、`account_write`、`strategy_read`、`deployment`。
- **策略 Agent**：`--role strategy --strategy ID [--run ID]`，每个策略单独签发一个令牌，它写的脚本也用这个令牌。新策略还在开发时可以只给 `--strategy`；建了实践后，用同一名称重新 `grant` 并带上原来的 `--strategy` 和新的 `--run`，令牌不变（重新授权会整体替换范围，原有的 `--strategy`、`--run` 都要再写一遍）。策略 Agent 负责开发和运行策略、提交和撤回指令；不能录入成交，也不能记录用户不做。展开为 `market_read`、`market_watch`、`run_read`、`run_decide`，以及限定到指定策略的 `strategy`。

只看行情的脚本可以只给 `market_read`、`market_watch`。`--grant` 可以与 `--role` 叠加。作废或更正成交（`trade_change`）、账户授权（`--account`、`account_*`）和部署级授权（`--all-objects`、`deployment`）都要用户明确同意。v0.3.0 的 `run_write`、`instruction_approve` 已删除；带这些授权组的令牌会被拒绝（`invalid_config`），需要按角色重新签发。

- **签发**：`remote agent grant NAME (--role ROLE | --grant …) [--run ID] [--account ID] [--strategy ID] --token-file PATH`。令牌只写入这个文件（权限 600），不在终端显示，也不要读出或复述到对话里。文件已存在时拒绝覆盖。同机的策略 Agent 可以直接从文件读取令牌，跨机时请用户自己把文件内容转交给策略机。
- **调整授权**：用相同 NAME 重新执行 `grant`，可省略 `--token-file`，令牌保持不变。
- **换发**：加 `--rotate --token-file PATH`，新令牌替换文件内容，旧令牌立即失效。**撤销**：`remote agent revoke NAME`，立即生效，无需重启服务。换发和撤销会让正在使用旧令牌的 Agent 立即断开，执行前要取得确认。
- `remote agent list` 核对现有 Agent 和授权范围，结果不含令牌。

## 指令推送

策略 Agent 提交的指令需要用户执行。服务会把需要用户处理的事件推送给管家，由管家通知用户。这些事件包括新指令、修改、即将到期（默认提前 30 分钟，可用 `remote.json` 的 `notify_options.expiring_lead_seconds` 调整）、到期、撤回、实践暂停和恢复。推送采用 Standard Webhooks 签名（`webhook-id`、`webhook-timestamp`、`webhook-signature`），同一事件重试时 ID 不变。

- **添加**：`remote notify add NAME --agent 管家名 --url http://127.0.0.1:8644/webhooks/strathive --secret-file PATH`。
  - `--secret-file` 不存在时，会生成 `whsec_` 开头的密钥写入该文件（权限 600）。把这个密钥配置到接收方，不要读出或复述到对话里。
  - 地址只允许本机或内网 IP。
  - `--events` 可改变推送范围，默认推送需要用户处理的事件。
  - 管家自己的操作不会推回给它，推送范围按管家的授权过滤。
  - 新订阅从当前事件开始，不补发历史；运行中的服务在下一轮读取新配置。
- **核对**：`remote notify test NAME` 发送一条签名的测试消息，用来检查接收方的签名和投递配置。`remote notify list` 列出订阅，不含密钥。`remote notify remove NAME` 删除订阅。
- **运行状况**：`remote status` 的 `notify` 部分给出各订阅的游标、最近一次投递结果和配置错误。
  - 投递失败时按退避重试，30 分钟或指令到期后放弃，并在实践监督中报 `notification_failed`。
  - 接收方返回 4xx（例如签名不符时 Hermes 返回 404）会立即判为失败，需要检查密钥和路由。

**Hermes**：在 `~/.hermes/config.yaml` 的 webhook 平台下添加一条路由，用直发模式把卡片原文发到用户的聊天窗口，不调用模型；同时抄送到该聊天的会话，用户回复时 Hermes 知道指的是哪条。`secret` 填写上面生成的同一密钥。

```yaml
platforms:
  webhook:
    enabled: true
    extra:
      host: 127.0.0.1
      port: 8644
      routes:
        strathive:
          secret: "whsec_..."
          deliver: telegram          # 或 wecom、weixin、feishu 等
          deliver_extra: {chat_id: "<用户会话>"}
          deliver_only: true
          mirror_to_session: true
          prompt: "{data.text}"
```

## 定时任务

`strathive schedule status [任务|all]` 查看证券目录和历史同步定时器：是否已注册、是否启用、下次和上次的触发时间，以及最近一次的执行结果。`register` 安装或更新定义，保留原有的启停状态；`enable` 和 `disable` 改变启停状态，`disable` 不会中断正在执行的同步。历史任务的时刻用 `data history schedule` 设置，见[同步与维护](sync.md#同步与维护)。

## 备份与恢复

- **备份**：`strathive db backup --file PATH` 生成一致性备份，服务运行时也可以执行。建议定期备份到另一块磁盘或其他存储介质。
- **恢复**：`strathive --db NEW_PATH db restore --file BACKUP` 只恢复到一个新文件。备份之后的业务记录不会出现在新账本中，执行前须向用户说明并取得确认。切换到恢复出的账本时，依次执行：`remote service disable`，运行 `strathive setup` 选用新文件，用新路径重新 `remote service register`，最后 `enable`。原账本文件保留，不要删除。
- **初始化与迁移**：`db init` 在服务运行时会返回 `service_running`，须先停止服务。

## 排障

| 现象 | 检查 |
| --- | --- |
| 策略 Agent 收到 401 | 令牌已撤销、已换发，或配置有误。用 `agent list` 核对后，按需 `--rotate` |
| 策略 Agent 收到 `forbidden` | 授权组或对象范围不足。确认用户的意图后，用 `grant` 调整 |
| 连接被拒绝或 403 | 用 `remote status` 核对监听地址，并检查 `--allow-network`、`--allow-host` 与客户端使用的地址 |
| 行情工具报 `source_unavailable` | 用 `data status` 查看来源配置，用 `remote status` 查看 `market.sources` 中会话的运行状态和重启次数；凭据问题通过 `setup` 处理，不要在对话中索取密码 |
| `db init` 返回 `service_running` | 先 `remote service disable`，或停止手动启动的 `serve` |
| `busy` | 有维护或其他写入正在进行，稍后重试 |
| 令牌返回 `invalid_config` | 授权组已在新版删除，用 `--role steward` 或 `--role strategy` 重新签发 |
| 用户收不到指令推送 | `remote notify test` 检查签名和路由；`remote status` 查看 `notify` 的最近结果；监督中的 `notification_failed` 给出失败的事件和错误 |
