"""Use a synthetic distribution and a stub transport. No Gateway or Feishu credentials."""
import json
from pathlib import Path
import subprocess

import pytest

from strathive.coordination import feishu_replies as replies
from strathive.core.rules import LedgerError
from test_upgrade_tools import onboarded


def package(tmp_path, version="1.0"):
    plugin = tmp_path / version
    dist = plugin / "dist/.setup"
    dist.mkdir(parents=True)
    (plugin / "package.json").write_text(json.dumps(dict(name="@openclaw/feishu", version=version)))
    (plugin / "openclaw.plugin.json").write_text('{"id":"feishu"}')
    (plugin / "dist/index.js").write_text("")
    sdk = tmp_path / "sdk"
    sdk.mkdir(exist_ok=True)
    (sdk / "package.json").write_text('{"name":"openclaw"}')
    (plugin / "node_modules").mkdir()
    (plugin / "node_modules/openclaw").symlink_to("../../sdk")
    (dist / "monitor.account-example.mjs").write_text("""
function resolveFeishuGroupSession(params) {
    const { rootId, threadId, chatType, feishuCfg } = params;
    const normalizedThreadId = threadId?.trim();
    const normalizedRootId = rootId?.trim();
    const threadReply = Boolean(normalizedThreadId || normalizedRootId);
    const replyInThread = (feishuCfg?.replyInThread ?? "disabled") === "enabled" || threadReply;
    return {threadReply, replyInThread};
}
export { resolveFeishuGroupSession };
""")
    return plugin


def selected(host, root):
    def cli(*args):
        assert args == ("plugins", "inspect", "feishu")
        return {"plugin": dict(id="feishu", enabled=True, status="loaded", rootDir=str(root))}
    host.cli = cli
    return replies.selected(host)


def test_isolated_fix_and_upgrade(tmp_path):
    host = onboarded(tmp_path, replyInThread="enabled", accounts={"bot": {"replyInThread": "enabled"}},
                     streaming={"mode": "partial"}, renderMode="card")
    source = selected(host, package(tmp_path))
    original = replies.fingerprint(source)
    config = host.config_path.read_bytes()
    plan = host.install(feishu_source=source, dry_run=True)
    assert plan["feishu_replies"]["patch"] and host.config_path.read_bytes() == config
    assert not (host.root / "feishu-compat").exists()

    installed = host.install(feishu_source=source)
    assert installed["changes"] == plan["changes"]
    assert Path(installed["backup"]).read_bytes() == config
    oc = json.loads(host.config_path.read_text())
    channel = oc["channels"]["feishu"]
    assert channel["replyInThread"] == channel["accounts"]["bot"]["replyInThread"] == "disabled"
    assert channel["renderMode"] == "card" and channel["streaming"] == {"mode": "partial"}
    root, bridge = oc["plugins"]["load"]["paths"]
    assert Path(bridge).name == "plugin"
    assert replies.fingerprint(source) == original
    assert not (Path(root) / "node_modules/openclaw").is_symlink()
    with pytest.raises(LedgerError):
        replies.check(host, oc)  # the selected plugin has not switched
    active = selected(host, root)
    assert replies.check(host, oc)[0]
    assert not host.install(feishu_source=active)["changes"]
    assert not host.install(feishu_source=source)["changes"]
    program = """
        const { resolveFeishuGroupSession: resolve } = await import(process.argv[1]);
        const result = [
            {}, {rootId:"a"}, {rootId:"a", threadId:" "}, {rootId:"a", threadId:"real"},
            {chatType:"topic_group", rootId:"a"}, {feishuCfg:{replyInThread:"enabled"}}
        ].map(input => resolve({chatType:"group", ...input}).replyInThread);
        console.log(JSON.stringify(result));
    """
    def cases(plugin):
        return json.loads(subprocess.check_output(
            ["node", "--input-type=module", "-e", program, str(replies.inspect(plugin)[1])], text=True))
    assert cases(source) == [False, True, True, True, True, True]
    assert cases(active) == [False, False, False, True, True, True]

    replacement = package(tmp_path, "2.0")
    host.install(feishu_source=replacement, explicit_source=True)
    oc = json.loads(host.config_path.read_text())
    updated, other = oc["plugins"]["load"]["paths"]
    assert updated != root and other == bridge and replies.fingerprint(active) == active.name
    with pytest.raises(LedgerError, match="选中"):
        replies.check(host, oc)
    selected(host, updated)
    assert replies.check(host, oc)[0]
    oc["channels"]["feishu"]["accounts"]["bot"]["groups"] = {"*": {"replyInThread": "enabled"}}
    with pytest.raises(LedgerError, match="话题"):
        replies.check(host, oc)
    (Path(updated) / "dist/index.js").write_text("changed")
    with pytest.raises(LedgerError, match="副本"):
        host.install(feishu_source=Path(updated))


def test_unknown_build_never_switches_or_edits_source(tmp_path):
    host = onboarded(tmp_path)
    source = package(tmp_path)
    config = host.config_path.read_bytes()
    _, module, _ = replies.inspect(source)
    code = module.read_text()
    for unknown in (code + code, code.replace("chatType,", ""), code.replace(replies.OLD, "const threadReply = false;")):
        module.write_text(unknown)
        with pytest.raises(LedgerError, match="未识别"):
            host.install(feishu_source=source)
        assert module.read_text() == unknown and host.config_path.read_bytes() == config
    module.write_text(code)
    (source / "unexpected").symlink_to(host.config_path)
    with pytest.raises(LedgerError, match="链接"):
        host.install(feishu_source=source)
    assert not (host.root / "feishu-compat").exists()


def test_fixed_native_package_needs_no_overlay(tmp_path):
    host = onboarded(tmp_path)
    source = selected(host, package(tmp_path))
    _, module, _ = replies.inspect(source)
    module.write_text(module.read_text().replace(replies.OLD, replies.FIXED))
    result = host.install(feishu_source=source)
    assert result["feishu_replies"]["mode"] == "native"
    assert not (host.root / "feishu-compat").exists()
    assert replies.check(host, json.loads(host.config_path.read_text()))[0]


def test_standalone_package_already_selected_in_profile(tmp_path):
    host = onboarded(tmp_path, accounts={"a": {}, "b": {}}, defaultAccount="a", replyInThread="enabled",
                     streaming={"mode": "partial", "block": {"enabled": True}})
    source = package(tmp_path)
    (source / "node_modules/openclaw").unlink()
    oc = json.loads(host.config_path.read_text())
    other = str(tmp_path / "other")
    oc["plugins"] = {"load": {"paths": [other, str(source)]}}
    host.config_path.write_text(json.dumps(oc))
    with pytest.raises(LedgerError, match="其他显式飞书路径"):
        host.install(feishu_source=package(tmp_path, "2.0"), explicit_source=True)
    assert json.loads(host.config_path.read_text()) == oc
    host.install(feishu_source=selected(host, source))
    oc = json.loads(host.config_path.read_text())
    channel = oc["channels"]["feishu"]
    paths = oc["plugins"]["load"]["paths"]
    assert str(source) not in paths and other in paths and len(paths) == 3
    assert channel["replyInThread"] == "enabled" and channel["streaming"]["block"]["enabled"]
    assert channel["accounts"]["a"] == {"replyInThread": "disabled", "streaming":
                                        {"mode": "partial", "block": {"enabled": False}}}
    assert channel["accounts"]["b"] == {}
    selected(host, paths[0])
    assert replies.check(host, oc)[0]
