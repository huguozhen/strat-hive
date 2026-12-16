from starlette.testclient import TestClient

from strathive.coordination.service import Bridge, create_app
from strathive.remote import access, notify
from test_hosting import host
from test_ledger import ledger
from test_notify import submit
from test_remote import service
from test_strategy_management import setup_strategy


def test_authenticated_bridge_over_real_mcp(service, host, tmp_path):
    ledger, url = service
    clock, _, sid = setup_strategy(ledger)
    p = host.platform
    p.feishu.token = lambda: "fake"
    original = "这笔先算了，今天行情不太对"
    p.feishu.read_reply = lambda message, chat, parent: dict(parent=parent, text=original)
    p.cfg.update(
        mcp=url, owner="owner", instance="demo", subscription="test", webhook_secret=tmp_path / "secret"
    )
    secret = notify.new_secret()
    (tmp_path / "secret").write_text(secret)
    (tmp_path / "bridge.token").write_text("a" * 40)
    for role in ("assistant", "instruction"):
        path = tmp_path / role
        p.cfg[role + "_token"] = path
        path.write_text(access.grant(access.load(), role, [], roles=[role], all_objects=True))
    bridge = Bridge(p)
    sent = []

    def send(chat, text, token):
        sent.append(text)
        return f"om{len(sent)}"

    bridge.inbox.send = send
    with TestClient(create_app(bridge)) as client:

        def delivery(url, body, headers):
            return client.post("/webhooks/strathive", content=body, headers=headers).status_code

        cfg = access.load()
        notify.add(
            cfg, "test", agent="instruction", url="http://127.0.0.1:8644/webhooks/strathive", secret=secret
        )
        assert notify.test(cfg, "test", send=delivery)["status"] == 200
        worker = notify.Notifier(ledger, load_config=lambda: cfg, send=delivery)
        worker.run_once()
        plan = submit(ledger, clock, sid)
        worker.run_once()
        assert len(sent) == 2
        assert client.post("/bridge", json={}).status_code == 403

        def call(**payload):
            return client.post(
                "/bridge", headers={"Authorization": "Bearer " + bridge.auth}, json=payload
            ).json()

        dm = dict(agent="main", session="agent:main:feishu:direct:owner")
        assert call(**dm, op="register", strategy=sid, mode="managed")["result"]["step"] == "ready"
        route = call(**dm, op="route", strategy=sid)["result"]
        manager = dict(agent=bridge.host.registry.name(sid), session=route, op="call")
        assert (
            call(**manager, tool="strategy_query", args={"strategy_id": sid})["result"]["identity"]["id"]
            == sid
        )
        assert call(**manager, tool="trade_record", args={})["error"] == "forbidden"
        assert "strategy_update" in call(**manager, tool="tools/list", args={})["result"]
        assert "trade_record" not in call(**dm, op="call", tool="tools/list", args={})["result"]
        # Checks the manager scheduled for itself run with its ordinary rights; other agents' sessions do not.
        own = dict(manager, session=f"agent:{manager['agent']}:cron:mine:run:x")
        assert (
            call(**own, tool="strategy_query", args={"strategy_id": sid})["result"]["identity"]["id"] == sid
        )
        tick = dict(manager, session=f"agent:{manager['agent']}:tick")
        assert "strategy_query" in call(**tick, tool="tools/list", args={})["result"]
        other = dict(manager, session="agent:main:cron:mine:run:x")
        assert call(**other, tool="strategy_query", args={"strategy_id": sid})["error"] == "forbidden"
        assert call(**dm, op="call", tool="instruction_submit", args={})["error"] == "forbidden"
        reply = dict(
            op="reply",
            session="agent:instruction:feishu:group:oc_desk",
            text="不做",
            message="om_reply",
            parent="om2",
        )
        assert call(**reply, sender="intruder")["error"] == "forbidden"
        result = call(**reply, sender="owner")
        assert result["result"]["dispatch"]
        assert call(**reply, sender="owner")["result"]["duplicate"]
        desk = dict(op="desk", session=reply["session"], agent="instruction", run="run1", sender="owner")
        assert call(**dict(desk, session=dm["session"]), tool="desk_context")["error"] == "forbidden"
        context = call(**desk, tool="desk_context")["result"]
        assert context["text"] == original
        assert context["instruction"]["id"] == plan["id"]
        import json

        def patch(method, path, **kw):
            assert method == "PATCH" and path == "im/v1/messages/om2"
            sent[1] = json.loads(kw["json"]["content"])

        p.feishu.request = patch
        result = call(
            **desk, tool="instruction_feedback", fields={"instruction_id": plan["id"], "action": "stop"}
        )
        assert result["result"]["status"] == "recorded"
        assert ledger.instructions(plan["id"])["status"] == "rejected"
        assert "未执行" in str(sent[1])
        assert call(**desk, tool="strategy_query")["result"][0]["id"] == sid
        assert "positions" in call(**desk, tool="position_query", fields={"strategy_id": sid})["result"]
        assert call(**desk, tool="account_update")["result"]["error"] == "forbidden"

        # #51: read both messages from Feishu, never trust a model's quoted text.
        from datetime import datetime
        from strathive.coordination.platform import Feishu
        from strathive.adapters.files import catalog_file

        ledger.store.catalog.update([row for row in catalog_file() if row["symbol"] == "SZ.158041"])
        clock.time = datetime.fromisoformat("2026-12-16T13:56:00+08:00")
        report = "策略 1，买入 SZ.158041 3000 份，成交价 0.678，理由看好科技，低开加仓"
        author = "intruder"

        def read(method, path):
            mid = path.split("/")[-1]
            assert method == "GET" and mid in ("om_trade", "om_time")
            return {
                "items": [
                    dict(
                        message_id=mid,
                        chat_id="oc_desk",
                        msg_type="text",
                        sender=dict(id=author if mid == "om_trade" else "owner", sender_type="user"),
                        create_time=str(int(clock.time.timestamp() * 1000)),
                        parent_id="om_trade" if mid == "om_time" else None,
                        body=dict(
                            content=json.dumps(
                                {
                                    "text": report
                                    if mid == "om_trade"
                                    else "系统升级了，能记录了吧，这是早上9：43成交的"
                                }
                            )
                        ),
                    )
                ]
            }

        p.feishu.request = read
        p.feishu.read_reply = Feishu.read_reply.__get__(p.feishu)
        reply.update(message="om_time", parent="om_trade", sender="owner")
        assert call(**reply)["error"] == "forbidden"
        author = "owner"
        assert call(**reply)["result"]["dispatch"]
        desk["run"] = "run2"
        context = call(**desk, tool="desk_context")["result"]
        assert context["original"] == report
        fields = dict(
            strategy_id=1,
            security="SZ.158041",
            side="buy",
            quantity=3000,
            price="0.678",
            reason="看好科技，低开加仓",
            effective_at="2026-12-16T09:43:00+08:00",
        )
        result = call(**desk, tool="trade_record", fields=fields)
        assert "receipt" in result["result"], result
        assert call(**reply)["result"]["operations"] == [result["result"]]
        assert len(ledger.trades()) == 1
        (trade,) = [t for t in ledger.trades() if t["symbol"] == "SZ.158041"]
        assert (
            datetime.fromisoformat(trade["effective_at"]) == datetime.fromisoformat(fields["effective_at"])
            and trade["quantity"] == 3000
        )


def test_bot_followup_can_be_quoted_but_cannot_authorize_writes():
    import pytest
    from strathive.coordination.platform import Feishu
    from strathive.core.rules import LedgerError

    feishu = Feishu("owner", "app_id", "unused")
    row = dict(
        message_id="om_bot",
        chat_id="oc_desk",
        sender={"id": "app_id", "sender_type": "app"},
        msg_type="text",
        body=dict(content='{"text":"价格是多少？"}'),
    )
    feishu.request = lambda *args: {"items": [row]}
    assert feishu.read_reply("om_bot", "oc_desk", None, reference=True)["text"] == ""
    with pytest.raises(LedgerError):
        feishu.read_reply("om_bot", "oc_desk", None)
    row.update(
        sender={"id": "owner", "sender_type": "user"},
        msg_type="post",
        create_time="10000",
        body=dict(content='{"content":[[{"tag":"at"},{"tag":"text","text":"3.48 元"}]]}'),
    )
    assert feishu.read_reply("om_bot", "oc_desk", None) == dict(text="3.48 元", parent=None, sent_at=10)
