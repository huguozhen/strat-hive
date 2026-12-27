"""Install and upgrade helpers: ledger identification, unattended setup, credential plan and OpenClaw merge."""
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import sys

from alembic import command
import pytest

from strathive import settings
from strathive.adapters.convert import convert
from strathive.adapters.inspect import inspect
from strathive.bootstrap import build
from strathive.coordination import check
from strathive.coordination.platform import Platform, changes, feishu_credentials
from strathive.core.rules import LedgerError
from strathive.remote import access, migration

from legacy_fixture import old_holdings
from test_ledger import CATALOG

ROOT = Path(__file__).parents[1]


def legacy(tmp_path, revision="0007"):
    ledger, store = build(tmp_path / f"old-{revision}.db")
    store.catalog.prepare(CATALOG)
    if revision == "0007":
        old_holdings(store, "0005")
    else:
        store.migrations.set_main_option("script_location", str(ROOT / "tests" / "legacy"))
        with store.engine.begin() as connection:
            store.migrations.attributes["connection"] = connection
            command.upgrade(store.migrations, revision)
    store.engine.dispose()
    return store.path


def cli(*args):
    process = subprocess.run([sys.executable, "-m", "strathive", *args], capture_output=True, text=True, timeout=60)
    return json.loads(process.stdout.strip().splitlines()[-1])


def test_inspect_identifies_every_generation(tmp_path):
    old = legacy(tmp_path)
    found = inspect(old, summary=True)
    assert found["format"] == "legacy-0007" and found["integrity"] == "ok" and found["records"]["run"] == 1
    assert found["summary"]["runs"][0]["id"] == 1 and found["summary"]["accounts"][0]["positions"] == [["SH.600000", 90]]
    assert inspect(legacy(tmp_path, "0005"))["format"] == "legacy-older"
    target = tmp_path / "new.db"
    convert(old, target)
    after = inspect(target, summary=True)
    assert after["format"] == "strategy" and after["summary"]["strategies"][0]["id"] == 1
    assert after["summary"]["accounts"][0]["cash"] == found["summary"]["accounts"][0]["cash"]
    sqlite3.connect(tmp_path / "plain.db").execute("CREATE TABLE x (a)")
    assert inspect(tmp_path / "plain.db")["format"] == "unknown"
    (tmp_path / "text.db").write_text("not sqlite")
    assert inspect(tmp_path / "text.db")["format"] == "unknown"
    sqlite3.connect(tmp_path / "empty.db").close()
    assert inspect(tmp_path / "empty.db")["format"] == "empty"
    assert inspect(old)["path"] == str(old) and old.read_bytes() == old.read_bytes()


def test_unattended_setup_selects_only_current_ledgers(tmp_path):
    assert cli("--version")["data"]["version"]
    old = legacy(tmp_path)
    refused = cli("setup", "--ledger", str(old))
    assert refused["error"]["code"] == "migration_required" and "convert" in refused["error"]["message"]
    assert "ledger" not in settings.settings()
    new = tmp_path / "data" / "ledger.sqlite3"
    assert cli("setup", "--ledger", str(new), "--new")["data"]["ledger"]["revision"] == "1002"
    assert settings.ledger_path() == new
    assert cli("setup", "--ledger", str(new), "--new")["error"]["code"] == "already_exists"
    assert cli("setup", "--ledger", str(new), "--source", "keep")["ok"]
    assert cli("setup", "--source", "public")["error"]["code"] == "invalid_input"
    assert cli("db", "inspect")["data"]["format"] == "strategy"


def test_migration_plan_maps_old_scopes_through_the_report():
    report = {"ok": True, "data": {"source_sha256": "x", "mapping": [
        dict(legacy_strategy_id=3, run_id=5, strategy_id=5), dict(legacy_strategy_id=3, run_id=8, strategy_id=8),
        dict(legacy_strategy_id=4, run_id=None, strategy_id=9)]}}
    config = {"agents": {
        "steward": dict(grants=["run_record", "deployment", "account_write"], all_objects=True, token_sha256="a"),
        "grid": dict(grants=["run_decide", "strategy", "market_read"], runs=[5], strategies=[3], token_sha256="b"),
        "wide": dict(grants=["run_decide"], strategies=[3], token_sha256="c"),
        "quotes": dict(grants=["market_read"], token_sha256="d"),
        "new": dict(grants=list(access.ROLES["strategy"]), strategies=[9], format_version=2, token_sha256="e")},
        "notify": {"desk": dict(agent="steward", url="http://127.0.0.1:8644/webhooks/strathive")}}
    plan = migration.plan(config, report)
    assert {k["agent"] for k in plan["keep"]} == {"quotes", "new"}
    rows = {r["agent"]: r for r in plan["reissue"]}
    assert [p["role"] for p in rows["steward"]["proposals"]] == ["assistant", "instruction"]
    assert rows["grid"]["proposals"] == [dict(agent="grid", role="strategy", strategy=5, command=
        "strathive remote agent grant grid --role strategy --strategy 5 --token-file <私有目录>/grid.token")]
    assert not rows["grid"]["decision_needed"] and "[8]" in rows["grid"]["notes"][0]
    assert [p["strategy"] for p in rows["wide"]["proposals"]] == [5, 8] and rows["wide"]["decision_needed"]
    assert plan["subscriptions"] == [dict(subscription="desk", agent="steward", keep_name=True, action="repoint",
        url="http://127.0.0.1:8644/webhooks/strathive", suggested_agent="steward-desk",
        note=plan["subscriptions"][0]["note"])]
    with pytest.raises(LedgerError):
        migration.plan(config, {"mapping": []})


class Owner:
    owner, app_id = "ou_owner", "app"

    def verify(self, chat):
        assert chat == "oc_desk"


def onboarded(tmp_path, **feishu):
    """The shape `openclaw onboard` writes, plus a Feishu channel the user connected."""
    path = tmp_path / "openclaw" / "openclaw.json"
    path.parent.mkdir()
    path.write_text(json.dumps({
        "agents": {"entries": {"main": {"name": "main", "workspace": str(tmp_path / "ws")}},
                   "defaults": {"workspace": str(tmp_path / "ws"), "model": "openai/gpt"}},
        "gateway": {"mode": "local", "auth": {"mode": "token", "token": "keep-me"}, "port": 19431},
        "tools": {"profile": "full"},
        "channels": {"feishu": {"enabled": True, "appId": "${FEISHU_APP_ID}", "appSecret": "${FEISHU_APP_SECRET}",
                                "dmPolicy": "pairing", **feishu}}}))
    root = tmp_path / "bridge"
    root.mkdir(mode=0o700)
    return Platform(dict(openclaw_config=str(path), skills=str(ROOT / "skills"), port=8644, desk="oc_desk"),
                    root, Owner())


def test_merge_into_default_openclaw_profile(tmp_path):
    p = onboarded(tmp_path)
    before = json.loads(p.config_path.read_text())
    plan = p.install(dry_run=True)
    assert json.loads(p.config_path.read_text()) == before
    paths = {c["path"] for c in plan["changes"]}
    assert {"channels.feishu.allowFrom", "session.dmScope", "agents.entries.instruction.workspace", "bindings"} <= paths
    assert "plugins.allow" not in paths and not any(p.startswith("gateway") or "model" in p for p in paths)
    result = p.install()
    after = json.loads(p.config_path.read_text())
    assert after["gateway"] == before["gateway"] and after["agents"]["defaults"]["model"] == "openai/gpt"
    assert after["channels"]["feishu"]["appSecret"] == "${FEISHU_APP_SECRET}"
    assert after["channels"]["feishu"]["allowFrom"] == ["ou_owner"] and "allow" not in after["plugins"]
    assert json.loads(Path(result["backup"]).read_text()) == before
    assert (tmp_path / "ws" / "skills" / "strathive-admin" / "references" / "upgrade.md").is_file()
    assert p.install()["changes"] == []
    daily = p.permissions("daily")
    tools = json.loads(p.config_path.read_text())["agents"]["entries"]["main"]["tools"]
    assert daily["changes"] and tools["profile"] == "minimal" and "strathive_host" in tools["alsoAllow"]
    p.permissions("admin")
    assert "profile" not in json.loads(p.config_path.read_text())["agents"]["entries"]["main"]["tools"]
    oc = json.loads(p.config_path.read_text())
    assert check._agents(dict(owner="ou_owner", desk="oc_desk"), p.root, oc)[0]
    assert check._plugin(dict(owner="ou_owner", desk="oc_desk", port=8644), p.root, oc)[0]
    assert not check._main_tools(oc)[0]
    assert check._desk_tools(oc)[0]
    oc["agents"]["entries"]["instruction"]["tools"]["alsoAllow"] = ["strathive_desk"]
    assert "trade_record" in check._desk_tools(oc)[1]["missing"]
    p.config_path.write_text(json.dumps(oc))
    p.install()
    assert check._desk_tools(json.loads(p.config_path.read_text()))[0]


def test_shared_bot_is_refused_and_secrets_are_masked(tmp_path, monkeypatch):
    p = onboarded(tmp_path, allowFrom=["ou_owner", "ou_other"])
    with pytest.raises(LedgerError) as found:
        p.install(dry_run=True)
    assert found.value.code == "feishu_shared"
    assert changes({"a": {"appSecret": "s1"}}, {"a": {"appSecret": "s2"}}) == [
        dict(path="a.appSecret", before="***", after="***")]
    monkeypatch.delenv("FEISHU_APP_ID", raising=False)
    monkeypatch.delenv("FEISHU_APP_SECRET", raising=False)
    with pytest.raises(LedgerError):
        feishu_credentials(p.config_path)
    (p.config_path.parent / ".env").write_text("FEISHU_APP_ID=cli_x\nexport FEISHU_APP_SECRET='s'\n")
    assert feishu_credentials(p.config_path) == ("cli_x", "s", "openclaw")


def test_receivers_and_jobs_are_single(tmp_path):
    cfg = dict(port=8644, subscription="desk")
    remote = {"agents": {"desk": dict(grants=list(access.ROLES["instruction"]), format_version=2)},
              "notify": {"desk": dict(agent="desk", url="http://127.0.0.1:8644/webhooks/strathive")}}
    assert check._subscription(cfg, remote)[0] and check._single_receiver(cfg, remote)[0]
    remote["notify"]["old"] = dict(agent="desk", url="http://127.0.0.1:9000/webhooks/strathive")
    assert not check._single_receiver(cfg, remote)[0]

    class Jobs:
        def cli(self, *args):
            return {"jobs": [dict(id="1", name="strathive.sh-a-1.check.x"), dict(id="2", name="lab strathive steward")]}

    ok, detail = check._cron(Jobs(), None, {})
    assert not ok and detail["leftovers"] == ["strathive.sh-a-1.check.x"]


def test_skills_are_self_contained():
    for skill in (ROOT / "skills").iterdir():
        for page in skill.rglob("*.md"):
            text = page.read_text()
            assert not re.search(r"docs/|F00\d", text), page
            for link in re.findall(r"\]\(([^)#]+)(?:#[^)]*)?\)", text):
                if not link.startswith("http"):
                    assert (page.parent / link).resolve().is_relative_to(skill.resolve()), (page, link)
                    assert (page.parent / link).exists(), (page, link)


def test_bridge_unit_environment_file_is_a_bare_path(tmp_path, monkeypatch):
    """Issue #38: systemd ignores a quoted EnvironmentFile= path."""
    from strathive import schedule
    root = tmp_path / "bridge dir%1"
    root.mkdir()
    (root / "feishu.env").write_text("FEISHU_APP_ID=x\n")
    units = tmp_path / "units"
    monkeypatch.setattr(schedule, "unit_directory", lambda: units)
    monkeypatch.setattr(schedule, "systemctl", lambda *args: None)
    check.register_service(root / "config.json", {"openclaw": "openclaw"})
    text = (units / "strathive-bridge.service").read_text()
    line = next(x for x in text.splitlines() if x.startswith("EnvironmentFile="))
    assert line == f"EnvironmentFile={root}/feishu.env".replace("%", "%%")
    assert '"' not in line


def test_check_lists_free_talk_groups_and_rejects_desk(tmp_path):
    cfg = {"desk": "oc_desk", "owner": "ou"}
    oc = {"agents": {"ownership": "explicit", "entries": {"main": {}, "instruction": {"workspace": str(tmp_path / "workspaces" / "instruction")},
                                 "sh-abc-2": {}}},
          "bindings": [{"agentId": "instruction", "match": {"channel": "feishu", "peer": {"kind": "group", "id": "oc_desk"}}},
                       {"agentId": "sh-abc-2", "match": {"channel": "feishu", "peer": {"kind": "group", "id": "oc_m"}}}],
          "channels": {"feishu": {"groupPolicy": "open", "allowFrom": ["ou"], "groupSenderAllowFrom": ["ou"], "requireMention": True,
                                  "groups": {"oc_m": {"requireMention": False}}}}}
    ok, detail = check._agents(cfg, tmp_path, oc)
    assert ok and detail["free_talk"] == {"oc_m": "sh-abc-2"}
    oc["channels"]["feishu"]["groups"]["oc_desk"] = {"requireMention": False}
    assert not check._agents(cfg, tmp_path, oc)[0]


def test_named_feishu_account_routes_groups_and_is_checked(tmp_path):
    """Issue #41: a group binding without accountId only matches an account named "default"."""
    from strathive.coordination.platform import feishu_account
    assert feishu_account({}) == "default"
    assert feishu_account({"accounts": {"main": {}}}) == "main"
    assert feishu_account({"accounts": {"a": {}, "b": {}}, "defaultAccount": "b"}) == "b"
    with pytest.raises(LedgerError):
        feishu_account({"accounts": {"a": {}, "b": {}}})
    cfg = {"desk": "oc_desk", "owner": "ou"}
    oc = {"agents": {"ownership": "explicit", "entries": {
              "main": {}, "instruction": {"workspace": str(tmp_path / "workspaces" / "instruction")}}},
          "bindings": [{"agentId": "instruction", "match": {"channel": "feishu", "peer": {"kind": "group", "id": "oc_desk"}}}],
          "channels": {"feishu": {"groupPolicy": "open", "allowFrom": ["ou"], "groupSenderAllowFrom": ["ou"], "requireMention": True,
                                  "defaultAccount": "main", "accounts": {"main": {}}}}}
    ok, detail = check._agents(cfg, tmp_path, oc)
    assert not ok and detail["wrong_account"] == ["instruction"]
    oc["bindings"][0]["match"]["accountId"] = "main"
    assert check._agents(cfg, tmp_path, oc)[0]
    del oc["agents"]["ownership"]
    ok, detail = check._agents(cfg, tmp_path, oc)
    assert not ok and "ownership" in detail
