"""Keep v2 signatures stable across the introduction of unsaved review views."""
from strathive.application import close_job
from strathive.application.assessment import PerformanceStage
from test_f008_periods import D1, D2, SYMBOL, weekly
from test_f008_research import client, decision
from test_ledger import ledger


def test_v2_draft_can_still_be_saved(weekly, ledger):
    clock, aid, sid, run, advance = weekly
    ledger.performance_stage = PerformanceStage.REVIEW
    terms = dict(valid_from=clock.at, valid_until=D1+"T15:00:00", quantity_min=100, quantity_max=100)
    plan = client(ledger, sid)("instruction_submit", dict(strategy_id=sid, security=SYMBOL, side="buy",
                               terms=terms, decision=decision(), request_id="order"))
    ledger.record_trade(sid, SYMBOL, "buy", 100, "10", clock.advance(), instruction_id=plan["id"])
    advance(D2+"T15:05:00")
    close_job.run(ledger, aid, D1, D2)
    scope = dict(start_date=D1, end_date=D2)
    draft = run("performance_period", **scope)
    # Captured with main e77a45d. Computing this from today's draft would hide a v2 format change.
    original = "b0f7f7f7220e22d402b78b7d5aa856ddee00a7f889289ce5eab91fa6609000c1"
    assert draft["format_version"] == 2 and draft["signature"] == original
    saved = run("review_save", request_id="save", window=draft["window"], expected_signature=original)
    assert not run("review_query", review_id=saved["id"])["stale"]
