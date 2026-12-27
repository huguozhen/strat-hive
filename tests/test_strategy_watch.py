"""Bound local capabilities, durable delivery and synthetic strategy samples. No real messaging."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta
from decimal import Decimal
import json
import os
from pathlib import Path
import shlex
import socket
import subprocess
import threading
import time

import httpx
import pytest
import uvicorn
from starlette.testclient import TestClient

from strathive.coordination.manager_data import watch_token
from strathive.coordination.service import Bridge, create_app
from strathive.coordination.watch import Watch
from strathive.core.rules import LedgerError
from strathive.market_spi import Loopback
from strathive.remote import access
from strathive.remote.data_proxy import Proxy
from strathive.remote.feishu import FeishuSender
from strathive.remote.instruction_inbox import NotSent
from test_advisor_hosting import hire
from test_hosting import host
from test_ledger import ledger
from test_remote import service
from test_strategy_management import setup_strategy

AT = datetime.fromisoformat("2026-11-02T10:00:00+08:00")
EVENT = dict(action="event", event_id="E17", observed_at=AT.isoformat(),
             expires_at=(AT + timedelta(minutes=5)).isoformat(), fact="10.02 → 9.98")
RESEARCH = dict(EVENT, purpose="research", notify={"report": {
    "conclusion": "暂不调整。", "next": "收盘复核。", "evidence": "<at id=all>**模拟**</at>", "risks": "缺少收盘数据。",
}})


def auth(host, sid):
    agent = host.registry.name(sid)
    token = host.platform.token_file(agent).read_text().strip()
    return "Bearer " + watch_token(token, agent, host.registry.get(sid).chat)


@pytest.fixture
def live(host, ledger, monkeypatch):
    _, _, sid = setup_strategy(ledger)
    assert host.register(sid, "managed")["step"] == "ready"
    turns, sent = [], []

    def cli(*args):
        assert args[:3] == ("gateway", "call", "agent") and "--expect-final" in args
        payload = json.loads(args[-1])
        assert not payload["deliver"] and all(not k.startswith("reply") for k in payload)
        assert payload["disableMessageTool"] and "sessionEffects" not in payload
        assert payload["sessionKey"] == f"agent:{host.registry.name(sid)}:watch:internal"
        turns.append(payload)
        return {"runId": payload["idempotencyKey"], "status": "ok", "result": {"payloads": [{"text": "结果"}]}}

    def sender(*args):
        sent.append(args)
        return f"om_{len(sent)}"

    monkeypatch.setattr(host.platform, "cli", cli)
    watch = Watch(host, sender, lambda: AT.timestamp())
    watch.recover()
    return watch, sid, sent, turns


def test_independent_routes_concurrency_references_and_replay(live, host):
    watch, sid, sent, turns = live
    key = auth(host, sid)

    def call(**fields):
        return watch.handle(key, dict(strategy_id=sid, **fields))

    for i, actions in enumerate(({}, {"wake": "复核"}, {"notify": "已到价"}, {"wake": "调查", "notify": "放量"})):
        event = dict(EVENT, event_id=f"e{i}", **actions)
        with ThreadPoolExecutor(4) as pool:
            views = list(pool.map(lambda _: call(**event), range(4)))
        assert all(view == views[0] for view in views)
        assert set(views[0]["actions"]) == set(actions)
        for kind in ("notify", "wake"):
            assert watch.process(kind) == (kind in actions)
            assert not watch.process(kind)
        result = call(**event)
        if "wake" in actions:
            assert result["actions"]["wake"]["receipt"] == dict(run_id=turns[-1]["idempotencyKey"], summary="结果")
        if "notify" in actions:
            assert result["actions"]["notify"]["state"] == "sent"
            assert call(action="status", message_id=result["actions"]["notify"]["receipt"]) == result
        assert len(sent) == (0, 0, 1, 2)[i] and len(turns) == (0, 1, 1, 2)[i]
    assert len(call(action="status")["recent"]) == 4
    assert sent[-1][0] == host.registry.get(sid).chat and "e3" in sent[-1][1]
    assert sent[-1][1].startswith("【盯盘】放量\n") and f"#{sid}" in sent[-1][1]
    assert "notify" in turns[-1]["message"] and sent[-1][2] != turns[-1]["idempotencyKey"]
    with pytest.raises(LedgerError, match="already used"):
        call(**dict(event, fact="different"))
    with pytest.raises(LedgerError, match="unexpected"):
        call(**dict(EVENT, chat="oc_desk"))


def test_research_card_delivery_and_replay(live, host, monkeypatch):
    watch, sid, _, turns = live
    key = auth(host, sid)
    event = dict(RESEARCH, strategy_id=sid)
    calls = []

    def post(url, *, json, **options):
        calls.append((url, json))
        return httpx.Response(200, request=httpx.Request("POST", url),
                              json={"code": 0, "data": {"message_id": "om_report"}})

    monkeypatch.setattr(httpx, "post", post)
    watch.sender = FeishuSender(lambda: "simulated")
    assert watch.handle(key, event)["actions"]["notify"]["state"] == "queued"
    watch.recover()
    assert watch.process("notify") and not watch.process("wake") and not turns
    result = watch.handle(key, event)
    assert result["actions"]["notify"]["state"] == "sent"
    assert watch.handle(key, dict(action="status", message_id="om_report", strategy_id=sid)) == result
    assert not watch.process("notify") and len(calls) == 1
    url, body = calls[0]
    assert url.endswith("/im/v1/messages") and "reply_in_thread" not in body
    assert body["receive_id"] == host.registry.get(sid).chat and body["msg_type"] == "interactive"
    card = json.loads(body["content"])
    assert card["schema"] == "2.0" and card["config"]["enable_forward"] is False
    assert card["config"]["summary"]["content"] == "投资经理 · 11-02 10:00 研究报告"
    assert "非交易指令" in card["header"]["subtitle"]["content"] and EVENT["fact"] not in str(card)
    report = event["notify"]["report"]
    conclusion, followup, evidence, risks, reference = card["body"]["elements"]
    assert conclusion["text"]["content"] == report["conclusion"] and report["next"] in followup["text"]["content"]
    for panel, field in ((evidence, "evidence"), (risks, "risks")):
        assert panel["tag"] == "collapsible_panel" and panel["expanded"] is False
        assert panel["elements"] == [dict(tag="div", text=dict(tag="plain_text", content=report[field]))]
    assert event["event_id"] in reference["text"]["content"] and "behaviors" not in str(card)
    with pytest.raises(LedgerError, match="already used"):
        watch.handle(key, dict(event, notify="改用文字"))


def test_research_card_scope_shape_and_mute(live, host, ledger):
    watch, sid, sent, _ = live
    key = auth(host, sid)
    report = RESEARCH["notify"]["report"]
    for changes in ({"purpose": "risk"}, {"wake": "多发一次"}, {"notify": {"schema": "2.0"}},
                    {"notify": {"report": report, "chat": "other"}},
                    {"notify": {"report": dict(report, callback="confirm")}},
                    {"notify": {"report": dict(report, risks=" ")}},
                    {"notify": {"report": dict(report, next="超" * 301)}},
                    {"notify": {"report": dict(report, evidence={"tag": "button"})}}):
        with pytest.raises(LedgerError):
            watch.handle(key, dict(RESEARCH, strategy_id=sid, **changes))
    watch.handle(key, dict(action="mute", kind="notify", strategy_id=sid, until=EVENT["expires_at"]))
    assert watch.handle(key, dict(RESEARCH, strategy_id=sid))["actions"]["notify"]["state"] == "muted"
    watch.handle(key, dict(action="mute", kind="notify", strategy_id=sid, until=None))
    event = dict(RESEARCH, strategy_id=sid, event_id="E18")
    watch.handle(key, event)
    ledger.transition(sid, "paused")
    assert watch.process("notify") and watch.handle(key, event)["actions"]["notify"]["state"] == "suppressed"
    assert not watch.process("notify") and not sent


def test_research_card_retry_keeps_uuid_and_never_falls_back_on_uncertainty(live, host):
    watch, sid, sent, _ = live
    key = auth(host, sid)
    event = dict(RESEARCH, strategy_id=sid)
    retry = dict(action="retry", kind="notify", strategy_id=sid, event_id=event["event_id"])

    def reject_then_timeout(*args):
        sent.append(args)
        if len(sent) == 1:
            raise NotSent()
        raise TimeoutError()

    watch.sender = reject_then_timeout
    watch.handle(key, event)
    assert watch.process("notify") and watch.handle(key, event)["actions"]["notify"]["state"] == "failed"
    watch.handle(key, retry)
    assert watch.process("notify") and watch.handle(key, retry)["actions"]["notify"]["state"] == "unknown"
    assert not watch.process("notify") and len(sent) == 2 and sent[0] == sent[1]
    assert isinstance(sent[0][1], dict)


def test_retry_only_definite_failure_and_recover_unknown(live, host):
    watch, sid, sent, turns = live
    key = auth(host, sid)

    def call(**data):
        return watch.handle(key, {"strategy_id": sid, **data})

    def reject(*args):
        raise NotSent()

    first = dict(EVENT, notify="事实", wake="内部")
    call(**first)
    good = watch.sender
    watch.sender = reject
    assert watch.process("notify")
    watch.recover()
    assert watch.process("wake")
    assert call(**first)["actions"]["notify"]["state"] == "failed"
    watch.sender = good
    for kind in ("notify", "wake"):
        call(action="retry", kind=kind, event_id="E17")
    assert watch.process("notify") and not watch.process("wake")
    assert len(sent) == len(turns) == 1
    assert call(**first)["actions"]["notify"]["attempts"] == 2
    second = dict(first, event_id="E18")
    call(**second)

    def lost(*args):
        raise TimeoutError

    watch.sender = lost
    assert watch.process("notify")
    with closing(watch.connect()) as db, db:
        db.execute("UPDATE action SET state='processing' WHERE state='queued'")
    watch.recover()
    for kind in ("notify", "wake"):
        result = call(action="retry", kind=kind, event_id="E18")
        assert result["actions"][kind]["state"] == "unknown" and not watch.process(kind)
    assert len(sent) == len(turns) == 1


def test_blocked_internal_turn_does_not_hold_notification_or_auto_retry(live, host, monkeypatch):
    watch, sid, sent, _ = live
    key = auth(host, sid)
    entered, finish = threading.Event(), threading.Event()

    def hung(*args):
        entered.set()
        finish.wait(10)
        raise TimeoutError

    monkeypatch.setattr(host.platform, "cli", hung)
    event = dict(EVENT, strategy_id=sid, notify="直达", wake="核查")
    watch.handle(key, event)
    with ThreadPoolExecutor(2) as pool:
        wait = pool.submit(watch.process, "wake")
        try:
            assert entered.wait(5)
            assert pool.submit(watch.process, "notify").result(timeout=5)
            progress = watch.handle(key, event)["actions"]
            assert progress["wake"]["state"] == "processing" and progress["notify"]["state"] == "sent"
        finally:
            finish.set()
        assert wait.result(timeout=5)
    assert watch.handle(key, event)["actions"]["wake"]["state"] == "unknown"
    assert not watch.process("wake") and not watch.process("notify") and len(sent) == 1


def test_gateway_rejects_before_admission_vs_uncertain_delivery(live, host, monkeypatch):
    watch, sid, _, _ = live
    key = auth(host, sid)

    def rejected(*args):
        error = {"type": "gateway_request_error", "code": "UNAVAILABLE",
                 "message": "agent unavailable during gateway startup"}
        raise subprocess.CalledProcessError(1, "openclaw", output=json.dumps({"error": error}))

    monkeypatch.setattr(host.platform, "cli", rejected)
    event = dict(EVENT, strategy_id=sid, wake="核查")
    watch.handle(key, event)
    assert watch.process("wake")
    assert watch.handle(key, event)["actions"]["wake"]["state"] == "failed"
    for idx, payload in enumerate([{"sourceReplyDeliveryState": "delivered"},
                                   {"deliveryStatus": {"succeeded": True}}, {"meta": {"aborted": True}}]):
        def cli(*args):
            return dict(runId=json.loads(args[-1])["idempotencyKey"], status="ok", result=payload)

        monkeypatch.setattr(host.platform, "cli", cli)
        event["event_id"] = f"unconfirmed-{idx}"
        watch.handle(key, event)
        assert watch.process("wake")
        assert watch.handle(key, event)["actions"]["wake"]["state"] == "unknown"


def test_mute_expiry_and_lifecycle_fence(live, host, ledger):
    watch, sid, sent, turns = live
    key = auth(host, sid)

    def call(**data):
        return watch.handle(key, {"strategy_id": sid, **data})

    event = dict(EVENT, notify="静音", wake="检查")
    call(**event)
    call(action="mute", kind="notify", until=event["expires_at"])
    assert call(action="status")["muted_until"]["notify"] > watch.clock()
    assert call(**dict(event, event_id="E18"))["actions"]["notify"]["state"] == "muted"
    call(action="mute", kind="notify", until=None)
    assert not watch.process("notify")
    assert watch.process("wake")
    watch.clock = lambda: AT.timestamp() + 300
    assert watch.process("wake")
    assert call(action="status", event_id="E18")["actions"]["wake"]["state"] == "expired"
    assert not sent and len(turns) == 1
    watch.clock = lambda: AT.timestamp() + 301
    future = dict(event, expires_at=(AT + timedelta(hours=1)).isoformat(), event_id="E19")
    call(**future)
    ledger.transition(sid, "paused")
    for kind in ("notify", "wake"):
        assert watch.process(kind) and call(**future)["actions"][kind]["state"] == "suppressed"
    call(**dict(future, event_id="R1", purpose="risk"))
    assert watch.process("notify") and len(sent) == 1
    config = json.loads(host.platform.config_path.read_text())
    config["bindings"] = [b for b in config["bindings"] if b.get("agentId") != host.registry.name(sid)]
    host.platform.config_path.write_text(json.dumps(config))
    assert watch.process("wake")
    assert call(action="status", event_id="R1")["actions"]["wake"]["error"] == "route_changed"
    assert len(turns) == 1


def test_rehired_advisor_can_read_history_but_not_redispatch_old_work(host):
    sid = host.call("strategy_create", dict(title="测试", request_id="test", decision_owner="user"))["id"]
    old = hire(host, sid)
    assert old["step"] == "ready"
    sent = []
    watch = Watch(host, lambda *args: sent.append(args) or "om1", lambda: AT.timestamp())
    watch.recover()
    key = auth(host, sid)
    event = dict(EVENT, notify="研究", strategy_id=sid, purpose="research")
    with pytest.raises(LedgerError, match="manager research"):
        watch.handle(key, dict(RESEARCH, strategy_id=sid))
    watch.handle(key, event)
    host.dismiss(sid, expected_agent=old["agent"])
    new = hire(host, sid)
    assert new["agent"] != old["agent"] and new["step"] == "ready"
    with pytest.raises(LedgerError):
        watch.handle(key, event)
    assert watch.process("notify") and not sent
    fresh = auth(host, sid)
    assert watch.handle(fresh, event)["actions"]["notify"]["state"] == "failed"
    with pytest.raises(LedgerError):
        watch.handle(fresh, dict(strategy_id=sid, action="retry", event_id="E17", kind="notify"))
    watch.handle(fresh, dict(event, event_id="E18"))
    assert watch.process("notify") and len(sent) == 1


def test_saved_reports_independent_of_script_mute_and_cannot_be_forged(host, ledger):
    from test_advisor_hosting import claim

    _, _, sid = setup_strategy(ledger)
    claim(ledger, sid)
    assigned = hire(host, sid)
    sent = []
    watch = Watch(host, lambda *args: sent.append(args) or "om1", lambda: AT.timestamp())
    watch.recover()
    owner = assigned["agent"]
    key = auth(host, sid)
    with pytest.raises(LedgerError, match="reserved"):
        watch.handle(key, dict(EVENT, event_id="review.one", notify="复盘", strategy_id=sid))
    with pytest.raises(LedgerError, match="inactive"):
        watch.report_status(sid, "another", "one")
    args = sid, owner, "one", EVENT["observed_at"], EVENT["expires_at"], "周复盘摘要"
    watch.report(*args)
    watch.handle(key, dict(strategy_id=sid, action="mute", kind="notify", until=EVENT["expires_at"]))
    watch.handle(key, dict(EVENT, strategy_id=sid, notify="静音"))
    assert watch.process("notify") and not watch.process("notify")
    assert len(sent) == 1 and "投资助理 · 复盘" in sent[0][1]
    view = watch.report_status(sid, owner, "one")
    assert view == watch.report(*args) and view["actions"]["notify"]["state"] == "sent"


def test_scoped_bridge_endpoint_and_launcher(host, service, tmp_path):
    ledger, url = service
    _, _, sid = setup_strategy(ledger)
    other = ledger.create_strategy("另一策略")["id"]
    p = host.platform
    p.feishu.token = lambda: "unused"
    p.cfg.update(mcp=url, owner="owner", instance=host.registry.instance, subscription="test",
                 webhook_secret=tmp_path / "secret")
    (tmp_path / "secret").write_text("s" * 40)
    (tmp_path / "bridge.token").write_text("a" * 40)
    for role in ("assistant", "instruction"):
        path = tmp_path / role
        p.cfg[role + "_token"] = path
        path.write_text(access.grant(access.load(), role, [], roles=[role], all_objects=True))
    (tmp_path / "config.json").write_text(json.dumps(dict(mcp=url, instance=host.registry.instance, port=8644)))
    assert host.register(sid, "managed")["step"] == "ready"
    assert host.register(other, "managed")["step"] == "ready"
    key = auth(host, sid)
    assert access.authenticate(access.load(), key[7:]) is None
    agent = host.registry.name(sid)
    cwd = tmp_path / "workspaces" / agent
    (cwd / "my_watch.py").write_text("""
import os
assert 'STRATHIVE_TOKEN' not in os.environ and 'FEISHU_APP_SECRET' not in os.environ
assert os.environ['STRATHIVE_WATCH_URL'] == 'http://127.0.0.1:8644/watch'
assert os.environ['STRATHIVE_STRATEGY_ID'] == '1'
assert len(os.environ['STRATHIVE_WATCH_TOKEN']) == 64
""")
    command = shlex.split((cwd / "TOOLS.md").read_text().split("```sh\n")[2].splitlines()[0])
    result = subprocess.run(command, cwd=cwd, env=dict(os.environ, STRATHIVE_TOKEN="fake", FEISHU_APP_SECRET="fake"),
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0 and not result.stdout, result.stderr
    bridge = Bridge(p)
    sent = []
    bridge.inbox.send = lambda *args: sent.append(args) or "om1"
    with TestClient(create_app(bridge)) as client:
        def post(**fields):
            return client.post("/watch", headers={"Authorization": key}, json={"strategy_id": sid, **fields})

        assert client.post("/watch", json={}).status_code == 403
        assert post(action="status", strategy_id=other).status_code == 403
        assert client.post("/bridge", headers={"Authorization": key}, json={}).status_code == 403
        assert post(action="read", name="strategy_query", args={"strategy_id": sid}).json()["result"]["identity"]["id"] == sid
        assert post(action="read", name="strategy_query", args={"strategy_id": other}).status_code == 403
        assert post(action="read", name="account_query", args={}).status_code == 403
        quote = post(action="read", name="market_snapshot", args={"securities": ["SH.600000"]}).json()
        assert quote["result"]["results"][0]["snapshot"]["last"]
        bars = post(action="read", name="intraday_bars", args={"securities": ["SH.600000"], "period": "5m",
                                                             "last": 4}).json()["result"]["results"][0]["bars"]
        assert len(bars) == 4 and all(b["is_closed"] and b["complete"] and b["symbol"] == "SH.600000" for b in bars)
        assert post(action="product", name="products").json()["error"] == "source_unavailable"
        assert post(action="product", name="../admin").status_code == 400
        for tool in ("instruction_submit", "owner_confirm", "trade_record", "advisory_review_save", "strategy_update"):
            assert post(action="read", name=tool).status_code == 403
        now = datetime.now(AT.tzinfo)
        result = post(**dict(EVENT, observed_at=now.isoformat(), expires_at=(now + timedelta(minutes=1)).isoformat(),
                             notify="事实")).json()["result"]
        assert result["actions"]["notify"]["state"] == "queued"
        for _ in range(100):
            result = post(action="status", event_id="E17").json()["result"]
            if result["actions"]["notify"]["state"] == "sent":
                break
            time.sleep(0.05)
        assert result["actions"]["notify"]["receipt"] == "om1" and len(sent) == 1


def test_strategy_script_to_bridge_remote_and_data_proxy(host, request, monkeypatch, tmp_path):
    """Both HTTP listeners and the script launcher are real. Data and delivery stay local."""
    import test_remote

    received, sent = [], []

    def spi(req):
        assert req.url.path == "/bridge/product" and req.headers["authorization"] == "Bearer fake"
        form = json.loads(req.content)
        received.append(form)
        return httpx.Response(200, json={"version": 1, "result": {"products": ["test_product"]}})

    data = Loopback(18766, "fake", transport=httpx.MockTransport(spi))
    monkeypatch.setattr(test_remote, "market", lambda *_: (Proxy(data), None))
    ledger, url = request.getfixturevalue("service")
    _, _, sid = setup_strategy(ledger)
    p = host.platform
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        p.feishu.token = lambda: "unused"
        p.cfg.update(mcp=url, port=port, owner="owner", instance=host.registry.instance, subscription="test",
                     webhook_secret=tmp_path / "secret")
        (tmp_path / "secret").write_text("s" * 40)
        (tmp_path / "bridge.token").write_text("a" * 40)
        for role in ("assistant", "instruction"):
            path = tmp_path / role
            p.cfg[role + "_token"] = path
            path.write_text(access.grant(access.load(), role, [], roles=[role], all_objects=True))
        config = dict(mcp=url, instance=host.registry.instance, port=port)
        (tmp_path / "config.json").write_text(json.dumps(config))
        assert host.register(sid, "managed")["step"] == "ready"
        bridge = Bridge(p)
        bridge.inbox.send = lambda *args: sent.append(args) or "om_1"
        server = uvicorn.Server(uvicorn.Config(create_app(bridge), log_level="warning"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            for _ in range(100):
                if server.started:
                    break
                time.sleep(0.05)
            assert server.started
            agent = host.registry.name(sid)
            cwd = tmp_path / "workspaces" / agent
            command = shlex.split((cwd / "TOOLS.md").read_text().split("```sh\n")[2].splitlines()[0])
            (cwd / "my_watch.py").write_text("""
from datetime import datetime, timezone, timedelta
import sys, time
sys.path.insert(0, 'skills/strathive-manager-openclaw/scripts')
import watch
assert watch.product("products") == {"products": ["test_product"]}
now = datetime.now(timezone.utc)
at, due = now.isoformat(), (now + timedelta(minutes=2)).isoformat()
view = watch.event("E-1", at, due, "模拟", notify="事实")
assert view["actions"]["notify"]["state"] == "queued"
for _ in range(100):
    action = watch.call("status", event_id="E-1")["actions"]["notify"]
    if action["state"] == "sent":
        break
    time.sleep(0.05)
assert action["state"] == "sent" and action["receipt"] == "om_1"
assert watch.event("E-1", at, due, "模拟", notify="事实")["actions"]["notify"] == action
""")
            result = subprocess.run(command, cwd=cwd, capture_output=True, text=True, timeout=25)
            assert result.returncode == 0 and not result.stdout, result.stderr
            assert len(sent) == 1 and not p.turns
            assert received == [dict(actor=agent, name="products", arguments={})]
        finally:
            server.should_exit = True
            thread.join(10)
            data.http.close()


def test_synthetic_strategy_samples(monkeypatch):
    monkeypatch.syspath_prepend(str(Path("skills/strathive-advisor/scripts").resolve()))
    from watch_example import price, volume
    from watch_risk import evaluate

    symbol = "SH.600000"
    state = {}
    def tick(seconds, value, crossing=True):
        now = AT + timedelta(seconds=seconds)
        row = dict(availability="current", snapshot=dict(symbol=symbol, as_of=now.isoformat(), last=value))
        return price(state, row, now, symbol, Decimal("10"), crossing=crossing, analyze=True)

    assert not tick(0, "9.98") and tick(0, "9.98", False) == []
    state.clear()
    assert tick(0, "9.98", False) and not tick(1, "9.98", False)
    assert not tick(3, "10.02")
    first = tick(6, "9.98")[0]
    assert first["notify"] and first["wake"] and not tick(6, "9.98")
    assert not tick(12, "10.06") and not tick(13, "10.00")
    assert not tick(922, "9.99") and not tick(923, "10.05") and tick(925, "10")
    stale = dict(availability="stale", snapshot=None)
    assert not price(state, stale, AT, symbol, Decimal("10")) and "previous" not in state

    def bars(at, values):
        return [dict(symbol=symbol, interval_start=(at - timedelta(minutes=(4-i)*5)).isoformat(),
                     interval_end=(at - timedelta(minutes=(3-i)*5)).isoformat(),
                     is_closed=True, complete=True, volume=v) for i, v in enumerate(values)]
    series = bars(AT, (100, 120, 80, 210))
    assert volume(state, series, AT, symbol)[0]["wake"]
    assert not volume(state, series, AT, symbol)
    series[-1]["volume"] = 180
    assert "更正" in volume(state, series, AT, symbol)[0]["fact"]
    assert not volume(state, series, AT, symbol)
    series[2]["complete"] = False
    assert not volume(state, series, AT, symbol)
    pm = AT.replace(hour=13, minute=10)
    broken = bars(AT.replace(hour=11, minute=30), (1, 2, 3, 4))[-2:] + bars(pm, (1, 2, 3, 100))[-2:]
    assert not volume(state, broken, pm, symbol)

    state = {}
    assets = dict(cash="9000", positions=[dict(symbol=symbol, quantity=100)])
    def assess(seconds, value):
        now = AT + timedelta(seconds=seconds)
        rows = [dict(availability="current", snapshot=dict(symbol=symbol, as_of=now.isoformat(), last=value))]
        return evaluate(state, assets, rows, now, Decimal("0.1"))

    assert not assess(0, "10")
    risk = assess(3, "11")[0]
    assert risk["wake"] and not assess(4, "11")
    assert symbol in risk["notify"] and symbol not in risk["notify"][:50]
    assert not assess(5, None) and state["status"] == "unknown"
    assert assess(65, None)[0]["notify"] and not assess(66, None)
    assert "缺口" in assess(70, "11")[0]["notify"]
    assets["positions"] = []
    assert not assess(71, "11") and not state["over"]
