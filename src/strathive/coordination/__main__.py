"""Run one local connector for an OpenClaw profile (the official `openclaw` command and its default profile work)."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import secrets
import sys

from strathive.core.rules import LedgerError, require
from .manager_data import remote_url
from .platform import Feishu, Platform, atomic, feishu_credentials, openclaw_config_path

NEEDS_FEISHU = {"install", "serve", "register", "transfer", "bind", "mention"}


def load(path):
    cfg = json.loads(path.read_text())
    root = path.resolve().parent
    require(root.stat().st_mode & 0o077 == 0, "use a private directory (0700)")
    remote_url(cfg["mcp"])
    cfg["config_path"] = path.resolve()
    cfg["openclaw_config"] = str(openclaw_config_path(cfg))
    return cfg, root


def platform(cfg, root, required):
    try:
        app_id, secret, _ = feishu_credentials(cfg["openclaw_config"])
    except LedgerError:
        if required:
            raise
        app_id = secret = None
    return Platform(cfg, root, Feishu(cfg["owner"], app_id, secret))


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["install", "serve", "status", "check", "register", "transfer", "bind", "dismiss",
                                           "permissions", "register-service", "mention"])
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--strategy", type=int)
    parser.add_argument("--mode", choices=["managed", "external"])
    parser.add_argument("--role", choices=["manager", "advisor"], default="manager",
                        help="register: advisor requires user decision ownership and managed mode")
    parser.add_argument("--expected-agent", help="dismiss: current advisor ID from status")
    parser.add_argument("--chat")
    parser.add_argument("--model", help="managed: provider/model")
    parser.add_argument("--runtime", choices=["openclaw", "codex", "claude-cli"])
    parser.add_argument("--thinking", help="managed: per-agent thinking default")
    parser.add_argument("--display-name", help="managed: strategy agent identity shown in chat")
    parser.add_argument("--level", choices=["daily", "admin"])
    parser.add_argument("--require-mention", choices=["on", "off"],
                        help="mention: off lets the owner talk in the strategy group without @")
    parser.add_argument("--restore-desk", action="store_true", help="install: restore missing desk settings from backup")
    parser.add_argument("--feishu-source", type=Path,
                        help="install: rebuild from a verified @openclaw/feishu package instead of the selected copy")
    parser.add_argument("--dry-run", action="store_true", help="install/permissions: list config changes only")
    args = parser.parse_args()
    try:
        require(not args.dry_run or args.action in ("install", "permissions"), "dry run unsupported for this action")
        require(not args.feishu_source or args.action == "install", "--feishu-source requires install")
        cfg, root = load(args.config)
        if args.action == "check":
            from .check import run
            report = run(cfg, root, platform(cfg, root, False))
            print(json.dumps(report, ensure_ascii=False, indent=1))
            return 0 if report["ok"] else 1
        if args.action == "register-service":
            from .check import register_service
            print(json.dumps(register_service(args.config.resolve(), cfg), ensure_ascii=False))
            return 0
        needs = args.action in NEEDS_FEISHU and not (args.action == "install" and args.dry_run)
        host = platform(cfg, root, needs)
        with (root / "operator.lock").open("a") as lock:
            if args.action != "status" and not args.dry_run:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise LedgerError("busy", "another coordinator process holds this directory; stop it first")
            if args.action == "install":
                from .feishu_replies import selected
                source = args.feishu_source or selected(host)
                if not args.dry_run and not (root / "bridge.token").exists():
                    atomic(root / "bridge.token", secrets.token_urlsafe(32))
                result = host.install(dry_run=args.dry_run, restore_desk=args.restore_desk, feishu_source=source,
                                      explicit_source=args.feishu_source is not None)
                if not args.dry_run and cfg.get("issue_credentials") is True:
                    from .ownership import install_owner
                    install_owner(host)
                print(json.dumps(result, ensure_ascii=False, indent=1))
                return 0
            if args.action == "permissions":
                require(args.level, "--level daily|admin required")
                print(json.dumps(host.permissions(args.level, dry_run=args.dry_run), ensure_ascii=False, indent=1))
                return 0
            from .service import Bridge, create_app
            bridge = Bridge(host)
            if args.action == "serve":
                import uvicorn
                uvicorn.run(create_app(bridge), host="127.0.0.1", port=cfg["port"], access_log=False)
            elif args.action == "status":
                for item in bridge.host.registry.all():
                    print(item.strategy, item.display_name, bridge.host.registry.name(item.strategy, item),
                          item.mode, item.status, item.step, item.error, item.hint, item.welcome,
                          item.effective_thinking, item.review, item.role)
            elif args.action == "dismiss":
                require(args.strategy and args.expected_agent, "--strategy and --expected-agent required")
                result = bridge.host.dismiss(args.strategy, expected_agent=args.expected_agent)
                print(json.dumps(result, ensure_ascii=False))
                return 1 if result["error"] else 0
            elif args.action == "mention":
                require(args.strategy and args.require_mention, "--strategy and --require-mention on|off required")
                result = bridge.host.set_mention(args.strategy, args.require_mention == "on")
                print(json.dumps(result, ensure_ascii=False))
                return 1 if result["error"] else 0
            else:
                require(args.strategy and args.mode, "--strategy and --mode required")
                result = bridge.host.register(args.strategy, args.mode, role=args.role, chat=args.chat,
                                              transfer=args.action == "transfer", model=args.model,
                                              runtime=args.runtime, thinking=args.thinking, display_name=args.display_name)
                print(json.dumps(result, ensure_ascii=False))
                return 1 if result["error"] else 0
    except LedgerError as exc:
        print(json.dumps({"ok": False, "error": {"code": exc.code, "message": str(exc)}}, ensure_ascii=False))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
