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
    extra = ledger.add_activity(sid, "finished", execution_id="e", evidence={"review_section": "summary"})
    client(ledger, sid)("strategy_activity_add", dict(strategy_id=sid, kind="decision", request_id="wait",
          decisions=[decision(action="defer")]))
    result = read(run)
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
    assert costs["estimated"] == "5.00" and costs["actual"] == "3.00"
    assert costs["items"][0]["booking_seconds"] == 5 and costs["items"][0]["receipt_seconds"] == 6
    assert costs["items"][1]["receipt_seconds"] is None
    row, = costs["prices"]["items"]
    assert row["adverse_bps"] == "40.0000" and row["vwap"] == "10.04000000"

