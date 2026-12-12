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
    def __init__(self, app, registry, *, ledger_slots=4, **settings):
        super().__init__("StratHive", instructions=(
            "StratHive business service. Write tools need a stable request_id; retry with the same "
            "request_id and inputs after a timeout. Amounts are decimal strings in CNY."), **settings)
        self.app = app
        self.registry = registry
        self.ledger_slots = anyio.CapacityLimiter(ledger_slots)
        for name in sorted(access.TOOLS):
            self._register(name)

    async def list_tools(self):
        principal = principal_of(self._mcp_server.request_context.request)
        return [tool for tool in await super().list_tools() if tool.name in principal.tools]

    async def invoke(self, principal, name, arguments):
        business = Business(self.app, principal, self.registry.key)
        target = arguments.get("request_id") or arguments.get("run_id") or arguments.get("account_id")
        try:
            result = await anyio.to_thread.run_sync(business.call, name, arguments, limiter=self.ledger_slots)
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


def build_app(app, *, host="127.0.0.1", port=8765, allowed_hosts=(), registry=None, **settings):
    registry = registry or Registry()
    hosts = sorted({f"{host}:{port}", *allowed_hosts})
    security = TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=hosts,
                                         allowed_origins=[f"http://{h}" for h in hosts])
    server = BusinessMCP(app, registry, host=host, port=port, transport_security=security, **settings)

    @server.custom_route("/health", methods=["GET"])
    async def health(request: Request):
        return JSONResponse({"ok": True})

    return Authenticate(server.streamable_http_app(), registry), server


def serve(app, *, host, port, allowed_hosts=()):
    import uvicorn
    asgi, _ = build_app(app, host=host, port=port, allowed_hosts=allowed_hosts)
    uvicorn.run(asgi, host=host, port=port, log_level="info")
