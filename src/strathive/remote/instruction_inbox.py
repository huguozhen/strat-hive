"""Signed notification -> Feishu message -> exact instruction reference.

The caller authenticates the Feishu event before resolving a reply. This module
does not interpret user text, run a model, or perform ledger writes.
"""
from contextlib import closing
from dataclasses import dataclass
import hashlib
import hmac
import json
import logging
from pathlib import Path
import sqlite3
import time
from typing import Callable
import uuid

from strathive.core import events
from . import notify


@dataclass(frozen=True)
class Reference:
    strategy_id: int
    instruction_id: int
    revision: int


class NotSent(Exception):
    """Transport guarantees no message was accepted. Retrying is safe."""


class InstructionInbox:
    def __init__(self, path: Path, *, source: str, secret: str, chat: str, owner: str,
                 send: Callable[[str, str | dict, str], str], clock=time.time):
        if not all((source, secret, chat, owner)):
            raise ValueError("a fixed source, secret, chat and owner are required")
        self.path, self.source, self.secret = path, source, secret
        self.chat, self.owner, self.send, self.clock = chat, owner, send, clock
        self.accept_event = self.resolve_card = None
        self.send_instruction = None
        self.after_delivery = None
        with closing(sqlite3.connect(path)) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS delivery (
                source TEXT NOT NULL, event TEXT NOT NULL, digest TEXT NOT NULL,
                chat TEXT NOT NULL, message TEXT, strategy_id INTEGER NOT NULL,
                instruction_id INTEGER NOT NULL, revision INTEGER NOT NULL,
                PRIMARY KEY(source, event), UNIQUE(chat, message))""")

    def receive(self, body: bytes, headers: dict[str, str]) -> int:
        """Return HTTP status. Each source identifies one service and subscription."""
        headers = {k.lower(): v for k, v in headers.items()}
        event = headers.get("webhook-id", "")
        stamp = headers.get("webhook-timestamp", "")
        if not (event.isascii() and stamp.isascii() and stamp.isdecimal() and len(stamp) <= 12
                and abs(self.clock() - int(stamp)) <= 300):
            return 401
        expected = notify.sign(self.secret, event, stamp, body).encode()
        if not any(hmac.compare_digest(expected, sig.encode())
                   for sig in headers.get("webhook-signature", "").split()):
            return 401
        try:
            payload = json.loads(body)
            data = payload["data"]
            probe = payload["name"] == "strathive.test" and event.startswith("strathive-test-")
            fields = (0, 0, 0) if probe else (data["strategy_id"], data["instruction_id"], data["revision"])
            text = data["text"]
            if (payload["schema_version"] != 2 or payload["eventId"] != event
                    or not probe and payload["name"] not in events.PUSHED
                    or not probe and not all(type(x) is int and x > 0 for x in fields)
                    or not isinstance(text, str) or not text.strip()):
                return 400
        except (ValueError, TypeError, KeyError):
            return 400

        # Commit the claim before contacting Feishu. A crash after sending may
        # leave a NULL receipt. Never guess that an unknown delivery failed.
        digest = hashlib.sha256(body).hexdigest()
        if self.accept_event and not probe:
            return self.accept_event(payload, digest)
        key = (self.source, event)
        with closing(sqlite3.connect(self.path)) as db:
            with db:
                claim = db.execute("INSERT INTO delivery VALUES (?, ?, ?, ?, NULL, ?, ?, ?) "
                                   "ON CONFLICT(source, event) DO NOTHING", (*key, digest, self.chat, *fields))
                if not claim.rowcount:
                    old, chat, message = db.execute(
                        "SELECT digest, chat, message FROM delivery WHERE source=? AND event=?", key).fetchone()
                    if old != digest or chat != self.chat:
                        return 409
                    return 200 if message else 503

            token = str(uuid.uuid5(uuid.NAMESPACE_URL, json.dumps(key)))
            try:
                message = (self.send_instruction(payload, token) if self.send_instruction and not probe
                           else self.send(self.chat, text, token))
            except NotSent:
                with db:
                    db.execute("DELETE FROM delivery WHERE source=? AND event=? AND message IS NULL", key)
                return 503
            except OSError:
                return 503
            if not isinstance(message, str) or not message.strip():
                return 503
            with db:
                db.execute("UPDATE delivery SET message=? WHERE source=? AND event=?", (message, *key))
        # A buzz is best effort. Commit the primary receipt first, even on failure or webhook replay.
        if self.after_delivery and not probe:
            try:
                self.after_delivery(payload, message)
            except Exception as exc:
                logging.getLogger(__name__).warning("post-delivery event=%s failure=%s", event, type(exc).__name__)
        return 200

    def resolve(self, *, chat: str, sender: str, parent_id: str,
                instruction_id: int | None = None) -> Reference | None:
        """Resolve only an authenticated, explicitly quoted message in our own group."""
        if chat != self.chat or sender != self.owner or not parent_id:
            return None
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT strategy_id, instruction_id, revision FROM delivery "
                             "WHERE source=? AND chat=? AND message=?", (self.source, chat, parent_id)).fetchone()
        if not row and self.resolve_card:
            row = self.resolve_card(parent_id)
        if not row or not row[1] or (instruction_id is not None and row[1] != instruction_id):
            return None
        return Reference(*row)
