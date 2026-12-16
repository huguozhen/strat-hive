# 成交回执

desk_context 可查本次已执行的操作。trade_record 单笔返回状态和成交，批量按输入顺序返回 results。以每笔结果为准，不能将部分成功说成全部已入账。

- recorded、corrected、voided 表示已记录、更正、作废。
- needs_input、possible_duplicate、rejected 表示本次未新增，核对相应字段或已存在成交。
- needs_confirmation 表示已生成待确认的变更。本人确认前不能提交。
- unknown 表示暂未取得结果，先查账本，仅可按原参数恢复回执。
