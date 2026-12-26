"""Exercise a standalone Skill as an offline consumer of public business results."""
import json
from pathlib import Path
import subprocess
import sys

from strathive.application import close_job
from strathive.application.assessment import PerformanceStage
from test_f008_periods import D1, D2, SYMBOL, weekly
from test_f008_research import client, decision
from test_ledger import ledger

SCRIPT = Path(__file__).parents[1] / "skills/strathive-manager/scripts/review.py"


def calculate(path, mode, report, *extra, valid=True):
    args = [sys.executable, "-I", str(SCRIPT), mode]
    for i, data in enumerate((report, *extra)):
        file = path / f"local-{i}.json"
        file.write_text(json.dumps(data))
        if i == 2:
            args.append("--prices")
        args.append(str(file))
    process = subprocess.run(args, cwd=path, capture_output=True, text=True)
    if not valid:
        assert process.returncode == 2 and not process.stdout and "Traceback" not in process.stderr
        return
    assert process.returncode == 0, process.stderr
    result = json.loads(process.stdout)
    assert result["report_signature"] == report["signature"]
    return result


def test_exit_close_and_independent_holding_scenario(weekly, ledger, tmp_path):
    ledger.performance_stage = PerformanceStage.REVIEW
    clock, aid, sid, run, advance = weekly
    ledger.record_trade(sid, SYMBOL, "buy", 100, "10", clock.advance())
    advance(D2+"T10:00:00")
    ledger.record_trade(sid, SYMBOL, "sell", 100, "11", clock.advance())
    advance(D2+"T16:00:00")
    close_job.run(ledger, aid, D1, D2)
    scope = dict(start_date=D2, end_date=D2)
    report = run("performance_period", **scope)
    rows = run("position_history", **scope)["items"]
    def hold(*extra, valid=True):
        return calculate(tmp_path, "hold", report, rows, *extra, valid=valid)
    missing = hold()
    assert not missing["complete"] and missing["trading_effect"] is None
    assert missing["items"][0]["unavailable"] == "missing_exit_close"
    mark = dict(symbol=SYMBOL, provider="fixture", price="12", adjustment="none", kind="close",
                currency="CNY", session_date=D2, retrieved_at=clock.at)
    result = hold([mark])
    assert result["static"] == "150.00" and result["trading_effect"] == "-105.00"
    assert result["items"][0]["sell_effect"] == "-105.00"
    # JSON numeric prices and decimal strings use the same half-up rounding.
    for price in (2.67505, "2.67505"):
        assert hold([dict(mark, price=price)])["static"] == "-782.49"
    hold([dict(mark, session_date=D1)], valid=False)
    hold([dict(mark, adjustment="forward")], valid=False)
    hold([dict(mark, retrieved_at=D2+"T17:00:00+08:00")], valid=False)
    event = rows[0]["positions"][0]["cycles"][0]["events"][0]
    original = event["net"]
    event["net"] = "0.00"
    hold([mark], valid=False)
    event["net"] = original
    rows[0]["revision"] += 1
    hold([mark], valid=False)
    assert run("performance_period", **scope)["signature"] == report["signature"]


def test_price_deviation_requires_an_actual_contemporaneous_input(weekly, ledger, tmp_path):
    ledger.performance_stage = PerformanceStage.REVIEW
    clock, aid, sid, run, advance = weekly
    def plan(day, side):
        ref = dict(key="reference_price", value="10", source="book", version="1", unit="CNY", scope=SYMBOL,
                   observed_at=clock.at[:19], available_at=clock.at)
        terms = dict(valid_from=clock.at, valid_until=day+"T14:00:00", quantity_min=100, quantity_max=100)
        return client(ledger, sid)("instruction_submit", dict(strategy_id=sid, security=SYMBOL, side=side,
                request_id=side, terms=terms, decision=decision(action=side, inputs=[ref])))
    buy = plan(D1, "buy")
    for qty, price in [(60, "10"), (40, "10.10")]:
        ledger.record_trade(sid, SYMBOL, "buy", qty, price, clock.advance(), instruction_id=buy["id"])
    advance(D2+"T09:30:00")
    sell = plan(D2, "sell")
    ledger.record_trade(sid, SYMBOL, "sell", 100, "9.90", clock.advance(), instruction_id=sell["id"])
    other = ledger.record_trade(sid, SYMBOL, "buy", 100, "10", clock.advance())
    advance(D2+"T15:10:00")
    close_job.run(ledger, aid, D1, D2)
    report = run("performance_period", start_date=D1, end_date=D2)
    result = calculate(tmp_path, "price", report)
    assert result["unknown_trade_ids"] == [other["id"]]
    assert [(t["vwap"], t["adverse_bps"]) for t in result["items"]] == [
        ("10.04000000", "40.0000"), ("9.90000000", "100.0000")]
    rows = run("position_history", start_date=D1, end_date=D2)["items"]
    held = calculate(tmp_path, "hold", report, rows)
    assert held["static"] == "0.00" and held["trading_effect"] == report["assets"]["period"]["profit"]
    calculate(tmp_path, "hold", dict(report, blocked=True), rows, valid=False)
