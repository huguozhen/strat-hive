# 工具需求登记与恢复

仍用数据中台私有工作区根目录的 `QUEUE.md`。先读原有手工记录，再从以下命令恢复新工具需求。不要把历史项目重新入队。启动新任务前按用途和来源去重。同一消息重试使用同一编号。来源用 `user` 或内部 Agent 标识，回告路由查工作区当前绑定，切勿存密钥、链接或对话原文。

```sh
q() { python3 -IB "{baseDir}/scripts/request_queue.py" "$@"; }
q list
q add T-42 --source main --need '查询公开说明书' --accept '给定关键词返回可核对的原文出处'
q move T-42 researching --note '检查存量和公开候选'
q move T-42 integrating --note '选官方只读服务，限制检索范围'
q move T-42 verifying --note '完成接入，待用消费者身份调用'
q move T-42 delivery --note '业务组实测查询，复核出处与时点，列明限制及回退办法'
q show T-42
```

仅在真实送达后执行 `q receipt T-42 user 消息编号`、`q receipt T-42 source 回执编号`，两方均登记后 `q move T-42 done --note '交付与使用说明已送达'`。用户直接提需只登记 user。也可结单时用 `--receipt` 记录来源回执，来源非用户时再用 `--user-receipt` 记录用户回执。仅接受实际回执或可复查的人工核验标识。内部确认不等于飞书送达。超时先核实，已送达方不重发。无法联系来源时保持待回告，请用户转达，确认送达后记录证据。

- 调研、接入或验证中遇授权、付费、风险或需选择，先通过专群请求用户协助。确认送达才执行 `q move T-42 waiting_user --reason auth --receipt 消息编号 --note '所需范围、用户动作和恢复条件'`。其余原因是 payment、risk、decision。用户答复并核实范围后 `q move T-42 integrating --receipt 回复编号 --note '已确认范围，待核验可用性'`。改方案可回 researching。用户明确拒绝或取消时执行 `q move T-42 delivery --declined --receipt 回复编号 --note "用户拒绝，未开通"`，停止原接入，回告未开通与替代方案。
- 调研命中存量可以直接进 verifying。验收失败回 integrating 或 blocked。等待不占用其他任务。阻塞用 `blocked --note` 标明原因与恢复条件，解除回 researching，已有验收证据可恢复 delivery。不要将阻塞、拒绝或发出授权请求记成成功。办结时写明实际结果。
- `list` 只列未办结项，`list --all` 包含已办结项。脚本加锁并在原文末尾写入事件，禁止与手工编辑并发。回执由执行者核实和登记，脚本本身不发送消息、不轮询、不替代授权检查。
