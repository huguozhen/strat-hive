"""OpenClaw cron adapter with a fake scheduler, real ledger, and isolated watch outbox."""
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from strathive.coordination import advisor_reviews as plans
from strathive.coordination.service import Bridge
from strathive.coordination.watch import Watch
from strathive.remote import access
from strathive.remote.business import Business
from strathive.remote.instruction_inbox import NotSent
from test_advisor_hosting import claim, hire
from test_hosting import host
from test_ledger import ledger
from test_remote import KEY, code
from test_strategy_management import setup_strategy


@pytest.fixture
def scheduled(host, ledger, monkeypatch):
    clock, _, sid = setup_strategy(ledger)
    claim(ledger, sid)
    advisor = hire(host, sid)["agent"]
    p = host.platform
    p.cfg["owner"] = p.feishu.owner
    sent, jobs = [], {}
    watch = Watch(host, lambda *arg: sent.append(arg) or "receipt", lambda: clock().timestamp())
    watch.recover()
    bridge = SimpleNamespace(host=host, platform=p, watch=watch, url="mock")
    principal = access.authenticate(access.load(), p.token_file(advisor).read_text().strip())
    business = Business(ledger, principal, KEY)

    def cli(command, op, *args):
        assert command == "cron"
        field = lambda key: args[args.index(key)+1]
        if op == "list":
            assert field("--agent") == advisor and "--all" in args
            return dict(jobs=list(jobs.values()))
        if op == "add":
            assert field("--agent") == advisor and field("--session") == "isolated" and "--no-deliver" in args
            name = field("--name")
            assert name not in jobs
            jobs[name] = dict(name=name, id=name, enabled=True, description=field("--description"),
                              agentId=advisor, payload=field("--message"), args=args)
            return jobs[name]
        assert op in ("enable", "disable")
        jobs[args[0]]["enabled"] = op == "enable"
        return jobs[args[0]]

    monkeypatch.setattr(p, "cli", cli)
    monkeypatch.setattr("strathive.coordination.service.mcp_client", lambda *_: business.call)
    monkeypatch.setattr(ledger.data, "calendar", lambda _: [])
    original = plans.invoke
    monkeypatch.setattr(plans, "invoke", lambda *args: original(*args, clock=clock))

    def run(op, trusted=False, **kwargs):
        return Bridge.handle(bridge, dict(op="call", tool=plans.TOOL, agent=advisor, args=dict(op=op, **kwargs),
                                          session=host.route(sid) if trusted else f"agent:{advisor}:cron:test",
                                          sender=p.cfg["owner"] if trusted else None))

    return SimpleNamespace(run=run, sid=sid, clock=clock, watch=watch, jobs=jobs, sent=sent)


def test_weekly_appointment_retries_receipt_and_disable(scheduled, ledger):
    s = scheduled
    options = dict(name="weekly", period="weekly", day=1, at="10:00", topic="risks")
    assert code(lambda: s.run("add", **options)) == "forbidden"
    plan = s.run("add", True, **options)
    assert s.run("add", True, **options) == plan
    assert len(s.jobs) == 1 and s.run("list") == [plan]
    assert "0 10 * * 1" in next(iter(s.jobs.values()))["args"]
    assert code(lambda: s.run("due", name="weekly")) == "ledger_conflict"
    s.run("pause", True, name="weekly")
    s.clock.advance(1800)
    assert code(lambda: s.run("due", name="weekly")) == "forbidden"
    assert code(lambda: s.run("resume", name="weekly")) == "forbidden"
    s.run("resume", True, name="weekly")
    raw = s.run("due", name="weekly")
    old = dict(name="weekly", conclusion="summary", signature=raw["signature"], as_of=raw["as_of"])
    ledger.record_trade(s.sid, "600000", "buy", 100, "10", s.clock.at)
    assert code(lambda: s.run("finish", **old)) == "revision_conflict"
    current = s.run("due", name="weekly")
    assert current["totals"]["fills"] == 1
    fields = dict(old, signature=current["signature"])
    saved = s.run("finish", **fields)
    assert saved["delivery"]["state"] == "queued" and len(ledger.reviews(s.sid)) == 1
    assert s.run("finish", **fields) == saved
    assert s.watch.process("notify") and not s.watch.process("notify")
    assert "summary" in s.sent[0][1] and "实成 1 笔" in s.sent[0][1]
    receipt = s.run("receipt", review_id=saved["review_id"])
    assert receipt["delivery"]["state"] == "sent"
    assert s.run("finish", **fields)["delivery"]["state"] == "sent"
    assert not s.watch.process("notify")
    assert len(s.sent) == 1 and len(ledger.reviews(s.sid)) == 1


def test_once_failure_and_retry_only_failed_delivery(scheduled, ledger):
    s = scheduled
    s.run("add", True, name="once", period="once", at="2026-11-02T09:31:00+08:00", topic="cash")
    s.clock.advance(61)
    due = s.run("due", name="once")
    report = s.run("finish", name="once", conclusion="known facts", signature=due["signature"], as_of=due["as_of"])
    sender = s.watch.sender

    def failed(*args):
        raise NotSent()

    s.watch.sender = failed
    assert s.watch.process("notify")
    s.watch.sender = sender
    rid = report["review_id"]
    assert s.run("receipt", review_id=rid)["delivery"]["state"] == "failed"
    assert code(lambda: s.run("retry", review_id=rid)) == "forbidden"
    s.run("retry", True, review_id=rid)
    assert s.watch.process("notify")
    assert len(s.sent) == 1 and len(ledger.reviews(s.sid)) == 1
    assert s.run("receipt", review_id=rid)["delivery"]["attempts"] == 2


def test_daily_silent_when_no_activity(scheduled, ledger):
    s = scheduled
    s.run("add", True, period="daily", at="16:00", delivery="changes", name="daily")
    s.clock.advance(7 * 3600)
    due = s.run("due", name="daily")
    report = s.run("finish", name="daily", signature=due["signature"], as_of=due["as_of"], conclusion="nothing new")
    assert report["delivery"]["state"] == "silent"
    assert len(ledger.reviews(s.sid)) == 1 and not s.watch.process("notify")


def test_month_boundary_and_daily_validation():
    plan, cli = plans._plan(dict(period="monthly", day=1, at="09:30"))
    assert "30 9 1 * *" in cli
    start, end = plans.window(plan, datetime.fromisoformat("2027-01-01T01:31:00Z"))
    assert end.isoformat() == "2027-01-01T09:30:00+08:00"
    assert start - timedelta(microseconds=1) == datetime.fromisoformat("2026-12-01T09:30:00+08:00")
    assert code(lambda: plans._plan(dict(period="monthly", day=31, at="09:30"))) == "invalid_input"
    assert code(lambda: plans._plan(dict(period="daily", at="24:00"))) == "invalid_input"
