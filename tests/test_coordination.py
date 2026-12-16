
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
    p.cfg.update(mcp=url, owner="owner", instance="demo", subscription="test", webhook_secret=tmp_path/"secret")
    secret = notify.new_secret()
    (tmp_path/"secret").write_text(secret)
    (tmp_path/"bridge.token").write_text("a"*40)
    for role in ("assistant", "instruction"):
        path = tmp_path / role
        p.cfg[role+"_token"] = path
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
        notify.add(cfg, "test", agent="instruction", url="http://127.0.0.1:8644/webhooks/strathive", secret=secret)
        assert notify.test(cfg, "test", send=delivery)["status"] == 200
        worker = notify.Notifier(ledger, load_config=lambda: cfg, send=delivery)
        worker.run_once()
        plan = submit(ledger, clock, sid)
        worker.run_once()
        assert len(sent) == 2
        assert client.post("/bridge", json={}).status_code == 403

        def call(**payload):
            return client.post("/bridge", headers={"Authorization": "Bearer " + bridge.auth}, json=payload).json()

        dm = dict(agent="main", session="agent:main:feishu:direct:owner")
        assert call(**dm, op="register", strategy=sid, mode="managed")["result"]["step"] == "ready"
        route = call(**dm, op="route", strategy=sid)["result"]
        manager = dict(agent=bridge.host.registry.name(sid), session=route, op="call")
        assert call(**manager, tool="strategy_query", args={"strategy_id": sid})["result"]["identity"]["id"] == sid
        assert call(**manager, tool="trade_record", args={})["error"] == "forbidden"
        assert "strategy_update" in call(**manager, tool="tools/list", args={})["result"]
        assert "trade_record" not in call(**dm, op="call", tool="tools/list", args={})["result"]
        # Checks the manager scheduled for itself run with its ordinary rights; other agents' sessions do not.
        own = dict(manager, session=f"agent:{manager['agent']}:cron:mine:run:x")
        assert call(**own, tool="strategy_query", args={"strategy_id": sid})["result"]["identity"]["id"] == sid
        tick = dict(manager, session=f"agent:{manager['agent']}:tick")
        assert "strategy_query" in call(**tick, tool="tools/list", args={})["result"]
        other = dict(manager, session="agent:main:cron:mine:run:x")
        assert call(**other, tool="strategy_query", args={"strategy_id": sid})["error"] == "forbidden"
        assert call(**dm, op="call", tool="instruction_submit", args={})["error"] == "forbidden"
        reply = dict(op="reply", session="agent:instruction:feishu:group:oc_desk", text="不做",
                     message="om_reply", parent="om2")
        assert call(**reply, sender="intruder")["error"] == "forbidden"
        result = call(**reply, sender="owner")
        assert result["result"]["dispatch"]
        assert call(**reply, sender="owner")["result"]["duplicate"]
        desk = dict(op="desk", session=reply["session"], agent="instruction")
        assert call(**dict(desk, session=dm["session"]), action="inspect")["error"] == "forbidden"
        context = call(**desk, action="inspect")["result"]
        assert context["text"] == original
        assert context["instruction"]["id"] == plan["id"]
        draft = call(**desk, action="停止", fields={"reason": "行情不对"}, turn=context["turn"])
        assert ledger.instructions(plan["id"])["status"] == "pending"
        assert "回复“确认”" in draft["result"]["preview"]
        original = "确认"
        reply.update(message="om_confirm", parent=None)
        result = call(**reply, sender="owner")
        assert "rejected" in result["result"]
        assert result == call(**reply, sender="owner")
        assert ledger.instructions(plan["id"])["status"] == "rejected"

        # A real scoped MCP call must be sufficient to populate a manual form.
        import json
        import threading
        updated = threading.Event()
        def patch(method, path, **kw):
            assert method == "PATCH" and path == "im/v1/messages/om3"
            sent[2] = json.loads(kw["json"]["content"])
            updated.set()
        p.feishu.request = patch
        assert call(op="cards_ready", session=desk["session"])["result"]["ready"]
        original = "记一笔"
        reply["message"] = "om_manual"
        assert call(**reply, sender="owner")["result"]["sent"]
        assert call(**reply, sender="owner")["result"]["sent"] and len(sent)==3
        form = sent[2]["body"]["elements"][-1]
        assert form["tag"] == "form"
        value = form["elements"][-1]["behaviors"][0]["value"]
        card = dict(op="card",session=desk["session"],message="om3",version=value["version"],
                    action="submit",fields=dict(strategy_id=str(sid),security="159915",side="buy",
                                                price="3.40",quantity="100",reason="低开补仓",effective_at=clock.at))
        assert call(**card,sender="stranger")["error"]=="forbidden"
        assert call(**card,sender="owner")["result"]["accepted"]
        assert updated.wait(15)
        assert "已记账" in str(sent[2])
        assert len(ledger.trades()) == 1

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
            return {"items": [dict(message_id=mid, chat_id="oc_desk", msg_type="text",
                sender=dict(id=author if mid == "om_trade" else "owner", sender_type="user"),
                create_time=str(int(clock.time.timestamp()*1000)),
                parent_id="om_trade" if mid == "om_time" else None,
                body=dict(content=json.dumps({"text": report if mid == "om_trade" else
                    "系统升级了，能记录了吧，这是早上9：43成交的"})))]}
        p.feishu.request = read
        p.feishu.read_reply = Feishu.read_reply.__get__(p.feishu)
        reply.update(message="om_time", parent="om_trade", sender="owner")
        assert call(**reply)["error"] == "forbidden"
        author = "owner"
        assert call(**reply)["result"]["dispatch"]
        context = call(**desk, action="inspect")["result"]
        assert context["original"] == report and context["continuation"]
        fields = dict(strategy_id=1, security="SZ.158041", side="buy", quantity=3000, price="0.678",
                      reason="看好科技，低开加仓", effective_at="2026-12-16T09:43:00+08:00")
        result = call(**desk, action="人工成交", fields=fields, turn=context["turn"])
        assert "receipt" in result["result"], result
        assert "已记录" in call(**reply)["result"]
        assert len(ledger.trades()) == 2
        trade, = [t for t in ledger.trades() if t["symbol"] == "SZ.158041"]
        assert datetime.fromisoformat(trade["effective_at"]) == datetime.fromisoformat(fields["effective_at"]) and trade["quantity"] == 3000
