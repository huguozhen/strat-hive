# 结构化参数

各工具的完整参数结构见 `tools/list` 的 inputSchema；未知字段会以 `invalid_input` 拒绝，并给出字段路径，例如 `terms.valid_until`。金额、价格和费率用十进制字符串，如 `"10.25"`（传数字也会按原文转换）；数量是整数，股票为股，ETF 为份。时间用 ISO 8601，不带时区时按北京时间处理。用户提供的文件由你读取后作为参数提交，服务机看不到你的文件。

## 交易指令

`instruction_submit` 的 `terms` 填写数量区间、可选价格上下限和有效期，有效期需覆盖预期的执行区间。

```json
{"quantity_min": 100, "quantity_max": 300, "price_max": "4.50",
 "valid_from": "2026-12-07T09:30:00+08:00", "valid_until": "2026-12-07T15:00:00+08:00"}
```

指令提交即生效，状态依次为 `pending`（待执行）、`executing`（已有成交）、`completed`（完结）；也可能结束于 `rejected`（用户不做）、`cancelled`（撤回）或 `expired`（到期）。策略暂停期间指令暂停执行，恢复后自动恢复有效，期间的成交会标为越权偏离。

- 调整价量或有效期用 `instruction_revise`，立即生效，用户会收到修改通知。
- 券商成交后用 `trade_record` 并带 `instruction_id` 入账，录入真实的价格、数量和成交时间。累计成交达到 `quantity_max` 时自动完结；已达到 `quantity_min` 但不再继续时，用 `instruction_transition(action="complete")`。
- 指令的每次变化都会写入事件流，用 `event_feed(after=...)` 按游标读取，见[角色与指令闭环](roles.md)。

## 待归属成交回单

建账后无法直接归属到策略的真实成交，用 `pending_fill_receive` 保留原始事实，确定归属后用 `pending_fill_resolve` 入账。这两个工具需要账户权限。

```json
{"security": "SH.600000", "side": "sell", "count": 100, "price": "10.25", "effective_at": "2026-12-07T10:30:00+08:00"}
```

## 成交更正

`trade_correct_preview` 的 `changes` 只填写要改的字段，可选 `security`、`side`、`quantity`、`price`、`effective_at`、`overrides`、`instruction_id`、`reason`、`note`。`overrides` 可包含 `commission`、`stamp_duty` 和 `transfer_fee`；`{"overrides": {"commission": null}}` 表示佣金恢复自动计算。把预览中的前后差异交给用户确认后，再带返回的 `preview_id` 调用 `trade_correct`。作废用 `trade_void_preview` 和 `trade_void`。只改 `note` 时可以不预览，直接提交。
