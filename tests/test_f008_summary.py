"""Daily reads share valuation and trust with v2 drafts without building signed reports."""
import json

import pytest

from strathive.application import archive, close_job, periods
from strathive.application.assessment import PerformanceStage
from strathive.remote.access import ROLES, TOOLS
from strathive.remote.business import Business
from test_f008_periods import D1, D2, D3, SYMBOL, save, weekly
from test_f008_research import client, decision, observation
from test_ledger import ledger
from test_remote import KEY, agent, code
from test_strategy_management import CUTOFF


@pytest.fixture(autouse=True)
def review_only(ledger):
    ledger.performance_stage = PerformanceStage.REVIEW


def test_short_view_skips_archival_work_and_separates_data_gaps(weekly, ledger, monkeypatch):
    clock, aid, sid, run, advance = weekly
    monkeypatch.setattr(ledger.data, "quotes", lambda *a, **kw: {"prices": {}})
    call = client(ledger, sid)
    plan = call("instruction_submit", dict(
        strategy_id=sid, request_id="single", security=SYMBOL, side="buy",
        terms=dict(valid_from=clock.at, valid_until=D1+"T15:00:00", quantity_min=300, quantity_max=300),
        decision=decision(target_quantity=300, inputs=[observation(clock.at)])))
    for price in ("10", "10.1", "10.2"):
        ledger.record_trade(sid, SYMBOL, "buy", 100, price, clock.advance(), instruction_id=plan["id"])
    claim = call("hypothesis_record", dict(strategy_id=sid, request_id="claim", operation="create",
                 record=dict(thesis="private claim", due_at=D2+"T09:30:00")))
    advance(D2+"T16:00:00")
    close_job.run(ledger, aid, D1, D2)
    scope = dict(start_date=D1, end_date=D2)
    full = run("performance_period", **scope)
    assert full == run("performance_period", **scope, view="full")
    saved = save(run, full, "save", content=dict(conclusion="keep this private"))
    public = Business(ledger, agent("strategy_read", accounts=[aid]), KEY).call
    with monkeypatch.context() as m:
        def unexpected(*a, **kw):
            pytest.fail("brief read built an archive or full research history")
        for target, name in ((periods, "analysis"), (periods, "evaluate"), (periods.research_history, "summary"),
                             (archive, "_cycle_stats")):
            m.setattr(target, name, unexpected)
        brief = call("performance_period", dict(strategy_id=sid, view="summary", **scope))
        assert brief["assets"]["period"] == full["assets"]["period"]
        assert brief["assets"]["since_start"] == full["assets"]["since_start"]
        assert brief["execution"]["created_count"] == 1 and brief["execution"]["trade_count"] == 3
        assert brief["research"]["first_decisions"] == 1 and brief["research"]["revisions"] == 0
        assert brief["research"]["gap_counts"]["observed_price"] == 1
        assert sum(brief["research"]["gap_counts"].values()) == 1
        assert brief["research"]["due"] == [claim["hypothesis_id"]]
        assert not {"signature", "sections", "assessment", "advisory"} & brief.keys()
        assert len(json.dumps(brief)) < len(json.dumps(full)) / 2
        assert "private" not in str(brief)
        safe = public("performance_period", dict(strategy_id=sid, view="summary", **scope))
        assert safe["assets"] == brief["assets"]
        assert safe == brief
    for name in ("execution", "materials", "methods"):
        assert public("performance_period", dict(strategy_id=sid, view=name, **scope)) == run(
            "performance_period", view=name, **scope)
    assert not run("review_query", review_id=saved["id"])["stale"]


def test_four_strategies_summary_and_exclusions(weekly, ledger, monkeypatch):
    clock, aid, sid, run, advance = weekly
    both = [(aid, sid)]
    for i in range(3):
        account = ledger.open_account(f"fixture {i}", "10000", "0.0003", CUTOFF)["id"]
        strategy = ledger.create_strategy(f"F{i}")["id"]
        ledger.edit_strategy(strategy, reason="test", definition=dict(body="plan"))
        ledger.start_strategy(strategy, account, "10000", clock.at)
        both.append((account, strategy))
    for i, (_, strategy) in enumerate(both):
        ledger.record_trade(strategy, SYMBOL, "buy", 100, str(10+i), clock.advance())
    advance(D3+"T16:00:00")
    for account, _ in both:
        close_job.run(ledger, account, D1, D3)
    args = dict(strategy_ids=[s for _, s in both], start_date=D1, end_date=D3)
    call = Business(ledger, agent(*ROLES["assistant"], all_objects=True), KEY).call
    def compare(**kw):
        return call("performance_compare", dict(**args, **kw))
    def unexpected(*a, **kw):
        pytest.fail("comparison generated unrelated sections")
    monkeypatch.setattr(periods, "analysis", unexpected)
    monkeypatch.setattr(periods, "earlier_items", unexpected)
    full = compare()
    monkeypatch.setattr(periods.research_history, "summary", unexpected)
    brief = compare(view="summary")
    assert len(brief["included"]) == len(full["included"]) == 4
    assert not brief["excluded"] and brief["boundaries"] == full["boundaries"]
    for original, short in zip(full["included"], brief["included"]):
        assert all(short[k] == original[k] for k in ("strategy_id", "profit", "return_rate", "drawdown"))
        assert not {"assessment", "attribution"} & short.keys()
    manager = client(ledger, sid)
    assert code(lambda: manager("performance_compare", dict(**args, view="summary"))) == "forbidden"
    own = manager("performance_compare", dict(args, strategy_ids=[sid], view="summary"))
    assert [row["strategy_id"] for row in own["included"]] == [sid]
    run("issue_record", occurred_at=D2+"T11:00:00", source="broker", kind="other", reference="check",
        evidence="receipt", reason="late", request_id="issue")
    result = compare(view="summary")
    assert len(result["included"]) == 3
    assert result["excluded"][0]["strategy_id"] == sid and "pending_issues" in result["excluded"][0]["gaps"]


def test_descriptive_reference_is_not_an_agreement(weekly, ledger, monkeypatch):
    clock, aid, sid, run, advance = weekly
    spec = dict(market="SH", code="SH.000300", kind="price", currency="CNY", calendar="CN", source="fixture")
    policy = run("assessment_record", terms=dict(min_excess_pp="0", benchmark=spec),
                 expected_revision=0, request_id="terms", confirmation="approved")
    advance(D2+"T15:10:00")
    close_job.run(ledger, aid, D1, D2)
    monkeypatch.setattr(ledger.data, "close_prices", lambda *_: pytest.fail("read used live data"))
    scope = dict(start_date=D2, end_date=D2)
    full = run("performance_period", **scope)
    compare = Business(ledger, agent(*ROLES["assistant"], all_objects=True), KEY).call
    def read(*points):
        return compare("performance_compare", dict(**scope, strategy_ids=[sid], reference=list(points),
                                                   view="summary"))["included"][0]
    a, b = [dict(session=d, point=v, spec=spec, retrieved_at=clock.at, version="v1")
            for d, v in [(D1, "1000"), (D2, "1010")]]
    item = read(a, b)
    assert item["reference"]["descriptive"] and item["reference"]["excess_pp"] == "-1.000000"
    assert item["benchmark"]["unavailable"] == "missing_point"
    assert read(a)["reference"]["unavailable"] == "missing_point"
    assert read(dict(a, session="2026-10-30"), b)["reference"]["unavailable"] == "unaligned_boundaries"
    assert code(lambda: read(a, dict(b, spec=dict(spec, source="other")))) == "invalid_input"
    assert run("performance_period", **scope)["signature"] == full["signature"]
    for point in (a, b):
        fields = dict(assessment_id=policy["id"], session=point["session"], point=point["point"],
                      source="fixture", reason="approved", expected_revision=0, request_id=point["session"],
                      evidence=point)
        assert code(lambda: run("benchmark_record", **dict(fields, point="999"))) == "invalid_input"
        stored = run("benchmark_record", **fields)
        assert json.loads(stored["reason"])["benchmark_evidence_v1"] == point
    assert run("performance_period", **scope, view="summary")["benchmark"]["excess_pp"] == "-1.000000"
    assert run("performance_period", **scope)["assessment"]["checks"]["min_excess_pp"]["status"] == "unknown"


def test_no_new_quality_gates_or_unreleased_tools(weekly):
    clock, aid, sid, run, advance = weekly
    assert {"benchmark_preview", "trade_fee_preview"}.isdisjoint(TOOLS)
    for n, fields in enumerate([dict(max_missing_evidence=0), dict(min_service_rate="1.0"),
                                dict(cycle="fixed"), dict(min_net_profit="10")]):
        assert code(lambda: run("assessment_record", terms=fields, confirmation="test",
                                request_id=f"q{n}", expected_revision=0)) == "invalid_input"
    assert not run("assessment_query")["assessment"]
    assert code(lambda: run("performance_period", start=clock.at, as_of=clock.at, supplement={})) == "invalid_input"


def test_existing_quality_terms_can_be_preserved_or_removed(weekly, ledger):
    clock, aid, sid, run, advance = weekly
    old = dict(min_service_rate="0.9", max_missing_evidence=1)
    with ledger.store.transaction(write=True) as tx:
        tx.add("assessment", strategy_id=sid, revision=1, terms=old, actor="steward",
               confirmation="prior", effective_at=ledger.now())
    def update(n, terms):
        return run("assessment_record", terms=terms, confirmation="confirmed",
                   expected_revision=n, request_id=f"terms-{n}")
    assert code(lambda: update(1, dict(old, max_missing_evidence=0))) == "invalid_input"
    carry = dict(old, min_return="0.02")
    assert update(1, carry)["revision"] == 2
    assert update(2, dict(min_return="0.03"))["revision"] == 3
    assert update(1, carry)["revision"] == 2  # receipt replay after removal
    assert code(lambda: update(3, old)) == "invalid_input"
    assert run("assessment_query")["assessment"][0]["terms"] == old
