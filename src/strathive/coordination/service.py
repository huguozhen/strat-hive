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
from .card_flow import CardFlow
from .hosting import Coordinator, Registry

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
                         read_original=lambda mid: platform.feishu.read_reply(mid, cfg["desk"], None))
        self.host = Coordinator(Registry(root / "hosting.db", cfg["instance"]),
                                mcp_client(self.url, cfg["assistant_token"]), platform)
        self.cards = CardFlow(self.desk, platform.feishu, lambda: self.host.call("strategy_query", {}))
        self.wake = threading.Event()
        self.stop = threading.Event()

    def reconcile(self):
        while not self.stop.is_set():
            self.wake.clear()
            for item in self.host.registry.all():
                if self.stop.is_set():
                    return
                if item.step != "archived":
                    try:
                        result = self.host.sync(item.strategy)
                        if result["error"]:
                            log.warning("strategy=%d step=%s error=%s", item.strategy, result["step"], result["error"])
                    except Exception as exc:
                        log.error("strategy=%d sync failed: %s", item.strategy, type(exc).__name__)
            self.wake.wait(60)

    def handle(self, payload):
        cfg = self.platform.cfg
        op = payload["op"]
        session = payload["session"]
        if op in {"reply", "desk", "card", "cards_ready"}:
            require(session == f"agent:instruction:feishu:group:{cfg['desk']}", "wrong group", "forbidden")
            if op == "cards_ready":
                self.cards.until = time.monotonic()+55
                (self.platform.root / "cards.ready").touch(mode=0o600)
                return {"ready": True}
            if op == "card":
                require(payload["sender"] == cfg["owner"], "wrong sender", "forbidden")
                self.cards.enqueue(payload)
                return {"accepted": True}
            if op == "desk":
                require(payload["agent"] == "instruction", "wrong agent", "forbidden")
                with self.cards.lock:
                    result = self.desk.propose(payload["action"], payload.get("fields", {}), payload.get("turn"))
                    result.pop("code", None)
                    return result
            require(payload["sender"] == cfg["owner"], "wrong sender", "forbidden")
            # Only trust the original Feishu text. Model-facing bodies may
            # include quoted text, sender names or other supplemental context.
            message = payload["message"]
            require(re.fullmatch(r"om_[a-zA-Z0-9_-]+", message), "message ID required")
            reply = self.platform.feishu.read_reply(message, cfg["desk"], payload.get("parent"))
            with self.cards.lock:
                if self.cards.active and not reply["parent"] and reply["text"] in ("记一笔", "人工成交", "我要录入成交", "打开记账表单"):
                    self.cards.manual({}, message)
                    return {"sent": True}
                return self.desk.reply(chat=cfg["desk"], sender=payload["sender"], message=message, **reply)
        agent = payload["agent"]
        if agent == "main":
            require(session == f"agent:main:feishu:direct:{cfg['owner']}", "owner DM required", "forbidden")
            if op == "list":
                return [dict(asdict(x), agent=self.host.registry.name(x.strategy)) for x in self.host.registry.all()]
            if op == "route":
                return self.host.route(payload["strategy"])
            if op == "mention":
                return self.host.set_mention(payload["strategy"], payload.get("require_mention"))
            if op == "register":
                # A remote request cannot switch an existing manager or select an arbitrary chat.
                result = self.host.register(payload["strategy"], payload["mode"])
                if result["error"]:
                    self.wake.set()
                return result
            require(op == "call", "unknown operation")
            tool, args = payload["tool"], payload["args"]
            require(tool == "tools/list" or tool in access.Principal("assistant", frozenset(access.ROLES["assistant"])).tools,
                    "assistant grant required", "forbidden")
            if tool == "strategy_start":
                item = self.host.registry.get(args["strategy_id"])
                require(item and item.step == "ready", "finish onboarding before starting")
            result = self.host.call(tool, args)
            if tool in {"strategy_start", "strategy_set_state", "strategy_close", "strategy_liquidate"}:
                self.wake.set()
            return result
        match = re.fullmatch(r"sh-[a-f0-9]{12}-([1-9][0-9]{0,17})", agent)
        require(match and self.host.registry.name(int(match[1])) == agent, "unknown manager", "forbidden")
        item = self.host.registry.get(int(match[1]))
        require(op == "call" and item and item.mode == "managed" and item.step == "ready",
                "no active assignment", "forbidden")
        tool = payload["tool"]
        require(tool == "tools/list" or tool in access.Principal(agent, frozenset(access.ROLES["strategy"])).tools,
                "manager grant required", "forbidden")
        # Its group, and any session it runs for itself, such as checks it scheduled.
        prefix = f"agent:{agent}:"
        require(session == self.host.route(item.strategy) or (session.startswith(prefix) and session[len(prefix):].strip()),
                "wrong session", "forbidden")
        return mcp_client(self.url, self.platform.token_file(agent))(tool, payload["args"])


def create_app(bridge):
    @asynccontextmanager
    async def lifespan(app):
        thread = threading.Thread(target=bridge.reconcile, daemon=True)
        thread.start()
        worker = threading.Thread(target=bridge.cards.run, args=(bridge.stop,), daemon=True)
        worker.start()
        try:
            yield
        finally:
            bridge.stop.set()
            bridge.wake.set()
            bridge.cards.ready.set()
            await run_in_threadpool(worker.join, 60)
            await run_in_threadpool(thread.join, 60)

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
            if not internal:
                status = await run_in_threadpool(bridge.inbox.receive, bytes(body), dict(request.headers))
                return Response(status_code=status)
            data = json.loads(body)
            result = await run_in_threadpool(bridge.handle, data)
            return JSONResponse({"result": result})
        except LedgerError as exc:
            return JSONResponse({"error": exc.code, "message": str(exc)}, status_code=400)
        except (KeyError, TypeError, ValueError):
            return JSONResponse({"error": "invalid_input"}, status_code=400)
        except Exception as exc:
            log.error("coordination request failed: %s", type(exc).__name__)
            return JSONResponse({"error": "unavailable"}, status_code=503)

    return Starlette(routes=[Route(path, post, methods=["POST"]) for path in ("/webhooks/strathive", "/bridge")],
                     lifespan=lifespan)
