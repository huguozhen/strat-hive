#!/usr/bin/env python3
"""StratHive data agent's local MCPHub v1.4.2 management client (stdlib only)."""

import argparse
import base64
import fcntl
import json
import os
import re
import secrets
import stat
import sys
import zipfile
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


class HubError(Exception):
    """Only controlled, non-sensitive diagnostics are suitable for the agent."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def segment(name):
    if not name or name in (".", "..") or "/" in name:
        raise HubError("名称无效")
    return quote(name, safe="")


def find(entries, name, key="name"):
    return next((s for s in entries if s[key] == name), None)


def member_tools(members, name):
    for member in members:
        if member == name:
            return "all"
        if isinstance(member, dict) and member["name"] == name:
            return member.get("tools", "all")
    return None


def check_url(url):
    parts = urlsplit(url)
    if (parts.scheme not in {"http", "https"} or not parts.hostname
            or parts.username is not None or parts.query or parts.fragment):
        raise HubError("请提供无凭证、无参数的 HTTP(S) 地址")
    return parts


class Hub:
    def __init__(self, config):
        self.base = config["base_url"].rstrip("/")
        if check_url(self.base).hostname not in {"127.0.0.1", "localhost", "::1"}:
            raise HubError("管理 API 仅允许本机回环地址")
        self.console = (config.get("console_url") or self.base).rstrip("/")
        check_url(self.console)
        self.group_name = config.get("group", "strathive")
        self.operator = config["operator_username"]
        self.config = config
        self.tokens = {}
        self.opener = build_opener(ProxyHandler({}), NoRedirect())

    def request(self, path, method="GET", body=None, operator=False, content_type="application/json"):
        headers = {"Content-Type": content_type}
        if path != "auth/login":
            if operator not in self.tokens:
                prefix = "operator_" if operator else ""
                login = {k: self.config[prefix + k] for k in ("username", "password")}
                self.tokens[operator] = self.request("auth/login", "POST", login)["token"]
            headers["x-auth-token"] = self.tokens[operator]
        if body is not None and not isinstance(body, bytes):
            body = json.dumps(body).encode()
        req = Request(f"{self.base}/api/{path}", body, headers, method=method)
        try:
            with self.opener.open(req, timeout=65) as response:
                result = json.load(response)
        except HTTPError as exc:
            raise HubError(f"MCPHub HTTP {exc.code}，请核对登录、权限及服务状态") from None
        except (URLError, OSError, ValueError):
            raise HubError("MCPHub 连接异常或响应无效，写入前请重新盘点") from None
        if not result.get("success"):
            raise HubError("MCPHub 未确认操作成功，请重新盘点")
        return result if path == "auth/login" else result.get("data")

    def group(self):
        group = find(self.request("groups"), self.group_name)
        if not group:
            raise HubError("尚未配置目标业务组")
        return group

    def inventory(self):
        group = self.group()
        gid = group["id"]
        return {
            "group": group["name"],
            "members": group["servers"],
            "skills_delivery": group.get("skillsDelivery", "default"),
            "servers": [{"name": s["name"], "status": s["status"],
                         "enabled": s.get("enabled", True)} for s in self.request("servers")],
            "skills": [skill_info(s, gid) for s in self.request("skills")],
        }

    def search(self, query, source):
        paths = {
            "registry": "registry/servers?" + urlencode(dict(search=query, limit=20)),
            "market": "market/servers/search?" + urlencode(dict(query=query)),
            "skills": "skills/discover?" + urlencode(dict(q=query)),
        }
        results, errors = {}, {}
        for key, path in paths.items():
            if source not in ("all", key):
                continue
            try:
                data = self.request(path)
                if key == "registry":
                    data = [s.get("server", s) for s in data["servers"]]
                results[key] = [candidate(s) for s in data[:20]]
            except HubError as exc:
                errors[key] = str(exc)
            except (KeyError, AttributeError, TypeError):
                errors[key] = "候选源格式不符"
        if not results:
            raise HubError("未能访问候选源，请检查 MCPHub 和上游连通性")
        return {"results": results, "errors": errors}

    def add_server(self, path, allow_stdio):
        spec = json.loads(Path(path).read_text())
        name = spec.pop("name")
        segment(name)
        kind = spec.get("type", "streamable-http")
        if kind == "stdio":
            if not allow_stdio or not spec.get("command"):
                raise HubError("执行本地程序须先核对来源与命令，再加 --allow-stdio")
        elif kind in {"streamable-http", "sse"}:
            check_url(spec["url"])
            if "command" in spec:
                raise HubError("远程 MCP 不接受本地命令")
        else:
            raise HubError("仅支持 streamable-http、sse 和 stdio")
        if set(spec) - {"type", "url", "description", "command", "args", "credentialTemplate", "oauth"}:
            raise HubError("不支持的字段，密钥请使用 credentialTemplate 绑定")
        if "oauth" in spec and spec["oauth"] not in ({"identityMode": "personal"}, {"enabled": False}):
            raise HubError("请配置个人 OAuth 或关闭 OAuth")
        if find(self.request("servers"), name):
            raise HubError("同名服务已存在，未覆盖，请用 inspect-server 核对或改用版本化服务名")
        spec.update(type=kind, enabled=True, visibility="group", sharedWithUsers=[self.operator])
        self.request("servers", "POST", {"name": name, "config": spec})
        return {"name": name, "created": True, "published": False}

    def inspect(self, name):
        # Personal runtimes are scoped to the operator, not the installing admin.
        server = self.request("servers/" + segment(name), operator=True)
        prefix = name + self.config.get("name_separator", "-")
        tools = []
        for tool in server["tools"]:
            schema = tool.get("inputSchema", {})
            tools.append({"name": tool["name"].removeprefix(prefix),
                          "enabled": tool.get("enabled", True),
                          "parameters": list(schema.get("properties", {})),
                          "required": schema.get("required", []),
                          "read_only_hint": tool.get("annotations", {}).get("readOnlyHint")})
        return {"name": name, "status": server["status"], "tools": tools}

    def auth(self, name):
        path = "servers/" + segment(name)
        config = self.request(path)["config"]
        if config.get("credentialTemplate"):
            creds = find(self.request("credentials", operator=True), name, "serverName")
            if not creds:
                raise HubError("请先核对操作账号对该服务的可见性")
            mode, page, ready = "credential", "credentials", creds["configured"]
        elif (config.get("oauth") or {}).get("identityMode") == "personal":
            status = self.request(path + "/oauth/personal", operator=True)
            mode, page, ready = "oauth", "servers", status["connected"]
        else:
            raise HubError("此服务未配置个人 OAuth 或个人凭证模板")
        # OAuth POST must originate in the user's browser to bind its nonce cookie.
        return {"name": name, "mode": mode, "bound": ready, "console_url": self.console + "/" + page}

    def server_publication(self, name, tools, replace=False):
        group = self.group()
        path = "groups/" + segment(group["id"])
        members = group["servers"]
        previous = member_tools(members, name)
        if tools:
            server = self.inspect(name)
            available = {t["name"] for t in server["tools"] if t["enabled"]}
            if server["status"] != "connected" or not set(tools) <= available:
                raise HubError("操作账号未连接或工具不可用，请先 inspect-server 核验工具短名")
            tools = list(dict.fromkeys(tools))
            if not replace and previous is not None:
                tools = "all" if previous == "all" else list(dict.fromkeys(previous + tools))
        if previous == tools:
            return {"name": name, "changed": False, "tools": tools}
        if not tools:
            self.request(path + "/servers/" + segment(name), "DELETE")
        elif previous is not None:
            self.request(path + "/server-configs/" + segment(name) + "/tools", "PUT", {"tools": tools})
        else:
            # The single-member POST grants all capabilities, even future ones.
            entry = {"name": name, "tools": tools, "prompts": [], "resources": []}
            if self.group() != group:
                raise HubError("业务组已变更，请重新盘点")
            self.request(path + "/servers/batch", "PUT", {"servers": members + [entry]})
        after = self.group()["servers"]
        if member_tools(after, name) != tools:
            raise HubError("业务组回读结果不符，请检查 inventory 再决定是否回退")
        return {"name": name, "changed": True, "tools": tools, "previous_tools": previous}

    def skill(self, name):
        item = find(self.request("skills"), name)
        if not item:
            raise HubError("未找到指定 Skill")
        return item

    def import_skill(self, source, expected):
        if "://" in source:
            url = check_url(source)
            if url.scheme != "https" or url.netloc not in {"github.com", "skills.sh", "www.skills.sh"}:
                raise HubError("仅支持 GitHub 目录或 skills.sh 公开地址")
            name = url.path.rstrip("/").split("/")[-1]
            payload = {"url": source}
            if expected:
                payload["expectedVersion"] = expected
            content_type = "application/json"
        else:
            name, payload, content_type = skill_upload(Path(source), expected)
        if len(name) > 64 or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name):
            raise HubError("请检查 Skill 的目录名")
        current = find(self.request("skills"), name)
        if (current and current["version"]) != expected:
            raise HubError("同名 Skill 已存在或版本不符，更新前请核对 inventory 并指定 --expected-version")
        guard_unlinked(current)
        item = self.request("skills", "POST", payload, content_type=content_type)
        if item["name"] != name:
            raise HubError("导入结果与预期名称不符，请重新盘点")
        return {"name": name, "version": item["version"], "previous_version": expected,
                "changed": expected != item["version"], "published": False}

    def skill_publication(self, name, publish):
        group = self.group()
        gid = group["id"]
        item = self.skill(name)
        if publish and (not item["enabled"] or group.get("skillsDelivery") == "off"):
            raise HubError("Skill 或业务组交付已停用，请先核对配置")
        if item["global"]:
            raise HubError("该 Skill 已全局发布，不在本组独立管理范围")
        changed = (gid in item["groupIds"]) != publish
        if changed:
            self.request("groups/" + segment(gid) + "/skills", "PATCH", {
                "add": [item["id"]] if publish else [],
                "remove": [] if publish else [item["id"]],
            })
            item = self.skill(name)
            if (gid in item["groupIds"]) != publish:
                raise HubError("Skill 发布回读结果不符，请重新盘点")
        return {"changed": changed, **skill_info(item, gid)}

    def revisions(self, name, restore=None):
        item = self.skill(name)
        path = "skills/" + segment(item["id"]) + "/revisions"
        if restore is None:
            return [{key: rev[key] for key in ("revision", "version", "current")}
                    for rev in self.request(path)]
        guard_unlinked(item)
        result = self.request(f"{path}/{restore}/restore", "POST", {"expectedVersion": item["version"]})
        return {"name": name, "version": result["version"], "previous_version": item["version"]}


def guard_unlinked(item):
    if item and (item["groupIds"] or item["global"]):
        raise HubError("更新或恢复前先撤销发布。其他组仍在使用时请另取版本化名称")


def skill_info(item, gid):
    return {"name": item["name"], "version": item["version"], "enabled": item["enabled"],
            "global": item["global"], "linked": gid in item["groupIds"],
            "other_groups": len(set(item["groupIds"]) - {gid})}


def candidate(item):
    # Never return market-supplied commands, auth values, headers or parameterized URLs.
    result = {k: item[k] for k in ("name", "version", "installs") if k in item}
    repo = item.get("repository")
    url = item.get("url") or (repo.get("url") if isinstance(repo, dict) else repo)
    if isinstance(url, str) and re.fullmatch(r"https://(?:github\.com|skills\.sh)/[\w./-]+", url):
        result["url"] = url
    return result


def skill_upload(path, expected):
    limit = 16 * 1024 * 1024
    files = []
    size = 0
    name = None

    def add(relative, length, load):
        nonlocal size, name
        size += length
        parts = relative.split("/")
        if (size > limit or len(files) >= 512 or "\\" in relative
                or any(not p or p.startswith(".") for p in parts)):
            raise HubError("Skill 包含隐藏文件、不规范路径或超过 512 文件 / 16 MiB")
        data = load()
        if relative == "SKILL.md":
            # Market packages may use a versioned or localized wrapping directory.
            # The Hub validates the actual YAML name against this logical directory.
            match = re.search(rb"""(?m)^name:[ \t]*['"]?([a-z0-9-]+)['"]?[ \t\r]*$""",
                              data[:65536])
            if not match:
                raise HubError("请检查 SKILL.md 顶层 name 字段")
            name = match[1].decode()
        files.append({"path": relative, "base64": base64.b64encode(data).decode()})

    if path.is_symlink():
        raise HubError("Skill 路径不能是符号链接")
    if path.is_dir():
        for child in path.rglob("*"):
            if child.is_symlink() or not (child.is_dir() or child.is_file()):
                raise HubError("Skill 仅支持普通文件")
            if child.is_file():
                add(child.relative_to(path).as_posix(), child.stat().st_size, child.read_bytes)
    else:
        with zipfile.ZipFile(path) as archive:
            entries = [f for f in archive.infolist() if not f.is_dir()]
            roots = {f.filename.removeprefix("./").partition("/")[0] for f in entries}
            prefix = roots.pop() + "/" if len(roots) == 1 else ""
            if prefix.startswith((".", "/")) or "\\" in prefix:
                raise HubError("ZIP 包装目录不规范")
            for entry in entries:
                if stat.S_ISLNK(entry.external_attr >> 16):
                    raise HubError("不接受符号链接")
                relative = entry.filename.removeprefix("./").removeprefix(prefix)
                add(relative, entry.file_size, lambda: archive.read(entry))
    if not name:
        raise HubError("缺少根目录 SKILL.md")
    raw = json.dumps({"directory": name, "files": files}, ensure_ascii=False).encode()
    boundary = secrets.token_hex(24)
    part = f'--{boundary}\r\nContent-Disposition: form-data; name="'.encode()
    payload = b""
    if expected:
        payload += part + b'expectedVersion"\r\n\r\n' + expected.encode() + b"\r\n"
    payload += part + b'directory"; filename="skill.json"\r\nContent-Type: application/json\r\n\r\n'
    payload += raw + f"\r\n--{boundary}--\r\n".encode()
    return name, payload, f"multipart/form-data; boundary={boundary}"


def run():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path.home() / ".config/strathive-tools/admin.json")
    commands = parser.add_subparsers(required=True)
    commands.add_parser("inventory").set_defaults(action=lambda h, a: h.inventory())
    p = commands.add_parser("search")
    p.add_argument("query")
    p.add_argument("--source", choices=["all", "registry", "market", "skills"], default="all")
    p.set_defaults(action=lambda h, a: h.search(a.query, a.source))
    p = commands.add_parser("add-server")
    p.add_argument("file")
    p.add_argument("--allow-stdio", action="store_true")
    p.set_defaults(action=lambda h, a: h.add_server(a.file, a.allow_stdio))
    p = commands.add_parser("import-skill")
    p.add_argument("source")
    p.add_argument("--expected-version")
    p.set_defaults(action=lambda h, a: h.import_skill(a.source, a.expected_version))
    for command, action in {
        "inspect-server": lambda h, a: h.inspect(a.name),
        "publish-server": lambda h, a: h.server_publication(a.name, a.tools, a.replace),
        "unpublish-server": lambda h, a: h.server_publication(a.name, None),
        "auth-start": lambda h, a: h.auth(a.name),
        "auth-status": lambda h, a: h.auth(a.name),
        "publish-skill": lambda h, a: h.skill_publication(a.name, True),
        "unpublish-skill": lambda h, a: h.skill_publication(a.name, False),
        "revisions": lambda h, a: h.revisions(a.name),
        "restore-skill": lambda h, a: h.revisions(a.name, a.revision),
    }.items():
        p = commands.add_parser(command)
        p.add_argument("name")
        if command == "publish-server":
            p.add_argument("tools", nargs="+")
            p.add_argument("--replace", action="store_true", help="替换原清单，默认保留原有工具")
        if command == "restore-skill":
            p.add_argument("revision", type=int)
        p.set_defaults(action=action)
    args = parser.parse_args()
    with args.config.open() as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
            raise HubError("管理配置应为私有文件，请设置权限 0600")
        # Serialize changes made by agents sharing the local config.
        fcntl.flock(handle, fcntl.LOCK_EX)
        return args.action(Hub(json.load(handle)), args)


if __name__ == "__main__":
    try:
        print(json.dumps(run(), ensure_ascii=False))
    except HubError as error:
        print(json.dumps({"error": str(error)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)
    except Exception:
        print('{"error":"请检查本机配置、输入文件和 MCPHub 接口格式，执行 inventory 核对后再试"}',
              file=sys.stderr)
        sys.exit(1)
