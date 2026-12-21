# 聘请投资经理

## 先核对需求

先查 `strategy_query` 和 `strathive_host` 的 `list`，按策略编号区分新建、派生、接管已有草稿和更换模型。一次问齐缺失项，用户已经说明的不要反复确认。可参考下面的问法。

> 想给这条策略起什么名字？请用一两句话描述方向或目标，也可以先留待和经理商量。打算由我在这里聘请，还是接入外部经理？托管可选 OpenClaw 原生、Claude Code 或 Codex。希望用哪个模型、什么推理强度？不确定的项目可以让我推荐。经理的称呼也可以指定。

说明组合的可用性、成本和限制。不能在认证失败时静默换模型。新建用 `strategy_create(title, description, request_id)`，派生用 `strategy_fork`，沿用已有策略时不重复建档。初步描述不能替本人定方法。聘请不包含启动、分配资金或提交指令的授权。

## 托管入职

1. 经理是独立、长期存在的 Agent，临时子 Agent 可协助研究。用 `strathive_host` 的 `register`，例如 `{"op":"register","strategy":42,"mode":"managed","model":"openai/demo","runtime":"codex","thinking":"high","display_name":"研究经理"}`。替换示例，运行时分别为 `openclaw`、`claude-cli`、`codex`。尽量同时提供已核实的完整模型名、运行时和支持的档位。仅改称呼时保留已有模型设置。
2. 根据 `error`、`hint` 或返回的可用档位处理预检问题，不索取凭证。Bridge 配置独立身份与工作区，建飞书私有群、绑定路由，核实两项 Skill、群会话模型、运行时和推理强度。用 `list` 查看续办进度。建群结果未知时先核对已有群，禁止重复建档、邀请或签发。
3. 仅 `step=ready` 表示登记已就绪。核对 `skills` 中的 `strathive-manager-openclaw` 和 `strathive-data-service`、`effective_thinking` 及实际回复。若出现覆盖或不匹配，核对原群会话，保留历史。缺消费 Skill 时由运维检查共享安装，不安装维护角色或上游凭证。
4. Bridge 自动把初始化提示送到新经理的群会话。经理先读工作区 TOOLS.md 和两个 Skill，核对策略并在群内问好，方向未定等本人分配，已有明确方向先建自主唤醒。不要再通过 sessions_send 重发初始化。若本人已明确方向但尚未传达，等首次回复后用 `route` 和 `sessions_send` 单独补充方向。
5. `welcome` 的 pending、sending、sent、existing 分别表示待投递、处理中、群投递成功、沿用原经理。unknown、failed 或 suppressed 时先核对群消息和最近运行，只有确认未送达且原任务已结束时才用 `retry_welcome` 加策略编号重试。更名、换模型和升级不重复迎新。

## 验收和持续监督

向本人分项说明策略编号和状态、经理称呼、运行时、模型、实际推理档位、两项 Skill、建群和首次回复、方向及下次唤醒。区分已核实、待确认、未送达和不适用。启动仍需本人明确授权账户和金额。

经理自主安排任务。Bridge 随同步检查工作区 WAKE.json、启用的定时任务和账本执行健康，用 `list` 看 `review`。next_at 是 Unix 秒，展示时转北京时间。scheduled 表示查到对应任务，declared 表示经理报备长任务，waiting 表示待方向。unreported 和 unverified_jobs 表示安排尚未核实。按实际情况核对，不擅自替经理设频率。

Bridge 只保存检查结果，不向私聊发送巡检提示。本人询问时按需查 `review`，结合 `strategy_query` 的 monitoring 和 activities 核对实际检查时间、未结指令、报备的下次检查和调度错误。考虑休市、策略状态与实际周期。发现逾期先排查原因，记录需要跟进的事项。日常沟通时向本人报告风险。未经授权不改计划或业务状态。按授权用 `strategy_monitoring_configure` 维护预期和宽限期，该设置只监督，不负责唤醒。不要把在线、群消息或空心跳当作工作成果。

## 外部经理

只登记 `mode="external"`。外部平台配置 `strathive-manager`、`strathive-data-service`、模型、凭证、通信和唤醒。无托管群、route 或原生跨会话委派。通过账本活动和本人反馈核实进展。

本人转来的数据需求保留原编号。按授权把脱敏需求交给数据中台，取得受理编号后回复本人。建设方案交本人确认。将交付说明、限制和验收样例交回本人转达，未核实收件前标记待转达。不能代批。
