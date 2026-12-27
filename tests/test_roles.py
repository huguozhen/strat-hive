import pytest

from strathive.core.rules import LedgerError
from strathive.remote import access
from strathive.remote.business import Business
from test_ledger import ledger
from test_remote import KEY, code
from test_strategy_management import setup_strategy


def test_separate_roles_and_scopes(ledger):
    clock, account, sid = setup_strategy(ledger)
    config = {}
    def role(name, **scope):
        token = access.grant(config, name, [], roles=[name], **scope)
        return access.authenticate(config, token)

    assistant = role("assistant", all_objects=True)
    desk = role("instruction", all_objects=True)
    manager = role("strategy", strategies=[sid])
    assert desk.http_tools == access.READ_TOOLS
    assert "pending_fill_resolve" not in assistant.tools
    assert "trade_record" in desk.tools
    assert not (desk.tools & {"strategy_set_state", "strategy_start", "strategy_close", "instruction_submit"})
    assert "instruction_transition" not in assistant.tools
    for identity, tool in [(assistant, "trade_record"), (desk, "strategy_set_state"), (manager, "trade_record")]:
        assert code(lambda: Business(ledger, identity, KEY).call(tool, {})) == "forbidden"
    assert code(lambda: Business(ledger, manager, KEY).call("strategy_query", {"strategy_id": sid+1})) == "not_found"
    result = Business(ledger, assistant, KEY).call("strategy_set_state", dict(
        strategy_id=sid, status="paused", expected_revision=ledger.strategies(sid)["revision"],
        request_id="pause", reason="test"))
    assert result["status"] == "paused"
    for scope in [dict(), dict(strategies=[sid, sid+1]), dict(all_objects=True),
                  dict(strategies=[sid], accounts=[account])]:
        with pytest.raises(LedgerError):
            role("strategy", **scope)
    for roles in [["assistant", "instruction"], ["steward"]]:
        with pytest.raises(LedgerError):
            access.grant(config, "mixed", [], roles=roles)
    with pytest.raises(LedgerError):
        access.principal("bad", dict(config["agents"]["strategy"], all_objects=True))


def test_strategy_fee_schedule_and_estimate(ledger):
    clock, account, sid = setup_strategy(ledger)
    manager = Business(ledger, access.Principal("manager", frozenset({"strategy_read"}), strategies={sid}), KEY)
    def fees(**kwargs):
        return manager.call("strategy_fee_query", dict(strategy_id=sid, **kwargs))
    ledger.edit_account(account, etf_rate="0.001")
    schedule = fees()
    assert "account_id" not in schedule and "cash" not in schedule
    assert schedule["rules"][2]["rates"]["commission"] == "0.001"
    assert code(lambda: manager.call("strategy_fee_query", {"strategy_id": sid+1})) == "not_found"
    assert code(lambda: fees(price="1")) == "invalid_input"
    assert fees(effective_at="2022-01-01T09:00:00")["rules"][1]["requires_actual"] == ["stamp_duty", "transfer_fee"]
    for security in ("600000", "159915"):
        for side in ("buy", "sell"):
            count = 700 if security == "159915" else 100
            estimate = fees(security=security, side=side, quantity=count, price="10")["estimate"]
            actual = ledger.record_trade(sid, security, side, count, "10", clock.advance())
            assert actual["fees"] == estimate["fees"]
            assert estimate["fees"]["commission"] == ("7.00" if count == 700 else "5.00")
            assert estimate["cash_delta"].startswith("-") == (side == "buy")
    draft = ledger.create_strategy("draft")
    owner = Business(ledger, access.Principal("owner", frozenset({"strategy_read"}), all_objects=True), KEY)
    assert owner.call("strategy_fee_query", {"strategy_id": draft["id"]})["status"] == "unbound"
