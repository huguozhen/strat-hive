"""Only synthetic ledger data. Replays do not require a broker, network, or delivery."""
import pytest

from strathive.application import close_job
from strathive.application.assessment import PerformanceStage
from strathive.remote.business import Business
from test_f008_periods import D1, D2, SYMBOL, save, weekly
from test_f008_research import client, decision
from test_ledger import ledger
from test_remote import KEY, agent, code


@pytest.fixture(autouse=True)
def review_only(ledger):
    ledger.performance_stage = PerformanceStage.REVIEW


def submit(ledger, clock, sid, key, lo=100, hi=200, day=D1, **args):
    terms = dict(valid_from=clock.at, valid_until=day+"T15:00:00", quantity_min=lo, quantity_max=hi)
    data = dict(strategy_id=sid, security=SYMBOL, side="buy", terms=terms, request_id=key, **args)
    return client(ledger, sid)("instruction_submit", data)


def read(run, day=D1, view="execution", **options):
    return run("performance_period", start_date=day, end_date=day, view=view, **options)


def test_progress_carry_and_unchanged_saved_report(weekly, ledger):
    clock, aid, sid, run, advance = weekly
    plan = submit(ledger, clock, sid, "expire", decision=decision())
    ledger.record_trade(sid, SYMBOL, "buy", 100, "10", clock.advance(), instruction_id=plan["id"])
    other = submit(ledger, clock, sid, "cancel")
    ledger.record_trade(sid, SYMBOL, "buy", 50, "10", clock.advance(), instruction_id=other["id"])
    ledger.change_instruction(other["id"], "cancel", reason="stop remainder")
    advance(D1+"T15:05:00")
    close_job.run(ledger, aid, D1, D1)
    base = run("performance_period", start_date=D1, end_date=D1)
    saved = save(run, base, "archived")
    advance(D1+"T18:00:00")
    carry = submit(ledger, clock, sid, "carry", 100, 100, D2, decision=decision())
    extra = read(run)
    assert {"materials", "html", "signature"}.isdisjoint(extra)
    materials = read(run, view="materials")["materials"]
    assert [row["instruction_id"] for row in materials["plans"]] == [carry["id"]]
    updated = run("performance_period", start_date=D1, end_date=D1)
    assert updated["signature"] == base["signature"] and updated["sections"] == base["sections"]
    stored = run("review_query", review_id=saved["id"])
    assert not stored["stale"]
    assert {"orders", "evidence", "costs", "materials"}.isdisjoint(stored["snapshot"])
    assert updated["execution"]["completion_rate"] == "0.00000000"
    orders = extra["orders"]
    assert orders["status"] == {"expired": 1, "cancelled": 1}
    assert orders["progress"] == {"within_target": 1, "partial": 1}
    first, second = orders["items"]
    assert first["headroom"] == 100 and first["minimum_shortfall"] == 0
    assert second["reason"] == "stop remainder" and second["minimum_shortfall"] == 50
    assert orders["missing_first_decision"] == [other["id"]]
    assert extra["evidence"]["instruction"]["count"] == 2
    assert extra["evidence"]["prior"]["count"] == 1
    assert extra["evidence"]["distinct_decisions"] == 1
    advance(D2+"T10:00:00")
    for qty in [40, 60]:
        ledger.record_trade(sid, SYMBOL, "buy", qty, "10", clock.advance(), instruction_id=carry["id"])
    advance(D2+"T16:00:00")
    close_job.run(ledger, aid, D2, D2)
    following = read(run, D2)
    assert not any(following["evidence"]["gap_counts"].values())
    assert following["evidence"]["gaps"][0]["decision_id"] == carry["decision"]["decision_id"]
    cohort = following["orders"]
    assert cohort["cohorts"] == dict(created=0, carry_in=1, fills=1, entered_terminal=1, open_at_end=0)
    assert cohort["items"][0]["window_quantity"] == 100
    assert len(cohort["items"][0]["fills"]) == 2


def test_private_after_close_does_not_move_cutoff(weekly, ledger):
    clock, aid, sid, run, advance = weekly
    ledger.add_activity(sid, "no_signal", evidence={"topic": "risk"})
    advance(D1+"T20:10:00")
    close_job.run(ledger, aid, D1, D1)
    late = ledger.add_activity(sid, "no_signal", occurred_at=D1+"T14:01:00", evidence={"topic": "risk"})
    extra = ledger.add_activity(sid, "finished", execution_id="e", summary="after close",
                                evidence={"review_section": "summary"})
    post = ledger.add_activity(sid, "no_signal", occurred_at=D1+"T19:30:00")
    client(ledger, sid)("strategy_activity_add", dict(strategy_id=sid, kind="decision", request_id="wait",
                                                      decisions=[decision(action="defer")]))
    assert read(run)["evidence"]["linked"]["rate"] is None
    result = read(run, view="materials")
    assert {"orders", "evidence", "costs", "html", "signature"}.isdisjoint(result)
    materials = result["materials"]
    assert materials["asset_cutoff"] == materials["behavior_cutoff"] < materials["materials_until"]
    assert materials["late_activity_ids"] == [late["id"]]
    assert "patrols" not in materials and "sections" not in materials
    assert extra["id"] in {a["id"] for a in materials["activities"]}
    assert len(materials["activities"]) == 3 and len(materials["decisions"]) == 1
    earlier = read(run, view="materials", materials_until=D1+"T20:00:00")["materials"]
    assert [a["id"] for a in earlier["activities"]] == earlier["received_after_cutoff"] == [post["id"]]
    assert not earlier["decisions"]
    exact = run("performance_period", view="materials", start=D1+"T09:30:00", as_of=D1+"T15:00:00")
    assert not exact["materials"]["activities"]
    assert code(lambda: read(run, materials_until=clock.at)) == "invalid_input"
    for at in [D1+"T14:59:59", D1+"T20:10:01", D2+"T10:00:00"]:
        assert code(lambda: read(run, view="materials", materials_until=at)) == "invalid_input"
    public = Business(ledger, agent("strategy_read", accounts=[aid]), KEY).call
    for view in ["execution", "materials"]:
        assert code(lambda: public("performance_period", dict(strategy_id=sid, start_date=D1,
                                                             end_date=D1, view=view))) == "forbidden"


def test_gap_counts_distinguish_missing_inputs_and_prices_from_late_evidence(weekly, ledger, monkeypatch):
    clock, aid, sid, run, advance = weekly
    call = client(ledger, sid)
    monkeypatch.setattr(ledger.data, "quotes", lambda *a, **kw: {"prices": {}})
    original = clock.at
    clock.advance()
    call("strategy_activity_add", dict(strategy_id=sid, kind="decision", request_id="record",
                                       occurred_at=original, decisions=[dict(action="buy", symbol=SYMBOL)]))
    call("strategy_activity_add", dict(strategy_id=sid, kind="decision", request_id="hold",
                                       decisions=[decision(action="hold")]))
    advance(D1+"T15:10:00")
    close_job.run(ledger, aid, D1, D1)
    evidence = read(run)["evidence"]
    assert evidence["gap_counts"] == dict(reason=1, thesis=1, invalidation=1, adopted_inputs=2,
                                          retrospective=1, observed_price=2, unverified_position=1)
    assert len(evidence["gaps"]) == 2
    assert read(run, view="summary")["research"]["gap_counts"] == evidence["gap_counts"]


def test_mixed_fees_and_reporting_clocks(weekly, ledger):
    clock, aid, sid, run, advance = weekly
    price = dict(key="reference_price", value="10", source="tick", version="1", unit="CNY", scope=SYMBOL,
                 observed_at=clock.at, available_at=clock.at)
    plan = submit(ledger, clock, sid, "reference", decision=decision(inputs=[price]))
    at = clock.advance()
    clock.advance(5)
    first = ledger.record_trade(sid, SYMBOL, "buy", 60, "10", at, instruction_id=plan["id"],
                                overrides={"commission": "3.00"})
    clock.advance()
    ledger.record_trade(sid, SYMBOL, "buy", 40, "10.1", clock.at, instruction_id=plan["id"])
    payload = dict(security=SYMBOL, side="buy", count=60, price="10", effective_at=at)
    fact = ledger.receive_trade_fact(aid, payload, source="fixture", reason="confirm")
    ledger.resolve_trade_fact(fact["id"], sid, trade_id=first["id"])
    advance(D1+"T15:10:00")
    close_job.run(ledger, aid, D1, D1)
    costs = read(run)["costs"]
    assert costs["by_instruction"] == [dict(instruction_id=plan["id"], actual="3.00", estimated="5.00", total="8.00")]
    assert costs["by_security"][0]["total"] == "8.00"
    assert costs["estimated"] == "5.00" and costs["actual"] == "3.00"
    assert costs["items"][0]["booking_seconds"] == 5 and costs["items"][0]["receipt_seconds"] == 6
    assert costs["items"][1]["receipt_seconds"] is None
    assert costs["estimated_share"] == "0.62500000"
    assert costs["items"][0]["details"]["commission"]["source"] == "actual"
    assert costs["items"][1]["details"]["commission"]["source"] == "estimated"
    assert "prices" not in costs


def test_unlinked_trade_leaves_execution_and_target_unknown(weekly, ledger):
    clock, aid, sid, run, advance = weekly
    trade = ledger.record_trade(sid, SYMBOL, "buy", 100, "4", clock.advance())
    advance(D1+"T15:20:00")
    close_job.run(ledger, aid, D1, D1)
    result = read(run)
    assert result["orders"]["items"] == []
    evidence = result["evidence"]
    item, = evidence["items"]
    assert item["trade_id"] == trade["id"] and item["target_status"] == "unlinked"
    assert item["instruction_id"] is item["decision_id"] is item["linked_after_fill"] is None
    assert all(evidence[key]["count"] == 0 and evidence[key]["total"] == 1
               for key in ("instruction", "linked", "prior", "measurable"))
    assert result["costs"]["by_instruction"][0]["instruction_id"] is None
    assert result["costs"]["estimated"] == trade["total_fees"]


def test_post_link_is_distinct_from_a_late_decision(weekly, ledger):
    clock, aid, sid, run, advance = weekly
    call = client(ledger, sid)

    def decide(key):
        record = call("strategy_activity_add", dict(strategy_id=sid, kind="decision", request_id=key,
                                                    decisions=[decision()]))
        return record["decisions"][0]["decision_id"]

    prior = decide("prior")
    fills = [ledger.record_trade(sid, SYMBOL, "buy", 100, "4", clock.advance()) for _ in range(2)]
    clock.advance()
    late = decide("late")
    for t, d in zip(fills, [prior, late]):
        call("decision_link", dict(strategy_id=sid, decision_id=d, decision_revision=1, trade_id=t["id"],
                                   reason="verified later", request_id=f"link-{d}"))
    # Simulate a migrated event which predates recording of the booking clock.
    with ledger.store.transaction(write=True) as tx:
        row = tx.get("ledger_event", fills[0]["id"])
        tx.update("ledger_event", row["id"], details={k: v for k, v in row["details"].items() if k != "recorded_at"})
    advance(D1+"T16:00:00")
    close_job.run(ledger, aid, D1, D1)
    report = read(run)
    evidence = report["evidence"]
    assert evidence["linked"]["count"] == 2 and evidence["prior"]["count"] == 1
    assert all(t["linked_after_fill"] for t in evidence["items"])
    assert report["costs"]["items"][0]["booking_seconds"] is None
    assert evidence["direct_trade_ids"] == [t["id"] for t in fills]


def test_trade_correction_retracts_verified_completion_without_rebooking(weekly, ledger):
    clock, aid, sid, run, advance = weekly
    plan = submit(ledger, clock, sid, "complete", 100, 100)
    trade = ledger.record_trade(sid, SYMBOL, "buy", 100, "10", clock.advance(), instruction_id=plan["id"])
    advance(D2+"T10:00:00")
    ledger.edit_trade(trade["id"], {"quantity": 60}, correction_reason="corrected quantity")
    advance(D2+"T15:30:00")
    close_job.run(ledger, aid, D1, D2)
    original = read(run)
    assert original["blocked"] and original["orders"]["items"][0]["completion_needs_review"]
    assert original["orders"]["items"][0]["minimum_shortfall"] == 40
    receipt = read(run, D2)
    item, = receipt["orders"]["items"]
    assert item["correction_ids"] == [original["costs"]["items"][0]["corrections"][0]["id"]]
    assert not item["carry_in"] and item["window_quantity"] == 0
    assert receipt["costs"]["total"] == "0.00"


def test_late_unordered_fills_are_visible_without_counting_them_twice(weekly, ledger):
    clock, aid, sid, run, advance = weekly
    trade = ledger.record_trade(sid, SYMBOL, "buy", 100, "10", clock.advance())
    advance(D2+"T10:00:00")
    ledger.edit_trade(trade["id"], {"quantity": 80}, correction_reason="reconcile")
    late = ledger.record_trade(sid, SYMBOL, "buy", 20, "10", D1+"T14:30:00")
    advance(D2+"T15:30:00")
    close_job.run(ledger, aid, D1, D2)
    received = read(run, D2)
    assert received["late_receipts"][0]["event_id"] == late["id"]
    assert received["corrections_received"][0]["trade_id"] == trade["id"]
    assert not received["orders"]["items"] and not received["evidence"]["items"]
    assert received["costs"]["total"] == "0.00"
    assert read(run)["evidence"]["direct_trade_ids"] == [trade["id"], late["id"]]
