"""Push instruction events to the instruction desk over signed webhooks.

Subscriptions are configured by the administrator in remote.json, never registered at run time. Each subscription
keeps a durable cursor in the ledger; events are sent one at a time in order, retried with backoff under the same
webhook-id, and every outcome is recorded so supervision can show what reached the person and what did not.
The default profile follows Standard Webhooks (webhook-id, webhook-timestamp, webhook-signature)."""
import base64
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import ipaddress
import json
import logging
import secrets
import threading
import time
from urllib.parse import urlsplit

from strathive.core import events
from strathive.core.rules import LedgerError, require, timestamp

from . import access

log = logging.getLogger("strathive.notify")
PROFILES = frozenset({"standard-webhooks"})
GIVE_UP_SECONDS = 1800
BACKOFF = (5, 15, 30, 60, 120, 300)
BATCH = 20
# Events which ask the person to act lose their point once the instruction has expired.
ACTIONABLE = frozenset({"instruction.submitted", "instruction.revised", "instruction.resumed", "instruction.expiring"})
RETRYABLE_STATUS = frozenset({408, 425, 429})


def new_secret():
    return "whsec_" + base64.b64encode(secrets.token_bytes(32)).decode()


def signing_key(secret):
    """A Standard Webhooks secret is whsec_ followed by the base64 key; any other text is used as it is."""
    if secret.startswith("whsec_"):
        return base64.b64decode(secret.removeprefix("whsec_"))
    return secret.encode()


def sign(secret, message_id, stamp, body):
    content = f"{message_id}.{stamp}.".encode() + body
    digest = hmac.new(signing_key(secret), content, hashlib.sha256).digest()
    return "v1," + base64.b64encode(digest).decode()


def check_url(url):
    """Pushes go to this machine or the private network only: the service never calls out to the internet."""
    parts = urlsplit(url)
    require(parts.scheme in {"http", "https"} and parts.hostname and not parts.username and not parts.password,
            "notify URL must be http(s)://host[:port]/path without credentials")
    host = parts.hostname
    if host == "localhost":
        return url
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        raise LedgerError("invalid_input", "notify URL host must be localhost or an IP address") from None
    require(address.is_loopback or address.is_private, "notify URL must be on this machine or a private network")
    return url


def subscriptions(config):
    return config.get("notify", {})


def add(config, name, *, agent, url, secret, events_=None, profile="standard-webhooks"):
    require(bool(access.NAME.fullmatch(name)), "subscription name must be 1-64 letters, digits, '.', '_' or '-'")
    require(agent in config.get("agents", {}), f"unknown agent {agent}; grant it first", "not_found")
    require(profile in PROFILES, f"profile must be one of {', '.join(sorted(PROFILES))}")
    chosen = sorted(events_ or events.PUSHED)
    require(set(chosen) <= events.NAMES, "unknown event names")
    require(isinstance(secret, str) and len(secret.strip()) >= 16, "secret must be at least 16 characters")
    config.setdefault("notify", {})[name] = {"agent": agent, "url": check_url(url), "profile": profile,
                                             "secret": secret.strip(), "events": chosen}
    access.save(config)
    return public(name, config["notify"][name])


def remove(config, name):
    require(name in subscriptions(config), "unknown subscription", "not_found")
    del config["notify"][name]
    access.save(config)


def public(name, entry):
    return {"name": name, **{k: v for k, v in entry.items() if k != "secret"}}


def test(config, name, send=None):
    """Send one signed test message so the receiver's secret, route and delivery can be checked by hand."""
    entry = subscriptions(config).get(name)
    require(entry is not None, "unknown subscription", "not_found")
    now = datetime.now(timezone.utc)
    message_id = f"strathive-test-{int(now.timestamp())}"
    body = json.dumps({"schema_version": 2, "eventId": message_id, "name": "strathive.test", "timestamp": now.isoformat(),
                       "cursor": None, "data": {"text": "【StratHive】推送测试：收到这条消息说明签名与投递配置正确。"}},
                      ensure_ascii=False, separators=(",", ":")).encode()
    stamp = str(int(now.timestamp()))
    headers = {"Content-Type": "application/json", "User-Agent": "StratHive-Notify", "webhook-id": message_id,
               "webhook-timestamp": stamp, "webhook-signature": sign(entry["secret"], message_id, stamp, body)}
    try:
        status = (send or http_send)(entry["url"], body, headers)
    except Exception as exc:
        raise LedgerError("notify_unavailable", f"{type(exc).__name__}: {exc}") from None
    require(200 <= status < 300, f"receiver answered HTTP {status}", "notify_rejected")
    return {"name": name, "status": status}


def http_send(url, body, headers):
    import httpx
    # Pushes stay on this machine or the private network: no proxy from the environment, no redirects.
    return httpx.post(url, content=body, headers=headers, timeout=10, follow_redirects=False,
                      trust_env=False).status_code


def visible_strategies(tx, principal):
    if principal.all_objects:
        return None
    owned = tx.find("strategy", account_id=sorted(principal.accounts)) if principal.accounts else []
    return set(principal.strategies) | {row["id"] for row in owned}


def later(at, seconds):
    return datetime.fromisoformat(at) + timedelta(seconds=seconds)


class Notifier:
    """One background thread in the service: deadline sweeps and webhook delivery."""

    def __init__(self, app, *, load_config=access.load, send=http_send, clock=time.time, poll_seconds=2,
                 sweep_seconds=60):
        self.app = app
        self.load_config = load_config
        self.send = send
        self.clock = clock
        self.poll_seconds = poll_seconds
        self.sweep_seconds = sweep_seconds
        self.last_sweep = None
        self.state = {}
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        self._thread = threading.Thread(target=self._loop, name="strathive-notify", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=15)

    def _loop(self):
        while not self._stop.is_set():
            try:
                self.run_once()
            except Exception:  # the loop outlives a bad round; the next one retries
                log.exception("notify round failed")
            self._stop.wait(self.poll_seconds)

    def status(self):
        return {name: dict(value) for name, value in self.state.items()}

    def run_once(self):
        config = self.load_config()
        if self.last_sweep is None or self.clock() - self.last_sweep >= self.sweep_seconds:
            lead = config.get("notify_options", {}).get("expiring_lead_seconds", 1800)
            self.app.instruction_deadlines(lead_seconds=lead)
            self.last_sweep = self.clock()
        for name, entry in sorted(subscriptions(config).items()):
            try:
                self._deliver(name, entry, config)
            except LedgerError as exc:
                self.state.setdefault(name, {})["error"] = f"{exc.code}: {exc}"
                log.warning("notify subscription=%s outcome=%s", name, exc.code)

    def _now(self):
        return timestamp(datetime.fromtimestamp(self.clock(), timezone.utc).isoformat())

    def _cursor(self, name):
        with self.app.store.transaction() as tx:
            row = tx.find("notification_cursor", subscriber=name)
            if row:
                return row[0]["last_event_id"]
        # A new subscription starts at the present: history it never asked for is not replayed.
        with self.app.store.transaction(write=True) as tx:
            start = events.latest(tx)
            self._move(tx, name, start)
            return start

    def _move(self, tx, name, cursor):
        tx.connection.exec_driver_sql(
            "INSERT INTO notification_cursor (subscriber, last_event_id, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(subscriber) DO UPDATE SET last_event_id = excluded.last_event_id, "
            "updated_at = excluded.updated_at", (name, cursor, self._now()))

    def _deliver(self, name, entry, config):
        agent = entry["agent"]
        require(agent in config.get("agents", {}), f"agent {agent} of subscription {name} is not configured",
                "invalid_config")
        principal = access.principal(agent, config["agents"][agent])
        principal.allow("event_feed")
        cursor = self._cursor(name)
        with self.app.store.transaction() as tx:
            held = tx.find("notification_delivery", subscriber=name, status="legacy_pending")
            require(not held, f"subscription {name} paused for legacy delivery review (db resolve-delivery)",
                    "migration_conflict")
            batch = events.read(tx, after=cursor, strategies=visible_strategies(tx, principal), names=entry["events"],
                                limit=BATCH)
        state = self.state.setdefault(name, {})
        state.pop("error", None)
        for event in batch["events"]:
            # The desk's own actions are not echoed back to it.
            if event["source"] != agent and not self._send(name, entry, event):
                with self.app.store.transaction(write=True) as tx:
                    self._move(tx, name, event["id"] - 1)
                state["cursor"] = event["id"] - 1
                return
        with self.app.store.transaction(write=True) as tx:
            self._move(tx, name, batch["next_after"])
        state["cursor"] = batch["next_after"]

    def _send(self, name, entry, event):
        """True when the event is settled (delivered or given up), False while it waits for a retry."""
        now = self._now()
        with self.app.store.transaction(write=True) as tx:
            found = tx.find("notification_delivery", subscriber=name, event_id=event["id"])
            row = found[0] if found else tx.add("notification_delivery", subscriber=name, event_id=event["id"],
                                                status="pending", attempts=0, first_attempt_at=now, updated_at=now)
        if row["status"] != "pending":
            return True
        if row["attempts"] and datetime.fromisoformat(now) < later(
                row["updated_at"], BACKOFF[min(row["attempts"], len(BACKOFF)) - 1]):
            return False
        body = json.dumps(events.envelope(event), ensure_ascii=False, separators=(",", ":")).encode()
        message_id = f"strathive-{event['id']}"
        stamp = str(int(self.clock()))
        headers = {"Content-Type": "application/json", "User-Agent": "StratHive-Notify",
                   "webhook-id": message_id, "webhook-timestamp": stamp,
                   "webhook-signature": sign(entry["secret"], message_id, stamp, body)}
        status, error = None, None
        try:
            status = self.send(entry["url"], body, headers)
        except Exception as exc:  # network failures are retried like a 5xx
            error = f"{type(exc).__name__}: {exc}"[:500]
        attempts = row["attempts"] + 1
        changes = {"attempts": attempts, "last_status": status, "last_error": error, "updated_at": now}
        if status is not None and 200 <= status < 300:
            changes.update(status="delivered", delivered_at=now)
        elif status is not None and 400 <= status < 500 and status not in RETRYABLE_STATUS:
            changes.update(status="failed", last_error=f"HTTP {status}")
        else:
            deadline = later(row["first_attempt_at"], GIVE_UP_SECONDS)
            if event["name"] in ACTIONABLE:
                deadline = min(deadline, datetime.fromisoformat(event["data"]["terms"]["valid_until"]))
            changes["last_error"] = error or f"HTTP {status}"
            if datetime.fromisoformat(now) >= deadline:
                changes["status"] = "failed"
        with self.app.store.transaction(write=True) as tx:
            tx.update("notification_delivery", row["id"], **changes)
        outcome = changes.get("status", "retry")
        state = self.state.setdefault(name, {})
        state.update(last_event_id=event["id"], last_outcome=outcome, last_attempt_at=now)
        log.info("notify subscription=%s event=%s outcome=%s status=%s", name, event["id"], outcome, status)
        return outcome != "retry"
