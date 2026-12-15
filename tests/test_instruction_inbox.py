"""Exercise real signed events with a simulated Feishu transport."""
import json

from strathive.remote import notify
from strathive.remote.instruction_inbox import InstructionInbox, NotSent, Reference
from test_ledger import ledger  # noqa: F401
from test_notify import SECRET, config, notifier, submit
from test_strategy_management import setup_strategy


def test_reply_to_middle_notification_survives_restart_and_revision(ledger, tmp_path):
    clock, _, strategy = setup_strategy(ledger)
    sent = []

    def send(chat, text, token):
        sent.append((chat, text, token))
        return f"om_{len(sent)}"

    def connect():
        return InstructionInbox(tmp_path / "messages.db", source="lab/instruction", secret=SECRET,
                                chat="group", owner="owner", send=send, clock=lambda: clock.time.timestamp())

    inbox = connect()
    requests = []

    def deliver(url, body, headers):
        requests.append((body, headers))
        return inbox.receive(body, headers)

    worker = notifier(ledger, clock, config(), deliver)
    worker.run_once()
    plans = [submit(ledger, clock, strategy, reason=f"模拟 {n}") for n in range(3)]
    worker.run_once()
    assert len(sent) == len(requests) == 3
    for (chat, text, _), (body, headers) in zip(sent, requests):
        assert chat == "group" and text == json.loads(body)["data"]["text"]
        assert connect().receive(body, headers) == 200
    assert len(sent) == 3
    middle = plans[1]["id"]
    ledger.change_instruction(middle, "revise", reason="修改", source="grid",
                              terms={**plans[1]["revision_record"]["terms"], "price_max": "3.40"})
    worker.run_once()
    resolve = connect().resolve
    args = dict(chat="group", sender="owner", parent_id="om_2")
    assert resolve(**args) == Reference(strategy, middle, 1)
    assert resolve(**{**args, "parent_id": "om_4"}) == Reference(strategy, middle, 2)
    for change in (dict(sender="other"), dict(chat="other"), dict(parent_id=""), dict(parent_id="om_unknown"),
                   dict(instruction_id=plans[0]["id"])):
        assert resolve(**{**args, **change}) is None


def test_retries_only_resend_when_known_not_sent(tmp_path):
    calls = []

    def send(chat, text, token):
        calls.append(token)
        if len(calls) == 1:
            raise NotSent()
        if len(calls) == 2:
            return "om_ok"
        raise TimeoutError()

    inbox = InstructionInbox(tmp_path / "inbox.db", source="one", secret=SECRET, chat="group", owner="me",
                             send=send, clock=lambda: 1000)
    def receive(event="one", stamp="1000", text="模拟", tamper=False):
        body = json.dumps(dict(eventId=event, schema_version=2, name="instruction.submitted",
                               data=dict(strategy_id=3, instruction_id=5, revision=1, text=text))).encode()
        signature = notify.sign(SECRET, event, stamp, body)
        return inbox.receive(body + (b" " if tamper else b""), {
            "Webhook-Id": event, "Webhook-Timestamp": stamp, "Webhook-Signature": signature})

    assert receive(stamp="699") == receive(tamper=True) == 401
    assert receive(text="") == 400
    assert not calls
    assert receive() == 503
    assert receive() == receive() == 200
    assert receive(text="changed") == 409
    assert calls[0] == calls[1] and len(calls) == 2
    assert receive("two") == receive("two") == 503
    assert len(calls) == 3


def test_feishu_send_and_reply_use_original_message_not_thread_root(tmp_path, monkeypatch):
    import httpx
    from strathive.remote.feishu import FeishuSender, resolve_reply

    def post(url, *, headers, params, json, **kwargs):
        assert params == {"receive_id_type": "chat_id"}
        assert headers["Authorization"] == "Bearer test-token"
        assert json["receive_id"] == "group" and json["msg_type"] == "text"
        assert json["uuid"] and json["content"] == '{"text": "模拟指令"}'
        return httpx.Response(200, request=httpx.Request("POST", url),
                              json={"code": 0, "data": {"chat_id": "group", "message_id": "om_2"}})

    monkeypatch.setattr(httpx, "post", post)
    inbox = InstructionInbox(tmp_path / "inbox.db", source="one", secret=SECRET, chat="group", owner="me",
                             send=FeishuSender(lambda: "test-token"), clock=lambda: 1000)
    body = json.dumps(dict(eventId="evt", schema_version=2, name="instruction.revised",
                           data=dict(strategy_id=3, instruction_id=5, revision=2, text="模拟指令"))).encode()
    assert inbox.receive(body, {"webhook-id": "evt", "webhook-timestamp": "1000",
                               "webhook-signature": notify.sign(SECRET, "evt", "1000", body)}) == 200
    event = {"sender": {"sender_id": {"open_id": "me"}, "sender_type": "user"},
             "message": {"chat_type": "group", "chat_id": "group", "parent_id": "om_2", "root_id": "om_1"}}
    assert resolve_reply(inbox, event) == Reference(3, 5, 2)
    assert resolve_reply(inbox, event, instruction_id=6) is None
    event["sender"]["sender_type"] = "app"
    assert resolve_reply(inbox, event) is None
    event["sender"]["sender_type"] = "user"
    del event["message"]["parent_id"]
    assert resolve_reply(inbox, event) is None


def test_concurrent_retry_does_not_send_again(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    started, release = Event(), Event()
    calls = []

    def send(chat, text, token):
        calls.append(token)
        started.set()
        assert release.wait(timeout=5)
        return "om_confirmed"

    inbox = InstructionInbox(tmp_path / "messages.db", source="test", secret=SECRET, chat="group", owner="me",
                             send=send, clock=lambda: 1000)
    body = json.dumps(dict(eventId="evt", schema_version=2, name="instruction.submitted",
                           data=dict(strategy_id=3, instruction_id=5, revision=1, text="模拟指令"))).encode()
    headers = {"webhook-id": "evt", "webhook-timestamp": "1000",
               "webhook-signature": notify.sign(SECRET, "evt", "1000", body)}
    with ThreadPoolExecutor(max_workers=1) as pool:
        original = pool.submit(inbox.receive, body, headers)
        try:
            assert started.wait(timeout=5)
            assert inbox.receive(body, headers) == 503
        finally:
            release.set()
        assert original.result() == 200
    assert inbox.receive(body, headers) == 200
    assert len(calls) == 1
