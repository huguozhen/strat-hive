import json
from pathlib import Path
import subprocess
import sys

import pytest

CLI = Path(__file__).resolve().parents[1] / "skills/strathive-data-agent/scripts/request_queue.py"


@pytest.fixture
def queue(tmp_path):
    path = tmp_path / "QUEUE.md"
    path.write_bytes(b"old\r\nnotes")

    def run(*args, fail=False):
        before = path.read_bytes()
        result = subprocess.run([sys.executable, "-IB", CLI, "--file", path, *args],
                                capture_output=True, text=True, timeout=10)
        assert path.read_bytes().startswith(before)
        if fail:
            assert result.returncode and before == path.read_bytes()
            return result.stderr
        assert not result.returncode, result.stderr
        return json.loads(result.stdout)

    return run


def test_waiting_and_partial_delivery(queue):
    start = ["add", "T", "--source", "main", "--need", "查公告", "--accept", "给出处"]
    first = queue(*start)
    assert queue(*start) == first
    queue(*start[:-1], "changed", fail=True)

    def move(state, *extra, **opts):
        return queue("move", "T", state, "--note", "公开样本复核", *extra, **opts)

    move("delivery", fail=True)
    move("researching")
    move("waiting_user", "--reason", "auth", fail=True)
    move("waiting_user", "--reason", "auth", "--receipt", "req1")
    move("integrating", fail=True)
    move("blocked")
    move("researching", fail=True)
    move("researching", "--receipt", "answer1")
    move("integrating")
    move("verifying")
    move("delivery")
    assert queue("show", "T")["evidence"]
    queue("receipt", "T", "source", "ok1")
    queue("receipt", "T", "source", "again", fail=True)
    move("done", fail=True)
    assert queue("list")[0]["receipts"] == {"source": "ok1"}
    move("done", "--user-receipt", "ok2")
    assert not queue("list")
    assert queue(*start)["state"] == "done"
    assert len(queue("list", "--all")) == 1


def test_user_only_and_no_secrets(queue):
    prefix = ["add", "X", "--source", "user", "--need", "查公告", "--accept"]
    for value in ("https://example.invalid/auth", "Bearer private", "token=private", "a\nb"):
        assert "private" not in queue(*prefix, value, fail=True)
    queue(*prefix, "日期")
    for state in ("researching", "verifying", "delivery"):
        queue("move", "X", state, "--note", "已核实")
    queue("move", "X", "done", "--note", "复用存量", "--receipt", "ok")


def test_declined_auth_reports_no_delivery_of_capability(queue):
    queue("add", "T", "--source", "user", "--need", "公告", "--accept", "来源")
    queue("move", "T", "researching", "--note", "访问上游")
    queue("move", "T", "waiting_user", "--reason", "auth", "--note", "需要同意", "--receipt", "msg1")
    queue("move", "T", "delivery", "--note", "未开通", "--declined", fail=True)
    queue("move", "T", "delivery", "--note", "未开通", "--declined", "--receipt", "msg2")
    result = queue("move", "T", "done", "--note", "已告知替代方案", "--receipt", "msg3")
    assert result["outcome"] == "declined" and "evidence" not in result
