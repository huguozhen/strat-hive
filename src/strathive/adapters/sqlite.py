"""SQLite persistence and maintenance for the local ledger."""

import fcntl
import os
import sqlite3
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path
from time import time_ns

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, delete, insert, select, update
from sqlalchemy.engine import URL
from sqlalchemy.exc import OperationalError

from strathive.core.rules import LedgerError, require
from strathive.core.archive_change import WATCH, invalidate

from .inspect import compatible
from .schema import instructions, instruments, metadata, opening, reviews, trades


class Transaction:
    def __init__(self, connection):
        self.connection = connection

    def find(self, entity, **filters):
        table = metadata.tables[entity]
        query = select(table)
        for key, value in filters.items():
            column = table.c[key]
            query = query.where(column.in_(value) if isinstance(value, list) else column == value)
        return [dict(row) for row in self.connection.execute(query.order_by(*table.primary_key)).mappings()]

    def range(self, entity, column, start, end, **filters):
        """Closed business interval, ordered by business time then stable primary key."""
        table = metadata.tables[entity]
        when = table.c[column]
        query = select(table)
        for name, value in filters.items():
            field = table.c[name]
            query = query.where(field.in_(value) if isinstance(value, list) else field == value)
        if start is not None:
            query = query.where(when >= start)
        if end is not None:
            query = query.where(when <= end)
        rows = self.connection.execute(query.order_by(when, *table.primary_key)).mappings()
        return [dict(row) for row in rows]

    def prior_review_items(self, sid, series, before):
        """Only read follow-ups in the same series, never deserialize past holdings or research."""
        r = reviews.c
        query = select(r.snapshot["items"]).where(
            r.strategy_id == sid, r.as_of < before,
            r.snapshot["window"]["series"].as_string() == series,
        ).order_by(r.as_of, r.id)
        return self.connection.execute(query).scalars()

    def review_page(self, sid, before_id, limit):
        r = reviews.c
        query = select(reviews).where(r.strategy_id == sid)
        if before_id is not None:
            query = query.where(r.id < before_id)
        result = self.connection.execute(query.order_by(r.id.desc()).limit(limit)).mappings()
        return [dict(row) for row in result]

    def has_revision(self, sid, review_id):
        query = select(reviews.c.id).where(reviews.c.strategy_id == sid, reviews.c.previous_id == review_id)
        return self.connection.scalar(select(query.exists()))

    def get(self, entity, identifier):
        column, = metadata.tables[entity].primary_key.columns
        rows = self.find(entity, **{column.name: identifier})
        require(bool(rows), f"{entity} {identifier} does not exist", "not_found")
        return rows[0]

    def add(self, entity, **values):
        table = metadata.tables[entity]
        row = dict(self.connection.execute(insert(table).values(**values).returning(table)).mappings().one())
        if entity in WATCH:
            invalidate(self, entity, None, row)
        return row

    def update(self, entity, identifier, **values):
        if not values:
            return self.get(entity, identifier)
        table = metadata.tables[entity]
        previous = self.get(entity, identifier) if entity in WATCH else None
        row = self.connection.execute(update(table).where(table.c.id == identifier)
                                      .values(**values).returning(table)).mappings().first()
        require(row is not None, f"{entity} {identifier} does not exist", "not_found")
        if previous is not None:
            invalidate(self, entity, previous, row)
        return dict(row)

    def invalidate_closes(self, account_id, when):
        """Keep later archives visibly pending until a checked replacement is published."""
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert
        states = metadata.tables["close_generation"]
        heads = metadata.tables["close_head"]
        self.connection.execute(sqlite_insert(states).values(id=account_id, generation=1)
                                .on_conflict_do_update(index_elements=["id"],
                                                       set_={"generation": states.c.generation + 1}))
        self.connection.execute(update(heads).where(heads.c.account_id == account_id,
                                                    heads.c.cutoff >= when, heads.c.dirty == 0).values(dirty=1))

    def remove(self, entity, identifier):
        table = metadata.tables[entity]
        if entity in WATCH:
            invalidate(self, entity, self.get(entity, identifier), None)
        self.connection.execute(delete(table).where(table.c.id == identifier))

    def remove_unused_instrument(self, symbol):
        self.connection.execute(delete(instruments).where(
            instruments.c.symbol == symbol,
            ~select(trades.c.symbol).where(trades.c.symbol == symbol).exists(),
            ~select(opening.c.symbol).where(opening.c.symbol == symbol).exists(),
            ~select(instructions.c.symbol).where(instructions.c.symbol == symbol).exists(),
        ))


class SQLiteStore:
    def __init__(self, path, catalog):
        self.path = Path(path).expanduser().resolve()
        self.catalog = catalog
        self.engine = create_engine(URL.create("sqlite", database=str(self.path)),
                                    connect_args={"timeout": 5})
        self.migrations = Config()
        self.migrations.set_main_option("script_location", str(Path(__file__).parent / "migrations"))
        scripts = ScriptDirectory.from_config(self.migrations)
        self.head = scripts.get_current_head()
        self.revisions = {item.revision for item in scripts.walk_revisions()}

    @contextmanager
    def lock(self, *, exclusive=False):
        with self.path.with_name(self.path.name + ".lock").open("a+b") as lock:
            try:
                mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
                fcntl.flock(lock, mode | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise LedgerError("busy", "ledger maintenance in progress; retry") from exc
            yield

    @staticmethod
    def check_sqlite():
        version = sqlite3.sqlite_version_info
        require(version >= (3, 51, 3) or version in {(3, 44, 6), (3, 50, 7)},
                f"SQLite {sqlite3.sqlite_version} lacks the required WAL fix", "unsupported_sqlite")

    @staticmethod
    def configure(connection):
        connection.exec_driver_sql("PRAGMA foreign_keys=ON")
        connection.exec_driver_sql("PRAGMA synchronous=FULL")
        connection.commit()

    @contextmanager
    def transaction(self, *, write=False, deferred=False):
        """Deferred saves acquire the WAL write lock only at INSERT.

        If a writer committed after the read snapshot, SQLite rejects the upgrade
        (BUSY_SNAPSHOT). The whole operation, including the receipt, must retry.
        """
        require(self.path.is_file(), "initialize the ledger with db init", "not_initialized")
        self.check_sqlite()
        try:
            with self.lock(), self.engine.connect() as connection:
                self.configure(connection)
                connection.exec_driver_sql("BEGIN IMMEDIATE" if write and not deferred else "BEGIN")
                require(MigrationContext.configure(connection).get_current_revision() == self.head,
                        "check db inspect first; use db init for version 1000 or 1001, convert-strategies for 0007", "migration_required")
                yield Transaction(connection)
                connection.commit()
        except OperationalError as exc:
            if getattr(exc.orig, "sqlite_errorcode", 0) & 255 in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise LedgerError("busy", "ledger is busy; retry") from exc
            raise

    def initialize(self, *, existing=None, upgrade=True):
        """创建新账本或核对当前格式。"""
        self.check_sqlite()
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self.lock(exclusive=True):
            exists = self.path.exists()
            if existing is True:
                require(self.path.is_file(), "ledger file does not exist", "not_found")
            if existing is False:
                require(not exists, "ledger already exists; open the existing file", "already_exists")
            if not exists:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                os.close(fd)
            else:
                require(os.access(self.path, os.W_OK), "ledger file is not writable", "invalid_ledger")
            try:
                backup = self._initialize_locked(exists, upgrade)
            except Exception:
                if not exists:
                    self.engine.dispose()
                    self.path.unlink(missing_ok=True)
                raise
        result = {"path": str(self.path), "revision": self.head, "sqlite": sqlite3.sqlite_version}
        if backup is not None:
            result["migration_backup"] = str(backup)
        return result

    @staticmethod
    def _verify_format(connection, revision):
        require(compatible(connection.connection.driver_connection, revision),
                "incomplete or incompatible ledger schema", "invalid_ledger")

    def _initialize_locked(self, exists, upgrade):
        with self.engine.connect() as connection:
            self.configure(connection)
            previous = MigrationContext.configure(connection).get_current_revision()
            backup = None
            if exists:
                require(previous in {self.head, "1000", "1001"},
                        "incompatible ledger; convert v0.4.3 with db convert-strategies", "invalid_ledger")
                require(upgrade or previous == self.head,
                        "ledger upgrade required; stop writers and run db init", "migration_required")
                self._verify_format(connection, previous)
            connection.commit()
            if previous and previous != self.head:
                backup = self.path.with_name(f"{self.path.name}.pre-{self.head}-from-{previous}-{time_ns()}.bak")
                self._copy_database(self.path, backup, {previous})
            connection.exec_driver_sql("PRAGMA journal_mode=WAL")
            connection.commit()
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            try:
                self.migrations.attributes["connection"] = connection
                command.upgrade(self.migrations, "head")
                self._verify_format(connection, self.head)
                require(not connection.exec_driver_sql("PRAGMA foreign_key_check").first(),
                        "migration left invalid references", "migration_conflict")
                connection.commit()
            finally:
                connection.rollback()
                self.configure(connection)
                self.migrations.attributes.pop("connection", None)
            return backup

    def backup(self, destination):
        require(self.path.is_file(), "initialize the ledger with db init", "not_initialized")
        self.check_sqlite()
        with self.lock():
            self._copy_database(self.path, Path(destination), self.revisions)
        return {"path": str(Path(destination).resolve())}

    def restore(self, source):
        self.check_sqlite()
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self.lock(exclusive=True):
            self._copy_database(Path(source), self.path, self.revisions)
        return {"path": str(self.path)}

    @staticmethod
    def _copy_database(source, destination, revisions):
        source = source.resolve()
        destination = destination.resolve()
        require(source.is_file(), f"database does not exist: {source}", "not_found")
        require(not destination.exists(), f"destination already exists: {destination}", "already_exists")
        require(not any(Path(str(destination) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")),
                "destination has SQLite sidecar files", "already_exists")
        fd, temporary = tempfile.mkstemp(prefix=".strathive-", dir=destination.parent)
        os.close(fd)
        try:
            with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=5)) as origin, \
                    closing(sqlite3.connect(temporary)) as target:
                origin.backup(target, pages=128)
                require(target.execute("PRAGMA quick_check").fetchall() == [("ok",)],
                        "database failed integrity check", "invalid_backup")
                try:
                    versions = target.execute("SELECT version_num FROM alembic_version").fetchall()
                except sqlite3.DatabaseError as exc:
                    raise LedgerError("invalid_backup", "backup is not a StratHive ledger") from exc
                require(len(versions) == 1 and versions[0][0] in revisions, "database schema is incompatible", "invalid_backup")
            os.link(temporary, destination)
        finally:
            os.unlink(temporary)
