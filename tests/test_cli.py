import json
import subprocess
import sys


def command(db, *args):
    return subprocess.run(
        [sys.executable, "-m", "strathive", "--db", str(db), *args],
        capture_output=True, text=True, timeout=15,
    )


def invoke(db, *args):
    process = command(db, *args)
    assert process.returncode == 0, process.stdout + process.stderr
    result = json.loads(process.stdout)
    assert result["ok"]
    return result["data"]


def test_admin_cli_envelope_backup_and_restore(tmp_path):
    from strathive.bootstrap import build
    db = tmp_path / "ledger.db"
    assert invoke(db, "db", "init")["revision"] == "0006"
    assert invoke(db, "db", "init")["revision"] == "0006"
    assert invoke(db, "security", "lookup", "000001")["market"] == "SZ"
    assert invoke(db, "security", "lookup", "SH.510300")["kind"] == "etf"
    bad = command(db, "security", "lookup", "不存在")
    assert bad.returncode == 3 and json.loads(bad.stdout)["error"]["code"] == "not_found"
    invalid = command(db, "db", "backup")
    assert invalid.returncode == 2 and json.loads(invalid.stdout)["error"]["code"] == "invalid_input"

    app, _ = build(db)
    account = app.open_account("test", "100", "0.0003", "2026-11-01T09:00:00")
    backup = tmp_path / "backup.db"
    restored = tmp_path / "restored.db"
    invoke(db, "db", "backup", "--file", str(backup))
    invoke(restored, "db", "restore", "--file", str(backup))
    assert build(restored)[0].accounts(account["id"]) == app.accounts(account["id"])
    duplicate = command(restored, "db", "restore", "--file", str(backup))
    assert duplicate.returncode
    assert json.loads(duplicate.stdout)["error"]["code"] == "already_exists"
