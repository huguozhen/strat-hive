"""Market-data use cases for agents; independent of any ledger grant."""
import base64
from datetime import date, timedelta
import hashlib
import hmac
import json
from dataclasses import dataclass, field
from typing import Literal

from strathive.core.rules import LedgerError, require
from strathive.data.intraday.service import Intraday
from strathive.data.intraday.watch import WatchRegistry, readiness

MARKET_TOOLS = frozenset({"security_lookup", "data_capabilities", "market_snapshot", "intraday_bars", "history_bars",
                          "reference_quote", "market_calendar", "market_close", "market_watch_set",
                          "market_watch_status"})


@dataclass
class Market:
    data: object                     # strathive.data.service.Data: catalog, reference quotes, history
    intraday: Intraday
    watches: WatchRegistry | None = None
    collector: object | None = None
    history: object | None = field(default=None)

    def resolve(self, securities):
        from strathive.core.ledger import resolve
        require(isinstance(securities, list) and bool(securities), "give at least one security")
        return [resolve(self.data.catalog.find, s)["symbol"] for s in securities]


class MarketTools:
    """Mixed into Business: every call has already passed the principal's tool grant."""
    market: Market | None

    def _market(self):
        require(self.market is not None, "market data is not enabled on this service", "source_unavailable")
        return self.market

    def security_lookup(self, query: str):
        """Resolve a code (510300), canonical ID (SH.510300) or exact name to one security."""
        from strathive.core.ledger import resolve
        return resolve(self._market().data.catalog.find, query)

    def data_capabilities(self):
        """What this deployment can serve: sources, depth, periods, limits, freshness and watch load."""
        market = self._market()
        history = market.history.status() if market.history is not None else {"enabled": False}
        result = {"intraday_sources": market.intraday.capabilities(),
                  "intraday_limits": {"snapshot_symbols": 100, "bar_symbols": 20, "periods": ["1m", "5m"],
                                      "depth_max": 5},
                  "history": {k: history.get(k) for k in ("enabled", "installed", "initialized", "version")},
                  "reference_quote": market.data.config.get("selection", {}).get("quote", []),
                  "calendar_verified": market.intraday.sessions(market.intraday.clock())[1]}
        if market.watches is not None:
            result["watch_limits"] = {"per_agent": market.watches.per_agent, "capacity": market.watches.capacity}
        if market.collector is not None:
            result["watch_load"] = market.collector.status()["demand"]
        return result

    def market_snapshot(self, securities: list[str], depth: int = 1, max_age_seconds: int = 10):
        """Current order book per security, no older than max_age_seconds; stale books come back empty with the
        last observation and reasons."""
        market = self._market()
        return market.intraday.snapshot(market.resolve(securities), depth=depth, max_age_seconds=max_age_seconds)

    def intraday_bars(self, securities: list[str], period: Literal["1m", "5m"] = "1m", session_date: str | None = None,
                      last: int | None = None, start: str | None = None, end: str | None = None,
                      include_forming: bool = False):
        """Closed unadjusted minute bars of one session (default today, last 5); start/end are HH:MM bar starts.
        Coverage lists missing minutes; nothing is filled with earlier prices."""
        market = self._market()
        return market.intraday.bars(market.resolve(securities), session_date=session_date, period=period, last=last,
                                    start=start, end=end, include_forming=include_forming)

    def history_bars(self, securities: list[str] | None = None, start: str | None = None, end: str | None = None,
                     period: Literal["1d", "1w", "1mo", "1q", "1m", "5m", "15m", "30m", "60m"] = "1d",
                     adjustment: Literal["none", "qfq", "hfq"] = "none", page_size: int = 5000,
                     cursor: str | None = None):
        """Published history for whole trading days (YYYY-MM-DD, inclusive) with snapshot, coverage and gaps.
        Large results come in pages of one history snapshot: repeat with next_cursor (alone) until it is null;
        snapshot_changed means the history was republished, so query again."""
        market = self._market()
        require(market.history is not None, "the history component is not installed on this service",
                "history_backend_unavailable")
        if cursor is not None:
            state = self._open_cursor(cursor)
        else:
            require(bool(securities) and bool(start) and bool(end), "give securities, start and end, or a cursor")
            require(1 <= page_size <= 10000, "page_size is 1-10000")
            query = dict(symbols=market.resolve(securities), start=start, end=end, period=period,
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
        page = market.history.bars([security], first, last, query["period"], query["adjustment"])
        if state["snapshot"] is not None and page["snapshot"] != state["snapshot"]:
            raise LedgerError("snapshot_changed", "history was republished while paging; query again")
        following = None
        if last < query["end"]:
            following = {**state, "snapshot": page["snapshot"],
                         "from": (date.fromisoformat(last) + timedelta(days=1)).isoformat()}
        elif state["symbol"] + 1 < len(query["symbols"]):
            following = {**state, "snapshot": page["snapshot"], "symbol": state["symbol"] + 1, "from": query["start"]}
        return {**page, "page": {"security": security, "start": first, "end": last,
                                 "securities": query["symbols"], "index": state["symbol"]},
                "next_cursor": self._seal_cursor(following) if following else None}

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
        """Valuation price per security; may degrade to an older price or the last close, always labelled."""
        market = self._market()
        return market.data.quotes(market.resolve(securities), offline=offline)

    def market_calendar(self, market: Literal["SH", "SZ"] = "SH", start: str | None = None, end: str | None = None):
        """Trading days (YYYY-MM-DD, inclusive bounds) from the configured calendar source."""
        days = self._market().data.calendar(market)
        return [d for d in days if (start is None or d >= start) and (end is None or d <= end)]

    def market_close(self, securities: list[str], session_date: str):
        """Official unadjusted close of each security for one completed session, with its source."""
        market = self._market()
        from strathive.data.history.bars import day
        day(session_date)
        return market.data.close_prices(market.resolve(securities), session_date)

    def market_watch_set(self, watch_id: str, items: list[dict], request_id: str, expires_at: str | None = None,
                         expected_revision: int | None = None, run_id: int | None = None):
        """Create, replace or (with items=[]) release one of your watch lists. items: [{security, kinds:
        ["snapshot", "1m"]}]. Defaults to expiring at today's close; pass expected_revision to replace."""
        market = self._market()
        require(market.watches is not None, "watches are not enabled on this service", "source_unavailable")
        if run_id is not None:
            with self.app.store.transaction() as tx:
                self.principal.run(tx, run_id)
        require(isinstance(items, list), "items must be a list")
        resolved = []
        for item in items:
            require(isinstance(item, dict) and "security" in item, "each item needs a security")
            resolved.append({"symbol": market.resolve([item["security"]])[0], "kinds": item.get("kinds")})
        now = market.intraday.clock()
        if expires_at is None and (close := market.intraday.next_close(now)) is not None:
            expires_at = close.isoformat()
        return market.watches.set(self.principal.name, watch_id, resolved, request_id=request_id,
                                  now=now, expires_at=expires_at,
                                  expected_revision=expected_revision, run_id=run_id)

    def market_watch_status(self, watch_id: str | None = None):
        """Your live watch lists with first-frame time and minute coverage per item."""
        market = self._market()
        require(market.watches is not None, "watches are not enabled on this service", "source_unavailable")
        now = market.intraday.clock()
        found = [readiness(market.intraday, w, now) for w in market.watches.watches(self.principal.name, now, watch_id)]
        if watch_id is not None and not found:
            raise LedgerError("not_found", f"no live watch {watch_id}")
        return found
