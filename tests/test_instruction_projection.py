"""Real SQLite, signed notifications and desk tools. Only Feishu is simulated."""
import json
import pytest

from strathive.coordination.card_flow import CardFlow
from strathive.core.rules import LedgerError
from strathive.remote import access
from strathive.remote.business import Business
from test_cards import Endpoint, flow, intent
from test_desk import desk, ledger
from test_notify import TERMS, submit
from test_remote import agent, KEY


def revise(ledger, desk, ident, **terms):
    item = ledger.instructions(ident)
    desk.clock.advance()
    return ledger.change_instruction(ident, "revise", expected_revision=item["revision"],
        terms=dict(item["revision_record"]["terms"], **terms), reason="收紧上限")


def fill(desk, ident, n, op="fill", **extra):
    result = desk.service.execute(op, "trade_record", dict(instruction_id=ident, quantity=n, price="3.40", **extra))
    assert result["status"] == "recorded", result
    return result


def feedback(desk, ident, action, op="feedback", **extra):
    return desk.service.execute(op, "instruction_feedback", dict(instruction_id=ident, action=action, **extra))


def test_rapid_revisions_one_message_restart_and_replay(flow, desk, ledger):
    c, i = flow
    for n in range(20):
        revise(ledger, desk, i, quantity_max=1900-n)
    desk.worker.run_once()
    desk.worker.run_once()
    assert len(desk.sent) == 2 and "第 21 版" in str(desk.sent[-1])
    c = CardFlow(desk.service, c.feishu)
    ledger.change_instruction(i, "cancel")
    desk.worker.run_once()
    assert len(desk.sent) == 2 and "已撤回" in str(desk.sent[-1])
    assert "button" not in str(desk.sent[-1])
    assert c.store.resolve("om2") == (1, i, 21)
    with c.store.db() as db:
        assert db.execute("SELECT count(*) FROM card_event WHERE ident=?", (i,)).fetchone()[0] == 22


def test_pause_resume_and_time_without_new_event(flow, desk, ledger):
    c, i = flow
    desk.clock.advance()
    ledger.transition(1, "paused")
    desk.worker.run_once()
    assert not ledger.instructions(i)["authorized"]
    assert "button" not in str(desk.sent[-1]) and "暂勿执行" in str(desk.sent[-1])
    desk.clock.advance()
    ledger.transition(1, "active")
    desk.worker.run_once()
    assert "先核旧委托" in str(desk.sent[-1])
    desk.clock.time = desk.clock.time.replace(hour=15)
    assert i in c.store.due()
    c.process(i)
    assert "已过期" in str(desk.sent[-1]) and "button" not in str(desk.sent[-1])


def test_order_outstanding_and_cancel_then_late_fill(flow, desk, ledger):
    c, i = flow
    desk.clock.advance()
    fill(desk, i, 400)
    current = lambda: ledger.instructions(i)
    first = current()["execution_ref"]
    report = dict(outstanding=600, seen=first)
    sent = feedback(desk, i, "working", **report)
    assert sent["status"] == "recorded"
    assert feedback(desk, i, "working", **report) == sent
    assert current()["new_quantity_max"] == 1000
    before = desk.clock.advance()
    v = revise(ledger, desk, i, quantity_min=700, quantity_max=700)
    desk.worker.run_once()
    assert v["remaining_quantity"] == 300 and v["new_quantity_max"] is None and v["check_orders"]
    assert "上限 2000 → 700" in str(desk.sent[-1]) and "未成交 600" in str(desk.sent[-1])
    assert feedback(desk, i, "cleared", "old", seen=first)["error"] == "revision_conflict"
    assert feedback(desk, i, "cancelling", "wait", seen=v["execution_ref"], outstanding=600)["status"] == "recorded"
    desk.clock.advance()
    ledger.change_instruction(i, "cancel")
    desk.worker.run_once()
    desk.clock.advance()
    fill(desk, i, 200, "before", effective_at=before)
    fill(desk, i, 100, "after")
    v = current()
    assert v["status"] == "cancelled" and v["filled_quantity"] == 700 and v["new_quantity_max"] == 0
    assert not v["fills"][1]["deviations"] and "execution_outside_authorization" in v["fills"][2]["deviations"]
    assert v["fills"][1]["instruction_revision_id"] == v["revisions"][0]["id"]
    assert "授权外成交" in str(desk.sent[-1]) and "button" not in str(desk.sent[-1])
    feedback(desk, i, "cleared", "done", seen=v["execution_ref"])
    assert current()["broker"]["status"] == "cleared" and current()["status"] == "cancelled"


def test_stop_finish_and_inferred_fill_bind_seen_state(flow, desk, ledger):
    _, i = flow
    seen = ledger.instructions(i)["execution_ref"]
    assert seen in intent(desk.sent[-1], 1)
    v = revise(ledger, desk, i, quantity_max=1500)
    for n, args in enumerate([{}, {"seen": seen}]):
        assert feedback(desk, i, "stop", str(n), **args)["error"] == "revision_conflict"
    fields = dict(instruction_id=i, quantity=100, price="3.4", seen=seen, finish_reason="stop")
    assert desk.service.execute("stale", "trade_record", fields)["error"] == "revision_conflict"
    assert not ledger.trades()
    assert feedback(desk, i, "cleared", seen=v["execution_ref"])["status"] == "recorded"
    info = ledger.instructions(i)
    assert info["new_quantity_max"] == 1500
    fields = dict(instruction_id=i, use_remaining=True, price="3.40", seen=info["execution_ref"])
    assert desk.service.execute("all", "trade_record", fields)["status"] == "recorded"
    assert ledger.instructions(i)["status"] == "completed"
    assert len(ledger.trades()) == 1


def test_remote_rechecks_after_read_and_shares_summary(flow, desk, ledger):
    _, i = flow
    current = ledger.instructions(i)
    desk.clock.advance()
    ledger.transition(1, "paused")
    with pytest.raises(LedgerError) as err:
        desk.call("instruction_transition", dict(instruction_id=i, action="reject", reason="stop",
                  expected_revision=current["revision"], request_id="race", seen=current["execution_ref"]))
    assert err.value.code == "revision_conflict"
    authorized = Business(ledger, agent(*access.ROLES["strategy"], strategies=[1]), KEY)
    with pytest.raises(LedgerError) as err:
        authorized.call("instruction_note", dict(instruction_id=i, expected_revision=1, seen=current["execution_ref"],
                        request_id="fake", reason="test", order_status="cleared"))
    assert err.value.code == "forbidden"
    outsider = Business(ledger, agent(*access.ROLES["strategy"], strategies=[2]), KEY)
    shared = outsider.call("instruction_query", dict(today_unfinished=True))
    result = authorized.call("instruction_query", dict(today_unfinished=True))
    assert shared == result
    assert result["count"] == 2 and not any(v["authorized"] for v in result["instructions"])


def test_daily_summary_cross_day_partial_and_future(flow, desk, ledger):
    _, i = flow
    revise(ledger, desk, i, valid_until="2026-11-03T15:00:00+08:00")
    fill(desk, i, 100)
    for day in ("03", "04"):
        ledger.submit_instruction(1, "159915", "buy", dict(TERMS,
            valid_from=f"2026-11-{day}T12:00:00+08:00",valid_until=f"2026-11-{day}T15:00:00+08:00"))
    desk.clock.advance(86400)
    summary = desk.service.execute(None, "instruction_query", {"today_unfinished": True})
    assert summary["date"] == "2026-11-03" and summary["count"] == 2
    assert {v["status"] for v in summary["instructions"]} == {"executing", "pending"}
    assert sum(v["authorized"] for v in summary["instructions"]) == 1
    desk.clock.advance(6*3600)
    assert desk.call("instruction_query", {"today_unfinished": True})["count"] == 0


def test_failed_patch_restart_and_lagging_webhook(flow, desk, ledger):
    c, i = flow
    c.feishu.fail = True
    revise(ledger, desk, i, quantity_max=1500)
    fill(desk, i, 1500)
    desk.worker.run_once()
    assert c.store.get(i)["failures"]
    c = CardFlow(desk.service, Endpoint(desk.sent))
    desk.clock.advance(90)
    assert i in c.store.due()
    c.process(i)
    assert len(desk.sent) == 2 and "已完成" in str(desk.sent[-1])
    assert not c.store.get(i)["error"] and len(ledger.trades()) == 1


def test_event_feed_catches_writes_from_elsewhere(flow, desk, ledger):
    c, i = flow
    c.store.poll()
    trade = ledger.record_trade(1, "159915", "buy", 2000, "3.40", desk.clock.advance(), instruction_id=i)
    c.store.poll()
    assert i in c.store.due()
    c.process(i)
    assert "已完成" in str(desk.sent[-1])
    ledger.delete_trade(trade["id"], reason="作废")
    c.store.poll()
    assert i in c.store.due()
    c.process(i)
    assert "待复核" in str(desk.sent[-1]) and "button" not in str(desk.sent[-1])


def test_migrate_known_cards_only_and_preserve_old_quotes(desk, ledger):
    i = desk.plan["id"]
    c = CardFlow(desk.service, Endpoint(desk.sent))
    with c.store.db() as db:
        db.execute("delete from main_card")
        for n in range(2,5):
            desk.sent.append({})
            db.execute("INSERT INTO delivery VALUES (?,?,?,?,?,?,?,?)", ("one",str(n),"d","chat",f"om{n}",1,i,1))
            db.execute("INSERT INTO instruction_view VALUES (?,?,?)", (desk.service.scope,f"om{n}",
                       json.dumps({"revision":1, "terms":TERMS})))
    ledger.change_instruction(i,"cancel")
    c = CardFlow(desk.service, Endpoint(desk.sent))
    c.process(i)
    assert "已撤回" in str(desk.sent[-1])
    assert all("已失效" in str(x) for x in desk.sent[1:3])
    assert c.inbox.resolve(chat="chat",sender="owner",parent_id="om2").instruction_id == i
    assert c.inbox.resolve(chat="chat",sender="other",parent_id="om2") is None
    again = CardFlow(desk.service, Endpoint(desk.sent))
    assert again.store.due() == [] and len(desk.sent) == 4


def test_unknown_first_post_never_blindly_repeats(desk, ledger):
    c = CardFlow(desk.service, Endpoint(desk.sent))
    def lost(chat, card, key):
        desk.sent.append(card)
        raise OSError("lost reply")
    c.inbox.send = lost
    i = submit(ledger, desk.clock, 1)["id"]
    desk.worker.run_once()
    assert c.store.get(i)["state"] == "unknown"
    desk.clock.advance(4000)
    c = CardFlow(desk.service, Endpoint(desk.sent))
    c.refresh(i)
    assert len(desk.sent) == 2 and i not in c.store.due()


def test_zero_cap_and_moved_trade_time(flow, desk, ledger):
    _, i = flow
    desk.clock.advance()
    r = fill(desk, i, 200)
    for n in (100, 200):
        with pytest.raises(LedgerError):
            revise(ledger, desk, i, quantity_min=n, quantity_max=n)
    v = revise(ledger, desk, i, price_max="3.00")
    t = desk.clock.advance()
    result = desk.service.execute("correct", "trade_correct", {"trade_id":r["trade_id"],"changes":{"effective_at":t}})
    assert result["status"] == "corrected"
    f = ledger.instructions(i)["fills"][0]
    assert f["instruction_revision_id"] == v["revision_record"]["id"]
    assert "price_above_maximum" in f["deviations"]


def test_before_submission_and_new_deadline(flow, desk, ledger):
    _, i = flow
    old = desk.clock.at
    desk.clock.advance(5)
    j = ledger.submit_instruction(1,"159915","buy",dict(TERMS,valid_from=old))
    fill(desk,j["id"],100,effective_at=old)
    assert "execution_outside_authorization" in ledger.instructions(j["id"])["fills"][0]["deviations"]
    desk.clock.time=desk.clock.time.replace(hour=14,minute=31)
    ledger.instruction_deadlines()
    revise(ledger, desk, i, valid_until="2026-11-02T16:00:00+08:00")
    desk.clock.time=desk.clock.time.replace(hour=15,minute=31)
    ledger.instruction_deadlines()
    assert sum(e["instruction_id"] == i for e in ledger.events(after=0,names=["instruction.expiring"])["events"]) == 2


def test_inflight_patch_cannot_drop_newer_cancel(desk, ledger):
    c = CardFlow(desk.service, Endpoint(desk.sent), background=True)
    i = submit(ledger, desk.clock, 1)["id"]
    desk.worker.run_once()
    c.process(i)
    revise(ledger, desk, i, quantity_max=1200)
    desk.worker.run_once()
    original = c.feishu.request
    def race(*args, **kw):
        original(*args, **kw)
        ledger.change_instruction(i, "cancel", reason="stop")
        desk.worker.run_once()
    c.feishu.request = race
    c.process(i)
    assert i in c.store.due()
    c.feishu.request = original
    c.process(i)
    assert "已撤回" in str(desk.sent[1]) and "button" not in str(desk.sent[1])
    assert sum(isinstance(m, dict) for m in desk.sent) == 1
    assert i not in c.store.due()


def test_patch_failure_isolated_stop_alert_coalesces_and_recovers(desk, ledger):
    c = CardFlow(desk.service, Endpoint(desk.sent), background=True)
    ids = [submit(ledger, desk.clock, 1)["id"] for _ in range(2)]
    desk.worker.run_once()
    for i in ids:
        c.process(i)
        ledger.change_instruction(i, "cancel")
    desk.worker.run_once()
    c.feishu.fail = True
    c.process(ids[0])
    c.process(ids[0])
    assert c.store.get(ids[0])["failures"] == 2
    assert len(desk.sent) == 4
    c.feishu.fail = False
    c.process(ids[1])
    c.process(ids[0])
    assert len(desk.sent) == 5
    assert all("已撤回" in str(m) for m in desk.sent[1:3])
    from strathive.coordination.projection import health
    import shutil
    path = c.inbox.path
    shutil.copyfile(path, path.parent / "desk.db")
    ok, stats = health(path.parent)
    assert ok and stats["ready"] == 2 and stats["legacy"] == 1


def test_unconfirmed_legacy_delivery_is_never_recreated(desk, ledger):
    with desk.service.db() as db:
        db.execute("UPDATE delivery SET message=NULL")
    c = CardFlow(desk.service, Endpoint(desk.sent))
    i = desk.plan["id"]
    revise(ledger, desk, i, quantity_max=1900)
    desk.worker.run_once()
    assert c.store.get(i)["state"] == "unknown" and len(desk.sent) == 1


def test_relink_refreshes_both_and_does_not_reopen_completed(flow, desk, ledger):
    _, i = flow
    j = submit(ledger, desk.clock, 1)["id"]
    desk.worker.run_once()
    r = fill(desk, i, 2000)
    result = desk.service.execute("correct", "trade_correct", dict(trade_id=r["trade_id"],changes={"instruction_id":j}))
    assert result["status"] == "corrected"
    assert "待复核" in str(desk.sent[1]) and "已完成" in str(desk.sent[2])
    assert len(desk.sent)==3


def test_quoted_header_contains_current_ref_and_repaints_once(flow, desk, ledger):
    c, ident = flow
    ref = ledger.instructions(ident)["execution_ref"]
    assert ref in desk.sent[-1]["header"]["subtitle"]["content"]
    with c.store.db() as db:
        data = json.loads(c.store.get(ident)["data"])
        data.pop("layout")
        db.execute("UPDATE main_card SET due=NULL,data=? WHERE ident=?", (json.dumps(data), ident))
    c = CardFlow(desk.service, c.feishu)
    assert c.store.due() == [ident]
    c.process(ident)
    assert CardFlow(desk.service, c.feishu).store.due() == []
    assert len(desk.sent) == 2
    fill(desk, ident, 200)
    subtitle = desk.sent[-1]["header"]["subtitle"]["content"]
    assert ledger.instructions(ident)["execution_ref"] in subtitle and ref not in subtitle
