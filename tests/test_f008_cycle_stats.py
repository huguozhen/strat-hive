"""Close-only cycle statistics, reconciled to archived ledger events."""
from strathive.application import archive, close_job
from test_f008_archive import D1, D2, D3, D4, ETF, FIRST, SECOND, book, ledger, sample


def test_closed_and_reopened_rounds_distinguish_cash_turnover_from_profit(book):
    app, aid, sid, _ = book
    sample(app, sid)
    payout = app.record_adjustment(sid, "dividend", D4+"T09:00:00", "receipt", "A", 2, amount="100",
                                   security=ETF, record_date=D2, entitled_quantity=200)
    app.record_adjustment(sid, "tax", D4+"T09:01:00", "receipt", "B", 3, amount="5", dividend_id=payout["event_id"])
    close_job.run(app, aid, D1, D4)
    with app.store.transaction() as tx:
        previous, current = archive.period(tx, sid, D1, D4)["positions"][0]["cycles"]
        tail = archive.cycles(archive.history(tx, sid, D4, D4))[0]
    assert previous["holding_days"] == previous["held_closes"] == 2
    assert not previous["truncated_start"] and not previous["truncated_end"]
    assert previous["peak_exposure"] == "2400.00" and previous["peak_exposure_date"] == D2
    assert previous["peak_contribution"] == "395.00" and previous["peak_contribution_date"] == D2
    assert previous["exit_profit"] == "185.00" and previous["cycle_profit"] == "280.00"
    assert previous["income"] == "95.00" and previous["giveback"] == "115.00"
    assert previous["buy_amount"] == "2000.00" and previous["sell_amount"] == "2200.00"
    assert previous["turnover_amount"] == "4200.00" and previous["fees"] == "15.00"
    assert previous["additions"] == 0 and previous["reductions"] == 1
    assert current["truncated_end"] and not current["truncated_start"] and current["holding_days"] == 1
    assert current["peak_exposure"] == "1080.00" and current["held_closes"] == 2
    assert tail["truncated_start"] and tail["turnover_amount"] == "0.00" and tail["held_closes"] == 0
    assert tail["exit_profit"] is None and tail["holding_days"] == 2


def test_missing_price_suppresses_extrema_not_known_trades_or_lifetime(book):
    app, aid, sid, prices = book
    app.record_trade(sid, ETF, "buy", 100, "10", FIRST)
    app.record_trade(sid, ETF, "buy", 100, "11", SECOND)
    del prices[D2]
    close_job.run(app, aid, D1, D3)
    with app.store.transaction() as tx:
        whole = archive.period(tx, sid, D1, D3)["positions"][0]["cycles"][0]
        tail = archive.cycles(archive.history(tx, sid, D2, D3))[0]
    assert whole["missing_close_dates"] == [D2] and whole["additions"] == 1
    assert whole["peak_exposure"] is whole["peak_contribution"] is whole["giveback"] is None
    assert whole["turnover_amount"] == "2100.00" and whole["fees"] == "10.00"
    assert whole["cycle_profit"] == whole["period_profit"] == "50.00"
    assert tail["holding_days"] == 2 and tail["held_closes"] == 2
    assert tail["truncated_start"] and tail["truncated_end"] and tail["turnover_amount"] == "1100.00"


def test_intraday_flat_has_no_close_exposure_or_synthetic_zero_peak(book):
    app, aid, sid, _ = book
    app.record_trade(sid, ETF, "buy", 100, "10", FIRST)
    app.record_trade(sid, ETF, "sell", 100, "10", FIRST)
    close_job.run(app, aid, D1, D1)
    with app.store.transaction() as tx:
        cycle = archive.cycles(archive.history(tx, sid, D1, D1))[0]
    assert cycle["holding_days"] == cycle["held_closes"] == 0
    assert cycle["peak_exposure"] == cycle["giveback"] == "0.00"
    assert cycle["peak_contribution"] == cycle["exit_profit"] == "-10.00"
    assert cycle["turnover_amount"] == "2000.00"
