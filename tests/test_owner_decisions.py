"""User decisions, against the real Remote and Bridge with an isolated simulated Feishu."""
from datetime import datetime
import json
import subprocess

import pytest

from strathive.coordination.ownership import install_owner, proposal_text
from strathive.coordination.service import Bridge
from strathive.core.rules import LedgerError
from strathive.remote import access
from strathive.remote.business import Business
from test_hosting import host
from test_ledger import CUTOFF, holdings, ledger
from test_remote import KEY, agent, code, service
from test_strategy_management import Clock, setup_strategy


@pytest.fixture
def user_flow(ledger):
    clock, _, sid = setup_strategy(ledger)
    owner = Business(ledger, agent("owner_bridge", all_objects=True, name="bridge"), KEY)
    identity = f"sh-aaaaaaaaaaaa-{sid}"
    advisor = Business(ledger, agent(*access.ROLES["advisor"], strategies=[sid], name=identity), KEY)
    return clock, sid, owner, advisor


def preview(owner, sid, action, data, by="main", ref="p"):
    return owner.call("owner_preview", dict(strategy_id=sid, agent=by, action=action, data=data, reference=ref))


def confirm(owner, clock, proposal, number):
    return owner.call("owner_confirm", dict(**proposal, message_ref=f"{number:064x}", confirmed_at=clock.at))


def hire(flow):
    clock, sid, owner, advisor = flow
    result = confirm(owner, clock, preview(owner, sid, "claim", {}), 1)
    assert result["result"]["decision_owner"] == "user"
    assignment = dict(strategy_id=sid, agent=advisor.principal.name, active=True, request_id="hire")
    assert owner.call("owner_assignment", assignment)["advisor"] == advisor.principal.name
    return assignment


def order_data(clock, revision=1, quantity=100):
    return dict(intent_id=1, revision=revision, reason="reviewed",
                terms=dict(valid_from=clock.at, valid_until="2026-11-02T15:00:00+08:00",
                           quantity_min=quantity, quantity_max=quantity, price_max="10"))


def check(sid, request_id="check", **kwargs):
    return dict(strategy_id=sid, request_id=request_id, security="SH.600000", side="buy", price="10",
                quantity=100, offline=True, **kwargs)


@pytest.mark.parametrize("via_main", [True, False])
def test_direct_owner_order_with_active_advisor_is_idempotent(user_flow, ledger, via_main):
    clock, sid, owner, advisor = user_flow
    hire(user_flow)
    advisor.call("advisory_check", check(sid))
    request = dict(strategy_id=sid, agent="main" if via_main else advisor.principal.name,
                   action="submit", data=order_data(clock), reference="d" * 64)
    result = owner.call("owner_execute", request)
    assert result["result"]["authorized"]
    assert owner.call("owner_execute", request) == result
    assert len(ledger.instructions()) == 1


def test_service_checks_actual_ownership_even_with_valid_old_manager_grants(user_flow, ledger):
    clock, sid, owner, advisor = user_flow
    assert code(lambda: advisor.call("strategy_query", dict(strategy_id=sid))) == "forbidden"
    hire(user_flow)
    old = Business(ledger, agent(*access.ROLES["strategy"], strategies=[sid]), KEY)
    request = dict(strategy_id=sid, security="600000", side="buy", terms=order_data(clock)["terms"], request_id="x")
    for caller in (old, advisor, owner):
        for name, args in [("instruction_submit", request), ("strategy_update", dict(strategy_id=sid, request_id="y",
                           expected_revision=2, title="x")), ("trade_record", {})]:
            assert code(lambda: caller.call(name, args)) == "forbidden"
    manager = Business(ledger, agent(*access.ROLES["assistant"], all_objects=True), KEY)
    assert code(lambda: manager.call("strategy_activity_add",
                        dict(strategy_id=sid, request_id="a", kind="decision"))) == "forbidden"
    assert code(lambda: manager.call("owner_confirm", {})) == "forbidden"
    assert code(lambda: advisor.call("owner_preview", {})) == "forbidden"
    assert not advisor.principal.http_tools & {"instruction_submit", "owner_confirm", "trade_record"}
    assert not owner.principal.http_tools
    for grants in (["strategy_assist", "strategy_decide"], ["strategy_assist", "instruction_record"],
                   ["owner_bridge", "strategy_read"]):
        with pytest.raises(LedgerError):
            access.grant({}, "bad", grants, strategies=[sid])


def test_legacy_conflict_then_unchanged_ticket_after_ten_minutes(user_flow):
    clock, sid, owner, advisor = user_flow
    proposal = preview(owner, sid, "claim", {})
    access.grant({}, "unregistered", [], roles=["strategy"], strategies=[sid])
    assert code(lambda: confirm(owner, clock, proposal, 1)) == "ledger_conflict"
    access.revoke(access.load(), "unregistered")
    clock.advance(601)
    assert confirm(owner, clock, proposal, 1)["result"]["decision_owner"] == "user"


def test_checked_authorization_replay_revise_partial_fill_and_cancel(user_flow, ledger):
    clock, sid, owner, advisor = user_flow
    by = advisor.principal.name
    hire(user_flow)
    rule = dict(definition={"body": "v2", "parameters": {"advisory": {"max_position_weight": "0.1"}}}, reason="risk")
    confirm(owner, clock, preview(owner, sid, "publish", rule), 2)
    assert advisor.call("advisory_check", check(sid))["checks"]["max_position_weight"] == "conflict"
    data = order_data(clock)
    assert code(lambda: preview(owner, sid, "submit", data, by)) == "invalid_input"
    data["exception"] = "本次允许到 11%"
    submit = preview(owner, sid, "submit", data, by)
    text = proposal_text(submit["ticket"], "ABC")
    assert "冲突　仓位上限" in text and '本次例外　"本次允许到 11%"' in text
    assert not ledger.instructions()
    bad = json.loads(json.dumps(submit))
    bad["ticket"]["data"]["terms"]["urgent"] = True
    assert code(lambda: confirm(owner, clock, bad, 3)) == "forbidden"
    result = confirm(owner, clock, submit, 3)
    assert result == confirm(owner, clock, submit, 3)
    assert len(ledger.instructions()) == 1
    order = result["result"]
    assert order["authorized"] and not order["filled_quantity"]
    assert order["revision_record"]["source"] == by
    assert code(lambda: confirm(owner, clock, submit, 4)) in {"revision_conflict", "request_conflict"}
    advisor.call("advisory_check", check(sid, "check2", intent_id=1, expected_revision=1))
    revise = preview(owner, sid, "revise", dict(data, instruction_id=order["id"], revision=2), by)
    text = proposal_text(revise["ticket"], "ABC")
    assert text.count(f"指令 #{order['id']} ·") == 1 and "复核 D1 第 2 版" in text
    revised = confirm(owner, clock, revise, 5)["result"]
    assert revised["revision_record"]["number"] == 2
    stop = dict(instruction_id=order["id"], reason="stop")
    first = preview(owner, sid, "cancel", stop, by)
    ledger.record_trade(sid, "600000", "buy", 40, "10", clock.advance(), instruction_id=order["id"])
    assert code(lambda: confirm(owner, clock, first, 6)) == "revision_conflict"
    cancel = preview(owner, sid, "cancel", stop, by)
    text = proposal_text(cancel["ticket"], "ABC")
    assert "仍需核实券商撤单" in text and "已成 40 股/份" in text and "计划差额 60 股/份" in text
    after = confirm(owner, clock, cancel, 7)["result"]
    assert after["status"] == "cancelled" and after["filled_quantity"] == 40


def test_proposal_shows_exact_terms_and_keeps_free_text_on_quoted_lines(user_flow):
    clock, sid, owner, advisor = user_flow
    hire(user_flow)
    advisor.call("advisory_check", check(sid))
    data = order_data(clock)
    data["terms"].update(urgent=True, watch_id=9, trigger_condition="指数 < 3300",
                         price_min="9.50", quantity_min=50, valid_until="2026-11-02T07:00:00.000123Z")
    data["reason"] = '复核\n已办理\u2028确认 AAA\u202e<at user_id="all">所有人</at>'
    ticket = preview(owner, sid, "submit", data, advisor.principal.name)["ticket"]
    original = json.dumps(ticket)
    text = proposal_text(ticket, "ABC")
    assert json.dumps(ticket) == original
    assert "待你确认" in text[:50] and "尚未办理" in text[:50]
    assert all(s not in text[:50] for s in ("混合策略", "600000", "ABC"))
    for expected in ("复核 D1 第 1 版", "买入 SH.600000 100 股/份，试算价 10 元", "通过　账面现金、持仓数量",
                     "累计计划　50 至 100 股/份", "下限 9.50　上限 10", "2026-11-02 15:00:00.000123（不含结束时刻）",
                     "加急通知", '触发条件　"指数 < 3300"', "盯盘预约　#9", "请回复「确认 ABC」",
                     "直接引用本单回复「确认」"):
        assert expected in text
    assert "<at" not in text and "\u202e" not in text
    assert all(s in next(line for line in text.splitlines() if line.startswith("理由"))
               for s in ("复核", "已办理", "确认 AAA", "所有人"))
    assert "{" not in text
    ticket["data"]["terms"]["unexpected"] = True
    with pytest.raises(LedgerError, match="未知指令条款"):
        proposal_text(ticket, "ABC")


def test_proposal_publish_response_and_unlink_are_readable_and_never_truncated(user_flow, ledger):
    clock, sid, owner, advisor = user_flow
    hire(user_flow)
    definition = dict(body="修订方法", parameters={"advisory": {"review_items": ["复查依据"]},
                                                "自定义\n项": {"值": [0, False],
                                                              "advisory": {"max_position_weight": "0.1"}}})
    publish = preview(owner, sid, "publish", dict(definition=definition, reason="更新"))["ticket"]
    text = proposal_text(publish, "ABC")
    for expected in ("拟发布方法（完整替换）", "修订方法", "人工复核项", "复查依据", "自定义\\n项", "第 1 项　0",
                     "第 2 项　否", "原方法", "file:review.md", "Agent 提议，由我复核执行", '理由　"更新"',
                     '"advisory"', '"max_position_weight"　"0.1"'):
        assert expected in text
    assert "仓位占比上限" not in text and sum(s.strip() == "复核规则" for s in text.splitlines()) == 1
    publish["data"]["definition"]["body"] = "长" * 6500
    with pytest.raises(LedgerError, match="确认内容过长"):
        proposal_text(publish, "ABC")
    response = dict(decision="defer", intent_id=2, revision=3, valid_until="2026-11-02T14:00:00+08:00")
    text = proposal_text(preview(owner, sid, "respond", response)["ticket"], "ABC")
    assert "暂缓" in text and "不发指令" in text and "复核 D2 第 3 版" in text and "14:00:00" in text
    response.pop("valid_until")
    assert "表态有效期沿用该版复核" in proposal_text(preview(owner, sid, "respond", response)["ticket"], "ABC")
    trade = ledger.record_trade(sid, "600000", "buy", 40, "10", clock.advance())
    data = dict(trade_id=trade["id"], intent_id=None, revision=None, expected_link_id=7)
    text = proposal_text(preview(owner, sid, "link", data)["ticket"], "ABC")
    assert "解除成交关联" in text and f"成交 #{trade['id']}" in text and "原关联记录　#7" in text
    for fields in (dict(intent_id=3), dict(revision=3)):
        half = preview(owner, sid, "link", dict(data, **fields))["ticket"]
        with pytest.raises(LedgerError, match="同时指定复核编号和版本"):
            proposal_text(half, "ABC")


def test_revoked_advisor_and_outdated_check_cannot_delegate(user_flow):
    clock, sid, owner, advisor = user_flow
    assignment = hire(user_flow)
    advisor.call("advisory_check", check(sid))
    proposal = preview(owner, sid, "submit", order_data(clock), advisor.principal.name)
    advisor.call("advisory_check", check(sid, "new", intent_id=1, expected_revision=1))
    assert code(lambda: confirm(owner, clock, proposal, 2)) == "revision_conflict"
    new = preview(owner, sid, "submit", order_data(clock, revision=2), advisor.principal.name)
    owner.call("owner_assignment", dict(assignment, active=False, request_id="dismiss"))
    assert code(lambda: confirm(owner, clock, new, 3)) == "forbidden"
    assert code(lambda: advisor.call("advisory_query", {"strategy_id": sid})) == "forbidden"
    assert code(lambda: owner.call("owner_assignment", dict(assignment, request_id="revive"))) == "forbidden"


@pytest.mark.parametrize("direct", [True, False])
def test_bridge_real_mcp_simulated_feishu_on_carryover(service, host, tmp_path, direct, monkeypatch):
    ledger, url = service
    ledger.clock = clock = Clock()
    ledger.open_account("A", "10000", "0.0003", CUTOFF, holdings(), opening_cash="5000")
    sid = ledger.strategies()[0]["id"]
    platform = host.platform
    platform.cfg.update(mcp=url, owner="owner", instance="demo", subscription="test", webhook_secret=tmp_path / "secret")
    (tmp_path / "secret").write_text("s" * 48)
    (tmp_path / "bridge.token").write_text("b" * 48)
    for role in ("assistant", "instruction"):
        path = tmp_path / role
        platform.cfg[role + "_token"] = path
        path.write_text(access.grant(access.load(), role, [], roles=[role], all_objects=True))
    install_owner(platform)
    install_owner(platform)
    messages, sent = [], []

    def simulate(method, path, **kwargs):
        if method == "POST":
            payload = kwargs["json"]
            sent.append(payload)
            return dict(chat_id="oc_dm" if payload["receive_id"] == "owner" else payload["receive_id"],
                        message_id="om_" + str(len(sent)))
        return {"items": messages}

    platform.feishu.request = simulate
    platform.feishu.token = lambda: "offline"
    bridge = Bridge(platform)
    dm = dict(agent="main", session="agent:main:feishu:direct:owner", sender="owner")

    def invoke(ctx, tool, **args):
        return bridge.handle(dict(ctx, op="call", tool=tool, args=args))

    def verify(ctx, draft, chat, **extra):
        at = int(datetime.fromisoformat(clock.advance()).timestamp() * 1000)
        message = dict(sender={"id": "owner", "sender_type": "user"}, chat_id=chat,
                       message_id="om_" + str(at), msg_type="text", create_time=str(at),
                       body=dict(content=json.dumps({"text": "确认 " + draft["code"]})))
        messages[:] = [dict(message, **extra)]
        return invoke(ctx, "owner_confirm", code=draft["code"])

    # Funding an authorized draft is independent of the collaborator's onboarding state.
    new = invoke(dm, "strategy_create", title="draft", decision_owner="manager" if direct else "user",
                 request_id="new")
    invoke(dm, "strategy_start", strategy_id=new["id"], account_id=ledger.accounts()[0]["id"],
           effective_at=clock.advance(), cash="1000", expected_revision=1, request_id="start")
    if not direct:
        claim = invoke(dm, "owner_prepare", strategy_id=sid, action="claim", data={}, request_id="claim")
        for wrong in [dict(sender={"id": "other", "sender_type": "user"}), dict(updated=True),
                      dict(body=dict(content=json.dumps({"text": "他说确认 " + claim["code"]})))]:
            assert code(lambda: verify(dm, claim, "oc_dm", **wrong)) == "forbidden"
        assert verify(dm, claim, "oc_dm")["result"]["decision_owner"] == "user"
    model = "openai/gpt-6.3-astra"
    # OpenClaw can report missing auth even for a working Codex session (#73).
    run = subprocess.run

    def cli(args, *a, **kw):
        if "models" in args and "status" in args:
            auth = dict(missingProvidersInUse=["openai"], runtimeAuthRoutes=[
                dict(provider="openai", runtime="codex", status="missing")])
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps(dict(resolvedDefault=model, auth=auth)))
        return run(args, *a, **kw)

    monkeypatch.setattr(subprocess, "run", cli)
    request = dict(dm, op="register", strategy=sid, mode="managed", role="advisor",
                   model=model, runtime="codex", thinking="high")
    for wrong in [dict(sender="other"), dict(session="agent:another:feishu:group:other")]:
        assert code(lambda: bridge.handle(dict(request, **wrong))) == "forbidden"
    if direct:
        request["session"] = "agent:main:feishu:group:family"
    reg = bridge.handle(request)
    assert reg["step"] == "ready", reg
    assert (reg["model"], reg["runtime"], reg["effective_thinking"]) == (model, "codex", "high")
    assert len(sent) == (0 if direct else 1)
    assert bridge.handle(request)["agent"] == reg["agent"]
    assert len(platform.feishu.groups) == 1 and not ledger.instructions()
    identity = invoke(dm, "strategy_query", strategy_id=sid)["identity"]
    assert identity["decision_owner"] == "user" and identity["advisor"] == reg["agent"]
    ctx = dict(agent=bridge.host.registry.name(sid), session=bridge.host.route(sid), sender="owner")
    tools = invoke(ctx, "tools/list")
    assert "owner_prepare" in tools and "instruction_submit" not in tools
    assert {"daily_report", "account_query", "pending_fill_query"}.isdisjoint(tools)
    assert [row["id"] for row in invoke(ctx, "strategy_query")] == [sid]
    assert code(lambda: invoke(ctx, "strategy_query", strategy_id=new["id"])) == "forbidden"
    assert code(lambda: invoke(ctx, "account_query")) == "forbidden"
    assert len(invoke(dm, "strategy_query")) > 1
    assert "action_inputs" in invoke(ctx, "tools/list", name="owner_prepare")["owner_prepare"]
    review = invoke(ctx, "advisory_check", **check(sid))
    assert review["intent_id"] == 1
    req = dict(strategy_id=sid, action="submit", data=order_data(clock), request_id="issue")
    for other in (dict(ctx, sender=None), dict(ctx, session=f"agent:{ctx['agent']}:cron:daily")):
        assert code(lambda: invoke(other, "owner_prepare", **req)) == "forbidden"
    assert code(lambda: invoke(ctx, "owner_prepare", **dict(req, strategy_id=new["id"]))) == "forbidden"
    proposal = invoke(ctx, "owner_prepare", **req)
    assert invoke(ctx, "owner_prepare", **req) == proposal
    assert len(sent) == (1 if direct else 2) and not ledger.instructions()
    assert sent[-1]["msg_type"] == "text"
    text = json.loads(sent[-1]["content"])["text"]
    assert f"确认 {proposal['code']}" in text and "普通通知" in text
    assert code(lambda: verify(ctx, proposal, "oc_other")) == "forbidden"
    ref = f"om_{len(sent)}"
    quoted = dict(body=dict(content=json.dumps({"text": "确认"})), root_id=ref)
    assert code(lambda: verify(ctx, proposal, reg["chat"], parent_id="om_other", **quoted)) == "forbidden"
    # Seeing the exact proposal and replying in the right thread grants no authority.
    family = dict(id="family", sender_type="user")
    assert code(lambda: verify(ctx, proposal, reg["chat"], sender=family, parent_id=ref, **quoted)) == "forbidden"
    assert not ledger.instructions()
    posted = verify(ctx, proposal, reg["chat"], parent_id=ref, **quoted)
    assert posted["result"]["authorized"]
    assert posted == invoke(ctx, "owner_confirm", code=proposal["code"])
    assert len(ledger.instructions()) == 1
    immediate = dict(action="cancel", strategy_id=sid, request_id="direct-cancel",
                     data=dict(instruction_id=posted["result"]["id"], reason="本人要求撤回剩余"))
    for sender in ("other", None):
        assert code(lambda: invoke(dict(ctx, sender=sender), "owner_execute", **immediate)) == "forbidden"
    before = len(sent)
    cancelled = invoke(ctx, "owner_execute", **immediate)
    assert cancelled["result"]["status"] == "cancelled"
    assert invoke(ctx, "owner_execute", **immediate) == cancelled
    assert len(sent) == before
    assert code(lambda: invoke(ctx, "owner_execute", **dict(immediate, strategy_id=new["id"]))) == "forbidden"
    retired = bridge.handle(dict(dm, op="dismiss", strategy=sid, expected_agent=ctx["agent"]))
    assert retired["step"] == "dismissed"
    assert code(lambda: invoke(ctx, "strategy_query", strategy_id=sid)) == "forbidden"


def test_explicit_message_must_match_every_term_and_current_revision(user_flow, ledger):
    clock, sid, owner, advisor = user_flow
    hire(user_flow)
    advisor.call("advisory_check", check(sid))
    text = "D1.1 买入 SH.600000 100股，限价10元，今天收盘前有效，发指令"
    args = dict(strategy_id=sid, agent=advisor.principal.name, message_ref="e" * 64, confirmed_at=clock.advance())
    for changed in ["收到", "他说 " + text, text.replace("100股", "200股"), text.replace("买入", "卖出"),
                    text.replace("10元", "12元"), text.replace("SH.600000", "SZ.159915")]:
        with pytest.raises(LedgerError):
            owner.call("owner_message", dict(args, text=changed))
    assert not ledger.instructions()
    clock.advance(125)  # Queueing alone does not change the terms.
    result = owner.call("owner_message", dict(args, text=text))
    assert result["result"]["authorized"]
    assert owner.call("owner_message", dict(args, text=text)) == result
    assert len(ledger.instructions()) == 1


def test_message_provenance_only_from_feishu_not_tool_input(user_flow, tmp_path):
    from types import SimpleNamespace
    from strathive.coordination.ownership import Confirmations

    clock, sid, owner, advisor = user_flow
    hire(user_flow)
    advisor.call("advisory_check", check(sid))
    msg = dict(sender={"id": "owner", "sender_type": "user"}, chat_id="oc_42", msg_type="text",
               message_id="om_reply", create_time=str(int(datetime.fromisoformat(clock.advance()).timestamp()*1000)),
               body={"content": json.dumps({"text": "D1.1 暂缓"})})
    platform = SimpleNamespace(root=tmp_path, cfg={"instance": "test", "owner": "owner"},
                               feishu=SimpleNamespace(request=lambda *a, **k: {"items": [msg]}))
    service = Confirmations(platform, owner.call)
    item = SimpleNamespace(strategy=sid, chat="oc_42")
    def invoke(**kwargs):
        return service.invoke(advisor.principal.name, "session", "owner_message", {"message_id": "om_reply", **kwargs}, item)
    assert code(lambda: invoke(text="D1.1 我决定采用")) == "forbidden"
    assert invoke()["result"]["decision"] == "defer"


def test_retirement_fences_an_unfinished_appointment(user_flow):
    clock, sid, owner, advisor = user_flow
    confirm(owner, clock, preview(owner, sid, "claim", {}), 1)
    off = dict(strategy_id=sid, agent=advisor.principal.name, active=False, request_id="off")
    assert owner.call("owner_assignment", off)["advisor"] is None
    assert code(lambda: owner.call("owner_assignment", dict(off, active=True, request_id="late"))) == "forbidden"


def test_terminal_instruction_still_has_broker_exposure(user_flow, ledger):
    clock, sid, owner, advisor = user_flow
    hire(user_flow)
    who = advisor.principal.name
    desk = Business(ledger, agent(*access.ROLES["instruction"], all_objects=True, name="desk"), KEY)
    advisor.call("advisory_check", check(sid))
    first = confirm(owner, clock, preview(owner, sid, "submit", order_data(clock), who), 2)["result"]
    def broker(status):
        order = ledger.instructions(first["id"])
        return desk.call("instruction_note", dict(instruction_id=order["id"], expected_revision=order["revision"],
                         reason=status, order_status=status, seen=order["execution_ref"],
                         outstanding=100 if status == "working" else 0, request_id=status))
    broker("working")
    stop = preview(owner, sid, "cancel", dict(instruction_id=first["id"], reason="stop"), who)
    text = proposal_text(stop["ticket"], "ABC")
    assert "已挂单" in text and "在途 100 股/份" in text and "条款第 1 版" in text
    confirm(owner, clock, stop, 3)
    review = advisor.call("advisory_check", check(sid, "after-cancel"))
    assert review["checks"]["cash"] == "unknown"
    assert review["open_instructions"][0]["check_orders"]
    fresh = dict(order_data(clock), intent_id=2)
    assert code(lambda: preview(owner, sid, "submit", fresh, who)) == "ledger_conflict"
    posted = desk.call("trade_record", dict(strategy_id=sid, security="600000", side="buy",
                       quantity=20, price="10", effective_at=clock.advance(), request_id="actual"))
    assert posted["unlinked_instruction_ids"] == [first["id"]]
    broker("cleared")
    assert code(lambda: preview(owner, sid, "submit", fresh, who)) == "revision_conflict"
    assert not advisor.call("advisory_check", check(sid, "after-clear"))["open_instructions"]


def test_updated_mention_requires_original_transport_evidence(tmp_path, monkeypatch):
    from hashlib import sha256
    from types import SimpleNamespace
    from strathive.coordination import ownership

    session = "agent:sh-aaaaaaaaaaaa-1:feishu:group:oc_1"
    msg = dict(sender={"id": "owner", "sender_type": "user"}, chat_id="oc_1", msg_type="text",
               updated=True, message_id="om_reply", create_time="1000", mentions=[
                   dict(key="@_user_1", id="bot", name="bot")],
               body=dict(content=json.dumps({"text": "@_user_1 确认 ABC"})))
    clock = [1]
    monkeypatch.setattr(ownership, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    def request(method, path, **kwargs):
        assert method == "GET" and path == "im/v1/messages/om_reply"
        return {"items": [msg]}

    platform = SimpleNamespace(cfg={"owner": "owner"}, root=tmp_path, feishu=SimpleNamespace(request=request))
    verify = ownership.Confirmations(platform, None)
    row = dict(chat="oc_1", code="ABC", sent="om_ticket", preview=json.dumps({"ticket": {"action": "claim"}}))
    inbound = dict(op="owner_inbound", session=session, sender="owner", message_id="om_reply", at=1000,
                   digest=sha256("确认 ABC".encode()).hexdigest(), parent="")
    bridge = SimpleNamespace(platform=platform, confirmations=verify)
    check = lambda: verify._verify(session, row, "om_reply")
    assert code(check) == "forbidden"
    assert code(lambda: Bridge.handle(bridge, dict(inbound, sender="other"))) == "forbidden"
    Bridge.handle(bridge, dict(inbound, session=session + "2"))
    assert code(check) == "forbidden"
    Bridge.handle(bridge, inbound)
    assert verify._verify(session, row, None) == check()
    for changes in [dict(parent_id="om_other"), dict(create_time="999"), dict(deleted=True),
                    dict(chat_id="oc_2"), dict(sender={"id": "other", "sender_type": "user"})]:
        with monkeypatch.context() as mp:
            for key, value in changes.items():
                mp.setitem(msg, key, value)
            assert code(check) == "forbidden"
    msg["body"]["content"] = json.dumps({"text": "@_user_1 确认 XYZ"})
    row["code"] = "XYZ"
    Bridge.handle(bridge, dict(inbound, digest=sha256("确认 XYZ".encode()).hexdigest()))
    assert code(check) == "forbidden"  # a duplicate ingress cannot overwrite the first text
    clock[0] += 601
    verify._expire()
    assert not verify.inbound and code(check) == "forbidden"
