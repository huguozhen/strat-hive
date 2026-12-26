"""Use the StratHive MCPHub endpoint without installing a client SDK."""
import argparse
from contextlib import suppress
from http.client import HTTPException
import json
import os
from pathlib import Path
import sys
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, ProxyHandler, Request


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def endpoint(url):
    url = url or os.getenv("STRATHIVE_TOOLS_URL")
    if not url:
        path = Path.home() / ".config/strathive-tools/client.json"
        if not path.is_file():
            raise ValueError("缺少工具入口，请设置 STRATHIVE_TOOLS_URL 或 client.json")
        config = json.loads(path.read_text(encoding="utf-8"))
        url = config.get("url") if isinstance(config, dict) else None
    parts = urlsplit(url if isinstance(url, str) else "")
    if (parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None
            or parts.query or parts.fragment or parts.path.rstrip("/") != "/mcp/strathive"):
        raise ValueError("请使用不带凭证的 /mcp/strathive 地址")
    return url.rstrip("/")


def messages(response):
    if response.headers.get_content_type() != "text/event-stream":
        yield json.load(response)
        return
    # Read one event at a time. The server may keep the stream open after the reply.
    lines = []
    deadline = time.monotonic() + 60
    for raw in response:
        if time.monotonic() > deadline:
            raise TimeoutError
        line = raw.rstrip(b"\r\n")
        if line.startswith(b"data:"):
            lines.append(line[5:].lstrip(b" "))
        elif not line and lines:
            yield json.loads(b"\n".join(lines))
            lines.clear()
    if lines:
        yield json.loads(b"\n".join(lines))


class Client:
    def __init__(self, url=None, *, timeout=60):
        self.url = endpoint(url)
        self.timeout = timeout
        self.http = build_opener(ProxyHandler({}), NoRedirect())
        self.headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
        self.sequence = 0

    def __enter__(self):
        try:
            result = self.rpc("initialize", {
                "protocolVersion": "2025-11-25", "capabilities": {},
                "clientInfo": {"name": "strathive-tools", "version": "1"},
            })
            self.headers["MCP-Protocol-Version"] = result["protocolVersion"]
            self.rpc("notifications/initialized", {}, notify=True)
        except Exception:
            self.close()
            raise
        return self

    def close(self):
        if "Mcp-Session-Id" in self.headers:
            with suppress(OSError, HTTPException):
                self.http.open(Request(self.url, headers=self.headers, method="DELETE"), timeout=5).close()

    def __exit__(self, *exc):
        self.close()

    def rpc(self, method, params, notify=False):
        payload = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notify:
            self.sequence += 1
            payload["id"] = self.sequence
        request = Request(self.url, data=json.dumps(payload).encode(), headers=self.headers)
        with self.http.open(request, timeout=self.timeout) as response:
            if method == "initialize" and response.headers.get("Mcp-Session-Id"):
                self.headers["Mcp-Session-Id"] = response.headers["Mcp-Session-Id"]
            if notify:
                return
            for msg in messages(response):
                if not isinstance(msg, dict) or msg.get("id") != self.sequence:
                    continue
                if "error" in msg:
                    code = msg["error"].get("code")
                    if not isinstance(code, int):
                        raise RuntimeError(f"{method} 返回未知 MCP 错误")
                    raise RuntimeError(f"{method} 返回 MCP 错误 {code}，请核对工具目录和参数")
                if isinstance(msg.get("result"), dict):
                    return msg["result"]
        raise RuntimeError(f"{method} 未收到对应的 MCP 回执")

    def call(self, name, arguments):
        if not isinstance(arguments, dict):
            raise ValueError("工具参数必须为 JSON 对象")
        result = self.rpc("tools/call", {"name": name, "arguments": arguments})
        if result.get("isError"):
            raise RuntimeError(f"{name} 执行失败，请核对参数或请数据中台复查")
        return result

    def skill_tool(self, name, arguments):
        result = self.call("mcphub_" + name, arguments)
        if "structuredContent" in result:
            return result["structuredContent"]
        return json.loads(result["content"][0]["text"])

    def catalog(self, kind, query=""):
        params, seen, found = {}, set(), []
        query = query.casefold()
        while True:
            page = (self.rpc("tools/list", params) if kind == "tools"
                    else self.skill_tool("list_skills", params))
            for item in page[kind]:
                if query in f"{item['name']} {item.get('description', '')}".casefold():
                    found.append(item)
            cursor = page.get("nextCursor")
            if not cursor:
                return {kind: found}
            if cursor in seen:
                raise RuntimeError("目录分页游标重复，请联系数据中台")
            seen.add(cursor)
            params = {"cursor": cursor}

    def find(self, query):
        """Search both live catalogs without invoking a research tool or loading a Skill."""
        matches, unavailable = {}, []
        for kind in ("skills", "tools"):
            try:
                items = self.catalog(kind, query.strip())[kind]
            except (OSError, HTTPException, RuntimeError, json.JSONDecodeError):
                unavailable.append(kind)
                continue
            matches[kind] = [
                {key: item[key] for key in ("name", "description", "uri") if key in item}
                for item in items
            ]
        if not matches:
            raise RuntimeError("两个目录均未读取成功，请核对入口、权限或稍后重试")
        if unavailable:
            matches["unavailable"] = unavailable
        return matches


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", help="临时指定 /mcp/strathive 入口")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("find", help="按实时名称和描述同时查工具与 Skill").add_argument("query")
    for name, purpose in (("list", "查工具和入参"), ("skills", "查 Skill")):
        commands.add_parser(name, help=purpose).add_argument("query", nargs="?", default="")
    commands.add_parser("skill", help="读 Skill 和附件索引").add_argument("skill")
    file = commands.add_parser("file", help="读 Skill 附件")
    file.add_argument("skill")
    file.add_argument("path")
    file.add_argument("--offset", type=int, default=0, help="上页的 nextOffset")
    call = commands.add_parser("call", help="调用工具")
    call.add_argument("name")
    call.add_argument("arguments", nargs="?", default="{}", help="JSON 对象，- 从标准输入读取")
    args = parser.parse_args()
    with Client(args.url, timeout=12 if args.command == "find" else 60) as client:
        if args.command == "find":
            return client.find(args.query)
        if args.command == "call":
            params = json.load(sys.stdin) if args.arguments == "-" else json.loads(args.arguments)
            return client.call(args.name, params)
        if args.command in ("list", "skills"):
            return client.catalog("tools" if args.command == "list" else "skills", args.query)
        params = {"uri" if ":" in args.skill else "name": args.skill}
        if args.command == "skill":
            return client.skill_tool("get_skill", params)
        if (not args.path or args.path.startswith("/") or ".." in args.path.split("/")
                or "\\" in args.path or args.offset < 0):
            raise ValueError("请使用索引内的相对路径和非负偏移量")
        return client.skill_tool("get_skill_file", dict(params, path=args.path, offset=args.offset))


if __name__ == "__main__":
    try:
        print(json.dumps(main(), ensure_ascii=False))
    except HTTPError as error:
        sys.exit(f"工具入口返回 HTTP {error.code}，请核对地址或联系数据中台")
    except (OSError, HTTPException):
        sys.exit("工具入口连接失败或超时，执行结果未知，请先核实")
    except (KeyError, TypeError, IndexError, AttributeError, json.JSONDecodeError, UnicodeError):
        sys.exit("请检查配置、JSON 参数或 MCP 返回格式")
    except (ValueError, RuntimeError) as error:
        sys.exit(str(error))
