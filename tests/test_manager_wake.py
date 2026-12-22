import json
import subprocess
import sys
from pathlib import Path

import pytest

SKILLS = Path(__file__).resolve().parents[1] / "skills"
MANAGER = SKILLS / "strathive-manager-openclaw"
CHECK = MANAGER / "scripts/check_wake.py"


def run_check(tmp_path, receipt, *, stop="completed", refusal=False, status="ok",
              tools=("mcp__openclaw__strathive_call", "mcp__openclaw__message")):
    log = tmp_path / "run.json"
    marker = tmp_path / "wake-current"
    # A completed run can include both a pre-trade write and corrected input errors.
    meta = {"toolSummary": {"tools": tools, "calls": 18, "failures": 5},
            "completion": {"stopReason": stop, "refusal": refusal}}
    log.write_text(json.dumps({"status": status, "result": {"meta": meta}}))
    if receipt is not None:
        marker.write_text(receipt if isinstance(receipt, str) else json.dumps(receipt))
    result = subprocess.run([sys.executable, str(CHECK), str(log), str(marker)],
                            text=True, capture_output=True)
    assert result.stderr == ""
    return result.returncode, result.stdout.strip()


@pytest.mark.parametrize("receipt", [
    None, "", "{", [], {"attempt": "wake-current"}, {"attempt": "wake-previous", "activity_id": 4},
    {"attempt": "wake-current", "activity_id": True}, {"attempt": "wake-current", "activity_id": 0},
    {"attempt": "wake-current", "skip": "cancelled"}, {"attempt": "wake-current", "skip": "unknown"},
    {"attempt": "wake-current", "skip": "paused", "activity_id": 1},
])
def test_completed_reply_without_current_close_is_incomplete(tmp_path, receipt):
    rc, text = run_check(tmp_path, receipt)
    assert rc == 1 and text.startswith("INCOMPLETE ")


def test_corrected_failures_do_not_invalidate_close(tmp_path):
    receipt = {"attempt": "wake-current", "activity_id": 5}
    assert run_check(tmp_path, receipt) == (0, "OK activity_id=5")


@pytest.mark.parametrize("reason", ["market_closed", "paused", "ended"])
def test_explicit_exemption_is_distinct_from_write(tmp_path, reason):
    receipt = {"attempt": "wake-current", "skip": reason}
    assert run_check(tmp_path, receipt, tools=["strathive_call"]) == (0, "SKIP " + reason)


@pytest.mark.parametrize("kwargs", [
    {"stop": "cancelled"}, {"refusal": True}, {"status": "error"}, {"tools": ["message"]}, {"tools": None},
])
def test_marker_alone_cannot_turn_failed_run_into_success(tmp_path, kwargs):
    assert run_check(tmp_path, {"attempt": "wake-current", "activity_id": 7}, **kwargs)[0] == 1


def test_incomplete_log_does_not_leak_private_contents(tmp_path):
    log = tmp_path / "log"
    log.write_text('{"partial": "sensitive data')
    result = subprocess.run([sys.executable, str(CHECK), str(log), str(tmp_path / "receipt")],
                            text=True, capture_output=True)
    assert (result.returncode, result.stdout.strip(), result.stderr) == (1, "INCOMPLETE invalid_log", "")


def test_managed_wake_guide_ships_with_skill():
    managed = (MANAGER / "SKILL.md").read_text()
    assert all(term in managed for term in ("final=false", "final=true", "cancelled", "references/wake.md"))
    assert "check_wake.py" in (MANAGER / "references/wake.md").read_text()
    assert "final=false" not in (SKILLS / "strathive-manager/SKILL.md").read_text()
