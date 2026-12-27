"""Local operator process. Only the signed event endpoint accepts ledger traffic."""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import asdict
import hmac
import json
import logging
import re
from pathlib import Path
import threading
import time

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from strathive.core.rules import LedgerError, require
from strathive.remote import access
from strathive.remote.feishu import FeishuSender
from strathive.remote.instruction_inbox import InstructionInbox

from .desk import Desk
from . import advisor_reviews, ownership
from .supervision import follow_up, retry_welcome
from .card_flow import CardFlow
from .hosting import Coordinator, Registry
from .watch import Watch

log = logging.getLogger(__name__)


def mcp_client(url, token_file):
    """Read the token on each call. No credentials in prompts or OpenClaw tool arguments."""
    async def invoke(tool, args):
        token = Path(token_file).read_text().strip()
        async with (
            httpx.AsyncClient(headers={"Authorization": "Bearer " + token}, trust_env=False, timeout=30) as http,
            streamable_http_client(url, http_client=http) as (read, write, _),
        ):
            async with ClientSession(read, write) as client:
                await client.initialize()
                if tool == "tools/list":
                    tools = (await client.list_tools()).tools
                else:
                    response = await client.call_tool(tool, args)
        # Raise after the MCP task groups close, so they cannot wrap a business
        # error in ExceptionGroup and turn a missing tool into a service outage.
        if tool == "tools/list":
            if not args:
                return [t.name for t in tools]
            match = {t.name: t.inputSchema for t in tools if args.get("name") == t.name}
            require(match, "当前入口没有这个工具，请核对工具名和负责写入的角色。", "not_found")
            return match
        if response.isError:
            error = json.loads(response.content[0].text)
            raise LedgerError(error["code"], error["message"])
        return response.structuredContent["result"]
    return lambda tool, args: asyncio.run(invoke(tool, args))


class Bridge:
    def __init__(self, platform):
        self.platform = platform
        cfg, root = platform.cfg, platform.root
        self.url = cfg["mcp"]
        self.auth = (root / "bridge.token").read_text().strip()
        require(len(self.auth) >= 32, "missing bridge secret")
        self.inbox = InstructionInbox(root / "desk.db", source=cfg["instance"] + "/" + cfg["subscription"],
                                      secret=Path(cfg["webhook_secret"]).read_text().strip(),
                                      chat=cfg["desk"], owner=cfg["owner"], send=FeishuSender(platform.feishu.token))
        self.desk = Desk(self.inbox, mcp_client(self.url, cfg["instruction_token"]),
                         lookup=lambda tool, fields: self.host.call(tool, fields))
        delegated = mcp_client(self.url, ownership.token_path(platform))
        assistant = mcp_client(self.url, cfg["assistant_token"])
        self.confirmations = ownership.Confirmations(platform, delegated)

        def operator(tool, args):
            return (delegated if tool == "owner_assignment" else assistant)(tool, args)

        self.host = Coordinator(Registry(root / "hosting.db", cfg["instance"]), operator, platform)
        self.cards = CardFlow(self.desk, platform.feishu, background=True)
        self.watch = Watch(self.host, lambda *args: self.inbox.send(*args))
        self.wake = threading.Event()
        self.stop = threading.Event()

    def follow_ups(self):
        since = int(time.time())
        # The operator lock guarantees no other serving worker is delivering a greeting.
        with self.host.registry.lock:
            for item in self.host.registry.all():
                if item.welcome == "sending":
                    item.welcome = "unknown"
                    self.host.registry.save(item)
        while not self.stop.wait(10):
            for item in self.host.registry.all():
                if self.stop.is_set():
                    return
                if item.welcome != "pending":
                    continue
                try:
                    # Resume just the new arrival on the welcome worker's next pass.
                    # Do not wait for a full reconciliation of every other strategy.
                    if item.step == "gateway":
                        self.host.sync(item.strategy)
                    follow_up(self.host, item.strategy, since)
                except Exception as exc:
                    log.warning("strategy=%d followup error=%s", item.strategy, type(exc).__name__)

    def reconcile(self):
        while not self.stop.is_set():
            self.wake.clear()
            for item in self.host.registry.all():
                if self.stop.is_set():
                    return
                if item.step not in {"archived", "dismissed"}:
                    try:
                        result = self.host.sync(item.strategy)
                        if result["error"]:
                            log.warning("strategy=%d step=%s error=%s", item.strategy, result["step"], result["error"])
                    except Exception as exc:
                        log.error("strategy=%d sync failed: %s", item.strategy, type(exc).__name__)
            self.wake.wait(60)

    def _owner_tool(self, payload, item=None):
        require(payload.get("sender") == self.platform.cfg["owner"], "此操作需要归属人本人发起，内部消息不能代为授权。", "forbidden")
        agent, session = payload["agent"], payload["session"]
        if item:
            require(item.role == "advisor" and item.active and session == self.host.route(item.strategy),
                    "assigned advisor group required", "forbidden")
        elif payload["tool"] in ("owner_execute", "owner_prepare") and payload["args"].get("action") == "claim":
            affected = self.host.registry.get(payload["args"]["strategy_id"])
            require(not affected or affected.step == "dismissed", "existing management assignment", "ledger_conflict")
        return self.confirmations.invoke(agent, session, payload["tool"], payload["args"], item)

    @staticmethod
    def _catalog(call, args, trusted):
        if trusted and args.get("name") in ownership.TOOLS:
            return {args["name"]: ownership.catalog(args["name"])}
        result = call("tools/list", args)
        if trusted and not args:
            return sorted([*result, *ownership.TOOLS])
        return result

    def _read(self, tool, args, call=None):
        call = call or self.host.call
        if tool == "tools/list" and not args:
            return sorted(set(call(tool, {})) & access.READ_TOOLS)
        name = args.get("name") if tool == "tools/list" else tool
        require(name in access.READ_TOOLS, "当前仅可查询。写入请由归属人本人发起，或交给获授权的角色。",
                "forbidden")
        return call(tool, args)

    def handle(self, payload):
        cfg = self.platform.cfg
        op = payload["op"]
        session = payload["session"]
        if op == "owner_inbound":
            return self.confirmations.remember(payload)
        agent = payload["agent"]
        tool = payload.get("tool")
        owner = payload.get("sender") == cfg["owner"]
        prefix = f"agent:{agent}:"
        require(isinstance(session, str) and session.startswith(prefix) and session[len(prefix):].strip(),
                "当前会话与调用身份不符，请回到对应角色的会话。", "forbidden")
        if agent == "instruction":
            if op == "call":
                return self._read(tool, payload["args"], self.desk.call)
            require(op == "desk", "未知的中台操作。")
            require(owner or tool in access.READ_TOOLS or tool == "position_query",
                    "记录或修改成交需要归属人本人发起，请由本人在中台说明操作。", "forbidden")
            return self.desk.execute(payload.get("invocation"), payload["tool"], payload.get("fields", {}))
        if agent == "main":
            if op == "call" and (not owner or tool in access.READ_TOOLS):
                return self._read(tool, payload["args"])
            if op == "list" and not owner:
                return [dict(strategy=x.strategy, role=x.role, mode=x.mode, step=x.step,
                             display_name=x.display_name, error=x.error) for x in self.host.registry.all()]
            require(owner,
                    "此操作需要归属人本人在飞书发起，当前会话可查询。", "forbidden")
            if op == "list":
                return [dict(asdict(x), agent=self.host.registry.name(x.strategy)) for x in self.host.registry.all()]
            if op == "route":
                return self.host.route(payload["strategy"])
            if op == "retry_welcome":
                return retry_welcome(self.host, payload["strategy"])
            if op == "mention":
                return self.host.set_mention(payload["strategy"], payload.get("require_mention"))
            if op == "dismiss":
                return self.host.dismiss(payload["strategy"], expected_agent=payload.get("expected_agent"))
            if op == "register":
                # A remote request cannot switch an existing manager or select an arbitrary chat.
                result = self.host.register(payload["strategy"], payload["mode"], model=payload.get("model"),
                                            role=payload.get("role", "manager"), owner_request=True,
                                            runtime=payload.get("runtime"), thinking=payload.get("thinking"),
                                            display_name=payload.get("display_name"))
                if result["error"]:
                    self.wake.set()
                return result
            require(op == "call", "unknown operation")
            tool, args = payload["tool"], payload["args"]
            if tool == "tools/list":
                return self._catalog(self.host.call, args, True)
            if tool in ownership.TOOLS:
                with self.host.registry.lock:
                    return self._owner_tool(payload)
            require(tool in access.Principal("assistant", frozenset(access.ROLES["assistant"])).tools,
                    "管家没有此写入权限，请交给该策略经理或指令中台。", "forbidden")
            result = self.host.call(tool, args)
            if tool in {"strategy_start", "strategy_set_state", "strategy_close", "strategy_liquidate"}:
                self.wake.set()
            return result
        match = re.fullmatch(r"sh-[a-f0-9]{12}-([1-9][0-9]{0,17})", agent)
        require(match and self.host.registry.name(int(match[1])) == agent, "未找到当前任职，请向管家核对。", "forbidden")
        item = self.host.registry.get(int(match[1]))
        require(op == "call" and item and item.connected,
                "当前没有有效任职，请向管家核对策略和任期。", "forbidden")
        role = "advisor" if item.role == "advisor" else "strategy"
        guest = payload.get("read_only") or (payload.get("sender") and not owner)
        schedule = role == "advisor" and tool == advisor_reviews.TOOL
        if guest and not schedule and tool != "tools/list":
            return self._read(tool, payload["args"], mcp_client(self.url, self.platform.token_file(agent)))
        if tool in ownership.TOOLS:
            return self._owner_tool(payload, item)
        require(tool == "tools/list" or schedule or tool in access.Principal(agent, frozenset(access.ROLES[role])).tools,
                "当前角色只可查询本策略，账户和跨策略查询请由本人联系管家。" if tool in access.READ_TOOLS
                else "当前角色无此写入权限，请由管家或指令中台办理。", "forbidden")
        call = mcp_client(self.url, self.platform.token_file(agent))
        trusted = role == "advisor" and owner and session == f"agent:{agent}:feishu:group:{item.chat}"
        if schedule:
            require(not guest or payload["args"].get("op") in {"list", "pending", "receipt"},
                    "当前仅可查询复盘任务，修改请由本人发起。", "forbidden")
            return advisor_reviews.invoke(self, item, agent, call, payload["args"], trusted)
        if tool == "tools/list":
            if role == "advisor" and payload["args"].get("name") == advisor_reviews.TOOL:
                return {advisor_reviews.TOOL: advisor_reviews.catalog()}
            result = self._read(tool, payload["args"], call) if guest else self._catalog(call, payload["args"], trusted)
            return sorted([*result, advisor_reviews.TOOL]) if role == "advisor" and not payload["args"] else result
        return call(tool, payload["args"])


def create_app(bridge):
    @asynccontextmanager
    async def lifespan(app):
        bridge.watch.recover()
        watchers = [threading.Thread(target=bridge.watch.run, args=(kind, bridge.stop), daemon=True)
                    for kind in bridge.watch.signals]
        for watcher in watchers:
            watcher.start()
        thread = threading.Thread(target=bridge.reconcile, daemon=True)
        worker = threading.Thread(target=bridge.follow_ups, daemon=True)
        cards = threading.Thread(target=bridge.cards.run, args=(bridge.stop,), daemon=True)
        cards.start()
        worker.start()
        thread.start()
        try:
            yield
        finally:
            bridge.stop.set()
            bridge.wake.set()
            for signal in bridge.watch.signals.values():
                signal.set()
            for watcher in watchers:
                await run_in_threadpool(watcher.join, 5)
            await run_in_threadpool(thread.join, 60)
            await run_in_threadpool(worker.join, 5)
            await run_in_threadpool(cards.join, 40)

    async def post(request: Request):
        internal = request.url.path == "/bridge"
        if internal and not hmac.compare_digest(request.headers.get("authorization", "").encode(),
                                                ("Bearer " + bridge.auth).encode()):
            return JSONResponse({"error": "forbidden", "message": "Bridge 身份校验失败，请管家核对插件配置。"}, status_code=403)
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 1024 * 1024:
                return JSONResponse({"error": "invalid_input", "message": "请求过大，请缩小本次提交范围。"}, status_code=413)
            body.extend(chunk)
        try:
            if request.url.path == "/watch":
                result = await run_in_threadpool(bridge.watch.handle, request.headers.get("authorization", ""),
                                                 json.loads(body))
                return JSONResponse({"result": result})
            if not internal:
                status = await run_in_threadpool(bridge.inbox.receive, bytes(body), dict(request.headers))
                return Response(status_code=status)
            data = json.loads(body)
            result = await run_in_threadpool(bridge.handle, data)
            return JSONResponse({"result": result})
        except LedgerError as exc:
            status = 403 if request.url.path == "/watch" and exc.code == "forbidden" else 400
            return JSONResponse({"error": exc.code, "message": str(exc)}, status_code=status)
        except (KeyError, TypeError, ValueError):
            return JSONResponse({"error": "invalid_input", "message": "请求字段缺失或格式有误，请核对工具参数。"}, status_code=400)
        except Exception as exc:
            log.error("coordination request failed: %s", type(exc).__name__)
            return JSONResponse({"error": "unavailable", "message": "服务未返回可核实结果，写入请先查询回执，勿重复提交。"}, status_code=503)

    return Starlette(routes=[Route(path, post, methods=["POST"])
                             for path in ("/webhooks/strathive", "/bridge", "/watch")],
                     lifespan=lifespan)
