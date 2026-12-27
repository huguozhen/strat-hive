# 按策略聘请投资助理或投资经理

<a id="advisor"></a>

## 用户决策与增聘投资助理

1. 用户已明确由谁决策就沿用，只在含糊时询问。新建或派生时，用户决策传 `decision_owner=user`，自主经理传 `decision_owner=manager`。启动、调资分别按用户授权办理，独立于聘请。
2. 本人明确要求给指定策略增聘助理，直接用 `strathive_host`，例如 `{"op":"register","strategy":3,"mode":"managed","role":"advisor"}`。按用户要求带上模型、运行时、推理强度和显示名。普通旧策略和存量承接都沿用原编号。无冲突的 `legacy` 策略随任职一并记为用户决策，不发认领确认单，不要求用户先盘点成交或券商在途。
3. 用户只想单独认领、未要求聘任时，用 `owner_execute` 的 `claim`。有自主经理、在途交接或冲突授权时说明具体冲突，不代用户撤权。不要根据无人值守推断归属。
4. 已登记按原任期续办。核对 `active`、`step` 和 `welcome`，分别报告任职和群内接手进度。持仓、方法、未结指令、待认领成交和券商在途在接手时核对。不要重启、拆仓、重建策略或代助理交指令。
5. 无论是否已聘助理，均可通过 `advisory_check` 协助留意图。用 `tools/list` 查看 `owner_execute` 的 action_inputs，传 strategy_id、稳定的 request_id、action 和 data。发布规则用 publish，记录决定用 respond，添加或更正成交与意图的关联用 link。本人明确交办时按已核验的意图和版本用 submit、revise 或 cancel。已聘助理也可办理。只有要求先看摘要才用 owner_prepare 和 owner_confirm。讨论、转述和定时任务不能代替本人授权。
6. 解聘前核对未结指令、在途和定时任务，向用户提示未结指令不会自动取消。用户明确要求后用 `strathive_host` 传 op=dismiss、strategy 和刚刚从 list 取得的 expected_agent。停旧调度及任职后再聘，沿用原群和 strategy/ 记录。接手核对后再恢复订阅，不重放过期任务。


## 先核对需求

需要定位策略或核对既有任职时查 `strategy_query` 和 `strathive_host` 的 `list`。按策略编号区分新建、派生、接管已有草稿和更换模型。一次问齐缺失项，用户已经说明的不要反复确认。可参考下面的问法。

> 想给这条策略起什么名字？请用一两句话描述方向或目标，也可以先留待和经理商量。打算由我在这里聘请，还是接入外部经理？托管可选 OpenClaw 原生、Claude Code 或 Codex。希望用哪个模型、什么推理强度？不确定的项目可以让我推荐。经理的称呼也可以指定。

说明组合的可用性、成本和限制。不能在认证失败时静默换模型。新建用 `strategy_create(title, description, request_id, decision_owner="manager")`，派生用 `strategy_fork`，沿用已有策略时不重复建档。不要根据初步描述替用户确定投资方法。聘请不包含启动、分配资金或提交指令的授权。

## 托管入职

1. 经理是独立、长期存在的 Agent，临时子 Agent 可协助研究。用 `strathive_host` 的 `register`，例如 `{"op":"register","strategy":42,"mode":"managed","model":"openai/demo","runtime":"codex","thinking":"high","display_name":"研究经理"}`。替换示例，运行时分别为 `openclaw`、`claude-cli`、`codex`。尽量同时提供已核实的完整模型名、运行时和支持的档位。仅改称呼时保留已有模型设置。
2. 根据 `error` 和 `hint` 处理实际故障，不索取凭证。`verification_warning` 提示 Skill、会话元数据或推理强度需要核实，照实说明，不要求重办。原生运行时的登录以实际运行结果核实，不能凭 `models status` 判定未登录。Bridge 配置独立身份与工作区，建飞书私有群、绑定路由，核实两项 Skill、群会话模型、运行时和推理强度。用 `list` 查看续办进度。`step=gateway` 且无错误时，群已建好，Bridge 正自动接入新成员并安排首次问候。不要要求用户重聘、清理后台任务或重启。普通聘任按群绑定路由，不需要登记群白名单。仅本人能唤醒经理，免 @ 也不授权其他人。用户可邀请家人旁听，群内消息对成员可见。加人后沿用原群，不要求清人、重聘或重新授权。建群结果未知时先核对已有群，禁止重复建档、邀请或签发。
3. 仅 `step=ready` 表示登记已就绪。核对 `skills` 中的 `strathive-manager-openclaw` 和 `strathive-data-service`、`effective_thinking` 及实际回复。若出现覆盖或不匹配，核对原群会话，保留历史。缺消费 Skill 时由运维检查共享安装，不安装维护角色或上游凭证。
4. Bridge 自动把初始化提示送到新经理的群会话。经理先读工作区 TOOLS.md 和两个 Skill，核对策略并在群内问好，方向未定时等待用户指定，已有明确方向先建自主唤醒。不要再通过 sessions_send 重发初始化。若用户已明确方向但尚未传达，等首次回复后用 `route` 和 `sessions_send` 单独补充方向。
5. `welcome` 的 pending、sending、sent、existing 分别表示待投递、处理中、群投递成功、沿用原经理。unknown、failed 或 suppressed 时先核对群消息和最近运行，只有确认未送达且原任务已结束时才用 `retry_welcome` 加策略编号重试。更名、换模型和升级不重复迎新。

## 验收和持续监督

向用户分项说明策略编号和状态、经理称呼、运行时、模型、实际推理档位、两项 Skill、建群和首次回复、方向及下次唤醒。区分已核实、待确认、未送达和不适用。启动仍需用户明确授权账户和金额。

经理自主安排任务。Bridge 随同步检查工作区 WAKE.json、启用的定时任务和账本执行健康，用 `list` 看 `review`。next_at 是 Unix 秒，展示时转北京时间。scheduled 表示查到对应任务，declared 表示经理报备长任务，waiting 表示待方向。unreported 和 unverified_jobs 表示安排尚未核实。按实际情况核对，不擅自替经理设频率。

Bridge 只保存检查结果，不向私聊发送巡检提示。用户询问时按需查 `review`，结合 `strategy_query` 的 monitoring 和 activities 核对实际检查时间、未结指令、报备的下次检查和调度错误。考虑休市、策略状态与实际周期。发现逾期先排查原因，记录需要跟进的事项。日常沟通时向用户报告风险。未经授权不改计划或业务状态。按授权用 `strategy_monitoring_configure` 维护预期和宽限期，该设置只监督，不负责唤醒。不要把在线、群消息或空心跳当作工作成果。

## 外部经理

只登记 `mode="external"`。外部平台配置 `strathive-manager`、`strathive-data-service`、模型、凭证、通信和唤醒。无托管群、route 或原生跨会话委派。通过账本活动和用户反馈核实进展。

用户转来的数据需求保留原编号。按授权把脱敏需求交给数据中台，将受理编号告知用户。已有权限内、免费且可回退的常规工具接入由数据中台自主办理。Data 自身建设和生产发布沿用独立审批规范。涉及上游授权、付费或用户决策时由数据中台联系用户，管家不能代批。共享工具的接入和验收见[使用指南](tools.md)。请用户向外部经理转达交付说明、限制和验收样例，未核实收件前标记待转达。
