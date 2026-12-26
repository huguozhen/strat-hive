"""OpenClaw cron adapter with a fake scheduler, real ledger, and isolated watch outbox."""
from datetime import datetime, timedelta
import json
from types import SimpleNamespace

import pytest

from strathive.application.assessment import PerformanceStage
from strathive.coordination import advisor_reviews as plans
from strathive.coordination.service import Bridge
from strathive.coordination.watch import Watch
from strathive.remote import access
from strathive.remote.business import Business
from strathive.remote.instruction_inbox import NotSent
from test_advisor_hosting import claim, hire
from test_hosting import host
from test_ledger import ledger
from test_remote import KEY, agent, code
from test_strategy_management import setup_strategy


@pytest.fixture
def scheduled(host, ledger, monkeypatch):
    clock, aid, sid = setup_strategy(ledger)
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

    return SimpleNamespace(run=run, aid=aid, sid=sid, clock=clock, watch=watch, jobs=jobs, sent=sent)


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
    brief = current["period_result"]
    assert "advisory" not in brief and "daily" not in brief["assets"]
    assert "assessment" not in brief and brief["window"]["as_of"] == current["as_of"]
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


def scheduled_fields(s, delivery="notify"):
    s.run("add", True, name="risk", period="daily", at="10:00", delivery=delivery)
    s.clock.advance(1801)
    due = s.run("due", name="risk")
    return dict(name="risk", signature=due["signature"], as_of=due["as_of"], conclusion="review")


def test_replayed_finish_cannot_recover_interrupted_enqueue(scheduled, ledger, monkeypatch):
    s = scheduled
    fields = scheduled_fields(s)
    with monkeypatch.context() as m:
        def crash(*args):
            raise RuntimeError("interrupted")
        m.setattr(s.watch, "report", crash)
        with pytest.raises(RuntimeError, match="interrupted"):
            s.run("finish", **fields)
    saved, = ledger.reviews(s.sid)
    original = s.run("finish", **fields)
    assert original["review_id"] == saved["id"]
    assert original["delivery"]["state"] == "not_enqueued"
    assert s.run("finish", True, **fields) == original
    assert not s.watch.process("notify") and not s.sent
    assert code(lambda: s.run("retry", review_id=saved["id"])) == "forbidden"
    s.run("retry", True, review_id=saved["id"])
    assert s.watch.process("notify") and len(s.sent) == 1
    assert s.run("finish", **fields)["delivery"]["state"] == "sent"
    assert code(lambda: s.run("retry", True, review_id=saved["id"])) == "ledger_conflict"
    assert not s.watch.process("notify")


def test_waiting_for_verification_does_not_spend_request(scheduled, ledger):
    s = scheduled
    call = s.watch.host.call
    issue = call("issue_record", dict(strategy_id=s.sid, occurred_at=s.clock.at, source="broker",
                 kind="entitlement", reference="pending", evidence="receipt", reason="verify", request_id="pending"))
    fields = scheduled_fields(s)
    assert s.run("due", name="risk")["period_result"]["blocked"]
    assert code(lambda: s.run("finish", **fields)) == "revision_conflict"
    assert not ledger.reviews(s.sid) and not s.watch.process("notify")
    call("issue_resolve", dict(account_id=s.aid, issue_id=issue["id"], outcome="withdrawn",
                               evidence="receipt cancelled", request_id="resolved"))
    clear = s.run("due", name="risk")
    assert not clear["period_result"]["blocked"] and clear["signature"] != fields["signature"]
    saved = s.run("finish", **dict(fields, signature=clear["signature"]))
    assert saved["delivery"]["state"] == "queued" and len(ledger.reviews(s.sid)) == 1
    assert s.watch.process("notify") and len(s.sent) == 1


def test_changes_includes_standalone_decline(scheduled, ledger):
    from test_owner_decisions import preview, confirm

    s = scheduled
    owner = Business(ledger, agent("owner_bridge", name="test-owner", all_objects=True), KEY)
    data = dict(decision=dict(symbol="SZ.159915", action="decline", reason="risk"))
    confirm(owner, s.clock, preview(owner, s.sid, "decision", data), 123)
    fields = scheduled_fields(s, "changes")
    report = s.run("finish", **fields)
    assert report["delivery"]["state"] == "queued"
    assert s.watch.process("notify") and len(s.sent) == 1
    message = s.sent[0][1]
    assert "首次决定 1 次" in message and "放弃 1 次" in message and "实成 0 笔" in message


@pytest.mark.parametrize("changed", [False, True])
def test_old_queue_must_be_reconfirmed_before_delivery(scheduled, ledger, changed):
    s = scheduled
    s.run("add", True, name="weekly", period="weekly", day=1, at="10:00")
    s.clock.advance(1801)
    name = s.watch.host.registry.name(s.sid)
    advisor = Business(ledger, agent(*access.ROLES["advisor"], name=name, strategies=[s.sid]), KEY)
    end = "2026-11-02T10:00:00+08:00"
    old = advisor.call("advisory_review_save", dict(strategy_id=s.sid, period="weekly", request_id="pre-upgrade",
                    start="2026-10-26T10:00:00.000001+08:00", as_of=end, offline=True,
                    content=dict(scheduled_by=name, schedule="weekly", conclusion="OK",
                                 next_action="", needs_attention=False)))
    rid = old["id"]
    s.watch.report(s.sid, name, str(rid), end, "2026-11-02T22:00:00+08:00", "legacy")
    s.watch.recover()
    assert s.run("pending")[0]["state"] == "queued"
    assert s.watch.process("notify") and not s.sent
    held, = s.run("pending")
    assert held["review_id"] == rid and held["state"] == "awaiting_confirmation"
    assert code(lambda: s.run("retry", review_id=rid)) == "forbidden"
    s.run("retry", True, review_id=rid)
    s.watch.recover()
    if changed:
        # Same schedule name, same period, different subscription after approval.
        job, = s.jobs.values()
        job["description"] = job["description"].replace('"topic": ""', '"topic": "new"')
    assert s.watch.process("notify")
    assert len(s.sent) == (0 if changed else 1)
    assert not s.run("pending")
    final = s.run("receipt", review_id=rid)["delivery"]
    assert final["state"] == ("suppressed" if changed else "sent")
    assert code(lambda: s.run("retry", True, review_id=rid)) == "ledger_conflict"
    assert not s.watch.process("notify")


@pytest.mark.parametrize("phase", ["preflight", "delivery_disabled", "sender"])
def test_only_definite_preflight_failure_is_recoverable(scheduled, ledger, monkeypatch, phase):
    s = scheduled
    report = s.run("finish", **scheduled_fields(s))
    rid = report["review_id"]
    original = s.watch.host.call

    def unavailable(*args):
        raise TimeoutError("fixture")

    def unstable(tool, args):
        if tool == "review_query":
            unavailable()
        return original(tool, args)

    with monkeypatch.context() as m:
        if phase == "sender":
            m.setattr(s.watch, "sender", unavailable)
        elif phase == "delivery_disabled":
            m.setattr(ledger, "performance_stage", PerformanceStage.REVIEW)
        else:
            m.setattr(s.watch.host, "call", unstable)
        assert s.watch.process("notify")
        if phase == "delivery_disabled":
            assert code(lambda: s.run("retry", True, review_id=rid)) == "forbidden"
    status = s.run("receipt", review_id=rid)["delivery"]
    assert not s.sent and not s.watch.process("notify")
    if phase == "sender":
        assert status["state"] == "unknown"
        assert code(lambda: s.run("retry", True, review_id=rid)) == "ledger_conflict"
        return
    assert status["state"] == "failed"
    assert status["error"] == ("review_unverified" if phase == "preflight" else "delivery_disabled")
    assert code(lambda: s.run("retry", review_id=rid)) == "forbidden"
    s.run("retry", True, review_id=rid)
    assert s.watch.process("notify") and len(s.sent) == 1


def test_review_only_allows_silent_schedule(scheduled, ledger):
    ledger.performance_stage = PerformanceStage.REVIEW
    s = scheduled
    result = s.run("finish", **scheduled_fields(s, "silent"))
    assert result["delivery"]["state"] == "silent"
    assert not s.watch.process("notify")


def test_route_changed_during_report_check_prevents_delivery(scheduled, ledger, monkeypatch):
    s = scheduled
    report = s.run("finish", **scheduled_fields(s))
    call = s.watch.host.call

    def changed(tool, args):
        result = call(tool, args)
        if tool == "review_query":
            path = s.watch.platform.config_path
            config = json.loads(path.read_text())
            agent_name = s.watch.host.registry.name(s.sid)
            config["bindings"] = [b for b in config["bindings"] if b.get("agentId") != agent_name]
            path.write_text(json.dumps(config))
        return result

    monkeypatch.setattr(s.watch.host, "call", changed)
    assert s.watch.process("notify") and not s.sent
    receipt = s.run("receipt", review_id=report["review_id"])
    assert receipt["delivery"]["error"] == "route_changed"
