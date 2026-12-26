"""Read-only ledger identification for installs and upgrades. Never migrates or writes the file."""
from contextlib import closing
from pathlib import Path
import sqlite3

from strathive.core.rules import require

CURRENT = "1002"
CONVERTIBLE = "0007"
OLDER = {"0001", "0002", "0003", "0004", "0005", "0006"}
COUNTED = ("account", "strategy", "run", "trade", "instruction", "event_log", "notification_cursor",
           "assessment", "benchmark_point", "service_observation", "strategy_review", "close_batch",
           "strategy_close", "ledger_issue", "decision_revision", "hypothesis_revision")


def compatible(db, revision):
    """Check the structure appropriate for the source version without writing a probe row."""
    from sqlalchemy import UniqueConstraint
    from .schema import BASE_TABLES, metadata

    expected = BASE_TABLES if revision in {"1000", "1001"} else set(metadata.tables)
    actual = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if actual.intersection(metadata.tables) != expected:
        return False
    for name in expected:
        table = metadata.tables[name]
        fields = db.execute(f'PRAGMA table_info("{name}")').fetchall()
        if [(r[1], r[2].upper(), bool(r[3]), bool(r[5])) for r in fields] != [
                (c.name, str(c.type), not c.nullable, c.primary_key) for c in table.columns]:
            return False
        indexes = db.execute(f'PRAGMA index_list("{name}")').fetchall()
        if not {i.name for i in table.indexes if i.unique} <= {r[1] for r in indexes if r[2]}:
            return False
        unique = {tuple(col[0] for col in db.execute("SELECT name FROM pragma_index_info(?) ORDER BY seqno", (r[1],)))
                  for r in indexes if r[3] == "u"}
        if unique != {tuple(c.columns.keys()) for c in table.constraints if isinstance(c, UniqueConstraint)}:
            return False
        foreign = {(r[3], r[2], r[4]) for r in db.execute(f'PRAGMA foreign_key_list("{name}")')}
        if foreign != {(fk.parent.name, fk.column.table.name, fk.column.name) for fk in table.foreign_keys}:
            return False
    return True


def _format(revision, tables):
    if not tables:
        return "empty", "选择或新建账本：strathive setup。"
    if revision in {"1000", "1001"}:
        return "upgrade-required", "停写后运行 db init，自动备份并升级到 1002。"
    if revision == CURRENT:
        return "strategy", "已是单策略账本，无需转换。"
    if revision == CONVERTIBLE:
        return "legacy-0007", "先 db convert-strategies --dry-run 预演，再转换到新文件。"
    if revision in OLDER:
        return "legacy-older", "先用 v0.4.3 在副本上升级到 0007，再转换。"
    return "unknown", "格式无法识别。停止切换，保留文件并联系维护者。"


def _summary(db, tables):
    """Cash, holdings count and owners per account, for comparing a ledger before and after conversion."""
    import json
    accounts = []
    for ident, name, current in db.execute("SELECT id, name, current FROM account ORDER BY id"):
        state = json.loads(current or "{}")
        accounts.append({"id": ident, "name": name, "cash": state.get("cash"),
                         "positions": sorted([p["symbol"], p["quantity"]] for p in state.get("positions", [])),
                         "owners": len(state.get("strategies", state.get("runs", {})))})
    owners = "run" if "run" in tables else "strategy"  # 0007 keeps assets on runs
    rows = db.execute(f"SELECT id, name, status, account_id FROM {owners} ORDER BY id").fetchall()
    return {"accounts": accounts, {"run": "runs", "strategy": "strategies"}[owners]:
            [dict(zip(("id", "name", "status", "account_id"), r)) for r in rows]}


def inspect(path, summary=False):
    """Identify a ledger copy: format generation, integrity, record counts and notification state."""
    path = Path(path).expanduser().resolve()
    require(path.is_file(), f"file does not exist: {path}", "not_found")
    result = {"path": str(path), "size": path.stat().st_size,
              "wal_pending": Path(str(path) + "-wal").is_file() and Path(str(path) + "-wal").stat().st_size > 0}
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
            tables = {name for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            revision = None
            if "alembic_version" in tables:
                rows = db.execute("SELECT version_num FROM alembic_version").fetchall()
                revision = rows[0][0] if len(rows) == 1 else None
            invalid = revision in {"1000", "1001", CURRENT} and not compatible(db, revision)
            result["integrity"] = db.execute("PRAGMA quick_check").fetchone()[0]
            result["records"] = {name: db.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]
                                 for name in COUNTED if name in tables}
            if "notification_delivery" in tables:
                result["deliveries"] = dict(db.execute(
                    "SELECT status, count(*) FROM notification_delivery GROUP BY status").fetchall())
            if "event_log" in tables:
                result["last_event_id"] = db.execute("SELECT max(id) FROM event_log").fetchone()[0]
            if summary and "account" in tables:
                result["summary"] = _summary(db, tables)
    except sqlite3.DatabaseError:
        result.update(format="unknown", revision=None, integrity="not_sqlite",
                      next_step="不是 SQLite 账本。停止切换，确认文件来源。")
        return result
    result["revision"] = revision
    result["format"], result["next_step"] = _format(revision, tables - {"alembic_version"} if revision else tables)
    if invalid:
        result["format"], result["next_step"] = "unknown", "账本结构与格式标识不符。停止切换并核对备份。"
    elif revision is None and tables:
        result["format"], result["next_step"] = "unknown", "缺少格式标识。停止切换，保留文件并联系维护者。"
    if result["integrity"] != "ok":
        result["next_step"] = "完整性检查未通过。停止切换，用最近一次可用备份核对。"
    return result
