"""F008 review regressions. Isolated SQLite with fixed clocks and simulated dispatch only."""
import pytest

from strathive.application import close_job, periods
from strathive.application.assessment import PerformanceStage
from strathive.core.rules import timestamp
from test_advisor_hosting import claim
from test_advisor_reviews import scheduled, scheduled_fields
from test_f008_periods import D1, D2, D3, SYMBOL, save, weekly
from test_f008_research import client, decision
from test_hosting import host
from test_ledger import ledger
from test_remote import code


def agree(run, revision=1, **terms):
    return run("assessment_record", terms=terms, expected_revision=revision-1,
               confirmation="prior agreement", request_id=f"agreement-{revision}")


def buy(ledger, clock, sid, key, target=100):
    detail = decision()
    if target is None:
        del detail["target_quantity"]
    else:
        detail["target_quantity"] = target
    terms = dict(valid_from=clock.at, valid_until=clock.at[:10]+"T15:00:00", quantity_min=60, quantity_max=60)
    plan = client(ledger, sid)("instruction_submit", dict(strategy_id=sid, security=SYMBOL, side="buy",
                                                         request_id=key, decision=detail, terms=terms))
    return ledger.record_trade(sid, SYMBOL, "buy", 60, "10", clock.advance(), instruction_id=plan["id"])


def test_intraday_issue_blocks_latest_report_without_rewriting_previous_close(weekly, ledger):
    clock, aid, sid, run, advance = weekly
    agree(run, max_deviations=0, max_decision_overruns=0)
    advance(D2+"T09:35:00")
    close_job.run(ledger, aid, D1, D1)
    trade = buy(ledger, clock, sid, "t")
    advance(D2+"T14:30:00")
    scope = dict(start=D1+"T14:30:00.000001", as_of=clock.at)
    view = run("performance_period", **scope)
    assert not view["blocked"] and view["execution"]["trade_count"] == 1
    assert view["assessment"]["checks"]["max_decision_overruns"]["status"] == "met"
    original = save(run, view, "before")
    advance(D2+"T14:45:00")
    run("issue_record", occurred_at=trade["effective_at"], source="broker", kind="other", reference="paper",
        evidence="document", reason="verify quantity", request_id="pending")
    after = run("performance_period", **scope)
    assert after["blocked"] and after["assets"] == view["assets"]
    assert after["trust_by_cutoff"] == {"assets": [], "behavior": ["pending_issues"]}
    assert all(c["status"] == "unknown" for c in after["assessment"]["checks"].values())
    stale = run("review_query", review_id=original["id"])
    assert stale["stale"] and stale["blocked"] and "trust_flags" in stale["changed_sections"]


@pytest.mark.parametrize("gap", ["unlinked", "missing_target"])
def test_one_known_target_cannot_certify_other_fills(weekly, ledger, gap):
    clock, aid, sid, run, advance = weekly
    agree(run, max_decision_overruns=0)
    buy(ledger, clock, sid, "first")
    if gap == "unlinked":
        other = ledger.record_trade(sid, SYMBOL, "buy", 600, "10", clock.advance())
    else:
        other = buy(ledger, clock, sid, "second", target=None)
    advance(D1+"T15:01:00")
    close_job.run(ledger, aid, D1, D1)
    report = run("performance_period", start_date=D1, end_date=D1)
    assert report["research"]["target_coverage"][gap] == [other["id"]]
    assessment = report["assessment"]
    assert assessment["samples"]["trades"] == 2
    assert assessment["samples"]["targets"]["assessed"] == 1
    assert assessment["checks"]["max_decision_overruns"]["status"] == "unknown"
    assert "weighted_score" not in assessment


def test_completion_after_quantity_correction_is_not_verified(weekly, ledger):
    clock, aid, sid, run, advance = weekly
    trade = buy(ledger, clock, sid, "trade")
    advance(D1+"T15:01:00")
    close_job.run(ledger, aid, D1, D1)
    initial = run("performance_period", start_date=D1, end_date=D1)
    assert initial["execution"]["completion_rate"] == "1.00000000"
    advance(D2+"T09:40:00")
    ledger.edit_trade(trade["id"], dict(quantity=50), correction_reason="correct receipt")
    close_job.run(ledger, aid, D1, D1)
    view = run("performance_period", start_date=D1, end_date=D1)
    execution = view["execution"]
    assert view["blocked"] and "completion_needs_review" in view["trust_flags"]
    assert execution["entered_terminal"][0]["completion_needs_review"]
    assert execution["completion_needs_review"][0]["shortfall"] == 10
    assert execution["reported_completed_count"] == 1
    assert execution["completed_count"] == execution["completion_denominator"] == 0
    assert execution["completion_rate"] is None


@pytest.mark.parametrize("boundary", ["15:00:00", "13:00:00"])
def test_midperiod_terms_keep_separate_outcomes(weekly, ledger, boundary):
    clock, aid, sid, run, advance = weekly
    agree(run, min_return="0")
    advance(D1+"T"+boundary)
    agree(run, 2, min_return="0.30")
    advance(D3+"T15:06:00")
    close_job.run(ledger, aid, D1, D3)
    view = run("performance_period", start_date=D1, end_date=D3)
    assessment = view["assessment"]
    assert assessment["coverage"] == "changed" and not assessment["checks"]
    parts = assessment["segments"]
    assert [p["revision"] for p in parts] == [1, 2]
    if boundary == "15:00:00":
        assert [p["checks"]["min_return"]["status"] for p in parts] == ["met", "missed"]
        assert parts[0]["ending_at"] == parts[1]["opening_at"] == timestamp(D1+"T15:00:00")
    else:
        assert all(p["coverage"] == "missing_change_valuation" and p["profit"] is None for p in parts)
        assert all(p["checks"]["min_return"]["status"] == "unknown" for p in parts)
    row = save(run, view, "changed")
    assert run("review_query", review_id=row["id"])["snapshot"]["assessment"]["segments"] == parts


def test_new_strategy_is_not_assessed_for_whole_week(weekly, ledger):
    clock, aid, sid, run, advance = weekly
    agree(run, cycle="weekly", min_return="0")
    advance(D1+"T15:06:00")
    close_job.run(ledger, aid, D1, D1)
    result = run("performance_period", start="2026-10-26T15:05:00.000001+08:00", as_of=D1+"T15:05:00")
    assert result["assets"]["status"] == "complete" and len(result["assets"]["daily"]) == 1
    assert result["assessment"]["coverage"] == "partial_cycle"
    assert result["assessment"]["checks"]["min_return"]["status"] == "unknown"


def test_new_ownership_does_not_change_prior_review(weekly, ledger):
    clock, aid, sid, run, advance = weekly
    advance(D1+"T15:06:00")
    close_job.run(ledger, aid, D1, D1)
    saved = save(run, run("performance_period", start_date=D1, end_date=D1), "preclaim")
    advance(D2+"T10:00:00")
    claim(ledger, sid)
    row = run("review_query", review_id=saved["id"])
    assert not row["stale"] and row["changed_sections"] == [] and "advisory" not in row["snapshot"]
    assert "advisory" in run("performance_period", start=D2+"T09:00:00", as_of=clock.at)


def test_descriptive_rollout_preserves_existing_review(weekly, ledger):
    clock, aid, sid, run, advance = weekly
    ledger.performance_stage = PerformanceStage.ARCHIVE
    assert code(lambda: agree(run, min_return="0", weights={"min_return": 100})) == "invalid_input"
    agree(run, min_return="0")
    advance(D1+"T15:06:00")
    close_job.run(ledger, aid, D1, D1)
    assert run("position_history", start_date=D1, end_date=D1)["items"]
    def read():
        return run("performance_period", start_date=D1, end_date=D1)
    view = read()
    assert run("performance_compare", strategy_ids=[sid], start_date=D1, end_date=D1)["included"]
    row = save(run, view, "descriptive")
    ledger.performance_stage = PerformanceStage.REVIEW
    assert read()["assets"] == view["assets"]
    assert view["assessment"]["coverage"] == "descriptive"
    assert view["assessment"]["checks"]["min_return"]["status"] == "unknown"
    ledger.performance_stage = PerformanceStage.ASSESSMENT
    assert read()["assessment"]["checks"]["min_return"]["status"] == "met"
    assert not run("review_query", review_id=row["id"])["stale"]


def test_delivery_rollout_blocks_both_before_save_and_before_dispatch(scheduled, ledger):
    s = scheduled
    ledger.performance_stage = PerformanceStage.REVIEW
    fields = scheduled_fields(s)
    assert code(lambda: s.run("finish", **fields)) == "unavailable"
    assert not ledger.reviews(s.sid)
    ledger.performance_stage = PerformanceStage.DELIVERY
    saved = s.run("finish", **fields)
    ledger.performance_stage = PerformanceStage.REVIEW
    assert s.watch.process("notify") and not s.sent
    rid = saved["review_id"]
    assert s.run("receipt", review_id=rid)["delivery"]["error"] == "delivery_disabled"
    assert code(lambda: s.run("retry", True, review_id=rid)) == "forbidden"
    ledger.performance_stage = PerformanceStage.DELIVERY
    s.run("retry", True, review_id=rid)
    assert s.watch.process("notify") and len(s.sent) == 1


def test_report_analysis_does_not_hold_write_lock_or_save_stale_snapshot(weekly, ledger, monkeypatch):
    clock, aid, sid, run, advance = weekly
    advance(D1+"T15:06:00")
    close_job.run(ledger, aid, D1, D1)
    def read():
        return run("performance_period", start_date=D1, end_date=D1)
    old = read()
    original = periods.analysis
    def concurrent_trade(*args, **kwargs):
        result = original(*args, **kwargs)
        ledger.record_trade(sid, SYMBOL, "buy", 100, "10", D1+"T14:55:00")
        return result
    with monkeypatch.context() as m:
        m.setattr(periods, "analysis", concurrent_trade)
        assert code(lambda: save(run, old, "concurrent")) == "busy"
    assert len(ledger.trades(strategy_id=sid)) == 1 and not ledger.reviews(sid)
    assert code(lambda: save(run, old, "concurrent")) == "revision_conflict"
    close_job.run(ledger, aid, D1, D1)
    fresh = read()
    assert save(run, fresh, "concurrent") == save(run, fresh, "concurrent")


def test_formal_report_is_held_after_rollout_downgrade(scheduled, ledger):
    s = scheduled
    rid = s.run("finish", **scheduled_fields(s))["review_id"]
    ledger.performance_stage = PerformanceStage.DELIVERY
    assert s.watch.process("notify") and not s.sent
    current = s.run("receipt", review_id=rid)
    assert not current["stale"] and current["delivery"]["error"] == "delivery_disabled"


def test_contracted_daily_interval_does_not_use_only_half_hour(weekly, ledger):
    clock, aid, sid, run, advance = weekly
    agree(run, cycle="daily", min_return="0")
    advance(D2+"T15:00:00")
    agree(run, 2, cycle="daily", min_return="0.01")
    advance(D2+"T15:06:00")
    close_job.run(ledger, aid, D1, D2)
    view = run("performance_period", start=D2+"T14:30:00", as_of=D2+"T15:00:00")
    part = view["assessment"]["segments"][0]
    assert part["coverage"] == "outside_cycle" and part["checks"]["min_return"]["status"] == "unknown"


def test_prior_close_policy_without_behavior_does_not_invert_interval(weekly, ledger):
    clock, aid, sid, run, advance = weekly
    agree(run, min_return="0")
    advance(D1+"T18:00:00")
    agree(run, 2, min_return="0.01")
    advance(D2+"T15:06:00")
    close_job.run(ledger, aid, D1, D2)
    view = run("performance_period", start_date=D2, end_date=D2)
    first, second = view["assessment"]["segments"]
    assert first["start"] is first["end"] is None
    assert first["samples"]["trades"] == 0 and second["coverage"] == "missing_change_valuation"


def test_review_page_only_recomputes_selected_distinct_windows(weekly, ledger, monkeypatch):
    clock, aid, sid, run, advance = weekly
    advance(D2+"T15:06:00")
    close_job.run(ledger, aid, D1, D2)
    earlier = save(run, run("performance_period", start_date=D1, end_date=D1), "first")
    view = run("performance_period", start_date=D2, end_date=D2)
    original = save(run, view, "original")
    revision = save(run, view, "revision", previous_id=original["id"], content=dict(correction_reason="comment"))
    calls = []
    analyze = periods.analysis
    def count(*args, **kwargs):
        calls.append(args[3]["start_date"])
        return analyze(*args, **kwargs)
    monkeypatch.setattr(periods, "analysis", count)
    current = run("review_query", limit=2)
    assert [r["id"] for r in current["items"]] == [revision["id"], original["id"]]
    assert calls == [D2] and current["items"][1]["superseded"]
    prior = run("review_query", limit=2, before_id=current["next_before_id"])
    assert prior["items"][0]["id"] == earlier["id"] and prior["next_before_id"] is None
    assert calls == [D2, D1]
    assert [r["id"] for r in run("review_query")] == [earlier["id"], original["id"], revision["id"]]


def test_large_unpaged_list_preserves_legacy_order_and_unknown_format_fails_closed(weekly, ledger):
    clock, aid, sid, run, advance = weekly
    advance(D1+"T15:06:00")
    close_job.run(ledger, aid, D1, D1)
    saved = save(run, run("performance_period", start_date=D1, end_date=D1), "original")
    with ledger.store.transaction(write=True) as tx:
        data = tx.get("strategy_review", saved["id"])
        data.pop("id")
        for _ in range(100):
            tx.add("strategy_review", **data)
    assert [r["id"] for r in run("review_query")] == list(range(1, 102))
    with ledger.store.transaction(write=True) as tx:
        changed = tx.add("strategy_review", **dict(data, snapshot=dict(data["snapshot"], format_version=99)))
    assert code(lambda: run("review_query", review_id=changed["id"])) == "incompatible"
