"""Exercise the client as shipped to an agent, with a local Streamable HTTP peer."""
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import subprocess
import sys
from threading import Thread

import pytest


ROOT = Path(__file__).resolve().parents[1]
CLIENT = ROOT / "skills/strathive-advisor/scripts/tools.py"


@pytest.fixture
def hub(tmp_path, monkeypatch):
    seen = []
    replies = []

    class Peer(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_DELETE(self):
            seen.append(("DELETE", self.headers))
            self.send_response(204)
            self.end_headers()

        def do_POST(self):
            message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append((message, self.headers))
            rpc = {"id": message.get("id"), "jsonrpc": "2.0"}
            if message["method"] == "initialize":
                self.send_response(200)
                self.send_header("Mcp-Session-Id", "demo")
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                rpc["result"] = {"protocolVersion": "2025-06-18"}
                self.wfile.write(json.dumps(rpc).encode())
            elif message["method"] == "notifications/initialized":
                self.send_response(202)
                self.end_headers()
            else:
                reply = replies.pop(0)
                if isinstance(reply, int):
                    self.send_error(reply)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.end_headers()
                self.wfile.write(b': ping\n\ndata: {"jsonrpc":"2.0","method":"notifications/progress"}\n\n')
                self.wfile.write(b"event: message\ndata: " + json.dumps(dict(rpc, **reply)).encode() + b"\n\n")

    with HTTPServer(("127.0.0.1", 0), Peer) as server:
        thread = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{server.server_port}/mcp/strathive"
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.delenv("STRATHIVE_TOOLS_URL", raising=False)
        monkeypatch.setenv("STRATHIVE_TOKEN", "private")
        config = tmp_path / ".config/strathive-tools/client.json"
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({"url": url}))
        try:
            yield url, seen, replies
        finally:
            server.shutdown()
            thread.join()


def run(*args, stdin="", fail=False):
    result = subprocess.run([sys.executable, "-I", "-S", str(CLIENT), *args], capture_output=True,
                            text=True, input=stdin, timeout=8)
    if fail:
        assert result.returncode and not result.stdout and "private" not in result.stderr
        return result.stderr
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_catalog_session_pagination_and_search(hub):
    _, seen, replies = hub
    tool = {"name": "issuer", "description": "查询公告", "inputSchema": {"type": "object"}}
    replies.extend([{"result": {"tools": [{"name": "other"}], "nextCursor": "next"}},
                    {"result": {"tools": [tool]}}])
    assert run("list", "公告") == {"tools": [tool]}
    assert seen[0][0]["method"] == "initialize"
    assert seen[1][0] == {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}
    assert seen[2][0]["method"] == seen[3][0]["method"] == "tools/list"
    assert seen[3][0]["params"] == {"cursor": "next"}
    assert seen[4][0] == "DELETE"
    for _, headers in seen[1:]:
        assert headers["Mcp-Session-Id"] == "demo"
        assert headers["MCP-Protocol-Version"] == "2025-06-18"
        assert "Authorization" not in headers


def test_find_follows_live_metadata_without_running_research(hub):
    _, seen, replies = hub
    tool = {"name": "one", "description": "词条 A", "inputSchema": {"type": "object"}}
    skill = {"name": "two", "uri": "skill://two/SKILL.md", "description": "词条 B"}
    replies.extend([
        {"result": {"structuredContent": {"skills": [skill]}}},
        {"result": {"tools": [{"name": "other"}], "nextCursor": "next"}},
        {"result": {"tools": [tool]}},
        {"result": {"structuredContent": {"skills": []}}},
        {"result": {"tools": []}},
    ])
    assert run("find", " 词条 ") == {
        "tools": [{"name": "one", "description": "词条 A"}], "skills": [skill],
    }
    assert run("find", "词条") == {"tools": [], "skills": []}
    assert [msg["params"]["name"] for msg, _ in seen
            if msg != "DELETE" and msg["method"] == "tools/call"] == ["mcphub_list_skills"] * 2


def test_find_distinguishes_partial_results_from_empty_catalogs(hub):
    _, _, replies = hub
    skills = {"result": {"structuredContent": {"skills": [{"name": "Example"}]}}}
    tools = {"result": {"tools": [{"name": "Example"}]}}
    replies.extend([skills, 504, 503, tools, 503, 504])
    assert run("find", "example") == {"skills": [{"name": "Example"}], "unavailable": ["tools"]}
    assert run("find", "example") == {"tools": [{"name": "Example"}], "unavailable": ["skills"]}
    assert "两个目录" in run("find", "example", fail=True)


def test_skill_directory_and_files(hub):
    _, seen, replies = hub
    uri = "skill://example/SKILL.md"
    entry = {"uri": uri, "name": "Example"}
    replies.extend([{"result": {"structuredContent": {"skills": [], "nextCursor": "page-2"}}},
                    {"result": {"structuredContent": {"skills": [entry]}}},
                    {"result": {"content": [{"type": "text", "text": '{"content":"example"}'}]}},
                    {"result": {"structuredContent": {"content": "details", "hasMore": False}}}])
    assert run("skills", "example") == {"skills": [entry]}
    assert run("skill", uri) == {"content": "example"}
    assert run("file", "Example", "notes.md", "--offset", "12")["content"] == "details"
    assert [msg["params"] for msg, _ in seen if msg != "DELETE" and msg["method"] == "tools/call"] == [
        {"name": "mcphub_list_skills", "arguments": {}},
        {"name": "mcphub_list_skills", "arguments": {"cursor": "page-2"}},
        {"name": "mcphub_get_skill", "arguments": {"uri": uri}},
        {"name": "mcphub_get_skill_file", "arguments": {"name": "Example", "path": "notes.md", "offset": 12}},
    ]


def test_call_and_errors(hub, tmp_path, monkeypatch):
    url, seen, replies = hub
    monkeypatch.setenv("HOME", str(tmp_path / "empty"))
    assert "STRATHIVE_TOOLS_URL" in run("list", fail=True)
    monkeypatch.setenv("STRATHIVE_TOOLS_URL", url)
    content = {"content": [{"type": "text", "text": "ok"}]}
    replies.extend([{"result": content}, {"error": {"code": -32602, "message": "private"}},
                    {"result": {"isError": True, "content": [{"type": "text", "text": "private"}]}}, 503])
    assert run("call", "announce", "-", stdin='{"market":"SH"}') == content
    assert seen[2][0]["params"] == {"name": "announce", "arguments": {"market": "SH"}}
    monkeypatch.setenv("STRATHIVE_TOOLS_URL", "invalid")
    assert "-32602" in run("--url", url, "call", "announce", fail=True)
    assert "执行失败" in run("--url", url, "call", "announce", fail=True)
    assert "503" in run("--url", url, "list", fail=True)
    assert "相对路径" in run("--url", url, "file", "example", "../secret", fail=True)
    assert not replies


def test_repeated_cursor_stops(hub):
    _, seen, replies = hub
    replies.extend([{"result": {"tools": [], "nextCursor": "stuck"}}] * 2)
    assert "分页游标重复" in run("list", fail=True)
    assert seen[-1][0] == "DELETE"


def test_consumer_bundles():
    for role in ("manager", "manager-openclaw", "advisor", "assistant", "data-agent"):
        bundle = ROOT / f"skills/strathive-{role}"
        assert (bundle / "scripts/tools.py").read_bytes() == (ROOT / "scripts/skills/tools.py").read_bytes()
        if role != "data-agent":
            assert "(references/tools.md)" in (bundle / "SKILL.md").read_text()
        guide = (bundle / "references/tools.md").read_text()
        assert "tools.py find" in guide and "{request}" not in guide
        assert ("sessions_send" in guide) == (role not in ("manager", "data-agent"))
        assert ("请用户把脱敏需求单转交" in guide) == (role == "manager")
