# 成交回执

trade_record 单笔返回状态和成交，批量按输入顺序返回 results。以每笔结果为准，不能将部分成功说成全部已入账。

- recorded、corrected、voided 表示已记录、更正、作废。
- warning 且 possible_duplicate 表示存在完全相同的成交，本笔尚未写入。结合上下文核对已有成交号。明确是另一笔就保留原成交时间，加 distinct_fill=true 只重提这笔。
- needs_input、rejected 表示本次未新增，核对缺失或有冲突的字段。
- unknown 表示暂未取得结果。用 trade_query 查实际成交再决定下一步。新工具调用可以新增另一笔相同成交。
