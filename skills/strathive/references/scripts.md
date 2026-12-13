# 脚本监控

需要持续监控时，可写一个脚本，通过 HTTP 接口轮询。它与 MCP 是同一套工具：参数、结果、授权和错误码完全一致，只是不需要 MCP 会话。

## 规则

- 地址是 MCP 地址去掉 `/mcp`，改为 `/api/v1/tools/<工具名>`，用 POST 发送 JSON 参数，带 `Authorization: Bearer <令牌>`。`GET /api/v1/tools` 列出当前令牌在 HTTP 上可用的工具及其参数结构。
- HTTP 只开放行情、观察清单和账本只读查询。账本写入（记活动、提指令、记成交）只能通过 MCP 由 Agent 完成：脚本发现信号后交给 Agent 判断和记录，不要绕开。
- 令牌从环境变量读取（如 `STRATHIVE_TOKEN`），不写进脚本或日志。最好请运维为脚本单独授权（`market_read`、`market_watch`，需要时加 `run_read`），与 Agent 本身分开审计和计数。
- 先用 `market_watch_set` 登记要监控的证券，服务端会保持这些证券的盘口和分钟最新；未登记的证券每次过期都会回源，较慢，也会加重上游负担。清单默认当日收盘到期，可设 `expires_at`（最长 7 天），到期前续期，并带上 `expected_revision`。
- 盘口约 3 秒一帧，轮询间隔取 3 秒左右即可，更快没有收益。每个 Agent 每分钟最多调用 600 次（运维可调整），MCP 与 HTTP 合计，超出返回 `rate_limited`。
- 增量读取：
  - 盘口：把上次结果的 `seq` 和 `epoch` 作为 `changed_since`、`epoch` 传回，只返回有新帧或不可用的证券，其余列在 `unchanged`。`resync` 为 true 说明服务重启过，本次已返回全部证券。同一帧可能重复出现，按证券比较 `seq` 去重。
  - 分钟：把上次结果的 `next_after` 作为 `after` 传回，只返回此后收完的 K 线。每只证券各自保存 `next_after`、各自调用；不要把多只证券合成一个位置，否则尚无 K 线的证券会漏掉首根。用已处理的 `interval_end` 集合去重，不要只记最大值：遇到缺口时游标停在缺口前，之后的 K 线会再次返回，晚到的那根补回时可能排在已处理的 K 线之后。回源失败时游标不越过任何缺口。新交易日照传昨天的值即可，会从开盘返回。晚到超过两分钟的缺口会在 `coverage.missing_starts` 报告一次后越过。
- 错误体是 `{"error": {"code", "message", "retryable"}}`。`retryable` 为 true（`busy`、`rate_limited`）时退避重试；其余错误不要重试，应报告。`stale`、`unavailable` 的盘口不当作实时价，只能引用 `last_observation` 及其时间。

## Python 范例

```python
import os, time
import httpx

BASE = os.environ.get("STRATHIVE_URL", "http://127.0.0.1:8765") + "/api/v1/tools/"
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
seen = {s: set() for s in securities}     # 每只证券已处理的 interval_end
while True:
    book = call("market_snapshot", securities=securities, changed_since=seq, epoch=epoch)
    seq, epoch = book["seq"], book["epoch"]
    for row in book["results"]:
        if row["availability"] != "current":
            continue  # 数据不足，不据此判断
        frame = row["snapshot"]
        ...  # 用 frame["last"]、frame["bids"]、frame["as_of"] 做判断
    for security in securities:
        row = call("intraday_bars", securities=[security], after=after[security])["results"][0]
        for bar in row["bars"]:
            if bar["interval_end"] not in seen[security]:  # 晚到的 K 线可能排在已处理的之后，不能只比最大值
                seen[security].add(bar["interval_end"])
                ...  # 新收的一根 K 线
        after[security] = row["next_after"] or after[security]  # 还没有 K 线时保留原位置
    time.sleep(3)
```

## curl 范例

```sh
curl -s -X POST "$STRATHIVE_URL/api/v1/tools/market_snapshot" \
  -H "Authorization: Bearer $STRATHIVE_TOKEN" -H 'Content-Type: application/json' \
  -d '{"securities": ["510300"], "depth": 5}'
```
