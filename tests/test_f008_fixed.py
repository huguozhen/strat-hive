"""Pinned calendars and official benchmark evidence, without live market access."""
import json
import pytest

from strathive.application import close_job
from strathive.application.assessment import PerformanceStage
from strathive.remote.business import Business
from test_f008_periods import D1, D2, D3, SYMBOL, weekly, save
from test_ledger import ledger
from test_remote import KEY, agent, code


BENCHMARK = dict(market="SH", code="SH.000300", kind="price", source="fixture", currency="CNY", calendar="CN")
WINDOW = dict(start_date=D2, end_exclusive=D3, required_roles=["manager"], fees="booked")


def register(run, **window):
    terms = dict(cycle="fixed", fixed=dict(WINDOW, **window), min_net_profit="10.00",
                 benchmark=BENCHMARK, min_excess_pp="0")
    return run("assessment_record", terms=terms, expected_revision=0, request_id="terms", confirmation="confirmed")


def tenure(run, revision=1):
    run("tenure_record", role="manager", subject=f"analyst {revision}", scope="assets", confirmation="agreement",
        expected_revision=revision-1, request_id=f"tenure-{revision}")


def test_review_fixed_and_reference_are_separate(weekly, ledger, monkeypatch):
    clock, aid, sid, run, advance = weekly
    ledger.performance_stage = PerformanceStage.REVIEW
    policy = register(run)
    tenure(run)
    advance(D2+"T10:00:00")
    ledger.record_trade(sid, SYMBOL, "buy", 100, "11", clock.advance())
    advance(D2+"T16:00:00")
    close_job.run(ledger, aid, D1, D2)
    opts = dict(start_date=D2, end_date=D2)
    before = run("performance_period", **opts)
    assert before["assessment"]["coverage"] == "descriptive"
    assert before["assessment"]["checks"]["min_net_profit"] == dict(limit="10.00", observed="95.00", status="unknown")
    points = run("benchmark_preview", benchmark=BENCHMARK, opening_date=D1, ending_date=D2)
    assert len(points["points"]) == 2 and points["gaps"] == [] and not points["saved"]
    monkeypatch.setattr(ledger.data, "close_prices", lambda *_: pytest.fail("read/save attempted to refresh"))
    result = run("performance_period", **opts, supplement=dict(reference=points["points"]))
    ref = result["supplement"]["reference"]
    assert ref["descriptive"] and ref["return_rate"] == "0.14285714"
    assert result["assessment"]["benchmark"]["unavailable"] == "missing_point"
    assert result["signature"] == before["signature"]
    saved = save(run, result, "fixed-review")
    html = run("review_visualization", review_id=saved["id"])["html"]
    assert "最低净收益 / 元" in html and "未启用正式考核" in html
    compare = Business(ledger, agent("strategy_read", strategies=[sid]), KEY).call
    same = compare("performance_compare", dict(**opts, strategy_ids=[sid], reference=points["points"]))
    assert same["included"][0]["reference"] == ref
    assert code(lambda: compare("benchmark_preview", dict(strategy_id=sid, benchmark=BENCHMARK,
                    opening_date=D1, ending_date=D2))) == "forbidden"
    for p in points["points"]:
        fields = dict(assessment_id=policy["id"], session=p["session"], point=p["point"], source="fixture",
                      expected_revision=0, reason="check", evidence=p, request_id="point"+p["session"])
        assert code(lambda: run("benchmark_record", **dict(fields, point="111"))) == "invalid_input"
        point = run("benchmark_record", **fields)
        assert json.loads(point["reason"])["benchmark_evidence_v1"] == p
    after = run("performance_period", **opts)
    assert after["assessment"]["benchmark"]["excess_pp"] == ref["excess_pp"]
    assert after["assessment"]["checks"]["min_excess_pp"]["status"] == "unknown"
    assert run("review_query", review_id=saved["id"])["changed_sections"] == ["assessment"]


@pytest.mark.parametrize("case,coverage", [
    ("complete", "eligible"), ("fees", "missing_actual_fees"), ("short", "outside_cycle"),
    ("empty", "incomplete_tenure"), ("handover", "incomplete_tenure"), ("calendar", "calendar_gap")])
def test_fixed_terms_require_full_evidence(weekly, ledger, case, coverage):
    clock, aid, sid, run, advance = weekly
    # The existing isolated test fixture exercises the formal evaluator. No service is started.
    register(run, fees="actual", end_exclusive={"short": "2026-11-05", "calendar": "2026-12-01"}.get(case, D3))
    if case != "empty":
        tenure(run)
    advance(D2+"T10:00:00")
    if case == "handover":
        tenure(run, 2)
    ledger.record_trade(sid, SYMBOL, "buy", 100, "11", clock.advance(),
                        overrides={} if case == "fees" else {"commission": "4", "transfer_fee": "0", "stamp_duty": "0"})
    advance(D2+"T16:00:00")
    close_job.run(ledger, aid, D1, D2)
    actual = run("performance_period", start_date=D2, end_date=D2)["assessment"]
    assert actual["coverage"] == coverage
    assert actual["checks"]["min_net_profit"]["status"] == ("met" if case == "complete" else "unknown")
    assert actual["checks"]["min_excess_pp"]["status"] == "unknown"


def test_reference_gaps_spec_and_dates(weekly, ledger, monkeypatch):
    clock, aid, sid, run, advance = weekly
    assert code(lambda: register(run, start_date=D1)) == "invalid_input"
    assert code(lambda: register(run, end_exclusive=D2)) == "invalid_input"
    advance(D2+"T15:01:00")
    close_job.run(ledger, aid, D1, D2)
    assert code(lambda: register(run)) == "invalid_input"
    def fetch(**kwargs):
        return run("benchmark_preview", benchmark=dict(BENCHMARK, **kwargs), opening_date=D1, ending_date=D2)
    assert code(lambda: fetch(kind="total_return")) == "invalid_input"
    assert len(fetch(source="other")["gaps"]) == 2
    first, last = fetch()["points"]
    def view(points):
        return run("performance_period", start_date=D2, end_date=D2, supplement=dict(reference=points))
    assert code(lambda: view([first, dict(last, spec=dict(BENCHMARK, currency="USD"))])) == "invalid_input"
    assert code(lambda: view([first, dict(last, spec=dict(BENCHMARK, source="other"))])) == "invalid_input"
    assert view([first])["supplement"]["reference"]["unavailable"] == "missing_point"
    assert code(lambda: view([first, dict(last, point="0")])) == "invalid_input"
    assert view([first, dict(last, session="2026-10-30")])["supplement"]["reference"]["unavailable"] == "unaligned_boundaries"
    assert not view([first, last])["assessment"]["agreements"]
