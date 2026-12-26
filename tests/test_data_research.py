import importlib.util
from hashlib import sha256
import io
import json
from pathlib import Path
import subprocess
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
import zipfile

import pytest


SCRIPT = Path(__file__).parents[1] / "skills/strathive-data-agent/scripts/research.py"
spec = importlib.util.spec_from_file_location("data_research", SCRIPT)
research = importlib.util.module_from_spec(spec)
spec.loader.exec_module(research)


def test_public_sources_and_candidate_provenance(monkeypatch, capsys):
    seen = {}

    def fetch(url, payload=None):
        parts = urlsplit(url)
        seen[parts.hostname] = parse_qs(parts.query)
        if parts.hostname == "api.skillhub.cn":
            assert parts.path == "/api/skills"
            assert seen[parts.hostname] == {"keyword": ["公告 PDF"], "sortBy": ["score"], "pageSize": ["3"]}
            return {"code": 0, "data": {"skills": [
                {"slug": "a-stock", "name": "A 股公告", "description_zh": "中文搜索", "version": "1.2.0",
                 "labels": {"requires_api_key": "true", "pricing_type": "paid"}, "credentials": "hidden"},
            ]}}
        if parts.hostname == "modelscope.cn":
            assert parts.path == "/openapi/v1/mcp/servers"
            assert payload == {"search": "公告 PDF", "filter": {}, "page_number": 1, "page_size": 3}
            return {"success": True, "data": {"mcp_server_list": [
                {"id": "@example/reports", "name": "A 股公告", "description": "魔搭工具"},
            ]}}
        if parts.hostname == "registry.modelcontextprotocol.io":
            server = {
                "name": "org.example/reports", "version": "0.3",
                "websiteUrl": "https://example.org/docs?token=hidden",
                "repository": {"url": "https://hidden@github.com/a/b"},
                "remotes": [{"type": "streamable-http", "url": "https://example.org/hidden"}],
                "packages": [{"registryType": "npm", "environmentVariables": [{"value": "hidden"}]}],
            }
            return {"servers": [{"server": server}, {
                "server": {**server, "version": "0.2"},
                "_meta": {"io.modelcontextprotocol.registry/official": {"isLatest": False}},
            }]}
        if parts.hostname == "clawhub.ai":
            skill = {"slug": "reports", "canonicalUrl": "/team/skills/reports"}
            return {"results": [skill, skill, {"slug": "bad", "native": {"skill": {"isSuspicious": True}}}]}
        if parts.hostname == "skills.sh":
            return {"skills": [{"id": "a/b/reports", "source": "a/b"}, {"id": "a/b/charts", "source": "a/b"}]}
        assert parts.hostname == "api.github.com"
        return {"items": [
            {"full_name": "a/b", "license": {"spdx_id": "MIT"}},
            {"full_name": "x/y", "archived": True},
            {"full_name": "x/z", "private": True},
        ]}

    monkeypatch.setattr(research, "fetch", fetch)
    assert research.main(["公告 PDF", "--limit", "3"]) == 0
    output = capsys.readouterr().out
    assert "hidden" not in output
    sources = json.loads(output)["sources"]
    assert len(sources) == len(seen) == 6
    assert list(sources)[:2] == ["skillhub", "modelscope"]
    skillhub, = sources["skillhub"]["candidates"]
    assert skillhub["url"] == "https://skillhub.cn/skills/a-stock" and skillhub["summary"] == "中文搜索"
    assert skillhub["requires_api_key"] == "true" and skillhub["pricing"] == "paid"
    modelscope, = sources["modelscope"]["candidates"]
    assert modelscope["url"] == "https://modelscope.cn/mcp/servers/%40example/reports"
    assert seen["registry.modelcontextprotocol.io"] == {"search": ["公告 PDF"], "limit": ["3"], "version": ["latest"]}
    assert seen["api.github.com"]["per_page"] == ["3"]
    server, = sources["registry"]["candidates"]
    assert server["url"].endswith("org.example%2Freports/versions/0.3")
    assert server["website"] == "https://example.org/docs"
    assert server["remotes"] == ["streamable-http"] and server["packages"] == ["npm"]
    skill, = sources["clawhub"]["candidates"]
    assert skill["url"] == "https://clawhub.ai/team/skills/reports"
    assert sources["clawhub"]["filtered_or_duplicate"] == 2
    assert len(sources["skills-sh"]["candidates"]) == 2
    repo, = sources["github"]["candidates"]
    assert repo["url"] == "https://github.com/a/b" and repo["license"] == "MIT"


def test_partial_results_survive_rate_limits_and_schema_drift(monkeypatch, capsys):
    def fetch(url, payload=None):
        if "modelscope.cn" in url:
            return {"success": False, "message": "hidden"}
        if url.startswith(research.REGISTRY):
            raise HTTPError(url, 429, "hidden", {}, None)
        assert parse_qs(urlsplit(url).query)["q"] == ["reports mcp archived:false"]
        return {"items": [None, {"full_name": "a/b"}]}

    monkeypatch.setattr(research, "fetch", fetch)
    assert research.main(["reports", "--kind", "mcp"]) == 0
    result = json.loads(capsys.readouterr().out)["sources"]
    assert set(result) == {"modelscope", "registry", "github"}
    assert result["modelscope"] == {"error": "ModelScope search failed"}
    assert result["registry"] == {"error": "HTTP 429"}
    assert result["github"]["incomplete"] and result["github"]["invalid_entries"] == 1
    assert result["github"]["candidates"][0]["kind"] == "repository"


def test_empty_search_is_distinct_from_failed_search(monkeypatch, capsys):
    def fetch(url):
        if "skillhub.cn" in url:
            return {"code": 403, "message": "hidden"}
        if "clawhub.ai" in url:
            return {"results": [{}]}
        if "skills.sh" in url:
            return {"moved": []}
        raise URLError("hidden")

    monkeypatch.setattr(research, "fetch", fetch)
    assert research.main(["reports", "--kind", "skill"]) == 1
    output = capsys.readouterr().out
    assert "hidden" not in output
    assert all("error" in r for r in json.loads(output)["sources"].values())
    monkeypatch.setattr(research, "fetch", lambda _: {"results": []})
    assert research.main(["reports", "--source", "clawhub"]) == 0
    sources = json.loads(capsys.readouterr().out)["sources"]
    assert list(sources) == ["clawhub"] and not sources["clawhub"]["candidates"]


@pytest.mark.parametrize("args", [
    ["https://example.org/private?token=hidden"],
    ["reports", "--kind", "skill", "--source", "registry"],
    ["reports", "--limit", "11"],
])
def test_invalid_search_never_sent(monkeypatch, args):
    monkeypatch.setattr(research, "fetch", lambda _: pytest.fail("unexpected request"))
    with pytest.raises(SystemExit) as exc:
        research.main(args)
    assert exc.value.code == 2


def test_cli_runs_in_isolated_mode():
    run = subprocess.run([sys.executable, "-IB", SCRIPT, "--help"], text=True, capture_output=True, check=True)
    assert "--kind" in run.stdout and "skills-sh" in run.stdout


def stub_package(monkeypatch, *, extra="_meta.json", tamper=False, version="1.2.3"):
    original = b"---\nname: reports\n---\n"
    package = io.BytesIO()
    with zipfile.ZipFile(package, "w") as archive:
        archive.writestr("SKILL.md", original.replace(b"reports", b"changed") if tamper else original)
        if extra:
            archive.writestr(extra, b"{}")

    def manifest(url):
        assert url == "https://api.skillhub.cn/api/v1/skills/reports/files?version=1.2.3"
        return {"version": version, "count": 1, "files": [
            {"path": "SKILL.md", "size": len(original), "sha256": sha256(original).hexdigest()},
        ]}

    monkeypatch.setattr(research, "fetch", manifest)
    monkeypatch.setattr(research, "download", lambda slug, version: package.getvalue())


def test_pin_and_stage_without_install(monkeypatch, tmp_path, capsys):
    stub_package(monkeypatch)
    assert research.main(["reports", "--stage-skillhub", "1.2.3", str(tmp_path)]) == 0
    result = json.loads(capsys.readouterr().out)
    archive = Path(result["archive"])
    assert result["installed"] is False and result["verified_files"] == 1
    assert archive.parent.parent == tmp_path and list(archive.parent.iterdir()) == [archive]
    assert result["sha256"] == sha256(archive.read_bytes()).hexdigest()
    assert result["excluded"] == ["_meta.json"]
    with zipfile.ZipFile(archive) as staged:
        assert staged.namelist() == ["SKILL.md"]


@pytest.mark.parametrize("changes", [
    {"version": "1.2.4"}, {"tamper": True}, {"extra": "../other"}, {"extra": "unlisted.py"},
])
def test_bad_archive_leaves_nothing(monkeypatch, tmp_path, changes):
    stub_package(monkeypatch, **changes)
    assert research.main(["reports", "--stage-skillhub", "1.2.3", str(tmp_path)]) == 1
    assert not list(tmp_path.iterdir())


def test_unknown_redirect_is_not_followed(monkeypatch):
    class Redirect:
        def open(self, url, timeout):
            assert url.startswith("https://api.skillhub.cn/")
            raise HTTPError(url, 302, "", {"Location": "https://example.org/pkg?key=hidden"}, None)

    monkeypatch.setattr(research, "build_opener", lambda _: Redirect())
    with pytest.raises(ValueError, match="unexpected download origin"):
        research.download("reports", "1.2.3")


def test_archive_limit_checked_before_staging(monkeypatch, tmp_path):
    stub_package(monkeypatch)
    monkeypatch.setattr(research, "MAX_PACKAGE", 8)
    assert research.main(["reports", "--stage-skillhub", "1.2.3", str(tmp_path)]) == 1
    assert not list(tmp_path.iterdir())
