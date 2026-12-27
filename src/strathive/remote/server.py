"""Streamable HTTP MCP entry: authenticates agents and exposes only their business tools."""
import hmac
import inspect
import ipaddress
import json
import logging
import sqlite3
from typing import Any

import anyio
from mcp.server.fastmcp import Context, FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from pydantic_core import to_jsonable_python
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse

from strathive.core.rules import LedgerError, require

from . import access
from .data_proxy import Proxy
from strathive.market_spi import Loopback
from .business import Business
from .exports import Exports
from .market import MARKET_TOOLS, Market
from .runtime import Activity, networks as parse_networks, parse_listen, running

log = logging.getLogger("strathive.remote")
PRINCIPAL = "strathive.principal"
RETRYABLE = {"busy", "rate_limited", "source_busy"}
RATE_PER_MINUTE = 600
MAX_BODY = 1 << 20
STATUS = {"invalid_input": 400, "unauthenticated": 401, "forbidden": 403, "not_found": 404,
          "request_conflict": 409, "revision_conflict": 409, "ledger_conflict": 409, "not_ready": 409,
          "quota_exceeded": 429, "rate_limited": 429, "request_too_large": 413, "busy": 503, "source_unavailable": 503,
          "ledger_unavailable": 503, "history_backend_unavailable": 503, "source_busy": 503,
          "source_configuration_changed": 503, "market_permission_denied": 403}


def error_body(exc):
    """The service's error shape, identical over MCP and HTTP."""
    return {"code": exc.code, "message": str(exc), "retryable": exc.code in RETRYABLE}


def http_status(code):
    if code in STATUS:
        return STATUS[code]
    return 503 if code.endswith("_unavailable") else 409 if code.endswith("_conflict") else 422


class RateLimit:
    """Calls per agent in the last minute, MCP and HTTP together; stops a runaway script loop."""
    def __init__(self, clock=None):
        import time
        self.clock = clock or time.monotonic
        self.calls = {}

    def take(self, agent, per_minute):
        now = self.clock()
        recent = [t for t in self.calls.get(agent, ()) if now - t < 60]
        if len(recent) >= per_minute:
            self.calls[agent] = recent
            raise LedgerError("rate_limited", f"more than {per_minute} calls in a minute; slow down and retry")
        recent.append(now)
        self.calls[agent] = recent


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
    def __init__(self, app, registry, *, market=None, ledger=True, ledger_slots=4, market_slots=8, **settings):
        super().__init__("StratHive", instructions=(
            "StratHive business service. Write tools need a stable request_id; retry with the same "
            "request_id and inputs after a timeout. Amounts are decimal strings in CNY."), **settings)
        self.app = app
        self.registry = registry
        self.market = market
        self.ledger = ledger
        self.activity = Activity()
        self.rate = RateLimit()
        self.ledger_slots = anyio.CapacityLimiter(ledger_slots)
        # Source calls can block for seconds; they get their own capacity so ledger writes are not starved.
        self.market_slots = anyio.CapacityLimiter(market_slots)
        for name in sorted(access.TOOLS):
            self._register(name)

    async def list_tools(self):
        principal = principal_of(self._mcp_server.request_context.request)
        offered = principal.tools if self.ledger else principal.tools & MARKET_TOOLS
        offered -= access.HTTP_ONLY
        return [tool for tool in await super().list_tools() if tool.name in offered]

    async def call_tool(self, name, arguments):
        """Grant and argument checks answer in the service's error shape, ahead of the SDK's own validation."""
        principal = principal_of(self._mcp_server.request_context.request)
        try:
            require(name not in access.HTTP_ONLY, 'use the HTTP API for this data operation', 'forbidden')
            Business(self.app, principal, self.registry.key, self.market, ledger=self.ledger).check(name, arguments)
        except LedgerError as exc:
            log.info("tool=%s agent=%s outcome=%s", name, principal.name, exc.code)
            self.activity.note(principal.name, name, exc.code)
            raise ToolError(json.dumps(error_body(exc), ensure_ascii=False)) from exc
        try:
            return await super().call_tool(name, arguments)
        except ToolError as exc:
            # The SDK prefixes tool errors with prose; agents get the service's JSON error alone.
            if isinstance(exc.__cause__, ToolError):
                raise exc.__cause__ from None
            raise

    def take_rate(self, principal):
        self.rate.take(principal.name, self.registry.config.get("market", {}).get("rate_per_minute",
                                                                                  RATE_PER_MINUTE))

    async def run(self, principal, name, arguments, *, protocol="mcp", rated=False):
        """One execution path for both protocols: rate, grant, validation, capacity, logging, activity.
        rated: the HTTP entry already counted this call before reading its body."""
        business = Business(self.app, principal, self.registry.key, self.market, ledger=self.ledger)
        target = (arguments.get("request_id") or arguments.get("strategy_id") or arguments.get("account_id")
                  or arguments.get("watch_id"))
        slots = self.market_slots if name in MARKET_TOOLS else self.ledger_slots
        try:
            if not rated:
                self.take_rate(principal)
            result = await anyio.to_thread.run_sync(business.call, name, arguments, limiter=slots)
        except LedgerError as exc:
            log.info("tool=%s agent=%s via=%s target=%s outcome=%s", name, principal.name, protocol, target, exc.code)
            self.activity.note(principal.name, name, exc.code)
            raise
        log.info("tool=%s agent=%s via=%s target=%s outcome=ok", name, principal.name, protocol, target)
        self.activity.note(principal.name, name, "ok")
        return {"result": result}

    async def invoke(self, principal, name, arguments):
        try:
            return await self.run(principal, name, arguments)
        except LedgerError as exc:
            raise ToolError(json.dumps(error_body(exc), ensure_ascii=False)) from exc

    def http_tools(self, principal):
        """Tools this agent may call over HTTP, with the same descriptions and argument schemas as MCP."""
        offered = principal.http_tools
        if not self.ledger:
            offered &= MARKET_TOOLS
        return [{"name": tool.name, "description": tool.description, "input_schema": tool.parameters}
                for tool in self._tool_manager.list_tools() if tool.name in offered]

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
    """Source-network and bearer-token gate in front of the MCP endpoint; tokens never reach logs.

    /health is open; /admin/status answers only the admin secret from the service record (same machine user)."""
    def __init__(self, inner, registry, *, networks=(), admin_secret=None):
        self.inner = inner
        self.registry = registry
        self.networks = list(networks)
        self.admin_secret = admin_secret

    def _network_allowed(self, scope):
        if not self.networks:
            return True
        client = (scope.get("client") or ("",))[0]
        try:
            address = ipaddress.ip_address(client)
        except ValueError:
            return False
        return address.is_loopback or any(address in network for network in self.networks)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.inner(scope, receive, send)
        if not self._network_allowed(scope):
            response = JSONResponse({"error": {"code": "forbidden", "message": "source network not allowed"}},
                                    status_code=403)
            return await response(scope, receive, send)
        headers = dict(scope["headers"])
        if scope["path"] == "/admin/status":
            offered = headers.get(b"x-strathive-admin", b"").decode("latin-1")
            if not (self.admin_secret and hmac.compare_digest(offered, self.admin_secret)):
                return await JSONResponse({"error": {"code": "forbidden"}}, status_code=403)(scope, receive, send)
        elif scope["path"] != "/health":
            scheme, _, token = headers.get(b"authorization", b"").decode("latin-1").partition(" ")
            try:
                principal = self.registry.authenticate(token.strip()) if scheme.lower() == "bearer" else None
            except LedgerError as exc:
                return await JSONResponse({"error": error_body(exc)}, status_code=403)(scope, receive, send)
            if principal is None:
                response = JSONResponse({"error": {"code": "unauthenticated", "message": "valid bearer token required"}},
                                        status_code=401, headers={"WWW-Authenticate": "Bearer"})
                return await response(scope, receive, send)
            scope[PRINCIPAL] = principal
        await self.inner(scope, receive, send)


def allowed_host_headers(listen, extra=()):
    """Host headers a client may send: each listen address, localhost for loopback, plus explicit names."""
    hosts = set(extra)
    for host, port in listen:
        hosts.add(f"[{host}]:{port}" if ":" in host else f"{host}:{port}")
        if ipaddress.ip_address(host).is_loopback:
            hosts.add(f"localhost:{port}")
    return sorted(hosts)


def build_app(app, *, listen=(("127.0.0.1", 8765),), allowed_hosts=(), registry=None, market=None,
              networks=(), record=None, ledger=True, notifier=None, **settings):
    registry = registry or Registry()
    hosts = allowed_host_headers(listen, allowed_hosts)
    security = TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=hosts,
                                         allowed_origins=[f"http://{h}" for h in hosts])
    server = BusinessMCP(app, registry, market=market, ledger=ledger, transport_security=security, **settings)

    @server.custom_route("/health", methods=["GET"])
    async def health(request: Request):
        return JSONResponse({"ok": True})

    @server.custom_route("/exports/{export_id}", methods=["GET"])
    async def download(request: Request):
        principal = request.scope.get(PRINCIPAL)
        try:
            require(principal is not None and "history_export" in principal.tools,
                    "history_export is not granted to this agent", "forbidden")
            if isinstance(market, Proxy):
                return await market.download(principal.name, request.path_params["export_id"])
            require(market is not None and market.exports is not None, "exports are not available", "not_found")
            path, meta = market.exports.file(principal.name, request.path_params["export_id"])
        except LedgerError as exc:
            status = {"source_unavailable": 503, "forbidden": 403, "not_found": 404, "not_ready": 409}.get(exc.code, 400)
            return JSONResponse({"error": {"code": exc.code, "message": str(exc)}}, status_code=status)
        media = "text/csv" if meta["format"] == "csv" else "application/x-ndjson"
        return FileResponse(path, media_type=media, filename=f"strathive-history-{meta['export_id']}.{meta['format']}",
                            headers={"X-Content-SHA256": meta["sha256"], "X-Row-Count": str(meta["row_count"])})

    origins = {f"http://{h}" for h in hosts}

    def http_error(exc, status=None):
        return JSONResponse({"error": error_body(exc)}, status_code=status or http_status(exc.code))

    def program_request(request):
        """The HTTP API keeps MCP's DNS-rebinding defence: known Host only, no foreign browser origin."""
        require(request.headers.get("host") in hosts, "host not allowed", "forbidden")
        origin = request.headers.get("origin")
        require(origin is None or origin in origins, "origin not allowed", "forbidden")
        principal = request.scope.get(PRINCIPAL)
        require(principal is not None, "valid bearer token required", "unauthenticated")
        return principal

    @server.custom_route("/api/v2/tools", methods=["GET"])
    async def http_catalog(request: Request):
        try:
            principal = program_request(request)
        except LedgerError as exc:
            return http_error(exc)
        return JSONResponse({"tools": server.http_tools(principal)})

    async def read_arguments(request):
        declared = request.headers.get("content-length")
        require(declared is None or (declared.isdigit() and int(declared) <= MAX_BODY),
                "request body is limited to 1 MiB", "request_too_large")
        chunks, size = [], 0
        async for chunk in request.stream():
            size += len(chunk)
            require(size <= MAX_BODY, "request body is limited to 1 MiB", "request_too_large")
            chunks.append(chunk)
        body = b"".join(chunks)
        try:
            arguments = json.loads(body or b"{}")
        except ValueError:
            raise LedgerError("invalid_input", "body must be a JSON object of arguments") from None
        require(isinstance(arguments, dict), "body must be a JSON object of arguments")
        return arguments

    @server.custom_route("/data/v1/{name}", methods=["POST"])
    async def product(request: Request):
        try:
            principal = program_request(request)
            require("market_read" in principal.grants or principal.shared_reads, "market_read required", "forbidden")
            require(isinstance(market, Proxy), "Data unavailable", "source_unavailable")
            server.take_rate(principal)
            arguments = await read_arguments(request)
            result = await anyio.to_thread.run_sync(market.product, principal.name,
                request.path_params["name"], arguments, limiter=server.market_slots)
            return JSONResponse({"result": result})
        except LedgerError as exc:
            return http_error(exc)

    @server.custom_route("/api/v2/tools/{name}", methods=["POST"])
    async def http_call(request: Request):
        name = request.path_params["name"]
        try:
            principal = program_request(request)
            # Tools outside the HTTP set do not exist here, whatever the agent's MCP grants.
            require(name in access.HTTP_TOOLS, f"no HTTP tool {name}", "not_found")
            require(name not in principal.tools or name in principal.http_tools,
                    f"{name} is served over MCP for this agent's grants", "not_found")
            # Rate first, then the body, counted as it streams: an oversized or chunked body never sits whole
            # in memory beside the ledger and market work of the same process.
            server.take_rate(principal)
            arguments = await read_arguments(request)
            result = await server.run(principal, name, arguments, protocol="http", rated=True)
        except LedgerError as exc:
            return http_error(exc)
        return JSONResponse(to_jsonable_python(result))

    @server.custom_route("/admin/status", methods=["GET"])
    async def status(request: Request):
        view = {key: value for key, value in (record or {}).items() if key != "admin_secret"}
        view.update(server.activity.view(), agents_configured=len(registry.config.get("agents", {})))
        if ledger:
            view["performance_stage"] = app.performance_stage.value
        if market is not None:
            view["market"] = await anyio.to_thread.run_sync(market_status, market)
        if notifier is not None:
            view["notify"] = notifier.status()
        return JSONResponse(view)

    secret = (record or {}).get("admin_secret")
    return Authenticate(server.streamable_http_app(), registry, networks=networks, admin_secret=secret), server


def market_status(market):
    """Collector demand, cache size, source calls and session health; never credentials."""
    if isinstance(market, Proxy):
        return market.status()
    view = {"collector": market.collector.status(), "source_stats": dict(market.intraday.stats),
            "sources": {}}
    for adapter in market.intraday.adapters:
        if hasattr(adapter, "status"):
            view["sources"][adapter.name] = adapter.status()
    return view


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
    try:
        for adapter in adapters:
            from strathive.sources.gateway import Gateway
            gateway = Gateway(adapter.session.connection, adapter.session)
            gateway.start()
            adapter.gateway = gateway
            provider = data.providers.get(adapter.name)
            if provider is not None:
                provider.session = adapter.session
                adapter.reference_provider = provider
        intraday = Intraday(adapters, sessions=sessions)
        watches = WatchRegistry(settings.data_dir() / "intraday" / "watch.sqlite3",
                                per_agent=limits.get("per_agent", 100), capacity=limits.get("capacity"))
        history = data.providers.get("cnequity")  # present only when configured and enabled
        if adapters:
            from strathive.data.intraday.settlement import CloseBook
            registered = getattr(history, 'config', {}).get('minute_symbols', [])
            try:
                book = CloseBook(settings.data_dir() / "intraday" / "review.sqlite3", registered,
                                 limits.get("close_symbols", ()))
            except (OSError, sqlite3.Error):
                log.exception("Close review and persistent replay unavailable")
            else:
                intraday.close_book = intraday.cache.tape = book
        exports = Exports(settings.data_dir() / "remote" / "exports")
        return Market(data, intraday, watches, Collector(intraday, watches), history, exports)
    except BaseException:
        for adapter in adapters:
            adapter.close()
        raise


def _uvicorn_server():
    import uvicorn

    class Server(uvicorn.Server):
        def handle_exit(self, sig, frame):
            super().handle_exit(sig, frame)
            # uvicorn re-raises the stop signal after shutting down; ending normally lets cleanup run.
            self._captured_signals.clear()
    return Server


def serve(app, *, listen, allowed_hosts=(), networks=(), ledger=True):
    """Serve every listen address from one process: one ledger writer, one cache, one collector."""
    import socket
    import uvicorn

    _Server = _uvicorn_server()
    addresses = [parse_listen(value) for value in listen]
    require(bool(addresses), "give at least one --listen HOST:PORT")
    allowed = parse_networks(networks)
    sockets = []
    try:
        for host, port in addresses:
            family = socket.AF_INET6 if ":" in host else socket.AF_INET
            sock = socket.socket(family, socket.SOCK_STREAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((host, port))
            sockets.append(sock)
    except OSError as exc:
        for sock in sockets:
            sock.close()
        raise LedgerError("address_unavailable", f"cannot listen on {host}:{port}: {exc.strerror}") from None
    with running(app.store if ledger else None, [f"{h}:{p}" for h, p in addresses]) as record:
        market = Proxy(app.data) if isinstance(app.data, Loopback) else market_service(app.data, access.load().get("market"))
        notifier = None
        valuations = None
        closes = None
        try:
            if ledger:
                from .notify import Notifier
                from .valuations import CloseWorker, ValuationWorker
                notifier = Notifier(app)
                valuations = ValuationWorker(app)
                closes = CloseWorker(app)
            asgi, _ = build_app(app, listen=addresses, allowed_hosts=allowed_hosts, market=market,
                                networks=allowed, record=record, ledger=ledger, notifier=notifier)
            if not isinstance(market, Proxy):
                market.collector.start()
            if notifier is not None:
                notifier.start()
                valuations.start()
                closes.start()
            # On SIGTERM uvicorn stops accepting, lets running calls finish, then closes idle streams.
            config = uvicorn.Config(asgi, log_level="info", timeout_graceful_shutdown=20)
            _Server(config).run(sockets=sockets)
        finally:
            if closes is not None:
                closes.stop()
            if valuations is not None:
                valuations.stop()
            if isinstance(market, Proxy):
                market.data.http.close()
            else:
                market.collector.stop()
            if notifier is not None:
                notifier.stop()
