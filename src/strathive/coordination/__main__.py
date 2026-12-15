"""Run one local connector for a dedicated OpenClaw profile."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import secrets
from urllib.parse import urlsplit

import uvicorn

from strathive.core.rules import require
from .platform import Feishu, Platform, atomic
from .service import Bridge, create_app


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["install", "serve", "status", "transfer", "bind"])
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--strategy", type=int)
    parser.add_argument("--mode", choices=["managed", "external"])
    parser.add_argument("--chat")
    args = parser.parse_args()
    cfg = json.loads(args.config.read_text())
    root = args.config.resolve().parent
    require(root.stat().st_mode & 0o077 == 0, "use a private directory (0700)")
    url = urlsplit(cfg["mcp"])
    require(url.scheme == "http" and url.hostname == "127.0.0.1" and url.path == "/mcp",
            "coordinator requires a loopback MCP endpoint")
    platform = Platform(cfg, root, Feishu(cfg["owner"], os.environ["FEISHU_APP_ID"], os.environ["FEISHU_APP_SECRET"]))
    with (root / "operator.lock").open("a") as lock:
        if args.action != "status":
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.action == "install":
            if not (root / "bridge.token").exists():
                atomic(root / "bridge.token", secrets.token_urlsafe(32))
            platform.install()
            return
        bridge = Bridge(platform)
        if args.action == "serve":
            uvicorn.run(create_app(bridge), host="127.0.0.1", port=cfg["port"], access_log=False)
        elif args.action == "status":
            for item in bridge.host.registry.all():
                print(item.strategy, bridge.host.registry.name(item.strategy), item.mode, item.status, item.step, item.error, item.jobs)
        else:
            require(args.strategy and args.mode, "--strategy and --mode required")
            print(bridge.host.register(args.strategy, args.mode, chat=args.chat, transfer=args.action == "transfer"))


if __name__ == "__main__":
    main()
