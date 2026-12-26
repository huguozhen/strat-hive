"""Cross-component acceptance examples. All prices and clock advances are local."""
from datetime import datetime

import pytest

from strathive.application import close_job
from strathive.remote.access import ROLES
from strathive.remote.business import Business
from test_advisor_reviews import scheduled
from test_hosting import host
from test_ledger import ledger
from test_remote import KEY, agent, code
from test_strategy_management import setup_strategy

D1, D2, D3 = days = ["2026-11-02", "2026-11-03", "2026-11-04"]
SYMBOL = "SZ.159915"


@pytest.fixture
def weekly(ledger, monkeypatch):
    clock, aid, sid = setup_strategy(ledger)
    calls = Business(ledger, agent(*ROLES["assistant"], name="steward", all_objects=True), KEY).call
    monkeypatch.setattr(ledger.data, "calendar", lambda _: ["2026-10-30", *days, "2026-11-05", "2026-11-06"])
    def quote(symbols, day):
        prices = {D1: "10.50", D2: "12.00", D3: "10.80"}
        return dict(prices={s: dict(symbol=s, price=prices[day], session_date=day, currency="CNY",
                                   adjustment="none", kind="close", provider="fixture",
                                   retrieved_at=clock.at, as_of=day+"T15:00:00+08:00") for s in symbols})
    monkeypatch.setattr(ledger.data, "close_prices", quote)
    def run(name, **args):
        return calls(name, dict(strategy_id=sid, **args))

    def advance(instant):
        clock.time = datetime.fromisoformat(instant + "+08:00")

    return clock, aid, sid, run, advance


def save(run, result, key, **fields):
    return run("review_save", request_id=key, window=result["window"],
               expected_signature=result["signature"], **fields)


def test_three_days_corrections_privacy_and_fixed_report(weekly, ledger, monkeypatch):
    clock, aid, sid, run, advance = weekly
    ledger.record_trade(sid, SYMBOL, "buy", 200, "10", clock.advance())
    advance(D3 + "T10:00:00")
    ledger.record_trade(sid, SYMBOL, "sell", 100, "11.10", clock.advance())
    trade = ledger.record_trade(sid, SYMBOL, "sell", 100, "10.90", clock.advance())
    ledger.record_trade(sid, SYMBOL, "buy", 100, "10.50", clock.advance())
    advance(D3 + "T15:05:00")
    close_job.run(ledger, aid, D1, D3)
    monkeypatch.setattr(ledger.data, "references", lambda: pytest.fail("archive read used catalog"))
    result = run("performance_period", start_date=D3, end_date=D3)
    assets = result["assets"]
    assert assets["period"]["profit"] == "-185.00"
    assert assets["since_start"]["profit"] == "210.00"
    assert [c["period_profit"] for c in assets["positions"][0]["cycles"]] == ["-210.00", "25.00"]
    assert result["execution"]["trade_count"] == 3
    content = dict(conclusion="private conclusion", followups=[dict(id="receipt", question="verify",
                                                                   owner="desk", condition="next week")])
    first = save(run, result, "save", content=content)
    assert save(run, result, "save", content=content) == first
    public = Business(ledger, agent("strategy_read", accounts=[aid]), KEY).call
    assert "private conclusion" not in str(public("review_query", dict(strategy_id=sid, review_id=first["id"])))
    assert "research" not in public("performance_period", dict(strategy_id=sid, start_date=D3, end_date=D3))
    assert code(lambda: public("decision_query", dict(strategy_id=sid))) == "forbidden"
    advance("2026-11-05T09:45:00")
    ledger.add_activity(sid, "no_signal", source="manager", summary="unrelated")
    assert not run("review_query", review_id=first["id"])["stale"]
    following = run("performance_period", start="2026-11-05T08:00:00", as_of=clock.at)
    assert following["outstanding"][0]["id"] == "receipt"
    save(run, following, "follow", content=dict(followups=[dict(id="receipt", state="done", result="fixed", evidence="R")]))
    later = run("performance_period", start=clock.advance(), as_of=clock.advance())
    assert not later["outstanding"]
    monkeypatch.setattr(ledger.data, "references", lambda: [])
    ledger.edit_trade(trade["id"], dict(quantity=90), correction_reason="changed receipt")
    assert run("review_query", review_id=first["id"])["stale"]
    assert code(lambda: save(run, result, "outdated", previous_id=first["id"],
                             content=dict(correction_reason="late"))) == "revision_conflict"


def test_mandates_benchmark_and_outcome(weekly, ledger):
    clock, aid, sid, run, advance = weekly
    spec = dict(market="SH", code="SH.000300", kind="price", source="paper", currency="CNY", calendar="CN")
    policy = run("assessment_record", terms=dict(min_return="0.01", max_drawdown="0.05", min_excess_pp="0",
                 benchmark=spec),
                 expected_revision=0, request_id="set", confirmation="user request")
    assert code(lambda: run("assessment_record", terms={}, expected_revision=0, request_id="set2",
                            confirmation="amendment")) == "revision_conflict"
    run("tenure_record", role="manager", subject="manager A", scope="assets", confirmation="agreement",
        expected_revision=0, request_id="tenure")
    ledger.record_trade(sid, SYMBOL, "buy", 200, "10", clock.advance())
    run("service_record", task="review", due_at=D2+"T10:00:00", subject="A", evidence="schedule",
        expected_revision=0, state="expected", request_id="schedule")
    advance(D2+"T15:01:00")
    run("service_record", task="review", due_at=D2+"T10:00:00", subject="A", evidence="run with no changes",
        expected_revision=1, state="silent", request_id="checked")
    close_job.run(ledger, aid, D1, D2)
    def read():
        return run("performance_period", start_date=D2, end_date=D2)
    assert read()["assessment"]["checks"]["min_excess_pp"]["status"] == "unknown"
    for day, point in [(D1, "1000"), (D2, "1010")]:
        run("benchmark_record", session=day, point=point, assessment_id=policy["id"], source="paper",
            reason="official", expected_revision=0, request_id="point"+day)
    result = read()
    facts = result["assessment"]
    assert facts["evaluated_manager"] == "manager A"
    assert facts["checks"]["min_excess_pp"]["status"] == "met"
    assert "weighted_score" not in facts and facts["service"]["met"] == 1
    assert facts["checks"]["min_return"]["status"] == facts["checks"]["max_drawdown"]["status"] == "met"
    old = save(run, result, "old")
    run("benchmark_record", session=D2, point="1040", assessment_id=policy["id"], source="paper",
        reason="corrected release", expected_revision=1, request_id="point-corrected")
    assert run("review_query", review_id=old["id"])["changed_sections"] == ["assessment"]
    assert read()["assessment"]["checks"]["min_excess_pp"]["status"] == "missed"
    new = save(run, read(), "new", previous_id=old["id"], content=dict(correction_reason="new point"))
    assert run("review_query", review_id=old["id"], compare_id=new["id"])["changed_sections"] == ["assessment"]
    advance(D3+"T10:00:00")
    run("tenure_record", role="manager", subject="manager B", scope="assets", confirmation="new",
        expected_revision=1, request_id="tenure2")
    assert not run("review_query", review_id=new["id"])["stale"]
    advance(D3+"T15:01:00")
    close_job.run(ledger, aid, D3, D3)
    whole = run("performance_period", start_date=D2, end_date=D3)
    assert whole["assessment"]["evaluated_manager"] is None
    assert whole["assets"]["period"]["drawdown"]["maximum"].startswith("-0.02")


def test_two_topics_and_save_before_enqueue_recovery(scheduled, ledger, monkeypatch):
    s = scheduled
    for name in ("risks", "cost"):
        s.run("add", True, name=name, period="daily", at="10:00", topic=name)
    s.clock.advance(1801)
    def finish(name):
        due = s.run("due", name=name)
        return s.run("finish", name=name, signature=due["signature"], as_of=due["as_of"], conclusion=name)
    with monkeypatch.context() as m:
        m.setattr(s.watch, "report", lambda *a: (_ for _ in ()).throw(RuntimeError("power cut")))
        with pytest.raises(RuntimeError, match="power cut"):
            finish("cost")
    rid = ledger.reviews(s.sid)[0]["id"]
    assert s.run("receipt", review_id=rid)["delivery"]["state"] == "not_enqueued"
    s.run("retry", True, review_id=rid)
    assert finish("risks")["review_id"] != rid
    assert s.watch.process("notify") and len(s.sent) == 1
    ledger.record_trade(s.sid, "600000", "buy", 100, "10", D1+"T09:59:00")
    assert s.watch.process("notify") and len(s.sent) == 1
    assert len(ledger.reviews(s.sid)) == 2


def test_visualization_and_comparison_are_read_only(weekly, ledger):
    clock, aid, sid, run, advance = weekly
    ledger.record_trade(sid, SYMBOL, "buy", 200, "10", clock.advance())
    advance(D3 + "T15:02:00")
    close_job.run(ledger, aid, D1, D3)
    data = run("performance_period", start_date=D1, end_date=D3)
    assert data["attribution"]["methods"][0]["profit"] == data["assets"]["period"]["profit"]
    old = save(run, data, "published", content=dict(conclusion="<script>oops</script>"))
    visual = run("review_visualization", review_id=old["id"])
    assert "<polyline" in visual["html"] and "&lt;script&gt;" in visual["html"]
    assert "<script>" not in visual["html"]
    d = ledger.create_strategy("draft")["id"]
    public = Business(ledger, agent("strategy_read", accounts=[aid]), KEY).call
    assert code(lambda: public("review_visualization", dict(strategy_id=sid, review_id=old["id"]))) == "forbidden"
    args = dict(strategy_ids=[sid, d], start_date=D1, end_date=D3)
    assert code(lambda: public("performance_compare", args)) == "forbidden"
    private = Business(ledger, agent(*ROLES["assistant"], all_objects=True), KEY).call
    comparison = private("performance_compare", args)
    assert comparison["included"][0]["strategy_id"] == sid
    assert comparison["excluded"] == [dict(strategy_id=d, reason="no_closes")]
    exact = run("performance_period", start=D1+"T15:00:00", as_of=D2+"T15:00:00", mode="exact")
    assert exact["assets"]["period"]["profit"] == "300.00"
    intraday = run("performance_period", start=D2+"T10:00:00", as_of=D2+"T11:20:00", mode="exact")
    assert intraday["assets"]["reasons"] == ["exact_boundary_unavailable"]


def test_late_issue_then_rebuild_never_uses_unqualified_result(weekly, ledger):
    clock, aid, sid, run, advance = weekly
    run("assessment_record", terms=dict(min_return="0"), request_id="terms",
        expected_revision=0, confirmation="terms confirmed")
    advance(D1+"T15:01:00")
    close_job.run(ledger, aid, D1, D1)
    result = run("performance_period", start_date=D1, end_date=D1)
    saved = save(run, result, "weekly")
    assert result["assessment"]["checks"]["min_return"]["status"] == "met"
    advance(D2+"T09:30:00")
    issue = run("issue_record", occurred_at=D1+"T14:30:00", source="receipt", kind="entitlement",
                reference="paper", evidence="document", reason="verify", request_id="case")
    assert run("review_query", review_id=saved["id"])["stale"]
    close_job.run(ledger, aid, D1, D1)
    provisional = run("performance_period", start_date=D1, end_date=D1)
    assert provisional["blocked"]
    assert provisional["assessment"]["checks"]["min_return"]["status"] == "unknown"
    steward = Business(ledger, agent(*ROLES["assistant"], all_objects=True), KEY).call
    steward("issue_resolve", dict(account_id=aid, issue_id=issue["id"], outcome="withdrawn",
                                   evidence="receipt cancelled", request_id="fix"))
    close_job.run(ledger, aid, D1, D1)
    assert not run("performance_period", start_date=D1, end_date=D1)["blocked"]


def test_common_window_starts_after_partial_launch_in_either_order(weekly, ledger):
    from test_ledger import CUTOFF

    clock, aid, sid, run, advance = weekly
    other = ledger.open_account("second", "10000", "0.0003", CUTOFF)["id"]
    late = ledger.create_strategy("late")["id"]
    advance(D1+"T13:00:00")
    ledger.start_strategy(late, other, "10000", clock.at)
    advance(D3+"T15:05:00")
    for account in (aid, other):
        close_job.run(ledger, account, D1, D3)
    call = Business(ledger, agent(*ROLES["assistant"], all_objects=True), KEY).call
    for ids in ([late, sid], [sid, late]):
        args = dict(strategy_ids=ids, start_date=D1, end_date=D3)
        comparison = call("performance_compare", args)
        assert comparison["common"]["start_date"] == D2
        assert {r["strategy_id"] for r in comparison["included"]} == {sid, late}
        assert not comparison["excluded"]
        short = call("performance_compare", dict(args, end_date=D1))
        assert not short["included"] and len(short["excluded"]) == 2


def test_missing_middle_close_does_not_score_or_draw_a_curve(weekly, ledger, monkeypatch):
    clock, aid, sid, run, advance = weekly
    ledger.record_trade(sid, SYMBOL, "buy", 200, "10", clock.advance())
    quote = ledger.data.close_prices
    monkeypatch.setattr(ledger.data, "close_prices", lambda symbols, day:
                        dict(prices={}) if day == D2 else quote(symbols, day))
    advance(D3+"T15:05:00")
    close_job.run(ledger, aid, D1, D3)
    data = run("performance_period", start_date=D1, end_date=D3)
    assert data["assets"]["period"]["profit"] == "155.00"
    assert data["attribution"]["methods"][0]["return_rate"] is None
    old = save(run, data, "gap")
    assert "<polyline" not in run("review_visualization", review_id=old["id"])["html"]


def test_exact_window_uses_capital_before_simultaneous_round_trip(weekly, ledger):
    clock, aid, sid, run, advance = weekly
    ledger.record_trade(sid, SYMBOL, "buy", 100, "10", clock.at)
    ledger.record_trade(sid, SYMBOL, "sell", 100, "11", clock.at)
    advance(D1+"T11:00:00")
    data = run("performance_period", start=D1+"T09:00:00", as_of=clock.at, mode="exact")
    assert data["assets"]["period"]["profit"] == data["assets"]["since_start"]["profit"] == "90.00"


def test_cycle_matching_rejects_near_misses():
    from strathive.application.assessment import matches_cycle

    assert matches_cycle("monthly", "2026-02-01T00:00:00", "2026-02-28T15:00:00", True)
    assert not matches_cycle("monthly", "2026-03-01T00:00:00", "2026-03-30T15:00:00", True)
    assert matches_cycle("quarterly", "2026-04-01T00:00:00", "2026-06-30T15:00:00", True)
    assert matches_cycle("weekly", "2026-09-01T19:00:00.000001", "2026-09-08T19:00:00", False)
    assert not matches_cycle("weekly", "2026-09-01T19:00:00", "2026-09-08T09:00:00", False)


def test_assignment_change_after_interruption_blocks_first_enqueue(scheduled, ledger, monkeypatch):
    s = scheduled
    s.run("add", True, name="risk", period="daily", at="10:00")
    s.clock.advance(1801)
    raw = s.run("due", name="risk")
    with monkeypatch.context() as m:
        m.setattr(s.watch, "report", lambda *a: (_ for _ in ()).throw(RuntimeError("interrupted")))
        with pytest.raises(RuntimeError, match="interrupted"):
            s.run("finish", name="risk", signature=raw["signature"], as_of=raw["as_of"], conclusion="saved")
    rid = ledger.reviews(s.sid)[0]["id"]
    monkeypatch.setattr(s.watch, "_advisor", lambda *args: "rotated")
    assert code(lambda: s.run("retry", True, review_id=rid)) == "forbidden"
    assert not s.watch.process("notify")


def test_full_three_day_review_with_five_decisions_and_split_fills(weekly, ledger):
    """The original design example, through the public manager and steward interfaces."""
    clock, aid, sid, run, advance = weekly
    manager = Business(ledger, agent(*ROLES["strategy"], name="manager", strategies=[sid]), KEY).call

    def instruct(key, side, quantity, **limits):
        plan = dict(valid_from=clock.at, valid_until=clock.at[:10]+"T15:00:00+08:00",
                    quantity_min=quantity, quantity_max=quantity, **limits)
        decision = dict(symbol=SYMBOL, action=side, target_quantity=quantity, reason="约定条件满足",
                        thesis="需求回升", invalidation="回款恶化")
        return manager("instruction_submit", dict(strategy_id=sid, request_id=key, security=SYMBOL,
                                                   terms=plan, side=side, reason="按计划执行", decision=decision))["id"]

    def note(key, action, symbol):
        return manager("strategy_activity_add", dict(strategy_id=sid, request_id=key, kind="decision",
                       external_event_id=key, decisions=[dict(symbol=symbol, action=action, reason="按规则复核")]))

    run("assessment_record", terms=dict(max_deviations=0, max_decision_overruns=0, max_drawdown="0.03"),
        expected_revision=0, request_id="terms", confirmation="example")
    buy = instruct("D1", "buy", 200)
    ledger.record_trade(sid, SYMBOL, "buy", 200, "10", clock.advance(), instruction_id=buy)
    advance(D2+"T10:00:00")
    note("D2", "hold", SYMBOL)
    advance(D3+"T09:35:00")
    sell = instruct("D3", "sell", 200, price_min="11")
    ledger.record_trade(sid, SYMBOL, "sell", 100, "11.10", clock.advance(), instruction_id=sell)
    below = ledger.record_trade(sid, SYMBOL, "sell", 100, "10.90", clock.advance(), instruction_id=sell)
    advance(D3+"T13:05:00")
    again = instruct("D4", "buy", 100)
    ledger.record_trade(sid, SYMBOL, "buy", 100, "10.50", clock.advance(), instruction_id=again)
    note("D5", "decline", "SH.600000")
    advance(D3+"T15:05:00")
    close_job.run(ledger, aid, D1, D3)
    view = run("performance_period", start_date=D1, end_date=D3)
    research, execution = view["research"], view["execution"]
    assert research["totals"]["first_decisions"] == 5
    assert research["totals"]["holds"] == research["totals"]["declined"] == 1
    assert execution["trade_count"] == 4 and execution["fees"] == "20.00"
    violation, = execution["deviations"]
    assert violation["trade_id"] == below["id"]
    checks = view["assessment"]["checks"]
    assert checks["max_deviations"]["status"] == "missed"
    assert checks["max_decision_overruns"]["status"] == "met"
    assert [r["profit"] for r in view["assets"]["daily"]] == ["95.00", "300.00", "-185.00"]
    position, = view["assets"]["positions"]
    first, second = position["cycles"]
    assert first["cycle_profit"] == "185.00" and second["cycle_profit"] == "25.00"
    assert sum(len(e["fills"]) for e in research["executions"]) == 4
    content = dict(conclusion="第三日亏损 185 元，三日合计盈利 210 元。第二笔卖出低于原限价。",
                   followups=[dict(id="sell-receipt-3", question="核对第二笔卖出回单",
                                   owner="中台", condition="下次核对券商回单时")])
    report = save(run, view, "week", content=content)
    page = run("review_visualization", review_id=report["id"])["html"]
    assert "未达标" in page and "核对第二笔卖出回单" in page and "三日合计盈利 210 元" in page
    return_value = run("review_query", review_id=report["id"])
    assert not return_value["stale"] and return_value["snapshot"] == report["snapshot"]


def test_cross_period_completion_and_late_receipts_have_independent_counts(weekly, ledger):
    clock, aid, sid, run, advance = weekly
    terms = dict(valid_from=clock.at, valid_until=D2+"T15:00:00", quantity_min=100, quantity_max=100)
    plan = ledger.submit_instruction(sid, SYMBOL, "buy", terms)
    advance(D2+"T12:00:00")
    fill = ledger.record_trade(sid, SYMBOL, "buy", 100, "10", D1+"T11:00:00", instruction_id=plan["id"])
    first = run("performance_period", start=D1+"T09:00:00", as_of=D1+"T23:59:59")["execution"]
    assert first["trade_count"] == first["created_count"] == 1 and not first["entered_terminal"]
    assert first["fills"][0]["received_after_window"]
    second = run("performance_period", start=D2+"T00:00:00", as_of=clock.at)["execution"]
    assert second["trade_count"] == second["created_count"] == 0
    assert second["late_receipts"][0]["event_id"] == fill["id"]
    assert second["entered_terminal"][0]["status"] == "completed"
    advance(D3+"T10:00:00")
    ledger.edit_trade(fill["id"], dict(price="9.99"), correction_reason="corrected receipt")
    third = run("performance_period", start=D3+"T00:00:00", as_of=clock.at)["execution"]
    assert third["corrections_received"][0]["trade_id"] == fill["id"] and not third["trade_count"]
