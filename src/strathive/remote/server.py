"""Streamable HTTP MCP entry: authenticates agents and exposes only their business tools."""
import inspect
import json
import logging
from typing import Any

import anyio
from mcp.server.fastmcp import Context, FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse

from strathive.core.rules import LedgerError

from . import access
from .business import Business
from .market import MARKET_TOOLS, Market

log = logging.getLogger("strathive.remote")
PRINCIPAL = "strathive.principal"
RETRYABLE = {"busy"}


class Registry:
    """Agent table re-read when its file changes, so revocation needs no restart."""
    def __init__(self):
        self._stamp = None
        self.config = access.load()
        self.key = access.preview_key(self.config)

    def authenticate(self, token):
        try:
            stamp = access.path().stat().st_mtime_ns
        except FileNotFoundError:
            stamp = None
        if stamp != self._stamp:
            self.config, self._stamp = access.load(), stamp
        return access.authenticate(self.config, token)


def principal_of(ctx_request):
    principal = ctx_request.scope.get(PRINCIPAL) if ctx_request is not None else None
    if principal is None:
        raise ToolError(json.dumps({"code": "unauthenticated", "message": "missing agent identity",
                                    "retryable": False}))
    return principal


class BusinessMCP(FastMCP):
    def __init__(self, app, registry, *, market=None, ledger_slots=4, market_slots=8, **settings):
        super().__init__("StratHive", instructions=(
            "StratHive business service. Write tools need a stable request_id; retry with the same "
            "request_id and inputs after a timeout. Amounts are decimal strings in CNY."), **settings)
        self.app = app
        self.registry = registry
        self.market = market
        self.ledger_slots = anyio.CapacityLimiter(ledger_slots)
        # Source calls can block for seconds; they get their own capacity so ledger writes are not starved.
        self.market_slots = anyio.CapacityLimiter(market_slots)
        for name in sorted(access.TOOLS):
            self._register(name)

    async def list_tools(self):
        principal = principal_of(self._mcp_server.request_context.request)
        return [tool for tool in await super().list_tools() if tool.name in principal.tools]

    async def call_tool(self, name, arguments):
        """Grant and argument checks answer in the service's error shape, ahead of the SDK's own validation."""
        principal = principal_of(self._mcp_server.request_context.request)
        try:
            Business(self.app, principal, self.registry.key, self.market).check(name, arguments)
        except LedgerError as exc:
            log.info("tool=%s agent=%s outcome=%s", name, principal.name, exc.code)
            raise ToolError(json.dumps({"code": exc.code, "message": str(exc), "retryable": False},
                                       ensure_ascii=False)) from exc
        try:
            return await super().call_tool(name, arguments)
        except ToolError as exc:
            # The SDK prefixes tool errors with prose; agents get the service's JSON error alone.
            if isinstance(exc.__cause__, ToolError):
                raise exc.__cause__ from None
            raise

    async def invoke(self, principal, name, arguments):
        business = Business(self.app, principal, self.registry.key, self.market)
        target = (arguments.get("request_id") or arguments.get("run_id") or arguments.get("account_id")
                  or arguments.get("watch_id"))
        slots = self.market_slots if name in MARKET_TOOLS else self.ledger_slots
        try:
            result = await anyio.to_thread.run_sync(business.call, name, arguments, limiter=slots)
        except LedgerError as exc:
            log.info("tool=%s agent=%s target=%s outcome=%s", name, principal.name, target, exc.code)
            raise ToolError(json.dumps({"code": exc.code, "message": str(exc),
                                        "retryable": exc.code in RETRYABLE}, ensure_ascii=False)) from exc
        log.info("tool=%s agent=%s target=%s outcome=ok", name, principal.name, target)
        return {"result": result}

    def _register(self, name):
        method = getattr(Business, name)
        params = [p for p in inspect.signature(method).parameters.values() if p.name != "self"]
        server = self

        async def tool(ctx: Context, **arguments) -> dict[str, Any]:
            return await server.invoke(principal_of(ctx.request_context.request), name, arguments)

        context = inspect.Parameter("ctx", inspect.Parameter.POSITIONAL_OR_KEYWORD, annotation=Context)
        tool.__signature__ = inspect.Signature([context, *params], return_annotation=dict[str, Any])
        tool.__annotations__ = {"ctx": Context, **{p.name: p.annotation for p in params}, "return": dict[str, Any]}
        tool.__name__ = name
        self.add_tool(tool, name=name, description=inspect.getdoc(method) or name.replace("_", " "),
                      structured_output=True)


class Authenticate:
    """Bearer-token gate in front of the MCP endpoint; tokens never reach logs."""
    def __init__(self, inner, registry):
        self.inner = inner
        self.registry = registry

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"] != "/health":
            header = dict(scope["headers"]).get(b"authorization", b"").decode("latin-1")
            scheme, _, token = header.partition(" ")
            principal = self.registry.authenticate(token.strip()) if scheme.lower() == "bearer" else None
            if principal is None:
                response = JSONResponse({"error": {"code": "unauthenticated", "message": "valid bearer token required"}},
                                        status_code=401, headers={"WWW-Authenticate": "Bearer"})
                return await response(scope, receive, send)
            scope[PRINCIPAL] = principal
        await self.inner(scope, receive, send)


def build_app(app, *, host="127.0.0.1", port=8765, allowed_hosts=(), registry=None, market=None, **settings):
    registry = registry or Registry()
    hosts = sorted({f"{host}:{port}", *allowed_hosts})
    security = TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=hosts,
                                         allowed_origins=[f"http://{h}" for h in hosts])
    server = BusinessMCP(app, registry, market=market, host=host, port=port, transport_security=security,
                         **settings)

    @server.custom_route("/health", methods=["GET"])
    async def health(request: Request):
        return JSONResponse({"ok": True})

    return Authenticate(server.streamable_http_app(), registry), server


def market_service(data, limits=None):
    """Intraday routing over the configured sources, plus the durable watch registry and its collector."""
    from strathive import settings
    from strathive.data.intraday.collector import Collector
    from strathive.data.intraday.galaxy import GalaxyIntraday
    from strathive.data.intraday.service import Intraday
    from strathive.data.intraday.watch import WatchRegistry

    def sessions():
        return data.calendar("SH")
    limits = limits or {}
    adapters = [GalaxyIntraday(value.get("connection", {}), sessions=sessions)
                for name, value in data.config.get("providers", {}).items() if name == "galaxy"]
    intraday = Intraday(adapters, sessions=sessions)
    watches = WatchRegistry(settings.data_dir() / "intraday" / "watch.sqlite3",
                            per_agent=limits.get("per_agent", 100), capacity=limits.get("capacity"))
    history = data.providers.get("cnequity")  # present only when configured and enabled
    return Market(data, intraday, watches, Collector(intraday, watches), history)


def serve(app, *, host, port, allowed_hosts=()):
    import uvicorn
    market = market_service(app.data, access.load().get("market"))
    asgi, _ = build_app(app, host=host, port=port, allowed_hosts=allowed_hosts, market=market)
    market.collector.start()
    try:
        uvicorn.run(asgi, host=host, port=port, log_level="info")
    finally:
        market.collector.stop()
