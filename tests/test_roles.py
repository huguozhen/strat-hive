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
    assert desk.http_tools == set()
    assert "pending_fill_resolve" not in assistant.tools
    assert "trade_record" in desk.tools
    assert not (desk.tools & {"strategy_set_state", "strategy_start", "strategy_close", "instruction_submit"})
    assert "instruction_transition" not in assistant.tools
    for identity, tool in [(assistant, "trade_record"), (desk, "strategy_set_state"), (manager, "trade_record")]:
        assert code(lambda: Business(ledger, identity, KEY).call(tool, {})) == "forbidden"
    assert code(lambda: Business(ledger, manager, KEY).call("strategy_query", {"strategy_id": sid+1})) == "forbidden"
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
