"""F008, using a fixed clock, local catalog and temporary SQLite only."""
from strathive.coordination.proposal import proposal_text
from strathive.core import research
from strathive.core.rules import timestamp
from strathive.remote.access import ROLES
from strathive.remote.business import Business
from test_ledger import ledger
from test_owner_decisions import user_flow, preview, confirm, hire, check
from test_remote import KEY, agent, code
from test_strategy_management import setup_strategy

SYMBOL = "SZ.159915"
END = "2026-11-02T15:00:00+08:00"


def observation(at):
    return dict(source="fixture", key="turnover", value=43, version="v1", unit="days", available_at=at)


def client(ledger, sid):
    return Business(ledger, agent(*ROLES["strategy"], strategies=[sid], name=f"m{sid}"), KEY).call


def decision(**extra):
    return dict(dict(symbol=SYMBOL, action="buy", reason="ETF rotation", thesis="private thesis",
                     invalidation="margin falls", target_quantity=100), **extra)


def test_decision_group_atomic_order_link_and_cross_order_overrun(ledger, monkeypatch):
    clock, aid, sid = setup_strategy(ledger)
    call = client(ledger, sid)
    tick = {"price": "4", "as_of": clock.at, "freshness": "current"}
    monkeypatch.setattr(ledger.data, "quotes", lambda *a, **kw: {"prices": {SYMBOL: tick}})
    basket = [decision(inputs=[observation(clock.at)]), decision(symbol="SH.600000", action="decline")]
    event = dict(strategy_id=sid, request_id="first", kind="decision", decisions=basket, external_event_id="batch-1")
    result = call("strategy_activity_add", event)
    assert len(result["decisions"]) == 2 and not result["decisions"][0]["gaps"]
    ref = result["decisions"][0]["decision_id"]
    assert call("strategy_activity_add", dict(event, request_id="retry")) == result
    assert code(lambda: call("strategy_activity_add",
                            dict(event, request_id="conflict", decisions=basket[:1]))) == "request_conflict"
    order = dict(strategy_id=sid, security=SYMBOL, side="buy", terms=dict(
        valid_from=clock.at, valid_until=END, quantity_min=60, quantity_max=60),
        reason="public", decision_id=ref, decision_revision=1)
    mismatch = dict(order, security="SH.600000", request_id="mismatch")
    assert code(lambda: call("instruction_submit", mismatch)) == "ledger_conflict"
    assert ledger.instructions(strategy_id=sid) == []
    for i in range(2):
        plan = call("instruction_submit", dict(order, request_id=f"order-{i}"))
        assert "private thesis" not in str(plan)
        ledger.record_trade(sid, SYMBOL, "buy", 60, "4", clock.advance(), instruction_id=plan["id"])
    report = call("decision_query", dict(strategy_id=sid, decision_id=ref))
    assert len(report["items"]) == 1
    execution, = report["executions"]
    assert execution["quantity_over_target"] == 20 and execution["filled_quantity"] == 120
    assert len(set(r["cycle_id"] for r in execution["fills"])) == 1
    with ledger.store.transaction() as tx:
        totals = research.summary(tx, sid, timestamp(order["terms"]["valid_from"]), ledger.now())["totals"]
    assert totals["groups"] == 1 and totals["first_decisions"] == 2 and totals["decision_overruns"] == 1
    account = Business(ledger, agent("strategy_read", "account_read", accounts=[aid]), KEY).call
    assert "private thesis" in str(account("decision_query", dict(strategy_id=sid)))
    activities = dict(strategy_id=sid, view="activities")
    assert account("strategy_query", activities) == call("strategy_query", activities)
    assert "private thesis" not in str(account("instruction_query", dict(strategy_id=sid)))


def test_instruction_revision_and_backdated_evidence(ledger, monkeypatch):
    clock, _, sid = setup_strategy(ledger)
    call = client(ledger, sid)
    original = clock.at
    args = dict(strategy_id=sid, security=SYMBOL, side="buy", request_id="submit", decision=decision(),
                terms=dict(valid_from=original, valid_until=END, quantity_min=50, quantity_max=100))
    order = call("instruction_submit", args)
    assert call("instruction_submit", args) == order
    ref = order["decision"]["decision_id"]
    clock.advance()
    rev = dict(instruction_id=order["id"], terms=dict(args["terms"], quantity_max=80), reason="adjust",
               request_id="revise", expected_revision=1,
               decision=decision(decision_id=ref, expected_revision=1, target_quantity=80))
    assert call("instruction_revise", rev)["decision"]["revision"] == 2
    assert code(lambda: call("instruction_revise", dict(rev, request_id="bad",
                expected_revision=2))) == "revision_conflict"
    assert ledger.instructions(order["id"])["revision"] == 2
    clock.advance()
    post = dict(strategy_id=sid, kind="decision", occurred_at=original, request_id="late",
                decisions=[decision(action="hold", inputs=[observation(original)])])
    call("strategy_activity_add", post)
    rows = call("decision_query", dict(strategy_id=sid))
    assert len(rows["items"]) == 3
    assert rows["items"][1]["payload"]["inputs"][0]["provenance"] == "retrospective"
    first = call("decision_query", dict(strategy_id=sid, limit=1))
    assert call("decision_query", dict(strategy_id=sid, limit=1, cursor=first["next_cursor"]))["items"][0] == rows["items"][1]
    assert code(lambda: call("decision_query", dict(strategy_id=sid, decision_id=ref,
                                                   cursor=first["next_cursor"]))) == "revision_conflict"
    ledger.transition(sid, "paused")
    assert code(lambda: call("strategy_activity_add", dict(post, request_id="paused", occurred_at=clock.at))) == "ledger_conflict"


def test_direct_fill_association_once_and_corrections(ledger):
    clock, _, sid = setup_strategy(ledger)
    call = client(ledger, sid)
    record = call("strategy_activity_add", dict(strategy_id=sid, kind="decision", request_id="buy",
                                               decisions=[decision()]))
    trade = ledger.record_trade(sid, SYMBOL, "buy", 100, "4", clock.advance())
    link = dict(strategy_id=sid, decision_id=record["decisions"][0]["decision_id"], decision_revision=1,
                trade_id=trade["id"], reason="matched receipt", request_id="link")
    def execution():
        return call("decision_query", dict(strategy_id=sid))["executions"][0]
    assert execution()["filled_quantity"] == 0
    first = call("decision_link", link)
    assert execution()["filled_quantity"] == 100
    ledger.edit_trade(trade["id"], {"quantity": 90}, correction_reason="fix")
    assert execution()["filled_quantity"] == 90
    unlink = dict(link, decision_id=None, decision_revision=None, request_id="unlink")
    assert code(lambda: call("decision_link", unlink)) == "revision_conflict"
    call("decision_link", dict(unlink, expected_link_id=first["id"]))
    assert execution()["filled_quantity"] == 0
    ledger.delete_trade(trade["id"], reason="voided")
    assert not execution()["fills"]


def test_hypothesis_lifecycle_extraction_cross_strategy_scope_and_period_membership(ledger):
    clock, _, sid = setup_strategy(ledger)
    call = client(ledger, sid)
    before = call("strategy_activity_add", dict(strategy_id=sid, request_id="source", kind="decision",
                                                decisions=[decision(action="decline")]))
    ref = before["decisions"][0]["decision_id"]
    first = clock.at
    claim = dict(decision_id=ref, decision_revision=1, due_at=END, event="quarterly data",
                 condition="turnover under 45 days")
    new = dict(strategy_id=sid, request_id="extract", operation="extract", record=claim)
    saved = call("hypothesis_record", new)
    hid = saved["hypothesis_id"]
    assert saved["payload"]["thesis"] == "private thesis"
    assert saved["payload"]["original_received_at"] == timestamp(first)
    other = ledger.create_strategy("other")["id"]
    assert code(lambda: client(ledger, other)("hypothesis_record", dict(new, strategy_id=other))) == "not_found"
    assert not call("hypothesis_query", dict(strategy_id=sid, due_only=True))["items"]
    observed = clock.advance()
    event = dict(strategy_id=sid, request_id="event", operation="observe", record=dict(
        hypothesis_id=hid, expected_revision=1, inputs=[observation(observed)]))
    assert call("hypothesis_record", event)["due_at"] == timestamp(observed)
    due, = call("hypothesis_query", dict(strategy_id=sid, due_only=True))["items"]
    assert due["hypothesis_id"] == hid and not due["waiting_for_publication"]
    assert code(lambda: call("hypothesis_record", dict(event, request_id="stale"))) == "revision_conflict"
    clock.advance()
    verified = dict(strategy_id=sid, request_id="met", operation="verify", record=dict(
        hypothesis_id=hid, expected_revision=2, reason="43 days", result="met", inputs=[observation(observed)]))
    call("hypothesis_record", verified)
    with ledger.store.transaction() as tx:
        past = research.summary(tx, sid, timestamp(first), timestamp(observed))
        current = research.summary(tx, sid, timestamp(first), ledger.now())
    assert past["due"] == [hid] and current["due"] == []
    assert past["totals"]["pending"] == current["totals"]["met"] == 1
    assert len(current["hypotheses"][0]["history"]) == 3
    assert not ledger.strategies(sid)["current"]["positions"]


def test_user_adoption_explicit_signed_version_and_retirement(user_flow, ledger):
    clock, sid, owner, advisor = user_flow
    assignment = hire(user_flow)
    by = advisor.principal.name
    note = dict(thesis="explicit claim", invalidation="too much risk", due_at=END)
    created = advisor.call("hypothesis_record", dict(strategy_id=sid, request_id="hyp", operation="create", record=note))
    ref = dict(hypothesis_id=created["hypothesis_id"], revision=1)
    review = advisor.call("advisory_check", check(sid, thesis="assistant only"))
    assert "observed" in review and review["observed"]["net_assets"] == "10000.00"
    start = clock.advance()
    data = dict(intent_id=1, revision=1, decision="defer")
    confirm(owner, clock, preview(owner, sid, "respond", data, by), 4)
    clock.advance()
    proposal = preview(owner, sid, "respond", dict(data, decision="accept", adoption=dict(hypotheses=[ref])), by)
    text = proposal_text(proposal["ticket"], "T")
    assert "explicit claim" in text and "assistant only" not in text
    confirm(owner, clock, proposal, 5)
    rows = advisor.call("decision_query", dict(strategy_id=sid))["items"]
    assert [r["action"] for r in rows] == ["defer", "buy"]
    assert rows[0]["decision_id"] == rows[1]["decision_id"]
    assert not rows[0]["payload"]["hypotheses"] and "thesis" not in rows[1]["payload"]
    assert rows[1]["payload"]["hypotheses"][0]["thesis"] == note["thesis"]
    with ledger.store.transaction() as tx:
        report = research.summary(tx, sid, timestamp(start), ledger.now())
    assert report["totals"]["first_decisions"] == 1 and report["totals"]["revisions"] == 1
    owner.call("owner_assignment", dict(assignment, active=False, request_id="retire"))
    assert code(lambda: advisor.call("hypothesis_query", dict(strategy_id=sid))) == "forbidden"
    personal = dict(decision=decision(action="hold", hypotheses=[ref]))
    proposal = preview(owner, sid, "decision", personal)
    assert "不发指令" in proposal_text(proposal["ticket"], "code")
    assert confirm(owner, clock, proposal, 6)["result"]["decision_id"]
    data = dict(operation="track", record=dict(hypothesis_id=ref["hypothesis_id"], expected_revision=1,
                                               tracking="stopped", reason="done"))
    assert confirm(owner, clock, preview(owner, sid, "hypothesis", data), 7)["result"]["tracking"] == "stopped"
    assert not ledger.instructions(strategy_id=sid)
    assert code(lambda: preview(owner, sid, "decision", dict(decision=decision()))) == "invalid_input"


def test_adoption_follows_only_the_confirmed_cycle_and_old_record_can_be_read(ledger, monkeypatch):
    clock, _, sid = setup_strategy(ledger)
    call = client(ledger, sid)
    claim = call("hypothesis_record", dict(strategy_id=sid, operation="create", request_id="hyp",
                                         record=dict(thesis="claim", invalidation="mispricing",
                                                     symbols=[SYMBOL], due_at=END)))
    adopted = dict(hypothesis_id=claim["hypothesis_id"], revision=1)
    ticker = {"price": "4", "as_of": clock.at, "freshness": "current"}
    monkeypatch.setattr(ledger.data, "quotes", lambda *a, **kw: {"prices": {SYMBOL: ticker}})
    acquired = ledger.record_trade(sid, SYMBOL, "buy", 100, "4", clock.advance())
    hold = dict(symbol=SYMBOL, action="hold", reason="still true", hypotheses=[adopted])
    call("strategy_activity_add", dict(strategy_id=sid, kind="decision", request_id="hold", decisions=[hold]))
    view = call("decision_query", dict(strategy_id=sid))["items"][0]["payload"]
    assert view["environment"]["weights"][SYMBOL] == "0.04002001"
    def current():
        return call("hypothesis_query", dict(strategy_id=sid))["items"][0]
    cycle = f"{sid}/{SYMBOL}/trade:{acquired['id']}"
    assert current()["current_positions"] == {SYMBOL: cycle}
    ledger.record_trade(sid, SYMBOL, "sell", 100, "5", clock.advance())
    ledger.record_trade(sid, SYMBOL, "buy", 100, "5", clock.advance())
    assert current()["current_positions"] == {}
    assert current()["applications"][0]["cycles"] == [cycle]


def test_private_inputs_and_future_data_rollback(ledger):
    clock, _, sid = setup_strategy(ledger)
    call = client(ledger, sid)
    payload = dict(strategy_id=sid, security=SYMBOL, side="buy", request_id="bad", decision=decision(),
                   terms=dict(valid_from=clock.at, valid_until=END, quantity_min=100, quantity_max=100))
    assert code(lambda: call("instruction_submit", dict(payload, evidence=dict(
        data_v1=[observation(END)])))) == "invalid_input"
    assert not ledger.instructions(strategy_id=sid)
    assert not call("decision_query", dict(strategy_id=sid))["items"]
    request = dict(payload, request_id="good", evidence=dict(data_v1=[observation(clock.at)]))
    plan = call("instruction_submit", request)
    assert "turnover" not in str(plan)
    row = call("decision_query", dict(strategy_id=sid))["items"][0]
    assert row["payload"]["inputs"][0]["key"] == "turnover"


def test_checked_and_accepted_are_separate_with_actual_weights_and_user_choice(user_flow, ledger, monkeypatch):
    clock, sid, owner, advisor = user_flow
    hire(user_flow)
    ledger.record_trade(sid, "SH.600000", "buy", 100, "10", clock.advance())
    quote = {"price": "11", "as_of": clock.at, "freshness": "current"}
    monkeypatch.setattr(ledger.data, "quotes", lambda *a, **kw: {"prices": {"SH.600000": quote}})
    review = advisor.call("advisory_check", check(sid, thesis="adopted by owner", invalidation="wrong"))
    assert review["observed"]["weights"]["SH.600000"] != review["weight_after"]
    proposal = preview(owner, sid, "respond", dict(intent_id=1, revision=1, decision="accept",
                        adoption=dict(adopt_check=True)), advisor.principal.name)
    assert "adopted by owner" in proposal_text(proposal["ticket"], "code")
    clock.advance()
    quote["price"] = "12"
    confirm(owner, clock, proposal, 8)
    record = advisor.call("decision_query", dict(strategy_id=sid))["items"][0]["payload"]
    assert record["actor"] == "user" and record["thesis"] == "adopted by owner"
    assert record["checked_environment"]["prices"]["SH.600000"]["price"] == "11"
    assert record["environment"]["prices"]["SH.600000"]["price"] == "12"
    assert record["scenario_price"] == "10"
    assert not ledger.instructions(strategy_id=sid)


def test_research_shared_in_activities_reports_and_recovered_receipts(user_flow, ledger):
    clock, sid, owner, advisor = user_flow
    aid = ledger.strategies(sid)["account_id"]
    confirm(owner, clock, preview(owner, sid, "claim", {}), 1)
    start = clock.advance()
    main = Business(ledger, agent(*ROLES["assistant"], name="main", all_objects=True), KEY).call
    args = check(sid, thesis="internal research")
    original = main("advisory_check", args)
    assert "observed" in original and main("advisory_check", args) == original
    report = dict(strategy_id=sid, request_id="old", offline=True, content=dict(conclusion="private conclusion"))
    old = main("review_save", report)
    assert "internal research" in str(old["snapshot"]["execution"]["activities"])

    # An account reader sees research without gaining the advisor mandate.
    scoped = Business(ledger, agent("strategy_read", "strategy_manage", accounts=[aid], name="main"), KEY).call
    assert "observed" in str(scoped("advisory_query", dict(strategy_id=sid)))
    assert code(lambda: scoped("advisory_check", args)) == "forbidden"
    owner.call("owner_assignment", dict(strategy_id=sid, agent=advisor.principal.name, active=True, request_id="hire"))
    # A new advisor does not invalidate the owner's original receipt.
    assert main("advisory_check", args) == original
    assert code(lambda: scoped("advisory_check", dict(args, request_id="another"))) == "forbidden"
    archive = advisor.call("advisory_review_save", dict(report, start=start, as_of=clock.advance()))
    assert "internal research" in str(archive["snapshot"]["advisory"])
    assert "observed" in str(advisor.call("advisory_query", dict(strategy_id=sid)))
    daily = Business(ledger, agent("deployment", all_objects=True), KEY).call
    rows = scoped("strategy_query", dict(strategy_id=sid, view="activities"))
    assert any(row["kind"] == "advisory_check" for row in rows)
    for visible in (rows, scoped("review_save", report), scoped("review_query", dict(strategy_id=sid)),
                    scoped("review_query", dict(strategy_id=sid, review_id=archive["id"])),
                    daily("daily_report", dict(day=clock.at[:10], offline=True))):
        assert "internal research" in str(visible)
    assert "private conclusion" in str(scoped("review_query", dict(strategy_id=sid)))
    assert "internal research" in str(advisor.call("review_query", dict(strategy_id=sid, review_id=old["id"])))


def test_account_activity_coverage_includes_last_event(ledger):
    clock, aid, sid = setup_strategy(ledger)
    ledger.configure_monitoring(sid, {"mode": "external", "interval_seconds": 60})
    call = client(ledger, sid)
    call("strategy_activity_add", dict(strategy_id=sid, request_id="d", kind="decision", decisions=[decision()],
                                      evidence={"key": "secret evidence"}, summary="sensitive summary"))
    account = Business(ledger, agent("strategy_read", "account_write", accounts=[aid]), KEY).call
    detail = dict(strategy_id=sid, view="monitoring", offline=True)
    assert "secret evidence" in str(call("strategy_query", detail))
    daily = Business(ledger, agent("deployment", all_objects=True), KEY).call
    for visible in (account("strategy_query", detail), account("strategy_query", dict(strategy_id=sid)),
                    account("valuation_complete", dict(strategy_id=sid, request_id="complete")),
                    daily("daily_report", dict(day=clock.at[:10], offline=True))):
        assert "last_activity" in str(visible)
        assert "secret evidence" in str(visible)
        assert "sensitive summary" in str(visible)


def test_target_evidence_at_each_fill_survives_later_revision_and_rechecks_corrections(ledger):
    clock, _, sid = setup_strategy(ledger)
    call = client(ledger, sid)
    start = clock.at
    args = dict(strategy_id=sid, kind="decision", decisions=[decision()], request_id="target")
    ref = call("strategy_activity_add", args)["decisions"][0]["decision_id"]
    order = dict(strategy_id=sid, security=SYMBOL, side="buy", terms=dict(
        valid_from=start, valid_until=END, quantity_min=60, quantity_max=60),
        reason="part", decision_id=ref, decision_revision=1)
    trades = []
    for i in range(2):
        plan = call("instruction_submit", dict(order, request_id=f"order-{i}"))
        trades.append(ledger.record_trade(sid, SYMBOL, "buy", 60, "4", clock.advance(), instruction_id=plan["id"]))

    def summary(since=start):
        with ledger.store.transaction() as tx:
            return research.summary(tx, sid, timestamp(since), ledger.now())

    # A later change can share the effective timestamp with the last receipt.
    call("strategy_activity_add", dict(args, request_id="later", decisions=[
        decision(decision_id=ref, expected_revision=1, target_quantity=120)]))
    view = summary()
    item, = view["executions"]
    assert [f["quantity_over_target"] for f in item["fills"]] == [0, 20]
    assert item["target_quantity"] == 120 and item["remaining_quantity"] == 0
    assert item["quantity_over_target"] == 20 and view["totals"]["decision_overruns"] == 1
    changed = clock.advance()
    assert summary(changed)["totals"]["decision_overruns"] == 0

    ledger.edit_trade(trades[1]["id"], {"quantity": 40}, correction_reason="verified")
    assert summary()["totals"]["decision_overruns"] == 0
    # The later increase now applies to the next fill and the cumulative total.
    plan = call("instruction_submit", dict(order, request_id="new", decision_revision=2))
    ledger.record_trade(sid, SYMBOL, "buy", 20, "4", clock.advance(), instruction_id=plan["id"])
    item, = summary(changed)["executions"]
    assert item["fills"][-1]["target_revision"] == 2
    assert item["fills"][-1]["quantity_over_target"] == 0
    assert [f["cumulative_quantity"] for f in item["fills"]] == [60, 100, 120]


def test_target_coverage_distinguishes_missing_and_late(ledger):
    clock, _, sid = setup_strategy(ledger)
    call = client(ledger, sid)
    start = clock.at
    no_target = decision()
    no_target.pop("target_quantity")
    args = dict(strategy_id=sid, kind="decision", decisions=[decision(), no_target], request_id="original")
    refs = call("strategy_activity_add", args)["decisions"]
    fills = [ledger.record_trade(sid, SYMBOL, "buy", 100, "4", clock.advance()) for _ in range(3)]
    clock.advance()
    late = call("strategy_activity_add", dict(args, request_id="late", occurred_at=start, decisions=[decision()]))
    for i, (trade, ref) in enumerate(zip(fills, refs + late["decisions"], strict=True)):
        call("decision_link", dict(strategy_id=sid, decision_id=ref["decision_id"], decision_revision=1,
                                   trade_id=trade["id"], reason="confirmed", request_id=f"link-{i}"))
    with ledger.store.transaction() as tx:
        view = research.summary(tx, sid, timestamp(start), ledger.now())
    assert view["target_coverage"] == dict(assessed=[fills[0]["id"]], missing_target=[fills[1]["id"]],
                                            invalid_decision=[fills[2]["id"]], needs_review=[])
    assert [e["quantity_over_target"] for e in view["executions"]] == [0, None, None]


def test_effective_user_response_shared_by_research_and_advisor(user_flow, ledger):
    clock, sid, owner, advisor = user_flow
    hire(user_flow)
    by = advisor.principal.name
    start = clock.at
    advisor.call("advisory_check", check(sid))
    key = dict(intent_id=1, revision=1)
    first = dict(key, decision="accept", valid_until="2026-11-02T09:30:02+08:00")
    confirm(owner, clock, preview(owner, sid, "respond", first, by), 2)
    within = clock.advance()
    expired = clock.advance()
    clock.advance()
    confirm(owner, clock, preview(owner, sid, "respond", dict(key, decision="withdraw"), by), 3)
    withdrawn = clock.advance()
    clock.advance()
    confirm(owner, clock, preview(owner, sid, "respond", dict(key, decision="accept"), by), 4)
    for i, when in enumerate([within, expired, withdrawn, clock.advance()], 10):
        trade = ledger.record_trade(sid, "SH.600000", "buy", 10, "10", when)
        confirm(owner, clock, preview(owner, sid, "link", dict(key, trade_id=trade["id"]), by), i)
    period = advisor.call("performance_period", dict(strategy_id=sid, start=start, as_of=clock.at))
    fills = period["research"]["executions"][0]["fills"]
    assert [f["revision"] for f in fills] == [1, 1, 1, 3]
    assert [f["target_status"] for f in fills] == ["missing_target", "invalid_decision",
                                                     "invalid_decision", "missing_target"]
    for section in (period["advisory"]["trades"], fills):
        assert [f["prior_decision"] for f in section] == [True, True, False, True]
        assert [f["outside_validity"] for f in section] == [False, True, False, False]
        assert section[2]["prior_response"] == "withdraw" and section[2]["prior_acceptance_id"]


def test_confirmed_adoption_pins_observed_deadline_and_verification(user_flow, ledger):
    clock, sid, owner, advisor = user_flow
    hire(user_flow)
    by = advisor.principal.name

    def record(op, **note):
        return advisor.call("hypothesis_record", dict(strategy_id=sid, request_id=op, operation=op, record=note))

    claim = record("create", thesis="improving", condition="below 40", event="release", due_at=END)
    hid = claim["hypothesis_id"]
    observed = clock.advance()
    record("observe", hypothesis_id=hid, expected_revision=1, inputs=[observation(observed)])
    clock.advance()
    record("verify", hypothesis_id=hid, expected_revision=2, result="missed", reason="too slow",
           inputs=[observation(observed)])
    clock.advance()
    record("track", hypothesis_id=hid, expected_revision=3, tracking="paused", reason="archived")
    advisor.call("advisory_check", check(sid))

    def propose(version):
        adoption = dict(hypotheses=[dict(hypothesis_id=hid, revision=version)])
        data = dict(intent_id=1, revision=1, decision="accept", adoption=adoption)
        return preview(owner, sid, "respond", data, by)

    assert "too slow" not in proposal_text(propose(1)["ticket"], "A")
    proposal = propose(3)
    pinned, = proposal["ticket"]["facts"]["research"]["hypotheses"]
    assert pinned["due_at"] == timestamp(observed) and pinned["original_due_at"] == timestamp(END)
    assert pinned["result"] == "missed" and pinned["tracking"] == "tracking"
    assert pinned["verification"]["inputs"][0]["value"] == 43
    text = proposal_text(proposal["ticket"], "B")
    assert "未达到" in text and "too slow" in text and "09:30:01" in text
    later = proposal_text(propose(4)["ticket"], "C")
    assert "暂停跟踪" in later and "too slow" in later
    confirm(owner, clock, proposal, 2)
    stored = advisor.call("decision_query", dict(strategy_id=sid))["items"][0]["payload"]
    assert stored["hypotheses"] == [pinned]


def test_only_pre_registered_criteria_count_toward_outcomes(ledger):
    clock, _, sid = setup_strategy(ledger)
    call = client(ledger, sid)
    start = clock.at
    due = "2026-11-02T09:30:02+08:00"
    notes = [dict(), dict(event="release", condition=" "), dict(condition="below 45"), dict(invalidation="over 45")]
    claims = [call("hypothesis_record", dict(strategy_id=sid, request_id=f"claim-{i}", operation="create",
                                             record=dict(thesis="improving", due_at=due, **note)))
              for i, note in enumerate(notes)]
    clock.advance(3)
    for i, claim in enumerate(claims):
        record = dict(hypothesis_id=claim["hypothesis_id"], expected_revision=1, result="met", reason="43",
                      inputs=[observation(start if i == 2 else due)])
        call("hypothesis_record", dict(strategy_id=sid, request_id=f"verify-{i}", operation="verify", record=record))
    with ledger.store.transaction() as tx:
        view = research.summary(tx, sid, timestamp(start), ledger.now())
    assert [r["criteria_status"] for r in view["hypotheses"]] == ["missing", "missing", "retrospective", "prior"]
    assert all(r["result"] == "met" for r in view["hypotheses"])
    assert view["totals"]["met"] == 1 and view["totals"]["unscored_hypotheses"] == 3
