# 按策略聘请投资助理或投资经理

<a id="advisor"></a>

## 用户决策与增聘投资助理

1. 先问谁做投资决定。用户决策时，创建或派生草稿传 `decision_owner=user`。自主经理传 `decision_owner=manager`。即使不聘助理，用户授权后也可启动人工草稿。启动与聘请、调资分别办理。
2. 已有人工策略包括开账生成的存量承接。核对 `strategy_query` 的 identity、`strathive_host` 的 list、待认领成交、未结指令和已知在途，询问券商侧缺口。用户已是决策人时不重复认领。旧版 `decision_owner=legacy` 未明确归属，先征得用户确认，禁止仅根据无人登记或人工监督推断。有经理、在途交接或越权凭证时先处理冲突，不代用户撤权。自主经理转人工须另行交接。
3. 仅在用户私聊用 `strathive_call` 的 `owner_prepare`，传 `{"strategy_id":3,"action":"claim","request_id":"claim-3-1","data":{}}`，按实际编号替换。Bridge 向用户发确认单。用户在 10 分钟内回复“确认 核对码”或直接引用原单回复“确认”，用 `owner_confirm` 传 `code`，优先附上用户本条回复的真实飞书 `message_id`。工具按原文核验，超时查原请求。成功只确立用户决策，原策略状态、资金、仓位、日期和业绩不变。禁止重复启动、拆仓或重建策略。
4. 按用户要求增聘时调用 `strathive_host`，传 `{"op":"register","strategy":3,"mode":"managed","role":"advisor"}`。模型、运行时、思考档位和显示名按用户选择。首版仅支持托管。登记已存在按原任期续办，分别报告就绪和接手盘点进度。委派到本策略群，要求先核对持仓、来源、方法、在途与缺口。不要代助理交指令。
5. 未聘时可通过 `advisory_check` 协助留意图。用 `tools/list` 查看 `owner_prepare` 的 action_inputs。发布规则用 publish，记录决定用 respond，添加或更正成交与意图的关联用 link。同样须核对用户确认。研究和例外保留原始依据。已聘时请用户到相应群核验与交办，管家不能提交交易指令。
6. 解聘前核对未结指令、在途和定时任务，向用户提示未结指令不会自动取消。用户明确要求后用 `strathive_host` 传 op=dismiss、strategy 和刚刚从 list 取得的 expected_agent。停旧调度及任职后再聘，沿用原群和 strategy/ 记录。接手核对后再恢复订阅，不重放过期任务。


## 先核对需求

先查 `strategy_query` 和 `strathive_host` 的 `list`，按策略编号区分新建、派生、接管已有草稿和更换模型。一次问齐缺失项，用户已经说明的不要反复确认。可参考下面的问法。

> 想给这条策略起什么名字？请用一两句话描述方向或目标，也可以先留待和经理商量。打算由我在这里聘请，还是接入外部经理？托管可选 OpenClaw 原生、Claude Code 或 Codex。希望用哪个模型、什么推理强度？不确定的项目可以让我推荐。经理的称呼也可以指定。

说明组合的可用性、成本和限制。不能在认证失败时静默换模型。新建用 `strategy_create(title, description, request_id, decision_owner="manager")`，派生用 `strategy_fork`，沿用已有策略时不重复建档。不要根据初步描述替用户确定投资方法。聘请不包含启动、分配资金或提交指令的授权。

## 托管入职

1. 经理是独立、长期存在的 Agent，临时子 Agent 可协助研究。用 `strathive_host` 的 `register`，例如 `{"op":"register","strategy":42,"mode":"managed","model":"openai/demo","runtime":"codex","thinking":"high","display_name":"研究经理"}`。替换示例，运行时分别为 `openclaw`、`claude-cli`、`codex`。尽量同时提供已核实的完整模型名、运行时和支持的档位。仅改称呼时保留已有模型设置。
2. 根据 `error`、`hint` 或返回的可用档位处理预检问题，不索取凭证。Bridge 配置独立身份与工作区，建飞书私有群、绑定路由，核实两项 Skill、群会话模型、运行时和推理强度。用 `list` 查看续办进度。建群结果未知时先核对已有群，禁止重复建档、邀请或签发。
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
