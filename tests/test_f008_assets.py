"""Offline regression cases for ordered boundaries, receipts and evidence visibility."""

from datetime import datetime

import pytest

from strathive.core.replay import cycle_at, snapshot_at
from strathive.core.rules import LedgerError, timestamp
from strathive.remote.access import ROLES
from strathive.remote.business import Business
from test_ledger import CUTOFF, FIRST, ledger
from test_market import make_ledger, NOW
from test_remote import KEY, agent, code
from test_strategy_management import Clock, setup_strategy


def actor(app, name, role, **scope):
    return Business(app, agent(*ROLES[role], **scope, name=name), KEY).call


def test_same_instant_exit_has_a_stable_ledger_boundary(tmp_path):
    app, _ = make_ledger(tmp_path)
    app.clock = lambda: NOW
    account = app.open_account("A", "10000", "0.0003", CUTOFF)
    sid = app.create_strategy("same instant")["id"]
    app.start_strategy(sid, account["id"], "10000", FIRST)
    buy = app.record_trade(sid, "600000", "buy", 100, "10", app.now())
    mark = app.liquidate_strategy(sid, 2, "stop")["exit"]
    assert mark["value"] == "10194.99"
    sold = app.record_trade(sid, "600000", "sell", 100, "11", app.now())
    app.close_strategy(sid, app.now())
    result = dict(exploration="194.99", liquidation="-105.56", lifetime="89.43")
    assert app.strategy_performance(sid)["phase_profit"] == result
    app.edit_trade(sold["id"], {"note": "no asset change"}, correction_reason="note")
    assert app.strategy_performance(sid)["phase_profit"] == result
    assert app.strategies(sid)["exit"] == mark
    app.edit_trade(buy["id"], {"price": "9"}, correction_reason="entry changed")
    assert app.strategy_performance(sid)["phase_profit"] == dict(
        exploration="294.99", liquidation="-105.56", lifetime="189.43")
    with app.store.transaction(write=True) as tx:
        tx.remove("exit_cutoff", mark["state_event_id"])
    # A migrated legacy ledger lacks the ordering evidence.
    assert app.strategy_performance(sid)["phase_profit"]["exploration"] is None


def test_rejected_correction_can_be_held_without_posting(ledger):
    clock, account, sid = setup_strategy(ledger)
    steward = actor(ledger, "steward", "assistant", accounts=[account])
    desk = actor(ledger, "desk", "instruction", strategies=[sid])
    manager = actor(ledger, "manager", "strategy", strategies=[sid])
    ledger.record_trade(sid, "159915", "buy", 100, "10", clock.advance())
    sale = ledger.record_trade(sid, "159915", "sell", 100, "11", clock.advance(),
                               external_source="broker", external_trade_id="fill")
    ledger.close_strategy(sid, clock.advance())
    saved = ledger.save_review(sid, kind="performance", offline=True)
    before = ledger.accounts(account)
    correction = dict(trade_id=sale["id"], changes={"quantity": 90}, reason="10 remaining")
    assert code(lambda: desk("trade_correct_preview", correction)) == "ledger_conflict"
    assert steward("issue_query", {"account_id": account})["items"] == []
    assert not ledger.reviews(review_id=saved["id"])["stale"]
    clock.advance()
    args = dict(kind="correction", source="broker", reference="fill", strategy_id=sid,
                occurred_at=sale["effective_at"], reason="quantity 90", evidence="private receipt", request_id="new")
    pending = desk("issue_record", args)
    assert pending["status"] == "pending"
    assert desk("issue_record", dict(args, request_id="retry")) == pending
    assert code(lambda: desk("issue_record", dict(args, request_id="bad", reason="different"))) == "request_conflict"
    assert ledger.reviews(review_id=saved["id"])["stale"]
    assert ledger.strategy_performance(sid)["status"] == "provisional"
    assert ledger.accounts(account) == before
    visible = manager("issue_query", dict(strategy_id=sid))["items"]
    assert len(visible) == 1 and "evidence" not in visible[0] and "account_id" not in visible[0]
    assert code(lambda: manager("issue_query", {"account_id": account})) == "forbidden"
    resolve = dict(account_id=account, issue_id=pending["id"], outcome="withdrawn",
                   evidence="broker verified", request_id="verified")
    assert code(lambda: desk("issue_resolve", resolve)) == "forbidden"
    previous = clock.at
    clock.advance()
    steward("issue_resolve", resolve)
    assert steward("issue_query", dict(account_id=account))["items"] == []
    assert steward("issue_query", dict(account_id=account, known_at=previous))["total"] == 1
    assert code(lambda: steward("issue_resolve", dict(resolve, request_id="again"))) == "revision_conflict"
    assert ledger.strategy_performance(sid)["status"] == "calculated"


def test_strategy_lead_and_account_verified_issue_scope(ledger):
    clock, aid, sid = setup_strategy(ledger)
    second = ledger.create_strategy("other")["id"]
    ledger.start_strategy(second, aid, "0", clock.advance())
    manager = actor(ledger, "manager", "strategy", strategies=[sid])
    steward = actor(ledger, "steward", "assistant", accounts=[aid])
    args = dict(strategy_id=sid, kind="entitlement", occurred_at=clock.at, source="issuer",
                reference="line", evidence="record", reason="please check", request_id="lead")
    proposal = manager("issue_record", args)
    assert proposal["status"] == "lead"
    assert code(lambda: manager("issue_record", dict(args, strategy_id=second))) == "forbidden"
    assert ledger.strategy_performance(sid)["status"] == "calculated"
    issue = steward("issue_record", dict(args, supersedes_id=proposal["id"]))
    assert issue["status"] == "pending"
    assert ledger.strategy_performance(second)["status"] == "calculated"
    assert ledger.strategy_performance(sid)["status"] == "provisional"
    assert "account_id" not in str(manager("issue_query", dict(strategy_id=sid)))


def test_knowledge_time_preserves_unassigned_history_and_rechecks_same_cutoff(ledger):
    clock, aid, sid = setup_strategy(ledger)
    effective = clock.advance()
    at = timestamp("2026-11-02T15:00:00")
    clock.advance(86400)
    payload = dict(security="159915", side="buy", count=100, price="10", effective_at=effective)
    fact = ledger.receive_trade_fact(aid, payload, source="feed", reason="pending")
    ledger.record_reconciliation(aid, "8995", [{"security": "159915", "quantity": 100}],
                                 snapshot_at=at, source="statement")

    def trust(known):
        with ledger.store.transaction() as tx:
            return ledger._trust(tx, tx.get("account", aid), at, known_at=known, strategy_id=sid)[0]

    pending = ledger.now()
    assert trust(at)["latest"] is None and not trust(at)["pending_facts"]
    assert trust(pending)["different"] and trust(pending)["pending_facts"] == [fact["id"]]
    clock.advance()
    resolved = ledger.resolve_trade_fact(fact["id"], sid)
    fixed = ledger.now()
    assert not trust(fixed)["different"] and not trust(fixed)["pending_facts"]
    ledger.move(aid, "deposit", "100", clock.advance())
    assert not trust(ledger.now())["stale"]
    ledger.edit_trade(resolved["resolved_trade_id"], {"quantity": 90}, correction_reason="quantity")
    assert trust(ledger.now())["different"]
    assert not trust(fixed)["different"]
    clock.advance()
    ledger.delete_trade(resolved["resolved_trade_id"], reason="withdrawn")
    assert trust(ledger.now())["pending_facts"] and trust(ledger.now())["different"]
    assert not trust(fixed)["different"] and not trust(fixed)["pending_facts"]
    assert trust(pending)["different"] and trust(pending)["pending_facts"]


def test_weekend_funding_recovery_and_late_trade_invalidates_close(ledger, monkeypatch):
    clock = Clock()
    ledger.clock = clock
    aid = ledger.open_account("A", "150000", "0.0003", CUTOFF)["id"]
    sid = ledger.create_strategy("TWR")["id"]
    ledger.start_strategy(sid, aid, "100000", clock.at)
    ledger.record_trade(sid, "159915", "buy", 10000, "10", clock.advance(), overrides={"commission": "0"})
    monkeypatch.setattr(ledger.data, "clock", clock)
    monkeypatch.setattr(ledger.data, "quotes", lambda symbols, **kw: {"prices": {}})
    monkeypatch.setattr(ledger.data, "recent_prices", lambda *args: {"prices": {}})
    monkeypatch.setattr(ledger.data, "calendar", lambda market: ["2026-11-02", "2026-11-06", "2026-11-09"])
    monkeypatch.setattr(ledger.data, "close_prices", lambda symbols, day: {"prices": {}})
    clock.time = datetime.fromisoformat("2026-11-07T10:00:00+08:00")
    assert ledger.strategy_cash_flow(sid, "allocate", "50000", "weekend", 2)["flow"]["missing"]
    clock.time = datetime.fromisoformat("2026-11-09T16:00:00+08:00")
    assert ledger.pending_valuations() == [sid]

    def close(symbols, day):
        price = "11" if day == "2026-11-06" else "12.6"
        return {"prices": {"SZ.159915": dict(price=price, session_date=day, adjustment="none",
                                            kind="close", provider="fixture", as_of=None)}}
    monkeypatch.setattr(ledger.data, "close_prices", close)
    flow = ledger.complete_valuation(sid)["current"]["cash_flows"][0]
    assert flow["prices"]["SZ.159915"]["session_date"] == "2026-11-06"
    assert flow["prices"]["SZ.159915"]["valuation_rule"] == "cash_flow_close_v1"
    perf = ledger.strategy_performance(sid, as_of=clock.at)
    assert perf["profit"] == "26000.00" and perf["return_rate"] == "0.21000000"
    ledger.record_trade(sid, "159915", "sell", 100, "11", "2026-11-06T15:10:00")
    assert ledger.strategy_performance(sid, as_of=clock.at)["return_rate"] is None


def test_paid_after_reentry_cash_dividend_tax_and_void(ledger):
    clock, account, sid = setup_strategy(ledger)
    steward = actor(ledger, "steward", "assistant", accounts=[account])
    manager = actor(ledger, "manager", "strategy", strategies=[sid])
    buy = ledger.record_trade(sid, "159915", "buy", 100, "10", clock.advance())
    ledger.record_trade(sid, "159915", "sell", 100, "11", clock.advance(86400))
    second = ledger.record_trade(sid, "159915", "buy", 100, "10", clock.advance())
    before = ledger.accounts(account)["current"]
    revision = ledger.strategies(sid)["revision"]
    fields = dict(strategy_id=sid, source="broker", effective_at=clock.advance(), reference="dividend",
                  kind="dividend", security="159915", amount="20", record_date="2026-11-02",
                  ex_date="2026-11-03", entitled_quantity=100, expected_revision=revision, request_id="div")
    post = "asset_adjustment_record"
    assert code(lambda: manager(post, fields)) == "forbidden"
    assert code(lambda: steward(post, dict(fields, entitled_quantity=200))) == "ledger_conflict"
    paid = steward(post, fields)
    assert paid["cycle_start"] == f"trade:{buy['id']}"
    assert steward(post, dict(fields, request_id="retry")) == paid
    assert code(lambda: steward(post, dict(fields, request_id="changed", amount="21"))) == "request_conflict"
    with pytest.raises(LedgerError, match="record-date"):
        ledger.edit_trade(buy["id"], {"quantity": 120}, correction_reason="unresolved")
    tax = steward(post, dict(strategy_id=sid, source="broker", effective_at=clock.advance(), reference="tax",
                             kind="tax", amount="2.50", dividend_id=paid["event_id"],
                             expected_revision=revision+1, request_id="tax"))
    assert tax["cycle_start"] == paid["cycle_start"]
    with ledger.store.transaction() as tx:
        assert cycle_at(tx, account, sid, "SZ.159915", clock.at) == f"trade:{second['id']}"
        current = snapshot_at(tx, account)
    assert current == ledger.accounts(account)["current"]
    assert before["cash"] == "9085.00" and current["cash"] == "9102.50"
    assert current["positions"] == before["positions"]
    assert current["unallocated_cash"] == before["unallocated_cash"]
    results = manager("asset_adjustment_query", dict(strategy_id=sid))
    assert len(results["items"]) == 2 and "account_id" not in str(results) and "broker" not in str(results)
    page = manager("asset_adjustment_query", dict(strategy_id=sid, limit=1))
    follow = dict(strategy_id=sid, limit=1, cursor=page["next_cursor"])
    assert manager("asset_adjustment_query", follow)["items"][0]["event_id"] == tax["event_id"]
    assert code(lambda: steward("asset_adjustment_query", follow)) == "revision_conflict"
    void = dict(strategy_id=sid, event_id=paid["event_id"], expected_revision=revision+2,
                reason="correct", request_id="void")
    assert code(lambda: steward("asset_adjustment_void", void)) == "ledger_conflict"
    prior = ledger.now()
    clock.advance()
    steward("asset_adjustment_void", dict(void, event_id=tax["event_id"], request_id="void-tax"))
    steward("asset_adjustment_void", dict(void, expected_revision=revision+3))
    assert ledger.accounts(account)["current"] == before
    assert code(lambda: manager("asset_adjustment_query", follow)) == "revision_conflict"
    audit = steward("asset_adjustment_query", dict(account_id=account))["items"]
    assert [r["status"] for r in audit] == ["void", "void"]
    with ledger.store.transaction() as tx:
        assert snapshot_at(tx, account, prior, known_at=prior) == current
    assert code(lambda: steward(post, dict(fields, request_id="duplicate"))) == "request_conflict"


def test_receipted_split_costs_across_strategies_and_independent_cash(ledger):
    clock, aid, sid = setup_strategy(ledger)
    other = ledger.create_strategy("other")["id"]
    ledger.move(aid, "deposit", "2000", clock.advance())
    ledger.start_strategy(other, aid, "2000", clock.advance())
    for ident in (sid, other):
        ledger.record_trade(ident, "159915", "buy", 100, "10", clock.advance())
    clock.advance(86400)
    revision = ledger.strategies(sid)["revision"]
    for index, (kind, changed, expected) in enumerate([("split", 100, 200), ("bonus", 50, 250),
                                                      ("consolidation", 150, 100)]):
        ledger.record_adjustment(sid, kind, clock.advance(), "broker", kind, revision+index,
                                 security="159915", record_date="2026-11-02", entitled_quantity=100,
                                 changed_quantity=changed)
        current = ledger.accounts(aid)["current"]
        assert current["positions"][0]["quantity"] == expected + 100
        assert current["cash_occupied"] == "2010.00"
        assert current["strategies"][str(sid)]["cash_occupied"] == "1005.00"
    with pytest.raises(LedgerError, match="invalid quantity"):
        ledger.record_adjustment(sid, "consolidation", clock.advance(), "broker", "bad", revision+3,
                                 security="159915", record_date="2026-11-02", entitled_quantity=100,
                                 changed_quantity=100)
    before = ledger.accounts(aid)["current"]
    for index, kind in enumerate(("income", "fee")):
        ledger.record_adjustment(sid, kind, clock.advance(), "broker", kind, revision+3+index, amount="1.25")
    assert ledger.accounts(aid)["current"] == before


def test_archive_attributes_cash_to_the_original_lot_after_reentry(tmp_path):
    app, _ = make_ledger(tmp_path)
    app.clock = lambda: NOW
    account = app.open_account("A", "10000", "0.0003", CUTOFF)
    sid = app.create_strategy("rights")["id"]
    app.start_strategy(sid, account["id"], "10000", FIRST)
    first = app.record_trade(sid, "159915", "buy", 100, "10", FIRST)
    app.record_trade(sid, "159915", "sell", 100, "11", "2026-11-03T09:30:00")
    second = app.record_trade(sid, "159915", "buy", 100, "10", "2026-11-03T10:00:00")
    dividend = app.record_adjustment(sid, "dividend", "2026-11-03T10:30:00", "broker", "div", 2,
                                     amount="20", security="159915", record_date="2026-11-02", entitled_quantity=100)
    app.record_adjustment(sid, "tax", "2026-11-03T11:30:00", "broker", "tax", 3,
                          amount="2.50", dividend_id=dividend["event_id"])
    app.record_adjustment(sid, "fee", "2026-11-03T12:30:00", "broker", "platform", 4, amount="1")
    steward = actor(app, "steward", "assistant", accounts=[account["id"]])
    period = dict(start_date="2026-11-02", end_date="2026-11-03")
    preview = steward("archive_preview", dict(account_id=account["id"], **period))
    steward("archive_apply", dict(account_id=account["id"], **period,
                                   expected_signature=preview["signature"], request_id="close"))
    positions = steward("position_history", dict(strategy_id=sid, **period))["items"]
    assert positions[-1]["positions"][0]["income"] == "17.50"
    assert positions[-1]["independent_cash"] == "-1.00"
    groups = steward("position_cycles", dict(strategy_id=sid, **period))["items"]
    totals = {row["origin"]: row["cycle_profit"] for row in groups}
    assert totals == {f"trade:{first['id']}": "107.50", f"trade:{second['id']}": "195.00"}
    assert positions[-1]["since_start"]["profit"] == "301.50"


def test_correction_scope_captures_cycle_merge_and_binds_new_reports(tmp_path, monkeypatch):
    from strathive.application.close_job import run
    app, _ = make_ledger(tmp_path)
    app.clock = lambda: NOW
    aid = app.open_account("A", "10000", "0.0003", CUTOFF)["id"]
    sid = app.create_strategy("two cycles")["id"]
    app.start_strategy(sid, aid, "10000", FIRST)
    t1 = app.record_trade(sid, "159915", "buy", 100, "10", FIRST)
    t2 = app.record_trade(sid, "159915", "sell", 100, "11", "2026-11-03T09:30:00")
    t3 = app.record_trade(sid, "159915", "buy", 100, "10", "2026-11-03T10:00:00")
    run(app, aid, "2026-11-02", "2026-11-03")
    unrelated = app.create_strategy("unrelated")["id"]
    app.start_strategy(unrelated, aid, "0", FIRST)
    app.save_review(unrelated, offline=True)
    report = app.save_review(sid, content={"conclusion": "private research"}, offline=True)
    with app.store.transaction() as tx:
        original = tx.find("close_head", account_id=aid)
        generation = tx.get("close_generation", aid)["generation"]
    desk = actor(app, "desk", "instruction", strategies=[sid])
    args = dict(trade_id=t2["id"], reason="correct quantity", changes={"quantity": 90})

    def offline(*args, **kwargs):
        pytest.fail("must not retrieve quotes for a preview")

    with monkeypatch.context() as network:
        for name in ("quotes", "close_prices", "references", "recent_prices"):
            network.setattr(app.data, name, offline)
        preview = desk("trade_correct_preview", args)
    impact = preview["impact"]
    first = f"{sid}/SZ.159915/trade:{t1['id']}"
    second = f"{sid}/SZ.159915/trade:{t3['id']}"
    assert impact["effective_dates"] == ["2026-11-03"] and impact["symbols"] == ["SZ.159915"]
    assert impact["archive_dates"] == ["2026-11-03"]
    assert impact["cycles_before"] == [first, second] and impact["cycles_after"] == [first]
    assert {r["review_id"] for r in impact["reports"]} == {report["id"]}
    assert "private research" not in str(preview) and "account_id" not in str(preview)
    with app.store.transaction() as tx:
        assert original == tx.find("close_head", account_id=aid)
        assert generation == tx.get("close_generation", aid)["generation"]
        assert not tx.find("trade_audit")
    app.save_review(sid, offline=True)
    apply = dict(args, preview_id=preview["preview_id"], request_id="fix")
    assert code(lambda: desk("trade_correct", apply)) == "revision_conflict"
    preview = desk("trade_correct_preview", args)
    apply["preview_id"] = preview["preview_id"]
    result = desk("trade_correct", apply)
    assert result == desk("trade_correct", apply)
    assert len(result["impact"]["reports"]) == 2
    audit_args = dict(trade_id=t2["id"], view="audit")
    history = desk("trade_query", audit_args)
    assert "account_id" in str(history) and "actor" in str(history)
    assert history[0]["previous"]["event_details"]["recorded_at"] == app.now()
    full = actor(app, "admin", "assistant", accounts=[aid])("trade_query", audit_args)
    assert full[0]["account_id"] == aid and full[0]["previous"]["event_details"]["actor"] == "user"


def test_relink_only_does_not_reprice_or_expose_instruction_evidence(ledger):
    clock, aid, sid = setup_strategy(ledger)
    terms = dict(valid_from=clock.at, valid_until="2026-11-02T15:00:00+08:00",
                 quantity_min=1, quantity_max=100)
    instruction = ledger.submit_instruction(sid, "159915", "buy", terms, evidence={"private": "estimate"})
    trade = ledger.record_trade(sid, "159915", "buy", 100, "10", clock.advance())
    desk = actor(ledger, "desk", "instruction", strategies=[sid])
    args = dict(trade_id=trade["id"], reason="link", changes={"instruction_id": instruction["id"]})
    before = ledger.accounts(aid)
    preview = desk("trade_correct_preview", args)
    assert "private" not in str(preview)
    assert not preview["impact"]["asset_replay"] and not preview["impact"]["archive_dates"]
    assert preview["impact"]["cycles_before"] == preview["impact"]["cycles_after"]
    assert ledger.accounts(aid) == before
