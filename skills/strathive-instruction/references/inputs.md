# 中台工具示例

以下示例只说明字段结构，实际参数取自用户的消息与账本。

## 人工成交与指令成交

“策略 1 买入 158041，3000 份，0.678。指令 28 也成交了 800 份，3.48。”

调用 `trade_record`，按原顺序提交两笔。

```json
{"trades":[
  {"strategy_id":1,"security":"SZ.158041","side":"buy","quantity":3000,"price":"0.678"},
  {"instruction_id":28,"quantity":800,"price":"3.48"}
]}
```

单笔可以直接传其中一个对象。用户给出实际成交时间时，加上 `effective_at`，例如 `2026-12-16T09:43:00+08:00`。收到券商流水时同时提供 `external_source` 和 `external_trade_id`。仅在有实际费用数据时提供 `overrides`。

## 查账与纠错

- `trade_query({"instruction_id":28})` 查看该指令的成交。按策略和日期查用 `trade_query({"strategy_id":1,"date":"2026-12-16"})`。
- 确认目标后，数量错误用 `trade_correct({"trade_id":5,"changes":{"quantity":2000}})`。
- “这笔应该关联到指令 28”用 `trade_correct({"trade_id":5,"changes":{"instruction_id":28}})`。解除关联传 `null`。
- 用户明确要求作废成交 5 时调用 `trade_void({"trade_id":5})`。
- `instruction_feedback({"instruction_id":28,"action":"stop"})` 表示用户决定结束该指令。只做备注时用 `action="note"` 并传 `reason`。

## 待归属成交回单

确有回单且暂时无法归属时才调用 `pending_fill_receive`，填写 `account_id`、`source`、`reason` 和 `payload`。回单的数量字段为 `count`，还需证券、方向、价格、实际时间。用 `pending_fill_query` 按账户查回单，核对后用 `pending_fill_resolve` 传 `fact_id` 和 `strategy_id` 认领。账本已有这笔成交时一并提供 `trade_id`。
