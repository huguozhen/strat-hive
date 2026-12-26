"""Exercise the packaged data-agent CLI against an isolated MCPHub REST fixture."""

import json
import subprocess
import sys
import threading
import zipfile
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import pytest

CLI = Path(__file__).resolve().parents[1] / "skills/strathive-data-agent/scripts/hub.py"
SECRET = "private-credential-do-not-return"


@pytest.fixture
def hub(tmp_path):
    legacy = {"name": "legacy", "alias": "old", "tools": ["one"], "prompts": "all",
              "pinnedTools": ["one"], "resources": ["r"]}
    group = {"name": "strathive", "id": "id-123", "servers": [legacy], "skillsDelivery": "tools"}
    servers, skills, calls = {}, [], []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def handle_request(self):
            path = urlsplit(self.path).path.removeprefix("/api/")
            token = self.headers.get("x-auth-token")
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            if self.headers.get_content_type() == "multipart/form-data":
                prefix = f'Content-Type: {self.headers["Content-Type"]}\r\n\r\n'.encode()
                msg = BytesParser(policy=policy.default).parsebytes(prefix + raw)
                body = {p.get_param("name", header="content-disposition"):
                        p.get_payload(decode=True).decode() for p in msg.iter_parts()}
            else:
                body = json.loads(raw) if raw else {}
            calls.append((self.command, path, token, body))
            if path == "auth/login":
                assert body["password"] == SECRET + body["username"]
                return self.reply({"success": True, "token": SECRET + body["username"]})
            assert token in {SECRET + "admin", SECRET + "operator"}
            if path == "groups":
                data = [{"id": "ignore", "name": "other", "servers": []}, group]
            elif path == "servers" and self.command == "POST":
                assert token == SECRET + "admin"
                servers[body["name"]] = body["config"]
                data = None
            elif path == "servers":
                data = [{"name": s, "status": "connected", "error": SECRET} for s in servers]
            elif path.endswith("/oauth/personal"):
                assert token == SECRET + "operator" and self.command == "GET"
                data = {"connected": False, "authorizationUrl": "https://provider/?code=" + SECRET}
            elif path == "credentials":
                assert token == SECRET + "operator"
                data = [{"serverName": "pat", "configured": True, "maskedValues": [SECRET]}]
            elif path.startswith("servers/"):
                name = path.split("/")[1]
                data = {"name": name, "status": "connected", "config": servers[name],
                        "tools": [{"name": name + "-price", "inputSchema": {
                            "properties": {"symbol": {"description": SECRET}}, "required": ["symbol"]}},
                                  {"name": name + "-write", "enabled": False}, {"name": name + "-news"}]
                        if token == SECRET + "operator" else []}
            elif path == "groups/id-123/servers/batch" and self.command == "PUT":
                group["servers"] = body["servers"]
                data = group
            elif path == "groups/id-123/server-configs/feed/tools" and self.command == "PUT":
                group["servers"][1]["tools"] = body["tools"]
                data = group
            elif path == "groups/id-123/servers/feed" and self.command == "DELETE":
                group["servers"].pop()
                data = group
            elif path == "skills" and self.command == "POST":
                if "directory" in body:
                    package = json.loads(body["directory"])
                    assert package["files"][0]["path"] == "SKILL.md"
                    name = package["directory"]
                else:
                    name = body["url"].split("/")[-1]
                if "expectedVersion" in body:
                    assert body["expectedVersion"] == skills[0]["version"]
                    skills[0]["version"] = "b" * 64
                    data = skills[0]
                else:
                    data = {"id": "id-" + name, "name": name, "version": "a" * 64, "groupIds": [],
                            "enabled": True, "global": False}
                    skills.append(data)
            elif path == "skills":
                data = skills
            elif path == "groups/id-123/skills" and self.command == "PATCH":
                item = skills[0]
                if body == {"add": [item["id"]], "remove": []}:
                    item["groupIds"].append(group["id"])
                else:
                    assert body == {"remove": [item["id"]], "add": []}
                    item["groupIds"].remove(group["id"])
                data = [item]
            elif path == "skills/id-demo/revisions":
                data = [{"revision": 1, "version": "a" * 64, "current": False, "actor": SECRET}]
            elif path == "skills/id-demo/revisions/1/restore" and self.command == "POST":
                assert body["expectedVersion"] == "b" * 64
                skills[0]["version"] = "a" * 64
                data = skills[0]
            elif path == "registry/servers":
                assert "search=a+b" in self.path
                data = {"servers": [{"server": {"name": "io.demo/a", "headers": SECRET,
                                                "url": "https://github.com/foo?token=" + SECRET}}]}
            elif path == "skills/discover":
                assert "q=a+b" in self.path
                data = [{"name": "demo", "url": "https://skills.sh/a/b/demo"}]
            elif path == "market/servers/search":
                assert "query=a+b" in self.path
                return self.reply({"success": False, "message": SECRET}, 502)
            else:
                return self.reply({"success": False, "message": SECRET}, 404)
            self.reply({"success": True, "data": data, "message": SECRET})

        do_GET = do_PUT = do_POST = do_DELETE = do_PATCH = handle_request

        def reply(self, obj, status=200):
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(obj).encode())

    http = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=http.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    config = tmp_path / "admin.json"
    config.write_text(json.dumps({"base_url": f"http://127.0.0.1:{http.server_port}",
                                  "username": "admin", "password": SECRET + "admin",
                                  "operator_username": "operator", "operator_password": SECRET + "operator",
                                  "console_url": "http://hub.local/dashboard/"}))
    config.chmod(0o600)

    def cli(*args, fail=False):
        proc = subprocess.run([sys.executable, "-IB", CLI, "--config", config, *args], cwd=tmp_path,
                              text=True, capture_output=True, timeout=10)
        assert SECRET not in proc.stdout + proc.stderr
        assert proc.returncode == int(fail), (proc.stdout, proc.stderr)
        return json.loads(proc.stderr if fail else proc.stdout)

    try:
        yield cli, group, servers, skills, calls
    finally:
        http.shutdown()
        thread.join()
        http.server_close()


def test_publish_scoped_mcp_and_rollback(hub, tmp_path):
    cli, group, servers, _, calls = hub
    spec = tmp_path / "feed.json"
    spec.write_text(json.dumps({"name": "feed", "url": "https://provider.example/mcp",
                                "oauth": {"identityMode": "personal"}}))
    before = cli("inventory")["members"]
    assert not cli("add-server", spec)["published"]
    assert servers["feed"]["sharedWithUsers"] == ["operator"]
    assert servers["feed"]["visibility"] == "group"
    cli("add-server", spec, fail=True)
    assert sum(path == "servers" and method == "POST" for method, path, *_ in calls) == 1
    assert cli("auth-start", "feed") == {"name": "feed", "mode": "oauth", "bound": False,
                                         "console_url": "http://hub.local/dashboard/servers"}
    assert not cli("auth-status", "feed")["bound"]
    assert cli("inspect-server", "feed")["tools"][0]["parameters"] == ["symbol"]
    cli("publish-server", "feed", "write", fail=True)
    assert group["servers"] == before
    assert cli("publish-server", "feed", "price", "price")["changed"]
    assert group["servers"] == before + [{"name": "feed", "prompts": [], "resources": [], "tools": ["price"]}]
    assert not cli("publish-server", "feed", "price")["changed"]
    assert cli("publish-server", "feed", "news")["previous_tools"] == ["price"]
    assert group["servers"][1]["tools"] == ["price", "news"]
    assert cli("publish-server", "feed", "price", "--replace")["tools"] == ["price"]
    assert cli("unpublish-server", "feed")["changed"]
    assert not cli("unpublish-server", "feed")["changed"]
    assert group["servers"] == before


def test_stdio_and_personal_credential(hub, tmp_path):
    cli, _, servers, _, _ = hub
    spec = tmp_path / "stdio.json"
    spec.write_text(json.dumps({"name": "pat", "type": "stdio", "command": "demo",
                                "credentialTemplate": [{"target": "env", "name": "TOKEN"}]}))
    cli("add-server", spec, fail=True)
    assert not servers
    cli("add-server", spec, "--allow-stdio")
    status = cli("auth-status", "pat")
    assert status["bound"] and status["console_url"].endswith("/credentials")


def test_skill_import_group_preservation_and_revision(hub, tmp_path):
    cli, _, _, skills, _ = hub
    folder = tmp_path / "demo-1.0.0"
    folder.mkdir()
    (folder / "SKILL.md").write_text("---\nname: demo\ndescription: example\n---\n")
    version = cli("import-skill", folder)["version"]
    cli("import-skill", folder, fail=True)
    assert cli("publish-skill", "demo")["linked"]
    assert not cli("publish-skill", "demo")["changed"]
    skills[0]["groupIds"].append("other")
    assert not cli("unpublish-skill", "demo")["linked"]
    assert skills[0]["groupIds"] == ["other"]
    cli("import-skill", folder, "--expected-version", version, fail=True)
    skills[0]["groupIds"].clear()
    cli("import-skill", folder, "--expected-version", "invalid", fail=True)
    (folder / "SKILL.md").write_text("---\nname: demo\ndescription: next\n---\n")
    assert cli("import-skill", folder, "--expected-version", version)["changed"]
    assert cli("revisions", "demo")[0]["revision"] == 1
    assert cli("restore-skill", "demo", "1")["version"] == version


def test_zip_and_github(hub, tmp_path):
    cli, _, _, skills, _ = hub
    archive = tmp_path / "demo.zip"
    with zipfile.ZipFile(archive, "w") as out:
        out.writestr("SKILL.md", "---\nname: demo\ndescription: example\n---\n")
    assert cli("import-skill", archive)["name"] == "demo"
    with zipfile.ZipFile(archive, "w") as out:
        out.writestr("./公告助手-v1.2/SKILL.md", "---\nname: 'filings'\ndescription: 公告助手\n---\n")
        out.writestr("./公告助手-v1.2/_meta.json", '{"version":"1.2"}')
    assert cli("import-skill", archive)["name"] == "filings"
    with zipfile.ZipFile(archive, "w") as out:
        out.writestr("unsafe/SKILL.md", "")
        out.writestr("unsafe/../.env", SECRET)
    cli("import-skill", archive, fail=True)
    assert cli("import-skill", "https://github.com/dev/repo/tree/main/other")["name"] == "other"
    cli("import-skill", "https://example.com/repo/tree/main/other", fail=True)
    assert len(skills) == 3


def test_search_isolates_upstream_outage(hub):
    cli, *_ = hub
    result = cli("search", "a b")
    assert result["results"]["registry"] == [{"name": "io.demo/a"}]
    assert result["results"]["skills"][0]["url"] == "https://skills.sh/a/b/demo"
    assert "502" in result["errors"]["market"]
    cli("search", "a b", "--source", "market", fail=True)


def test_refuse_nonlocal_or_public_admin_file(hub, tmp_path):
    cli, *_, calls = hub
    config = tmp_path / "admin.json"
    config.chmod(0o644)
    cli("inventory", fail=True)
    config.chmod(0o600)
    config.write_text(json.dumps(dict(json.loads(config.read_text()), base_url="http://example.com")))
    cli("inventory", fail=True)
    assert not calls
