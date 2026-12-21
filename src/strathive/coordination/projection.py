"""Durable projection work. Legacy delivery remains an immutable reference for old replies."""

from contextlib import closing, contextmanager
from pathlib import Path
import json
import sqlite3

from .desk import _key

CARD_LAYOUT = 2


class Projection:
    def __init__(self, desk):
        self.desk = desk
        self.inbox = desk.inbox
        self.scope = _key(self.inbox.source.rsplit("/", 1)[0], self.inbox.chat)
        with self.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS card_event (
                    scope TEXT, event TEXT, digest TEXT, ident INTEGER, revision INTEGER,
                    PRIMARY KEY(scope,event));
                CREATE TABLE IF NOT EXISTS main_card (
                    scope TEXT, ident INTEGER, strategy INTEGER, message TEXT, state TEXT,
                    generation INTEGER DEFAULT 1, due REAL DEFAULT 0, failures INTEGER DEFAULT 0,
                    error TEXT, data TEXT, quiet INTEGER DEFAULT 0,
                    PRIMARY KEY(scope,ident), UNIQUE(scope,message));
                CREATE TABLE IF NOT EXISTS obsolete_card (
                    scope TEXT, ident INTEGER, message TEXT, done INTEGER DEFAULT 0,
                    PRIMARY KEY(scope,message));
                CREATE TABLE IF NOT EXISTS card_cursor (scope TEXT PRIMARY KEY, position INTEGER);
                CREATE TABLE IF NOT EXISTS card_notice (
                    scope TEXT, ident INTEGER, token TEXT, status TEXT, PRIMARY KEY(scope,ident,token));
            """)
            db.execute("BEGIN IMMEDIATE")
            self._backfill(db)
            # Repaint existing cards in place on layout upgrades, including terminal cards.
            for ident, data in db.execute("SELECT ident,data FROM main_card WHERE scope=? AND state='ready'",
                                          (self.scope,)).fetchall():
                if data and json.loads(data).get("layout", 1) < CARD_LAYOUT:
                    self.mark(db, ident)

    @contextmanager
    def db(self):
        with closing(self.desk.db()) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def _backfill(self, db):
        # Don't infer a card from a text delivery. An unknown POST must never become a new POST.
        rows = db.execute("""SELECT d.instruction_id,d.strategy_id,d.message,v.data FROM delivery d
            LEFT JOIN instruction_view v ON v.scope=? AND v.message=d.message
            WHERE d.source=? AND d.chat=? AND d.instruction_id>0 ORDER BY d.rowid DESC""",
                          (self.desk.scope, self.inbox.source, self.inbox.chat)).fetchall()
        grouped = {}
        for row in rows:
            grouped.setdefault(row[0], []).append(row)
        for ident, group in grouped.items():
            known = [r for r in group if r["data"]]
            state = "ready" if known else "legacy"
            if any(not r["message"] for r in group):
                state = "unknown"
            chosen = (known or group)[0]
            inserted = db.execute("""INSERT OR IGNORE INTO main_card
                (scope,ident,strategy,message,state,data,quiet) VALUES (?,?,?,?,?,?,1)""",
                                  (self.scope, ident, chosen[1], chosen[2], state, chosen[3]))
            if inserted.rowcount:
                db.executemany("INSERT INTO obsolete_card(scope,ident,message) VALUES(?,?,?)",
                               [(self.scope, ident, r["message"]) for r in known[1:]])

    def resolve(self, message):
        with self.db() as db:
            row = db.execute("SELECT * FROM main_card WHERE scope=? AND message=?", (self.scope, message)).fetchone()
            if row and row["data"]:
                return row["strategy"], row["ident"], json.loads(row["data"])["revision"]

    def mark(self, db, ident, strategy=None):
        if strategy is not None:
            db.execute("""INSERT OR IGNORE INTO main_card(scope,ident,strategy,state)
                           VALUES(?,?,?,'new')""", (self.scope, ident, strategy))
        db.execute("""UPDATE main_card SET generation=generation+1,due=0
                      WHERE scope=? AND ident=? AND state NOT IN ('unknown','legacy')""", (self.scope, ident))

    def accept(self, payload, digest):
        event, data = payload["eventId"], payload["data"]
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT digest,chat,message FROM delivery WHERE source=? AND event=?",
                             (self.inbox.source, event)).fetchone()
            if old:
                return 409 if old[0] != digest or old[1] != self.inbox.chat else 200
            previous = db.execute("SELECT digest FROM card_event WHERE scope=? AND event=?",
                                  (self.scope, event)).fetchone()
            if previous:
                return 200 if previous[0] == digest else 409
            db.execute("INSERT INTO card_event VALUES(?,?,?,?,?)",
                       (self.scope, event, digest, data["instruction_id"], data["revision"]))
            self.mark(db, data["instruction_id"], data["strategy_id"])
        return 201

    def poll(self):
        with self.db() as db:
            row = db.execute("SELECT position FROM card_cursor WHERE scope=?", (self.scope,)).fetchone()
        page = self.desk.call("event_feed", {"after": row[0]} if row else {})
        with self.db() as db:
            if not row:
                # A previous process may have stopped after a desk commit but before its local refresh.
                db.execute("UPDATE main_card SET due=0,generation=generation+1 WHERE scope=? AND state IN ('ready','text')",
                           (self.scope,))
            for e in page["events"]:
                if e.get("instruction_id"):
                    self.mark(db, e["instruction_id"])
            db.execute("INSERT OR REPLACE INTO card_cursor VALUES (?,?)", (self.scope, page["next_after"]))

    def due(self):
        with self.db() as db:
            return [r[0] for r in db.execute("""SELECT ident FROM main_card WHERE scope=? AND due<=?
                AND state IN ('new','ready','text') ORDER BY due, failures, ident""", (self.scope, self.desk.clock()))]

    def get(self, ident):
        with self.db() as db:
            return db.execute("SELECT * FROM main_card WHERE scope=? AND ident=?", (self.scope, ident)).fetchone()

    def claim(self, ident):
        with self.db() as db:
            return db.execute("""UPDATE main_card SET state='unknown'
                WHERE scope=? AND ident=? AND state='new' AND message IS NULL""", (self.scope, ident)).rowcount

    def update(self, ident, **values):
        with self.db() as db:
            db.execute("UPDATE main_card SET " + ",".join(f"{k}=?" for k in values)
                       + " WHERE scope=? AND ident=?", (*values.values(), self.scope, ident))

    def settle(self, row, *, due=None, error=None):
        failures = row["failures"] + 1 if error else 0
        if error:
            due = self.desk.clock() + min(300, 2 ** min(9, failures))
        with self.db() as db:
            db.execute("""UPDATE main_card SET failures=?,error=?,due=? WHERE scope=? AND ident=? AND generation=?""",
                       (failures, error, due, self.scope, row["ident"], row["generation"]))


def health(root):
    path = Path(root) / "desk.db"
    if not path.exists():
        return True, "not initialized"
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='main_card'").fetchone():
            return True, "before card migration"
        counts = dict(db.execute("SELECT state,count(*) FROM main_card GROUP BY state"))
        counts["failed_updates"] = db.execute("SELECT count(*) FROM main_card WHERE failures>0").fetchone()[0]
        counts["obsolete_pending"] = db.execute("SELECT count(*) FROM obsolete_card WHERE done=0").fetchone()[0]
        counts["notice_unknown"] = db.execute("SELECT count(*) FROM card_notice WHERE status='unknown'").fetchone()[0]
        return not any(counts.get(k) for k in ("unknown", "failed_updates", "obsolete_pending", "notice_unknown")), counts
