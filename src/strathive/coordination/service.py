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
                    return {t.name: t.inputSchema for t in tools if args.get("name") == t.name} if args else [
                        t.name for t in tools]
                response = await client.call_tool(tool, args)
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
        require(payload.get("sender") == self.platform.cfg["owner"], "owner message required", "forbidden")
        agent, session = payload["agent"], payload["session"]
        if item:
            require(item.role == "advisor" and item.active and session == self.host.route(item.strategy),
                    "assigned advisor group required", "forbidden")
        elif payload["tool"] == "owner_prepare" and payload["args"].get("action") == "claim":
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

    def handle(self, payload):
        cfg = self.platform.cfg
        op = payload["op"]
        session = payload["session"]
        if op == "owner_inbound":
            return self.confirmations.remember(payload)
        if op == "desk":
            require(session == f"agent:instruction:feishu:group:{cfg['desk']}", "wrong group", "forbidden")
            require(payload["agent"] == "instruction" and payload.get("sender") == cfg["owner"],
                    "wrong agent or sender", "forbidden")
            return self.desk.execute(payload.get("invocation"), payload["tool"], payload.get("fields", {}))
        agent = payload["agent"]
        if agent == "main":
            require(session == f"agent:main:feishu:direct:{cfg['owner']}" and payload.get("sender") == cfg["owner"],
                    "owner DM required", "forbidden")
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
                                            role=payload.get("role", "manager"),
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
                    "assistant grant required", "forbidden")
            if tool == "strategy_start":
                item = self.host.registry.get(args["strategy_id"])
                if not item or item.step != "ready":
                    identity = self.host.call("strategy_query", {"strategy_id": args["strategy_id"]})["identity"]
                    require(identity["decision_owner"] == "user", "finish onboarding before starting")
            result = self.host.call(tool, args)
            if tool in {"strategy_start", "strategy_set_state", "strategy_close", "strategy_liquidate"}:
                self.wake.set()
            return result
        match = re.fullmatch(r"sh-[a-f0-9]{12}-([1-9][0-9]{0,17})", agent)
        require(match and self.host.registry.name(int(match[1])) == agent, "unknown manager", "forbidden")
        item = self.host.registry.get(int(match[1]))
        require(op == "call" and item and item.mode == "managed" and item.step == "ready"
                and agent == self.host.registry.name(item.strategy, item),
                "no active assignment", "forbidden")
        tool = payload["tool"]
        role = "advisor" if item.role == "advisor" else "strategy"
        if tool in ownership.TOOLS:
            return self._owner_tool(payload, item)
        schedule = role == "advisor" and tool == advisor_reviews.TOOL
        require(tool == "tools/list" or schedule or tool in access.Principal(agent, frozenset(access.ROLES[role])).tools,
                "manager grant required", "forbidden")
        # Its group, and any session it runs for itself, such as checks it scheduled.
        prefix = f"agent:{agent}:"
        require(session == self.host.route(item.strategy) or (session.startswith(prefix) and session[len(prefix):].strip()),
                "wrong session", "forbidden")
        call = mcp_client(self.url, self.platform.token_file(agent))
        trusted = role == "advisor" and session == self.host.route(item.strategy) and payload.get("sender") == cfg["owner"]
        if schedule:
            return advisor_reviews.invoke(self, item, agent, call, payload["args"], trusted)
        if tool == "tools/list":
            if role == "advisor" and payload["args"].get("name") == advisor_reviews.TOOL:
                return {advisor_reviews.TOOL: advisor_reviews.catalog()}
            result = self._catalog(call, payload["args"], trusted)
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
            return Response(status_code=403)
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 1024 * 1024:
                return Response(status_code=413)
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
            return JSONResponse({"error": "invalid_input"}, status_code=400)
        except Exception as exc:
            log.error("coordination request failed: %s", type(exc).__name__)
            return JSONResponse({"error": "unavailable"}, status_code=503)

    return Starlette(routes=[Route(path, post, methods=["POST"])
                             for path in ("/webhooks/strathive", "/bridge", "/watch")],
                     lifespan=lifespan)
