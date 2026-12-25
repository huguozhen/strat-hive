# 脚本监控

需要持续监控时，可写一个脚本，通过 HTTP 接口轮询。共用工具沿用 MCP 的参数、结果和错误码。按日期查询历史在市清单用 `history_directory`，查看分钟登记缺口用 `history_minutes`，查收盘判定历史用 `market_close_review`。这三项仅开放给 HTTP。

## 规则

- 地址是 MCP 地址去掉 `/mcp`，改为 `/api/v2/tools/<工具名>`，用 POST 发送 JSON 参数，带 `Authorization: Bearer <令牌>`。`GET /api/v2/tools` 列出当前令牌在 HTTP 上可用的工具及其参数结构。
- HTTP 开放行情、观察清单、账本只读查询、事件流，以及策略的指令决定：`strategy_activity_add`、`instruction_submit`、`instruction_revise`、`instruction_note`，和用于撤回的 `instruction_transition(action="cancel")`。指令中台通过 MCP 记录成交和拒绝，管家通过 MCP 管理策略生命周期。
- 脚本使用所属策略的令牌（`--role strategy` 签发），从环境变量读取（如 `STRATHIVE_TOKEN`），不写进脚本或日志。
- 先用 `market_watch_set` 登记要监控的证券，服务端会保持这些证券的盘口和分钟最新；未登记的证券每次过期都会回源，较慢，也会加重上游负担。清单默认当日收盘到期，可设 `expires_at`（最长 7 天），到期前续期，并带上 `expected_revision`。
- 盘口约 3 秒一帧，轮询间隔取 3 秒左右即可，更快没有收益。每个 Agent 每分钟最多调用 600 次（运维可调整），MCP 与 HTTP 合计，超出返回 `rate_limited`。
- 增量读取：
  - 盘口：把上次结果的 `seq` 和 `epoch` 作为 `changed_since`、`epoch` 传回，只返回有新帧或不可用的证券，其余列在 `unchanged`。`resync` 为 true 说明服务重启过，本次已返回全部证券。同一帧可能重复出现，按证券比较 `seq` 去重。
  - 每只证券各自保存 `next_after`、`revision`、`epoch`。下次把 `next_after` 作为 `after`，其余两项原样传回。用区间结束时刻合并 `bars` 与 `revisions`，保留较新修订。发生 `resync` 时重建该证券当日结果。检查 `pending_starts` 和 `overlap_from`，游标越过的旧缺口仍可能被补回。修订仅用于重算，禁止自动重发交易指令。
- 错误体是 `{"error": {"code", "message", "retryable"}}`。`retryable` 为 true（`busy`、`rate_limited`）时退避重试；其余错误不要重试，应报告。`stale`、`unavailable` 的盘口不当作实时价，只能引用 `last_observation` 及其时间。

## Python 范例

```python
import os, time
import httpx

BASE = os.environ.get("STRATHIVE_URL", "http://127.0.0.1:8765") + "/api/v2/tools/"
client = httpx.Client(headers={"Authorization": f"Bearer {os.environ['STRATHIVE_TOKEN']}"}, timeout=30)


def call(tool, **arguments):
    while True:
        response = client.post(BASE + tool, json=arguments)
        body = response.json()
        if "result" in body:
            return body["result"]
        if body["error"]["retryable"]:
            time.sleep(5)
            continue
        raise RuntimeError(f"{tool}: {body['error']['code']} {body['error']['message']}")


securities = ["510300", "159915"]
watch = call("market_watch_set", watch_id="breakout", request_id=f"watch-{time.strftime('%Y%m%d')}",
             items=[{"security": s, "kinds": ["snapshot", "1m"]} for s in securities])

book = call("market_snapshot", securities=securities)
seq, epoch = book["seq"], book["epoch"]
opening = time.strftime("%Y-%m-%dT09:00:00+08:00")
after = {s: opening for s in securities}  # 每只证券各自的续读位置，首轮从当日开盘读起
seen = {s: {} for s in securities}
position = {s: {} for s in securities}
while True:
    book = call("market_snapshot", securities=securities, changed_since=seq, epoch=epoch)
    seq, epoch = book["seq"], book["epoch"]
    for row in book["results"]:
        if row["availability"] != "current":
            continue  # 数据不足，不据此判断
        frame = row["snapshot"]
        ...  # 用 frame["last"]、frame["bids"]、frame["as_of"] 做判断
    for security in securities:
        result = call("intraday_bars", securities=[security], after=after[security], **position[security])
        row = result["results"][0]
        if result["resync"]:
            seen[security].clear()
            after[security] = opening
        for bar in row["bars"] + row["revisions"]:
            key = bar["interval_end"]
            if bar["revision"] > seen[security].get(key, -1):
                seen[security][key] = bar["revision"]
                ...  # 更新该区间，新行情与历史修订分开处理
        position[security] = {k: result[k] for k in ("revision", "epoch")}
        after[security] = row["next_after"] or after[security]  # 还没有 K 线时保留原位置
    time.sleep(3)
```

## 提交指令并跟踪结果

指令提交即生效，服务会推送给指令中台通知用户，脚本不需要自己通知用户。结果用 `event_feed` 读取：首次不带 `after`，取得当前游标后保存下来，脚本重启后从保存的位置接着读，不会漏掉事件。

```python
cursor = load_cursor() or call("event_feed")["next_after"]   # 首次取当前位置，之后用保存的值

plan = call("instruction_submit", strategy_id=3, security="510300", side="buy", request_id="grid-20261214-1",
            reason="跌破网格下沿 3.52",
            terms={"quantity_min": 1000, "quantity_max": 2000, "price_max": "3.50",
                   "valid_from": "2026-12-14T09:30:00+08:00", "valid_until": "2026-12-14T14:57:00+08:00"})

while True:
    feed = call("event_feed", after=cursor, strategy_id=3)
    for event in feed["events"]:
        data = event["data"]
        if event["name"] == "instruction.filled":
            ...  # data["filled_quantity"]、data["remaining_quantity"]
        elif event["name"] in {"instruction.completed", "instruction.rejected", "instruction.expired",
                               "instruction.cancelled"}:
            ...  # 指令结束，按结果决定下一步
    cursor = feed["next_after"]
    save_cursor(cursor)
    if not feed.get("more"):
        time.sleep(30)  # 人工执行以分钟计，半分钟一轮足够
```

信号消失时撤回：`call("instruction_transition", instruction_id=plan["id"], action="cancel", expected_revision=..., request_id=..., reason="信号消失")`。

## curl 范例

```sh
curl -s -X POST "$STRATHIVE_URL/api/v2/tools/market_snapshot" \
  -H "Authorization: Bearer $STRATHIVE_TOKEN" -H 'Content-Type: application/json' \
  -d '{"securities": ["510300"], "depth": 5}'
```
