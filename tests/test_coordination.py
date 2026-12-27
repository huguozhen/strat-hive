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
    from strathive.coordination import check

    assert check._role(p.cfg, "instruction_token", check.DESK, check.ASSISTANT)[0]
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
        import time
        for _ in range(100):
            if len(sent) == 2:
                break
            time.sleep(0.1)
        assert len(sent) == 2
        assert client.post("/bridge", json={}).status_code == 403

        def call(**payload):
            return client.post(
                "/bridge", headers={"Authorization": "Bearer " + bridge.auth}, json=payload
            ).json()

        dm = dict(agent="main", session="agent:main:feishu:direct:owner")
        for sender in (None, "stranger", "sh-delegated"):
            untrusted = dict(dm, sender=sender)
            assert call(**untrusted, op="register", strategy=sid, mode="managed")["error"] == "forbidden"
            assert call(**untrusted, op="call", tool="strategy_cash_flow", args={})["error"] == "forbidden"
        dm["sender"] = "owner"
        registered = call(**dm, op="register", strategy=sid, mode="managed",
                          model="demo/model", display_name="网格经理")["result"]
        assert registered["step"] == "ready" and registered["display_name"] == "网格经理"
        assert call(**dm, op="list")["result"][0]["display_name"] == "网格经理"
        route = call(**dm, op="route", strategy=sid)["result"]
        manager = dict(agent=bridge.host.registry.name(sid), session=route, op="call")
        assert (
            call(**manager, tool="strategy_query", args={"strategy_id": sid})["result"]["identity"]["id"]
            == sid
        )
        denied = call(**manager, tool="account_query", args={})
        assert denied["error"] == "forbidden" and "本策略" in denied["message"]
        assert call(**manager, tool="trade_record", args={})["error"] == "forbidden"
        tools = call(**manager, tool="tools/list", args={})["result"]
        assert "strategy_update" in tools and "strategy_fee_query" in tools and "strategy_cash_flow" not in tools
        missing = call(**manager, tool="tools/list", args={"name": "trade_record"})
        assert missing["error"] == "not_found" and "负责写入的角色" in missing["message"]
        assert call(**manager, tool="strategy_fee_query", args={"strategy_id": sid})["result"]["status"] == "bound"
        assert call(**manager, tool="strategy_cash_flow", args={})["error"] == "forbidden"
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
        desk = dict(
            op="desk", session="agent:instruction:feishu:group:oc_desk", agent="instruction", sender="owner"
        )
        for change in (dict(agent="other"), dict(session=dm["session"])):
            assert call(**dict(desk, **change), tool="strategy_query")["error"] == "forbidden"
        assert (
            call(**desk, tool="instruction_query", fields={"instruction_id": plan["id"]})["result"]["id"]
            == plan["id"]
        )
        guest = dict(desk, sender="family")
        assert call(**guest, tool="strategy_query")["result"][0]["id"] == sid
        assert call(**dict(guest, op="call"), tool="account_query", args={})["result"]
        outside = dict(guest, session="agent:instruction:main")
        assert call(**outside, tool="strategy_query")["result"]
        assert call(**outside, tool="trade_record", fields={})["error"] == "forbidden"
        assert call(**guest, tool="trade_record", fields={})["error"] == "forbidden"
        assert call(**dict(dm, sender="family"), op="call", tool="account_query", args={})["result"]
        assert call(**manager, read_only=True, tool="strategy_query", args={})["result"]
        denied = call(**manager, read_only=True, tool="instruction_submit", args={})
        assert denied["error"] == "forbidden" and "归属人" in denied["message"]
        assert "instruction_submit" not in call(**manager, read_only=True, tool="tools/list", args={})["result"]
        desk["invocation"] = "stop"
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
        for _ in range(100):
            if "未执行" in str(sent[1]):
                break
            time.sleep(0.1)
        assert "未执行" in str(sent[1])
        flow = dict(strategy_id=sid, kind="release", amount="1.00", reason="核减预算",
                    expected_revision=ledger.strategies(sid)["revision"], request_id="release-1")
        assert call(**dm, op="call", tool="strategy_cash_flow", args=flow)["result"]["cash"] == "9999.00"
        assets = call(**manager, tool="strategy_query", args={"strategy_id": sid})["result"]["assets"]
        assert assets["cash_flows"][-1]["cash_delta"] == "-1.00"
        assert call(**desk, tool="strategy_query")["result"][0]["id"] == sid
        assert "positions" in call(**desk, tool="position_query", fields={"strategy_id": sid})["result"]
        assert call(**desk, tool="account_update")["result"]["error"] == "forbidden"

        # OpenClaw supplies the context. Recording requires no Feishu reads, message or run.
        from datetime import datetime
        from strathive.adapters.files import catalog_file

        ledger.store.catalog.update([row for row in catalog_file() if row["symbol"] == "SZ.158041"])
        clock.time = datetime.fromisoformat("2026-12-16T13:56:00+08:00")
        desk["invocation"] = "record"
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
        assert call(**desk, tool="trade_record", fields=fields) == result
        desk["invocation"] = "repeat"
        warning = call(**desk, tool="trade_record", fields=fields)["result"]
        assert warning["status"] == "warning" and warning["trade_ids"] == [result["result"]["trade_id"]]
        assert len(ledger.trades()) == 1
        (trade,) = [t for t in ledger.trades() if t["symbol"] == "SZ.158041"]
        assert (
            datetime.fromisoformat(trade["effective_at"]) == datetime.fromisoformat(fields["effective_at"])
            and trade["quantity"] == 3000
        )
        desk["invocation"] = "distinct"
        assert (
            call(**desk, tool="trade_record", fields=dict(fields, distinct_fill=True))["result"]["status"]
            == "recorded"
        )
        assert len(ledger.trades()) == 2


def test_check_reports_outdated_trade_service(monkeypatch):
    from strathive.coordination import check
    from strathive.coordination import service as remote

    def old_list(name, args):
        return {"trade_record": {"properties": {}}} if args else list(check.DESK)

    monkeypatch.setattr(remote, "mcp_client", lambda *_: old_list)
    ok, detail = check._role(
        {"mcp": "url", "instruction_token": "path"}, "instruction_token", check.DESK, check.ASSISTANT
    )
    assert not ok and "升级" in detail
