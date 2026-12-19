"""Market-data use cases for agents; independent of any ledger grant."""
import base64
from datetime import date, timedelta
import hashlib
import hmac
import json
import re
import time
from dataclasses import dataclass, field
from typing import Literal

from strathive.core.rules import LedgerError, require
from strathive.data import indices
from strathive.data.intraday.service import Intraday
from strathive.data.intraday.watch import WatchRegistry, readiness

MARKET_TOOLS = frozenset({"history_routes", "history_route_change", "history_extend_preview",
                          "market_close_review", "history_directory", "history_minutes", "history_quality", "history_repair_preview", "history_repair_apply",
                          "security_lookup", "data_capabilities", "market_snapshot", "intraday_bars", "history_bars",
                          "reference_quote", "market_calendar", "market_close", "market_watch_set",
                          "market_watch_status", "history_export", "history_export_status", "market_bars"})
LEASE_SECONDS = 3600


@dataclass
class Market:
    data: object                     # strathive.data.service.Data: catalog, reference quotes, history
    intraday: Intraday
    watches: WatchRegistry | None = None
    collector: object | None = None
    history: object | None = field(default=None)
    exports: object | None = None    # strathive.remote.exports.Exports

    def __post_init__(self):
        self._indices, self._indices_at = None, None

    def indices(self):
        """Index directory: the realtime majors plus indices published by the history component (cached 1 h)."""
        now = time.monotonic()
        if self._indices is None or now - self._indices_at > 3600:
            directory = {symbol: {"name": name, "realtime": True, "history": False}
                         for symbol, name in indices.MAJOR.items()}
            if self.history is not None and hasattr(self.history, "index_list"):
                try:
                    for row in self.history.index_list()["indices"]:
                        entry = directory.setdefault(row["symbol"], {"name": row.get("name"), "realtime": False})
                        entry.update(history=True, name=entry["name"] or row.get("name"),
                                     first_date=row.get("first_date"), last_date=row.get("last_date"),
                                     tracking_etfs=row.get("tracking_etfs", []))
                except LedgerError:
                    pass  # history unavailable: majors still resolve
            self._indices, self._indices_at = directory, now
        return self._indices

    def lookup(self, query):
        """Tradable securities first, so a bare 000001 stays 平安银行; then indices by symbol, code or name."""
        from strathive.core.ledger import resolve
        try:
            return indices.describe(resolve(self.data.catalog.find, query))
        except LedgerError as exc:
            if exc.code != "not_found":
                raise
        text = str(query).strip()
        directory = self.indices()
        matches = [s for s, entry in directory.items()
                   if text.upper() in (s, s.split(".")[1]) or text == entry.get("name")]
        require(bool(matches), f"unknown security: {text}", "not_found")
        require(len(matches) == 1, f"ambiguous index: {text}; use SH.###### or SZ.######")
        symbol = matches[0]
        market, code = symbol.split(".")
        return {"symbol": symbol, "market": market, "code": code, "kind": "index", **directory[symbol],
                "board": None, "risk_warning": None, "limit_ratio": None}

    def resolve(self, securities):
        require(isinstance(securities, list) and bool(securities), "give at least one security")
        return [self.lookup(s)["symbol"] for s in securities]

    def history_symbols(self, securities):
        """Only historical reads may resolve an explicit ID absent from the current catalog."""
        require(isinstance(securities, list) and bool(securities), "give at least one security")
        symbols, unknown = [], set()
        for value in securities:
            try:
                code = self.lookup(value)['symbol']
            except LedgerError as exc:
                code = str(value).strip().upper()
                if (exc.code != 'not_found' or not re.fullmatch(r'(?:SH|SZ)\.[0-9]{6}', code)
                        or indices.is_index(code) or not hasattr(self.history, 'known_instruments')):
                    raise
                unknown.add(code)
            symbols.append(code)
        if unknown:
            missing = unknown - set(self.history.known_instruments(sorted(unknown)))
            require(not missing, f"unknown historical securities: {sorted(missing)}", "not_found")
        return symbols

    def tradable(self, securities):
        """Valuation prices exist only for stocks and ETFs."""
        symbols = self.resolve(securities)
        named = [s for s in symbols if indices.is_index(s)]
        require(not named, f"indices have no valuation price: {', '.join(named)}; use market_snapshot or history_bars")
        return symbols

    def realtime(self, securities):
        """Securities for intraday tools; of indices only the realtime majors are covered."""
        symbols = self.resolve(securities)
        outside = [s for s in symbols if indices.is_index(s) and s not in indices.MAJOR]
        require(not outside, f"realtime index coverage is {', '.join(indices.MAJOR)}; "
                             f"use history_bars for {', '.join(outside)}")
        return symbols

    def available(self, securities, *, realtime=False):
        """Resolve each read independently; an unknown code cannot discard its neighbours."""
        require(isinstance(securities, list) and bool(securities), "give at least one security")
        require(len(securities) <= 100, "at most 100 securities per request")
        symbols, unsupported = [], []
        for security in securities:
            try:
                resolved = self.realtime([security]) if realtime else self.tradable([security])
                symbols.extend(s for s in resolved if s not in symbols)
            except LedgerError as exc:
                # Keep existing input errors for indices / unsupported realtime
                # series. Only an unresolved security becomes a per-item failure.
                if exc.code != 'not_found':
                    raise
                unsupported.append({'security': security, 'code': exc.code, 'message': str(exc)})
        if not symbols:
            raise LedgerError(unsupported[0]['code'], unsupported[0]['message'])
        return symbols, unsupported


class MarketTools:
    ledger = True  # False on a market-only deployment

    """Mixed into Business: every call has already passed the principal's tool grant."""
    market: Market | None

    def _market(self):
        require(self.market is not None, "market data is not enabled on this service", "source_unavailable")
        return self.market

    def security_lookup(self, query: str):
        """Resolve a code (510300), canonical ID (SH.510300) or exact name to one stock, ETF or index.
        Bare codes prefer tradable securities: use SH.000001 or 上证指数 for the index. Stocks carry their board
        (main, star, chinext), risk_warning (ST, *ST) and nominal limit_ratio; market_snapshot gives the actual
        limit prices. Indices are reference series only and cannot be traded or held."""
        return self._market().lookup(query)

    def _history_service(self):
        history = self._market().history
        require(history is not None, "history component not enabled", "history_backend_unavailable")
        return history

    def market_close_review(self, session_date: str, securities: list[str]):
        """Recorded close checks, latest scheduled retry and prior decisions. Local only.
        Supply qualified SH/SZ codes. An absent review is not a successful close."""
        from strathive.data.history.bars import day, symbol
        day(session_date)
        require(1 <= len(securities) <= 20, "request 1-20 securities")
        codes = sorted({symbol(s) for s in securities})
        require(all(s.startswith(("SH.", "SZ.")) for s in codes), "only exchange codes supported")
        book = self._market().intraday.close_book
        require(book is not None, "close review unavailable", "source_unavailable")
        return book.report(session_date, codes)

    def history_directory(self, session_date: str, securities: list[str] | None = None,
                          kind: Literal["stock", "etf"] | None = None, offset: int = 0, limit: int = 100,
                          snapshot: int | None = None):
        """Reconstructed historical listings. Use qualified IDs for before/after listing checks.
        Pin snapshot while paging. Unknown names, risk and tracking are not backdated from today's directory."""
        return self._history_service().call("directory", request=dict(session_date=session_date, securities=securities,
                                            kind=kind, offset=offset, limit=limit, snapshot=snapshot))

    def history_minutes(self, offset: int = 0, limit: int = 10):
        """Local minute registration, daily completeness, missing intervals and sources. No upstream reads."""
        return self._history_service().call("minute_report", request=dict(offset=offset, limit=limit))

    def history_quality(self, security: str | None = None, plan: str | None = None, offset: int = 0, limit: int = 30):
        """Daily gap counts, scheduled index results and plan IDs. Supply plan for itemized repair receipts.
        Security uses its qualified ID. This read never starts a source query."""
        from pathlib import Path
        from strathive.data.history.repair import quality
        return quality(Path(self._history_service().config['root']), security=security, plan=plan,
                       offset=offset, limit=limit)

    def history_routes(self, revision: int | None = None):
        """List incremental source policies and observations, without querying any upstream."""
        return self._history_service().call("migration_status", request=dict(revision=revision))

    def history_route_change(self, dataset: Literal["daily","minute","factor","all"], kind: Literal["stock","etf","all"],
                             mode: Literal["legacy","shadow","galaxy"], start: str, expected_revision: int,
                             securities: list[str] | None = None, approved: bool = False):
        """Dedicated routing operator only. Apply one versioned change. No automatic promotion."""
        return self._history_service().call("migration_change", request=dict(dataset=dataset,kind=kind,
            mode=mode,start=start,expected_revision=expected_revision,securities=securities,approved=approved))

    def history_extend_preview(self, securities: list[str], start: str, end: str, period: Literal["1d","1m"]):
        """Plan missing security-days only. No automatic registration. Apply with history_repair_apply."""
        return self._history_service().call("extend_preview",request=dict(securities=securities,period=period,
                                                                        start=start,end=end))

    def history_repair_preview(self, scope: Literal["daily", "index", "all"] = "all",
                               securities: list[str] | None = None, start: str | None = None, end: str | None = None):
        """HTTP history operator only. Freeze a local gap plan without upstream calls or price changes."""
        require(not securities or len(securities) <= 100, "at most 100 symbols")
        return self._history_service().call('repair_preview', request=dict(scope=scope, securities=securities,
                                                                          start=start, end=end))

    def history_repair_apply(self, plan: str, expected_processed: int, maximum: int = 1,
                             actions: list[str] | None = None):
        """HTTP history operator only. Execute 1-5 plan items. Use processed from history_quality as a cursor.
        On retry or timeout reread progress. An old cursor cannot start a second batch."""
        require(1 <= maximum <= 5 and expected_processed >= 0, 'invalid batch size or progress')
        return self._history_service().call('repair_apply', request=dict(plan=plan, maximum=maximum,
            actions=actions, expected_processed=expected_processed))

    def data_capabilities(self):
        """Sources, depth, periods, limits, freshness, watches, catalog board counts and sync health.
        Board counts describe directory coverage only; they are not an account entitlement model."""
        market = self._market()
        history = market.history.status() if market.history is not None else {"enabled": False}
        result = {"ledger": self.ledger, "intraday_sources": market.intraday.capabilities(),
                  "intraday_limits": {"snapshot_symbols": 100, "bar_symbols": 20, "periods": ["1m", "5m", "15m", "30m", "60m"],
                                      "depth_max": 5},
                  "history": {k: history.get(k) for k in ("enabled", "installed", "initialized", "version")},
                  "reference_quote": market.data.config.get("selection", {}).get("quote", []),
                  "indices": {"realtime": sorted(indices.MAJOR), "history": "indices tracked by listed ETFs "
                              "(SH/SZ exchange codes, CSI.xxxxxx, CNI.xxxxxx); see security_lookup"},
                  "merged_bars": {"periods": ["1d", "1w", "1mo", "1q", "1m", "5m", "15m", "30m", "60m"], "max_securities": 20},
                  "calendar_verified": market.intraday.sessions(market.intraday.clock())[1]}
        result['catalog'] = market.data.catalog_coverage()
        if market.watches is not None:
            result["watch_limits"] = {"per_agent": market.watches.per_agent, "capacity": market.watches.capacity}
        if market.collector is not None:
            result["watch_load"] = market.collector.status()["demand"]
        return result

    def market_snapshot(self, securities: list[str], depth: int = 1, max_age_seconds: int = 10,
                        changed_since: int | None = None, epoch: str | None = None):
        """Current order book per security, no older than max_age_seconds; stale books come back empty with the
        last observation and reasons. Frames carry seq; the result carries epoch and the seq high-water mark.
        For polling, pass the previous result's seq as changed_since with its epoch: only securities with a
        newer frame or no usable one return, the rest are listed in unchanged. resync=true (the service
        restarted) means everything was returned; a frame may repeat, compare seq per security.
        Mixed batches return valid securities and list unresolved inputs in unsupported; if all are unknown,
        not_found is returned. Directory absence alone is not proof of missing account permission."""
        market = self._market()
        symbols, unsupported = market.available(securities, realtime=True)
        result = market.intraday.snapshot(symbols, depth=depth, max_age_seconds=max_age_seconds,
                                         changed_since=changed_since, epoch=epoch)
        return {**result, 'unsupported': unsupported}

    def intraday_bars(self, securities: list[str], period: Literal["1m", "5m", "15m", "30m", "60m"] = "1m", session_date: str | None = None,
                      last: int | None = None, start: str | None = None, end: str | None = None,
                      include_forming: bool = False, after: str | None = None, revision: int | None = None,
                      epoch: str | None = None, known_at: str | None = None, raw: bool = False):
        """Closed unadjusted minute bars of one session (default today, last 5); start/end are HH:MM bar starts.
        Coverage lists missing minutes; nothing is filled with earlier prices. For polling, pass each security's
        next_after as after to get only the bars closed since, one security per call so each keeps its own
        position. Merge bars and revisions by interval_end, accepting newer revisions. An after from an earlier session returns
        today from the open. next_after stops before a gap a late source may still fill and moves past gaps
        older than two minutes. Pass revision with epoch to receive corrections behind the cursor. A changed
        epoch restarts from open. known_at replays locally received minutes without upstream reads.
        raw=true returns unmerged 1m plus the extra prints in outside_session_bars."""
        market = self._market()
        return market.intraday.bars(market.realtime(securities), session_date=session_date, period=period, last=last,
                                    start=start, end=end, include_forming=include_forming, after=after,
                                    revision=revision, epoch=epoch, known_at=known_at, raw=raw)

    def history_bars(self, securities: list[str] | None = None, start: str | None = None, end: str | None = None,
                     period: Literal["1d", "1w", "1mo", "1q", "1m", "5m", "15m", "30m", "60m"] = "1d",
                     adjustment: Literal["none", "qfq", "hfq"] = "none", page_size: int = 5000,
                     cursor: str | None = None):
        """Published history for whole trading days (YYYY-MM-DD, inclusive) with snapshot, coverage and gaps.
        Large results come in pages that all read the first page's history snapshot: repeat with next_cursor
        (alone) until it is null. snapshot_expired means paging paused for over an hour, so query again.
        For a whole result in one file use history_export."""
        market = self._market()
        require(market.history is not None, "the history component is not installed on this service",
                "history_backend_unavailable")
        if cursor is not None:
            state = self._open_cursor(cursor)
        else:
            require(bool(securities) and bool(start) and bool(end), "give securities, start and end, or a cursor")
            require(1 <= page_size <= 10000, "page_size is 1-10000")
            query = dict(symbols=market.history_symbols(securities), start=start, end=end, period=period,
                         adjustment=adjustment, page_size=page_size)
            try:
                whole = market.history.bars(query["symbols"], start, end, period, adjustment)
                if whole["row_count"] <= page_size:
                    return {**whole, "next_cursor": None}
                snapshot = whole["snapshot"]
            except LedgerError as exc:
                if exc.code != "history_export_required":
                    raise
                snapshot = None
            state = {"query": query, "snapshot": snapshot, "symbol": 0, "from": start}
        return self._history_page(market, state)

    def _history_page(self, market, state):
        query = state["query"]
        per_day = {"1d": 1, "1m": 240, "5m": 48, "15m": 16, "30m": 8, "60m": 4}.get(query["period"])
        security = query["symbols"][state["symbol"]]
        first = state["from"]
        if per_day is None:  # weekly and longer periods: one security per page, whole window
            last = query["end"]
        else:
            span = max(query["page_size"] // per_day, 1)
            last = min((date.fromisoformat(first) + timedelta(days=span - 1)).isoformat(), query["end"])
        # Every page reads the first page's snapshot and renews its lease against history maintenance.
        page = market.history.bars([security], first, last, query["period"], query["adjustment"],
                                   snapshot=state["snapshot"], lease_seconds=LEASE_SECONDS)
        following = None
        if last < query["end"]:
            following = {**state, "snapshot": page["snapshot"],
                         "from": (date.fromisoformat(last) + timedelta(days=1)).isoformat()}
        elif state["symbol"] + 1 < len(query["symbols"]):
            following = {**state, "snapshot": page["snapshot"], "symbol": state["symbol"] + 1, "from": query["start"]}
        return {**page, "page": {"security": security, "start": first, "end": last,
                                 "securities": query["symbols"], "index": state["symbol"]},
                "next_cursor": self._seal_cursor(following) if following else None}

    def market_bars(self, securities: list[str], start: str,
                    period: Literal["1d", "1w", "1mo", "1q", "1m", "5m", "15m", "30m", "60m"] = "1d",
                    adjustment: Literal["none", "qfq", "hfq"] = "none"):
        """One continuous series per security from start through today: history up to the last session plus
        today's bar from intraday data (forming until the close). Weekly and longer periods fold today into the
        current period. With qfq the series is re-anchored to today, so on an ex-rights day the history rows move
        and today's raw price stays comparable; hfq extends the factor to today. today says how prices joined
        (ex_rights, ratio, reason when today could not be added). Index points are not adjusted."""
        market = self._market()
        symbols = market.resolve(securities)
        require(len(symbols) <= 20, "request at most 20 securities")
        from strathive.data.history.bars import day
        day(start)
        from .merged import safe
        return safe(market, symbols, period, start, adjustment)

    def history_export(self, securities: list[str], start: str, end: str,
                       period: Literal["1d", "1w", "1mo", "1q", "1m", "5m", "15m", "30m", "60m"] = "1d",
                       adjustment: Literal["none", "qfq", "hfq"] = "none", format: Literal["jsonl", "csv"] = "jsonl"):
        """Export a whole history result on the service, one snapshot, with coverage. Poll history_export_status;
        when done, GET its download_path on this server with your bearer token. Kept for 24 hours."""
        market = self._market()
        require(market.history is not None, "the history component is not installed on this service",
                "history_backend_unavailable")
        require(market.exports is not None, "exports are not available on this service", "source_unavailable")
        symbols = market.history_symbols(securities)
        query = dict(securities=symbols, start=start, end=end, period=period, adjustment=adjustment, format=format)
        return market.exports.start(self.principal.name, query, lambda path: market.history.bars(
            symbols, start, end, period, adjustment, output=str(path)))

    def history_export_status(self, export_id: str):
        """State of one of your exports: running, done (with row_count, bytes, sha256, download_path) or failed."""
        market = self._market()
        require(market.exports is not None, "exports are not available on this service", "source_unavailable")
        return market.exports.view(market.exports.find(self.principal.name, export_id))

    def _seal_cursor(self, state):
        body = base64.urlsafe_b64encode(json.dumps({**state, "agent": self.principal.name},
                                                   sort_keys=True).encode()).decode()
        mac = hmac.new(self.preview_key, body.encode(), hashlib.sha256).hexdigest()[:32]
        return f"{body}.{mac}"

    def _open_cursor(self, cursor):
        body, _, mac = cursor.rpartition(".")
        expected = hmac.new(self.preview_key, body.encode(), hashlib.sha256).hexdigest()[:32]
        require(bool(body) and hmac.compare_digest(mac, expected), "invalid cursor")
        state = json.loads(base64.urlsafe_b64decode(body))
        require(state.pop("agent") == self.principal.name, "cursor belongs to another agent", "forbidden")
        return state

    def reference_quote(self, securities: list[str], offline: bool = False):
        """Valuation prices, possibly degraded; age_seconds is elapsed age, stale_days counts calendar days
        since session_date. Unresolved inputs in a mixed batch are listed in unsupported; all-unknown is not_found."""
        market = self._market()
        symbols, unsupported = market.available(securities)
        return {**market.data.quotes(symbols, offline=offline), 'unsupported': unsupported}

    def market_calendar(self, market: Literal["SH", "SZ"] = "SH", start: str | None = None,
                        end: str | None = None, details: bool = False):
        """Inclusive trading days. Set start=end for a session check. Uncovered dates raise
        source_unavailable, never imply closure. details adds source and observed bounds."""
        from strathive.data.history.bars import day
        for bound in (start, end):
            if bound is not None:
                day(bound)
        require(not start or not end or start <= end, "开始日期不能晚于结束日期。")
        source, days = self._market().data.calendar_range(market, start, end, latest=True)
        result = [d for d in days if (start is None or d >= start) and (end is None or d <= end)]
        if not details:
            return result
        response = dict(days=result, source=source, first_session=days[0], last_session=days[-1])
        if start and start == end:
            response["is_trading_day"] = bool(result)
        return response

    def market_close(self, securities: list[str], session_date: str):
        """Official unadjusted close of each security for one completed session, with its source."""
        market = self._market()
        from strathive.data.history.bars import day
        day(session_date)
        return market.data.close_prices(market.tradable(securities), session_date)

    def market_watch_set(self, watch_id: str, items: list[dict], request_id: str, expires_at: str | None = None,
                         expected_revision: int | None = None, strategy_id: int | None = None):
        """Create, replace or (with items=[]) release one of your watch lists. items: [{security, kinds:
        ["snapshot", "1m"]}]. Defaults to expiring at today's close; pass expected_revision to replace.
        A known native subscription denial rejects a new write. Query errors do not establish subscription access.
        Otherwise pending_first_frame acknowledges
        registration only: inspect market_watch_status for source permission_denied or source_error."""
        market = self._market()
        require(market.watches is not None, "watches are not enabled on this service", "source_unavailable")
        if strategy_id is not None:
            require(self.ledger, "this deployment serves market data only; omit strategy_id", "ledger_unavailable")
            with self.app.store.transaction() as tx:
                self.principal.strategy(tx, strategy_id)
        require(isinstance(items, list), "items must be a list")
        resolved = []
        for item in items:
            require(isinstance(item, dict) and "security" in item, "each item needs a security")
            resolved.append({"symbol": market.realtime([item["security"]])[0], "kinds": item.get("kinds")})
        def validate_access(items):
            # The registry checks idempotent retries first. A newly observed
            # source failure must not change an earlier write's receipt.
            for item in items:
                for kind in item['kinds']:
                    denied = [e for e in market.intraday.errors_for(item['symbol'], kind)
                              if e['code'] == 'market_permission_denied']
                    if denied:
                        raise LedgerError('market_permission_denied',
                                          f"银河账号无 {item['symbol']} 的 {kind} 数据权限（SDK -95）。")
        now = market.intraday.clock()
        close = market.intraday.next_close(now) if expires_at is None else None
        return market.watches.set(self.principal.name, watch_id, resolved, request_id=request_id,
                                  now=now, expires_at=expires_at,
                                  default_expires_at=close.isoformat() if close is not None else None,
                                  expected_revision=expected_revision, strategy_id=strategy_id, validate=validate_access)

    def market_watch_status(self, watch_id: str | None = None):
        """Live watches with first-frame time, minute coverage and explicit source errors per item/kind.
        permission_denied is a native -95 rejection; source_error includes other native failures.
        pending_first_frame alone does not establish whether the broker has granted permission."""
        market = self._market()
        require(market.watches is not None, "watches are not enabled on this service", "source_unavailable")
        now = market.intraday.clock()
        found = [readiness(market.intraday, w, now) for w in market.watches.watches(self.principal.name, now, watch_id)]
        if watch_id is not None and not found:
            raise LedgerError("not_found", f"no live watch {watch_id}")
        return found
