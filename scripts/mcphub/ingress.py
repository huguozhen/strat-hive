"""Provision the single StratHive group and render its LAN ingress for original MCPHub."""

import argparse
from importlib.util import module_from_spec, spec_from_file_location
from ipaddress import IPv4Address, IPv4Network
import json
import os
from pathlib import Path
import re
import sys


def render(host, network, port, token, alias):
    if host not in network or network.prefixlen == 0 or not 1 <= port <= 65535:
        raise ValueError("Invalid LAN or port")
    if not re.fullmatch(r"[A-Za-z0-9_.=-]{20,512}", token):
        raise ValueError("Invalid key format")
    routes = "(strathive|workbuddy)" if alias else "strathive"
    return (Path(__file__).with_name("nginx.conf.in").read_text()
            .replace("@HOST@", str(host)).replace("@LAN@", str(network))
            .replace("@HOSTREGEX@", str(host).replace(".", "[.]"))
            .replace("@PORT@", str(port)).replace("@ROUTES@", routes).replace("@KEY@", token))


def provision(hub, key_name):
    group = next((g for g in hub.request("groups") if g["name"] == "strathive"), None)
    if not group:
        hub.request("groups", "POST", {
            "name": "strathive", "description": "StratHive 共享工具", "servers": [],
            "visibility": "group", "sharedWithUsers": [hub.operator], "skillsDelivery": "both",
        })
        group = hub.group()
    if (hub.group_name != "strathive" or hub.operator not in group["sharedWithUsers"]
            or group["visibility"] != "group" or group["skillsDelivery"] != "both"):
        raise ValueError("Check group settings")
    if any(k["name"] == key_name for k in hub.request("auth/keys", operator=True)):
        raise ValueError("Key already exists")
    key = hub.request("auth/keys", "POST", {
        "name": key_name, "kind": "user", "accessType": "groups", "allowedGroups": [group["id"]],
    }, operator=True)
    return key["token"]


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--host", required=True, type=IPv4Address)
    parser.add_argument("--lan", required=True, type=IPv4Network)
    parser.add_argument("--port", default=18080, type=int)
    parser.add_argument("--key-name", default="strathive-ingress")
    parser.add_argument("--workbuddy-alias", action="store_true")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    if args.output.exists() or args.config.stat().st_mode & 0o077:
        sys.exit("Use a new output file and a private admin configuration")
    render(args.host, args.lan, args.port, "0" * 40, args.workbuddy_alias)
    script = Path(__file__).resolve().parents[2] / "skills/strathive-data-agent/scripts/hub.py"
    spec = spec_from_file_location("strathive_hub", script)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    hub = module.Hub(json.loads(args.config.read_text()))
    if hub.group_name != "strathive":
        sys.exit("Expected the strathive group")
    with args.output.open("x") as handle:
        token = provision(hub, args.key_name)
        handle.write(render(args.host, args.lan, args.port, token, args.workbuddy_alias))
    print("Group verified and ingress rendered. Keep the output private.")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.exit("Check group, key name, local settings and output before retrying. Revoke any unused new key.")
