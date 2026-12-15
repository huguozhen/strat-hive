"""Signed webhook delivery of instruction events to the steward, with durable cursors and recorded outcomes."""

import base64
import hashlib
import hmac
import json
import stat

import pytest
from typer.testing import CliRunner

from strathive.cli import app as cli
from strathive.core.rules import LedgerError
from strathive.remote import access, notify
from test_ledger import ledger  # noqa: F401  (fixture)
from test_strategy_management import setup_strategy

TERMS = {"valid_until": "2026-11-02T15:00:00+08:00", "quantity_min": 1000, "quantity_max": 2000, "price_max": "3.50"}
SECRET = notify.new_secret()


class Receiver:
    """Records requests and answers with scripted statuses (an exception stands for a network failure)."""
    def __init__(self):
        self.requests = []
        self.answers = []

    def __call__(self, url, body, headers):
        self.requests.append((url, json.loads(body), headers, body))
        answer = self.answers.pop(0) if self.answers else 200
        if isinstance(answer, Exception):
            raise answer
        return answer

    @property
    def names(self):
        return [body["name"] for _, body, _, _ in self.requests]


def config(**agent):
    entry = {"format_version": 2, "token_sha256": "x", "grants": list(access.ROLES["instruction"]), "all_objects": True, **agent}
    return {"agents": {"hermes": entry},
            "notify": {"hermes": {"agent": "hermes", "url": "http://127.0.0.1:8644/webhooks/strathive",
                                  "profile": "standard-webhooks", "secret": SECRET,
                                  "events": sorted(notify.events.PUSHED)}}}


def notifier(ledger, clock, settings, receiver):
    return notify.Notifier(ledger, load_config=lambda: settings, send=receiver, clock=lambda: clock.time.timestamp())


def submit(ledger, clock, strategy, **kwargs):
    return ledger.submit_instruction(strategy, "159915", "buy", {**TERMS, "valid_from": clock.at}, source="grid", **kwargs)


def verify(headers, body, secret=SECRET):
    """What a Standard Webhooks receiver does."""
    key = base64.b64decode(secret.removeprefix("whsec_"))
    content = f"{headers['webhook-id']}.{headers['webhook-timestamp']}.".encode() + body
    expected = "v1," + base64.b64encode(hmac.new(key, content, hashlib.sha256).digest()).decode()
    return hmac.compare_digest(expected, headers["webhook-signature"])


def test_pushes_what_needs_the_person_signed_and_in_order(ledger):
    clock, account, strategy = setup_strategy(ledger)
    receiver, settings = Receiver(), config()
    worker = notifier(ledger, clock, settings, receiver)
    submit(ledger, clock, strategy)  # before the subscription existed: not replayed
    worker.run_once()
    assert receiver.requests == []
    plan = submit(ledger, clock, strategy, reason="跌破网格下沿")
    ledger.record_trade(strategy, "159915", "buy", 1000, "3.4", clock.advance(), instruction_id=plan["id"])
    worker.run_once()
    assert receiver.names == ["instruction.submitted"]  # fills are the steward's own news
    url, body, headers, raw = receiver.requests[0]
    assert url.endswith("/webhooks/strathive") and verify(headers, raw)
    assert headers["webhook-id"] == body["eventId"] == f"strathive-{body['cursor']}"
    assert body["data"]["instruction_id"] == plan["id"] and "跌破网格下沿" in body["data"]["text"]
    assert ledger.instructions(plan["id"])["notifications"][0]["status"] == "delivered"
    pending = [i for i in ledger.assess_strategy(strategy)["issues"] if i["code"] == "instruction_pending"]
    assert pending[0]["delivery"] in {"delivered", "none"}


def test_the_stewards_own_actions_are_not_echoed(ledger):
    clock, account, strategy = setup_strategy(ledger)
    receiver, settings = Receiver(), config()
    worker = notifier(ledger, clock, settings, receiver)
    worker.run_once()
    first, second = submit(ledger, clock, strategy), submit(ledger, clock, strategy)
    ledger.change_instruction(first["id"], "cancel", reason="用户：不做了", source="hermes")
    ledger.change_instruction(second["id"], "cancel", reason="信号消失", source="grid")
    worker.run_once()
    assert receiver.names == ["instruction.submitted", "instruction.submitted", "instruction.cancelled"]
    assert receiver.requests[-1][1]["data"]["instruction_id"] == second["id"]


def test_retries_keep_the_id_hold_the_queue_and_give_up(ledger):
    clock, account, strategy = setup_strategy(ledger)
    receiver, settings = Receiver(), config()
    worker = notifier(ledger, clock, settings, receiver)
    worker.run_once()
    first, second = submit(ledger, clock, strategy), submit(ledger, clock, strategy)
    receiver.answers = [503]
    worker.run_once()
    assert len(receiver.requests) == 1
    worker.run_once()  # inside the backoff: nothing sent, the second event waits behind the first
    assert len(receiver.requests) == 1
    clock.advance(6)
    worker.run_once()
    ids = [headers["webhook-id"] for _, _, headers, _ in receiver.requests]
    assert ids[0] == ids[1] and receiver.names == ["instruction.submitted"] * 3
    assert receiver.requests[0][2]["webhook-timestamp"] != receiver.requests[1][2]["webhook-timestamp"]
    assert [n["attempts"] for n in ledger.instructions(first["id"])["notifications"]] == [2]

    third = submit(ledger, clock, strategy)
    receiver.answers = [ConnectionError("refused")] * 50
    for _ in range(40):
        clock.advance(60)
        worker.run_once()
    failed = ledger.instructions(third["id"])["notifications"][0]
    assert failed["status"] == "failed" and "ConnectionError" in failed["last_error"]
    issues = [i for i in ledger.assess_strategy(strategy)["issues"] if i["code"] == "notification_failed"]
    assert issues and issues[0]["instruction_id"] == third["id"] and issues[0]["severity"] == "high"
    receiver.answers = []
    later = submit(ledger, clock, strategy)
    worker.run_once()
    assert receiver.requests[-1][1]["data"]["instruction_id"] == later["id"]  # the queue moved on


def test_a_refusal_fails_at_once_and_an_unknown_agent_is_reported(ledger):
    clock, account, strategy = setup_strategy(ledger)
    receiver, settings = Receiver(), config()
    worker = notifier(ledger, clock, settings, receiver)
    worker.run_once()
    plan = submit(ledger, clock, strategy)
    receiver.answers = [404]  # Hermes answers a bad signature with 404
    worker.run_once()
    assert ledger.instructions(plan["id"])["notifications"][0]["status"] == "failed"
    del settings["agents"]["hermes"]
    worker.run_once()
    assert "invalid_config" in worker.status()["hermes"]["error"]


def test_only_runs_in_the_stewards_grant_are_pushed(ledger):
    clock, account, strategy = setup_strategy(ledger)
    other = ledger.create_strategy("另一套")["id"]
    ledger.start_strategy(other, account, "0", clock.advance())
    receiver, settings = Receiver(), config(all_objects=False, strategies=[strategy])
    worker = notifier(ledger, clock, settings, receiver)
    worker.run_once()
    submit(ledger, clock, other)
    mine = submit(ledger, clock, strategy)
    worker.run_once()
    assert [body["data"]["instruction_id"] for _, body, _, _ in receiver.requests] == [mine["id"]]


def test_the_deadline_sweep_runs_in_the_service_and_reminds_the_person(ledger):
    clock, account, strategy = setup_strategy(ledger)
    receiver, settings = Receiver(), config()
    worker = notifier(ledger, clock, settings, receiver)
    worker.run_once()
    submit(ledger, clock, strategy)
    worker.run_once()
    clock.time = clock.time.replace(hour=14, minute=40)
    worker.run_once()
    assert receiver.names == ["instruction.submitted", "instruction.expiring"]
    assert "即将到期" in receiver.requests[-1][1]["data"]["text"]


def test_subscriptions_are_managed_on_the_server(tmp_path):
    with pytest.raises(LedgerError, match="private network"):
        notify.check_url("http://8.8.8.8/hook")
    with pytest.raises(LedgerError, match="IP address"):
        notify.check_url("https://hooks.example.com/x")
    with pytest.raises(LedgerError):
        notify.check_url("http://user:pw@127.0.0.1/x")
    runner = CliRunner()

    def call(*args):
        result = runner.invoke(cli, ["remote", *args])
        return result.exception or json.loads(result.stdout)["data"]

    path = tmp_path / "hermes.secret"
    refused = call("notify", "add", "hermes", "--agent", "hermes", "--url", "http://127.0.0.1:8644/w",
                   "--secret-file", str(path))
    assert isinstance(refused, LedgerError) and refused.code == "not_found"
    assert not isinstance(call("agent", "grant", "hermes", "--role", "instruction", "--all-objects", "--token-file",
                               str(tmp_path / "hermes.token")), Exception)
    added = call("notify", "add", "hermes", "--agent", "hermes", "--url", "http://127.0.0.1:8644/w",
                 "--secret-file", str(path))
    secret = path.read_text().strip()
    assert added["secret_created"] and secret.startswith("whsec_") and stat.S_IMODE(path.stat().st_mode) == 0o600
    assert added["events"] == sorted(notify.events.PUSHED) and "secret" not in added
    listed = runner.invoke(cli, ["remote", "notify", "list"]).stdout
    assert secret not in listed and "hermes" in listed
    reused = call("notify", "add", "hermes", "--agent", "hermes", "--url", "http://127.0.0.1:8644/w",
                  "--secret-file", str(path), "--events", "instruction.submitted")
    assert not reused["secret_created"] and reused["events"] == ["instruction.submitted"]
    assert access.load()["notify"]["hermes"]["secret"] == secret
    sent = []
    assert notify.test(access.load(), "hermes", send=lambda u, b, h: sent.append((b, h)) or 204)["status"] == 204
    assert verify(sent[0][1], sent[0][0], secret)
    assert call("notify", "remove", "hermes")["removed"]


@pytest.mark.parametrize("action", ["retry", "skip"])
def test_unresolved_legacy_delivery_holds_subscription_until_review(ledger, action, monkeypatch):
    clock, _, strategy = setup_strategy(ledger)
    receiver = Receiver()
    worker = notifier(ledger, clock, config(), receiver)
    worker.run_once()
    submit(ledger, clock, strategy)
    receiver.answers = [503]
    worker.run_once()
    with ledger.store.transaction(write=True) as tx:
        delivery, = tx.find("notification_delivery")
        tx.update("notification_delivery", delivery["id"], status="legacy_pending")
    submit(ledger, clock, strategy)
    clock.advance(120)
    worker.run_once()
    assert "migration_conflict" in worker.status()["hermes"]["error"]
    assert len(receiver.requests) == 1
    monkeypatch.setattr("strathive.core.strategies.utc_now", clock)
    result = CliRunner().invoke(cli, ["--db", str(ledger.store.path), "db", "resolve-delivery",
                                      str(delivery["id"]), action])
    assert result.exit_code == 0, result.output
    clock.advance(120)
    worker.run_once()
    assert receiver.names.count("instruction.submitted") == (3 if action == "retry" else 2)
