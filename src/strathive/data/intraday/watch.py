"""Durable per-agent watch lists; the union of live items is what the service keeps warm."""
from contextlib import contextmanager
from datetime import datetime, timedelta
from hashlib import sha256
import json
import re
import sqlite3

from strathive.core.rules import SHANGHAI, LedgerError, require

KINDS = ("snapshot", "1m")
SCHEMA = """
CREATE TABLE IF NOT EXISTS watch (owner TEXT NOT NULL, watch_id TEXT NOT NULL, revision INTEGER NOT NULL,
    items TEXT NOT NULL, expires_at TEXT NOT NULL, strategy_id INTEGER, updated_at TEXT NOT NULL,
    PRIMARY KEY (owner, watch_id));
CREATE TABLE IF NOT EXISTS watch_request (owner TEXT NOT NULL, request_id TEXT NOT NULL, fingerprint TEXT NOT NULL,
    result TEXT NOT NULL, PRIMARY KEY (owner, request_id));
"""


def default_expiry(now):
    """Watches end at the session close unless renewed."""
    local = now.astimezone(SHANGHAI)
    close = local.replace(hour=15, minute=0, second=0, microsecond=0)
    return close if local < close else close + timedelta(days=1)


class WatchRegistry:
    def __init__(self, path, *, per_agent=100, capacity=None):
        self.path = path
        self.per_agent = per_agent
        self.capacity = {"snapshot": 500, "1m": 500, **(capacity or {})}

    @contextmanager
    def _db(self, write=False):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        try:
            connection.executescript(SCHEMA)
            if "run_id" in {r[1] for r in connection.execute("PRAGMA table_info(watch)")}:
                connection.execute("BEGIN IMMEDIATE")
                if "run_id" in {r[1] for r in connection.execute("PRAGMA table_info(watch)")}:
                    connection.execute("ALTER TABLE watch RENAME COLUMN run_id TO strategy_id")
                    connection.execute("UPDATE watch_request SET fingerprint='retired'")
                connection.commit()
            connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield connection
            connection.execute("COMMIT")
        except BaseException:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()

    @staticmethod
    def _live(connection, now):
        rows = connection.execute("SELECT owner, watch_id, revision, items, expires_at, strategy_id, updated_at FROM watch")
        return [dict(zip(("owner", "watch_id", "revision", "items", "expires_at", "strategy_id", "updated_at"), row))
                | {"items": json.loads(row[3])} for row in rows
                if datetime.fromisoformat(row[4]) > now]

    @staticmethod
    def _items(items):
        require(isinstance(items, list), "items must be a list")
        merged = {}
        for item in items:
            require(isinstance(item, dict) and isinstance(item.get("symbol"), str)
                    and re.fullmatch(r"(SH|SZ)\.\d{6}", item["symbol"]) is not None,
                    "each item needs a symbol such as SH.510300")
            kinds = item.get("kinds")
            require(isinstance(kinds, list) and bool(kinds) and set(kinds) <= set(KINDS),
                    "kinds are snapshot and/or 1m; 5m is derived from 1m")
            merged.setdefault(item["symbol"], set()).update(kinds)
        return [{"symbol": s, "kinds": sorted(k)} for s, k in sorted(merged.items())]

    def set(self, owner, watch_id, items, *, request_id, now, expires_at=None, expected_revision=None, strategy_id=None,
            default_expires_at=None, validate=None):
        """expires_at is what the caller sent; default_expires_at (e.g. the next close) applies when it is None.
        A retry is matched on the caller's own input before any time-dependent check, so it can cross the close."""
        require(bool(re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", watch_id)), "watch_id is 1-64 letters, digits, '.', '_' or '-'")
        require(isinstance(request_id, str) and 0 < len(request_id.strip()) <= 128, "invalid request ID")
        items = self._items(items)
        inputs = [watch_id, items, expires_at, expected_revision, strategy_id]
        fingerprint = sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()
        with self._db(write=True) as db:
            previous = db.execute("SELECT fingerprint, result FROM watch_request WHERE owner=? AND request_id=?",
                                  (owner, request_id)).fetchone()
            if previous:
                require(previous[0] == fingerprint, "request ID was already used for different input", "request_conflict")
                return json.loads(previous[1])
            chosen = expires_at or default_expires_at
            try:
                expiry = datetime.fromisoformat(chosen) if chosen else default_expiry(now)
            except (TypeError, ValueError) as exc:
                raise LedgerError("invalid_input", "expires_at must be an ISO 8601 time with timezone") from exc
            require(expiry.tzinfo is not None and now < expiry <= now + timedelta(days=7),
                    "expires_at must carry a timezone and fall within the next 7 days")
            current = db.execute("SELECT revision, expires_at FROM watch WHERE owner=? AND watch_id=?",
                                 (owner, watch_id)).fetchone()
            if current and datetime.fromisoformat(current[1]) > now:
                require(expected_revision == current[0], "watch changed; read it and pass expected_revision",
                        "revision_conflict")
            live = [w for w in self._live(db, now) if not (w["owner"] == owner and w["watch_id"] == watch_id)]
            self._admit(owner, live, items)
            if validate is not None:
                validate(items)
            revision = (current[0] if current else 0) + 1
            if items:
                db.execute("INSERT OR REPLACE INTO watch VALUES (?,?,?,?,?,?,?)",
                           (owner, watch_id, revision, json.dumps(items), expiry.isoformat(), strategy_id, now.isoformat()))
                result = {"watch_id": watch_id, "revision": revision, "expires_at": expiry.isoformat(),
                          "items": items, "strategy_id": strategy_id, "state": "pending_first_frame", "updated_at": now.isoformat()}
            else:
                db.execute("DELETE FROM watch WHERE owner=? AND watch_id=?", (owner, watch_id))
                result = {"watch_id": watch_id, "revision": revision, "released": True, "items": []}
            db.execute("INSERT INTO watch_request VALUES (?,?,?,?)", (owner, request_id, fingerprint, json.dumps(result)))
            return result

    def _admit(self, owner, others, items):
        """All-or-nothing: the old list stays if the new one breaks a quota."""
        mine = {i["symbol"] for w in others if w["owner"] == owner for i in w["items"]} | {i["symbol"] for i in items}
        if len(mine) > self.per_agent:
            raise LedgerError("quota_exceeded", json.dumps({"scope": "agent", "limit": self.per_agent,
                                                            "requested": len(mine)}))
        for kind in KINDS:
            union = {i["symbol"] for w in others for i in w["items"] if kind in i["kinds"]}
            wanted = union | {i["symbol"] for i in items if kind in i["kinds"]}
            if len(wanted) > self.capacity[kind]:
                raise LedgerError("quota_exceeded", json.dumps({"scope": kind, "limit": self.capacity[kind],
                                                                "available": max(self.capacity[kind] - len(union), 0)}))

    def watches(self, owner, now, watch_id=None):
        with self._db() as db:
            return [w for w in self._live(db, now) if w["owner"] == owner and watch_id in (None, w["watch_id"])]

    def demand(self, now):
        with self._db() as db:
            live = self._live(db, now)
        return {kind: sorted({i["symbol"] for w in live for i in w["items"] if kind in i["kinds"]}) for kind in KINDS}


def readiness(intraday, watch, now):
    """Per item: first frame seen since the watch was set, and today's closed-minute coverage."""
    from . import session as clock
    since = watch["updated_at"]
    today = clock.local(now).date().isoformat()
    closed = clock.closed_minutes(today, now)
    items = []
    for item in watch["items"]:
        state = {"symbol": item["symbol"], "kinds": item["kinds"]}
        if "snapshot" in item["kinds"]:
            frames = [f for f in intraday.cache.frames_for(item["symbol"]) if f["received_at"] >= since]
            first = min((f["received_at"] for f in frames), default=None)
            state["snapshot"] = {"state": "ready" if first else "pending_first_frame", "first_frame_at": first,
                                 "latest_as_of": max((f["as_of"] for f in frames), default=None)}
        if "1m" in item["kinds"]:
            bars = intraday.cache.closed_bars(item["symbol"], today)
            present = [m for m in closed if m in bars]
            state["1m"] = {"state": "ready" if closed and len(present) == len(closed) else
                           "partial" if present else "pending_first_frame",
                           "expected_minutes": len(closed), "present_minutes": len(present),
                           "first_missing_start": next((clock.minute_start(m) for m in closed if m not in bars), None)}
        for kind in item['kinds']:
            errors = intraday.errors_for(item['symbol'], kind)
            if errors:
                state[kind]['state'] = ('permission_denied' if any(e['code'] == 'market_permission_denied' for e in errors)
                                        else 'source_error')
                state[kind]['errors'] = errors
        items.append(state)
    return {**{k: watch[k] for k in ("watch_id", "revision", "expires_at", "strategy_id", "updated_at")}, "items": items}
