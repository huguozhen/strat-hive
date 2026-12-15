"""Offline 0007 reader. The new ledger never needs the old schema at runtime."""
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlalchemy import MetaData, select
from sqlalchemy.exc import SQLAlchemyError

from strathive.application.reports import ReportUseCases
from strathive.core.events import card
from strathive.core.replay import rebuild
from strathive.core.rules import LedgerError, require
from strathive.core.strategies import utc_now
from .sqlite import SQLiteStore


def check(valid, message):
    require(valid, message, "migration_conflict")


def read_snapshot(store):
    with store.engine.connect() as conn:
        schema = MetaData()
        schema.reflect(conn)
        check(conn.exec_driver_sql("PRAGMA integrity_check").all() == [("ok",)], "source integrity check failed")
        check(not conn.exec_driver_sql("PRAGMA foreign_key_check").first(), "invalid source references")
        data = {name: [dict(r) for r in conn.execute(select(table).order_by(*table.primary_key)).mappings()]
                for name, table in schema.tables.items() if name != "alembic_version"}
        sequences = dict(conn.exec_driver_sql("SELECT name,seq FROM sqlite_sequence").all())
    return data, sequences


def translate(payload, versions=None):
    """Translate system keys only. Do not rewrite user supplied evidence, methods or broker data."""
    if isinstance(payload, list):
        return [translate(item, versions) for item in payload]
    if not isinstance(payload, dict):
        return payload
    result = {}
    keys = {"run_id": "strategy_id", "candidate_run_id": "candidate_strategy_id",
            "successor_run_id": "successor_strategy_id", "runs": "strategies", "run_name": "strategy_name"}
    for key, value in payload.items():
        if (key == "strategy_id" and "run_id" in payload) or (key == "strategy_name" and "run_name" in payload):
            continue
        if key == "return_basis" and value == "since_run_opening":
            result[key] = "since_strategy_opening"
        elif key in {"definition", "evidence", "content", "payload", "parameters", "resources"}:
            result[key] = value
        elif versions and key in {"version_id", "decision_version_id", "execution_version_id"} and value is not None:
            result[key] = versions[value]
        elif versions and key == "version" and isinstance(value, dict) and "id" in value:
            result[key] = {**value, "id": versions[value["id"]], "strategy_id": payload["run_id"]}
        else:
            result[keys.get(key, key)] = translate(value, versions)
    return result


def import_strategies(tx, old, report):
    runs = old["run"]
    parents = {p["id"]: p for p in old["strategy"]}
    next_id = max([0, *parents, *(r["id"] for r in runs)]) + 1
    now = utc_now().isoformat()
    reviews = {r["id"]: r["run_id"] for r in old["run_review"]}
    maps = {}
    for parent_id, parent in parents.items():
        children = [r for r in runs if r["strategy_id"] == parent_id]
        if not children and not parent["system_key"]:
            children = [None]
        for run in children:
            ident = run["id"] if run else next_id
            if not run:
                next_id += 1
            draft = not run or run["status"] == "draft"
            if run and draft:
                check(not run["opening_cash"] and not run["started_at"] and
                      not any(r["run_id"] == ident for r in old["ledger_event"] + old["opening_position"]),
                      f"draft {ident} has financial facts")
            timeline = [e for e in old["run_version_event"] if e["run_id"] == ident]
            current = max(timeline, key=lambda e: (e["effective_at"], e["id"]))["version_id"] if timeline else (
                run["strategy_version_id"] if run else None)
            copies = maps[ident] = {}
            definition = parent["definition"]
            for v in old["strategy_version"]:
                if v["strategy_id"] != parent_id:
                    continue
                record = {k: val for k, val in v.items() if k not in ("id", "strategy_id")}
                if record["review_id"] is not None and reviews[record["review_id"]] != ident:
                    report["detached_reviews"].append([ident, record["review_id"]])
                    record["review_id"] = None
                copies[v["id"]] = tx.add("strategy_version", strategy_id=ident, created_by="legacy", **record)["id"]
                if v["id"] == current:
                    definition = v["definition"]
            if current is not None and not timeline:
                at = now if draft else run["started_at"]
                tx.add("strategy_version_event", id=-ident, strategy_id=ident, version_id=copies[current],
                       effective_at=at, recorded_at=now, source="migration", reason="legacy binding")
            if definition != parent["definition"]:
                if parent_id not in report["unpublished_sources"]:
                    report["unpublished_sources"].append(parent_id)
            tx.add("strategy", id=ident, name=(run or parent)["name"], description=parent["description"],
                   definition=definition, created_at=parent["created_at"], updated_at=parent["updated_at"],
                   revision=max(parent["revision"], (run or parent)["revision"]), status=(run or {}).get("status","draft"),
                   account_id=None if draft else run["account_id"], started_at=None if draft else run["started_at"],
                   closed_at=None if draft else run["closed_at"], purpose=(run or {}).get("purpose") or "normal")
            report["mapping"].append(dict(legacy_strategy_id=parent_id, run_id=ident if run else None,
                                          strategy_id=ident, versions=copies, legacy_name=parent["name"], name=(run or parent)["name"],
                                          suggested_account_id=run["account_id"] if run and draft else None))
    return maps


def restore_review_signatures(tx, old):
    """Only re-sign reviews whose original evidence still matches the 0007 digest."""
    for review in old["run_review"]:
        ident = review["run_id"]
        run = next(r for r in old["run"] if r["id"] == ident)
        account = tx.get("account", run["account_id"])
        material = [account["ledger_revision"], run["revision"],
                    *[[r for r in old[name] if r["run_id"] == ident]
                      for name in ("instruction", "run_activity", "run_monitoring_policy")],
                    [r for r in old["reconciliation"] if r["account_id"] == account["id"]],
                    [(r["id"], r["resolved_trade_id"]) for r in old["trade_fact"] if r["account_id"] == account["id"]]]
        digest = sha256(json.dumps(material, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        if digest == review["signature"] and run["status"] != "draft":
            signature = ReportUseCases._report_signature(tx, tx.get("strategy", ident), review["as_of"])
            tx.update("strategy_review", review["id"], signature=signature)


def import_facts(tx, old, maps):
    instructions = {row["id"]: row["run_id"] for row in old["instruction"]}
    for name, records in old.items():
        if name in {"run", "strategy", "strategy_version"}:
            continue
        for original in records:
            if name == "write_request":
                tx.add(name, id=original["id"], fingerprint="retired", result={})
                continue
            ident = original.get("run_id") or instructions.get(original.get("instruction_id"))
            record = translate(original, maps.get(ident))
            if name == "ledger_event":
                record["successor_strategy_id"] = record["details"].pop("successor_strategy_id", None)
            if name == "account":
                record["current"] = {}
            if name == "notification_delivery" and record["status"] == "pending":
                record["status"] = "legacy_pending"
            if name == "run_review":
                # The old evidence hash uses a different projection. Keep the snapshot visibly stale.
                record["signature"] = "legacy:" + original["signature"]
            if name == "event_log" and "run_name" in original["data"]:
                data = record["data"]
                data["text"] = card(record["name"], data, data.get("reason", ""))
            tx.add(name.replace("run_", "strategy_", 1) if name.startswith("run_") else name, **record)

    for run in old["run"]:
        ident = run["id"]
        if run["status"] == "draft":
            continue
        starts = tx.find("ledger_event", kind="start", strategy_id=ident)
        incoming = tx.find("ledger_event", successor_strategy_id=ident)
        if starts or incoming:
            check(len(starts) + len(incoming) == 1 and not run["opening_cash"], f"duplicate start {ident}")
            check((starts or incoming)[0]["effective_at"] == run["started_at"], f"start time mismatch {ident}")
        else:
            check(run["opening_cash"] or tx.find("opening_position", strategy_id=ident)
                  or tx.find("ledger_event", strategy_id=ident, kind="legacy_allocate")
                  or run["legacy_status"] or run["purpose"] == "carryover", f"missing start {ident}")
            tx.add("ledger_event", id=-ident, account_id=run["account_id"], strategy_id=ident,
                   effective_at=run["started_at"], kind="start", amount=run["opening_cash"], details={})


def verify(tx, old, sequences):
    conn = tx.connection
    for name, high in sequences.items():
        if name in {"ledger_event", "event_log"}:
            conn.exec_driver_sql("INSERT INTO sqlite_sequence(name,seq) SELECT ?,? WHERE NOT EXISTS "
                                 "(SELECT 1 FROM sqlite_sequence WHERE name=?)", (name, high, name))
            conn.exec_driver_sql("UPDATE sqlite_sequence SET seq=max(seq,?) WHERE name=?", (high, name))
    for account in old["account"]:
        prior = translate(account["current"])
        after = rebuild(tx, account["id"])["current"]
        for run in old["run"]:
            if run["status"] == "draft" and run["account_id"] == account["id"]:
                empty = prior["strategies"].pop(str(run["id"]), None)
                check(not empty or (empty["cash"] == "0.00" and not empty["positions"]), "nonempty draft")
        check(prior == after, f"asset mismatch in account {account['id']}")
    check(not conn.exec_driver_sql("PRAGMA foreign_key_check").first(), "invalid references")
    check(conn.exec_driver_sql("PRAGMA integrity_check").all() == [("ok",)], "integrity check failed")


def convert(source, target, *, dry_run=False):
    source, target = Path(source).resolve(), Path(target).resolve()
    require(source.is_file(), "source must be a file")
    require(source != target and not target.exists(), "target already exists", "already_exists")
    require(target.parent.is_dir(), "target directory must exist")
    original = SQLiteStore(source, None)
    with original.lock(exclusive=True), TemporaryDirectory(dir=target.parent) as tmp:
        snapshot = SQLiteStore(Path(tmp) / "source.db", None)
        result = SQLiteStore(Path(tmp) / "converted.db", None)
        original._copy_database(source, snapshot.path, {"0007"})
        report = dict(dry_run=dry_run, source_sha256=sha256(snapshot.path.read_bytes()).hexdigest(),
                      source_revision="0007", target_revision=result.head, mapping=[], detached_reviews=[], unpublished_sources=[])
        try:
            old, sequences = read_snapshot(snapshot)
            report["records"] = {name: len(rows) for name, rows in old.items()}
            report["pending_deliveries"] = [r["id"] for r in old["notification_delivery"] if r["status"] == "pending"]
            result.initialize()
            with result.transaction(write=True) as tx:
                tx.connection.exec_driver_sql("PRAGMA defer_foreign_keys=ON")
                maps = import_strategies(tx, old, report)
                import_facts(tx, old, maps)
                verify(tx, old, sequences)
                restore_review_signatures(tx, old)
            if not dry_run:
                result.backup(target)
        except (SQLAlchemyError, KeyError, ValueError, TypeError) as exc:
            raise LedgerError("migration_conflict", f"invalid 0007 data ({type(exc).__name__})") from exc
        finally:
            snapshot.engine.dispose()
            result.engine.dispose()
        return report
