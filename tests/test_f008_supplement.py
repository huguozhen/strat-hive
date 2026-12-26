"""Only synthetic ledger data. Replays do not require a broker, network, or delivery."""
from decimal import Decimal

from strathive.application import close_job
from strathive.application.assessment import PerformanceStage
from strathive.remote.business import Business
from test_f008_periods import D1, D2, D3, SYMBOL, save, weekly
from test_f008_research import client, decision
from test_ledger import ledger
from test_remote import KEY, agent, code


def submit(ledger, clock, sid, key, lo=100, hi=200, day=D1, **args):
    terms = dict(valid_from=clock.at, valid_until=day+"T15:00:00", quantity_min=lo, quantity_max=hi)
    return client(ledger, sid)("instruction_submit", dict(strategy_id=sid, security=SYMBOL, side="buy",
                                       terms=terms, request_id=key, **args))


def read(run, day=D1, **options):
    return run("performance_period", start_date=day, end_date=day, supplement=options)["supplement"]


def test_progress_carry_and_unchanged_saved_report(weekly, ledger):
    clock, aid, sid, run, advance = weekly
    ledger.performance_stage = PerformanceStage.REVIEW
    plan = submit(ledger, clock, sid, "expire", decision=decision())
    ledger.record_trade(sid, SYMBOL, "buy", 100, "10", clock.advance(), instruction_id=plan["id"])
    other = submit(ledger, clock, sid, "cancel")
    ledger.record_trade(sid, SYMBOL, "buy", 50, "10", clock.advance(), instruction_id=other["id"])
    ledger.change_instruction(other["id"], "cancel", reason="stop remainder")
    advance(D1+"T15:05:00")
    close_job.run(ledger, aid, D1, D1)
    base = run("performance_period", start_date=D1, end_date=D1)
    saved = save(run, base, "archived")
    assert "supplement" not in base
    advance(D1+"T18:00:00")
    carry = submit(ledger, clock, sid, "carry", 100, 100, D2)
    updated = run("performance_period", start_date=D1, end_date=D1, supplement={})
    extra = updated.pop("supplement")
    assert updated["signature"] == base["signature"] == extra["base_signature"]
    assert updated["sections"] == base["sections"] and not extra["saved"]
    assert not run("review_query", review_id=saved["id"])["stale"]
    assert "supplement" not in run("review_query", review_id=saved["id"])["snapshot"]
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
    cohort = read(run, D2)["orders"]
    assert cohort["cohorts"] == dict(created=0, carry_in=1, fills=1, entered_terminal=1, open_at_end=0)
    assert cohort["items"][0]["window_quantity"] == 100
    assert len(cohort["items"][0]["fills"]) == 2


def test_private_after_close_does_not_move_cutoff(weekly, ledger):
    clock, aid, sid, run, advance = weekly
    ledger.add_activity(sid, "no_signal", evidence={"topic": "risk"})
    advance(D1+"T20:10:00")
    close_job.run(ledger, aid, D1, D1)
    late = ledger.add_activity(sid, "no_signal", occurred_at=D1+"T14:01:00", evidence={"topic": "risk"})
    extra = ledger.add_activity(sid, "finished", execution_id="e", summary="<script>x</script>", evidence={"review_section": "summary"})
    client(ledger, sid)("strategy_activity_add", dict(strategy_id=sid, kind="decision", request_id="wait",
          decisions=[decision(action="defer")]))
    result = read(run, include_html=True)
    assert "&lt;script&gt;x&lt;/script&gt;" in result["html"]
    assert "<script>" not in result["html"] and "未存档" in result["html"]
    assert result["evidence"]["linked"]["rate"] is None
    materials = result["materials"]
    assert materials["late_activity_ids"] == [late["id"]]
    assert materials["patrols"][0]["count"] == 2
    assert materials["sections"]["summary"] == [extra["id"]]
    assert len(materials["activities"]) == 2 and len(materials["decisions"]) == 1
    assert not read(run, materials_until=D1+"T20:00:00")["materials"]["activities"]
    assert code(lambda: read(run, materials_until=D2+"T10:00:00")) == "invalid_input"
    public = Business(ledger, agent("strategy_read", accounts=[aid]), KEY).call
    assert code(lambda: public("performance_period", dict(strategy_id=sid, start_date=D1, end_date=D1,
                                                         supplement={}))) == "forbidden"



def test_only_proven_after_close_method_boundary_is_recovered(weekly, ledger):
    clock, aid, sid, run, advance = weekly
    advance(D1+"T18:00:00")
    changed = ledger.edit_strategy(sid, definition=dict(body="new", parameters=dict(method_label="v6")),
                                   reason="cash switch")
    advance(D2+"T10:00:00")
    ledger.record_trade(sid, SYMBOL, "buy", 100, "10", clock.advance())
    advance(D2+"T16:00:00")
    ledger.edit_strategy(sid, definition=dict(body="third"), reason="holding")
    advance(D3+"T16:00:00")
    close_job.run(ledger, aid, D1, D3)
    report = run("performance_period", start_date=D1, end_date=D3, supplement={})
    assert report["attribution"]["methods"][-1]["reason"] == "missing_change_valuation"
    methods = report["supplement"]["methods"]
    assert methods["versions"][1]["method_label"] == "v6"
    first, second = methods["boundaries"]
    assert first["profit"] == "0.00" and first["cash"] == "10000.00"
    assert second["reason"] == "opening_positions"
    parts = methods["segments"]
    assert parts[1]["version_id"] == changed["version"]["id"]
    assert parts[1]["start"] == first["end"] and parts[1]["profit"] == "195.00"
    assert parts[-1]["reason"] == "missing_change_valuation"
    assert sum(Decimal(p["profit"]) for p in parts) == Decimal(report["assets"]["period"]["profit"])
    assert sum(p["days"] for p in parts) == 3


def test_static_original_lots_and_exited_price(weekly, ledger):
    clock, aid, sid, run, advance = weekly
    ledger.record_trade(sid, SYMBOL, "buy", 100, "10", clock.advance())
    advance(D2+"T10:00:00")
    ledger.record_trade(sid, SYMBOL, "sell", 100, "11", clock.advance())
    advance(D3+"T16:00:00")
    close_job.run(ledger, aid, D1, D3)
    missing = read(run, D2)["holdings"]
    assert missing["items"][0]["unavailable"] == "missing_exit_close"
    assert missing["trading_effect"] is None
    price = dict(symbol=SYMBOL, provider="fixture", price="12", adjustment="none", kind="close",
                 currency="CNY", session_date=D2, retrieved_at=clock.at)
    result = read(run, D2, exit_prices=[price])["holdings"]
    assert result["static"] == "150.00" and result["trading_effect"] == "-105.00"
    assert result["items"][0]["sell_effect"] == "-105.00"
    assert code(lambda: read(run, D2, exit_prices=[dict(price, session_date=D1)])) == "invalid_input"
    original = read(run)["holdings"]["items"][0]
    assert original["static"] == "0.00" and original["trading_effect"] == "45.00"


def test_declared_reference_mixed_fees_and_reporting_clocks(weekly, ledger):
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
    row, = costs["prices"]["items"]
    assert row["adverse_bps"] == "40.0000" and row["vwap"] == "10.04000000"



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
        tx.update("ledger_event", row["id"], details={k:v for k,v in row["details"].items() if k != "recorded_at"})
    advance(D1+"T16:00:00")
    close_job.run(ledger, aid, D1, D1)
    report = read(run)
    evidence = report["evidence"]
    assert evidence["linked"]["count"] == 2 and evidence["prior"]["count"] == 1
    assert all(t["linked_after_fill"] for t in evidence["items"])
    assert report["costs"]["items"][0]["booking_seconds"] is None
    assert report["costs"]["prices"]["unknown_trade_ids"] == [t["id"] for t in fills]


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
    assert item["correction_ids"] and not item["carry_in"] and item["window_quantity"] == 0
    assert receipt["costs"]["total"] == "0.00"


def test_outstanding_broker_order_prevents_cash_inference(weekly, ledger):
    clock, aid, sid, run, advance = weekly
    plan = submit(ledger, clock, sid, "overnight", day=D2)
    with ledger.store.transaction(write=True) as tx:
        ledger.report_order(tx, plan["id"], plan["revision"], plan["execution_ref"], "working", 100, "open")
    advance(D1+"T16:00:00")
    ledger.edit_strategy(sid, definition=dict(body="new"), reason="cash switch")
    advance(D2+"T15:05:00")
    close_job.run(ledger, aid, D1, D2)
    extra = read(run, D2)
    assert extra["methods"]["boundaries"][0]["reason"] == "outstanding_order"
    assert extra["methods"]["segments"][0]["version_id"] is None



def test_sell_below_reference_is_adverse_and_day_close_is_never_substituted(weekly, ledger):
    clock, aid, sid, run, advance = weekly
    original = ledger.record_trade(sid, SYMBOL, "buy", 100, "9", clock.advance())
    advance(D2+"T09:30:00")
    ref = dict(key="reference_price", value="10", source="book", version="1", unit="CNY", scope=SYMBOL,
               observed_at=clock.at, available_at=clock.at)
    terms = dict(valid_from=clock.at, valid_until=D2+"T14:00:00", quantity_min=100, quantity_max=100)
    order = client(ledger, sid)("instruction_submit", dict(strategy_id=sid, security=SYMBOL, side="sell",
        request_id="sell", terms=terms, decision=decision(action="sell", inputs=[ref])))
    ledger.record_trade(sid, SYMBOL, "sell", 100, "9.90", clock.advance(), instruction_id=order["id"])
    advance(D2+"T15:10:00")
    close_job.run(ledger, aid, D1, D2)
    costs = run("performance_period", start_date=D1, end_date=D2, supplement={})["supplement"]["costs"]
    assert costs["prices"]["unknown_trade_ids"] == [original["id"]]
    assert costs["prices"]["items"][0]["adverse_bps"] == "100.0000"
    assert sum(Decimal(t["total"]) for t in costs["by_instruction"]) == Decimal(costs["total"])
