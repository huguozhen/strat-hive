"""Capability routing, bounded price cache and explicit degradation."""
from datetime import datetime, time, timedelta
import json
from pathlib import Path

from strathive import settings
from strathive.adapters.catalog import Catalog
from strathive.core.rules import SHANGHAI, LedgerError, require
from .cache import PriceCache
from .models import Price, utcnow
from .providers.galaxy import Galaxy
from .history.provider import History


def configuration(values):
    if "providers" in values:
        return values
    source = values.get("source")
    return {**values, "schema_version": 2,
            "providers": {source: {"connection": values.get("connection", {})}} if source else {},
            "selection": {"reference": [source] if source else [], "quote": [], "close": [], "calendar": []}}


class Data:
    def __init__(self, config=None, providers=None, cache=None, clock=utcnow, catalog=None):
        self.config = configuration(settings.settings() if config is None else config)
        self.clock = clock
        self.catalog = catalog or Catalog(settings.catalog_path())
        self.cache = cache or PriceCache(settings.market_path())
        self.providers = providers if providers is not None else {
            name: Galaxy(value.get("connection", {}))
            for name, value in self.config.get("providers", {}).items() if name == "galaxy"
        }
        if providers is None and "history" in self.config and self.config["history"].get("enabled", True):
            self.providers["cnequity"] = History(self.config["history"])

    def status(self):
        return {"selection": self.config.get("selection", {}),
                "providers": list(self.providers), "cache": str(self.cache.path), "history": History().status(),
                "catalog": self.catalog_coverage()}

    def catalog_coverage(self):
        from collections import Counter
        from .indices import board
        counts = Counter(board(row['symbol'], row['kind']) for row in self.catalog.find(active=True))
        sources = self.config.get('selection', {}).get('reference', [])
        syncs = [self.catalog.status(source) for source in sources]
        for status in syncs:
            status['status'] = 'failed' if status['error'] else 'ok' if status['succeeded_at'] else 'never_synced'
        return {'boards': {b: {'count': counts[b], 'covered': bool(counts[b])}
                           for b in ('main', 'chinext', 'star')},
                'sync': syncs,
                'note': '目录覆盖不代表行情或交易权限；缺少某板块不能据此判定账号未授权。'}

    def instruments(self, query):
        from strathive.core.ledger import resolve
        return resolve(self.catalog.find, query)

    def _sources(self, capability):
        return [(name, self.providers[name]) for name in self.config.get("selection", {}).get(capability, [])
                if name in self.providers]

    def calendar(self, market):
        return self.calendar_range(market)[1]

    def calendar_range(self, market, start=None, end=None, *, latest=False):
        """Only infer closures inside a single source's observed trading dates."""
        best = None
        for name, provider in self._sources("calendar"):
            try:
                dates = sorted({str(value) for value in provider.calendar(market)})
                if not dates or (start and not dates[0] <= start <= dates[-1]) or (
                        end and not dates[0] <= end <= dates[-1]):
                    continue
                if not latest or end:
                    return name, dates
                if best is None or dates[-1] > best[1][-1]:
                    best = name, dates
            except (LedgerError, ValueError, TypeError, AttributeError):
                continue
        if best:
            return best
        raise LedgerError("source_unavailable", "交易日历未覆盖查询日期或不可用，不能判定休市。")

    def boundary_date(self, effective_at):
        at = datetime.fromisoformat(effective_at).astimezone(SHANGHAI)
        dates = self.calendar("SH")
        day = at.date().isoformat()
        if day in dates:
            require(not ("09:15" <= at.strftime("%H:%M") < "15:00"),
                    "期初和持仓交接须在盘前或盘后生效。")
        before = day if at.hour >= 15 or day not in dates else (at.date() - timedelta(days=1)).isoformat()
        available = [value for value in dates if value <= before]
        require(bool(available) and day <= dates[-1], "交易日历未覆盖生效日期。", "source_unavailable")
        return available[-1]

    def _fetch(self, capability, symbols, session_date=None):
        found, errors, issues = {}, {}, {}
        for name, provider in self._sources(capability):
            pending = sorted(set(symbols) - found.keys())
            if not pending:
                break
            try:
                method = provider.quotes if capability == "quote" else provider.close_prices
                rows = method(pending) if capability == "quote" else method(pending, session_date)
                for error in getattr(rows, 'errors', []):
                    issues.setdefault(error['symbol'], []).append(error)
                for row in rows:
                    try:
                        price = Price(**row)
                        if price.symbol not in pending or price.provider != name:
                            raise ValueError("unexpected source or symbol")
                        if price.kind != ("last" if capability == "quote" else "close"):
                            raise ValueError("wrong price kind")
                        if price.session_date > self.clock().astimezone(SHANGHAI).date().isoformat():
                            raise ValueError("future session")
                        if session_date and price.session_date != session_date:
                            raise ValueError("wrong session")
                        if name != "cnequity":
                            self.cache.put(price)
                        if capability == "quote" and price.as_of and (self.clock() - datetime.fromisoformat(price.as_of)).total_seconds() > 300:
                            continue
                        found[price.symbol] = price
                    except (ValueError, TypeError, KeyError):
                        continue
            except (LedgerError, ValueError, TypeError, AttributeError) as exc:
                errors[name] = exc.code if isinstance(exc, LedgerError) else "unsupported_capability" if isinstance(exc, AttributeError) else "invalid_market_data"
        return found, errors, issues

    def close_prices(self, symbols, session_date):
        symbols = sorted(set(symbols))
        prices = {}
        for symbol in symbols:
            candidates = [p for p in self.cache.find(symbol, "close") if p.session_date == session_date]
            if candidates:
                prices[symbol] = max(candidates, key=lambda p: p.retrieved_at)
        fetched, errors, issues = self._fetch("close", set(symbols) - prices.keys(), session_date)
        prices.update(fetched)
        return {"prices": {s: p.to_dict() for s, p in prices.items()}, "errors": errors,
                "missing": sorted(set(symbols) - prices.keys()), 'errors_by_symbol': issues}

    def _close_snapshot(self, symbols, now):
        config = self.config.get('history')
        local = now.astimezone(SHANGHAI)
        if not config or not config.get('enabled', True) or local.time() < time(15, 30):
            return {}
        root = Path(config.get('root') or settings.data_dir() / 'history').expanduser()
        try:
            data = json.loads((root / 'latest-close-snapshot.json').read_text(encoding='utf-8'))
            session = local.date().isoformat()
            if data['session_date'] != session:
                return {}
        except (OSError, KeyError, ValueError, TypeError):
            return {}
        prices = {}
        for row in data.get('rows', ()):
            try:
                if row['symbol'] not in symbols or row['session_date'] != session or row['quote_stage'] != 'closed':
                    continue
                at = datetime.fromisoformat(row['as_of']).astimezone(SHANGHAI)
                if at.date() != local.date() or at.time() < time(15) or at > local:
                    continue
                price = Price(row['symbol'], row['close'], 'close', 'sina_snapshot',
                              row['as_of'], session, row['retrieved_at'])
                prices[price.symbol] = price
            except (KeyError, TypeError, ValueError):
                continue
        return prices

    def quotes(self, symbols, refresh=False, offline=False):
        require(not (refresh and offline), "--refresh 与 --offline 不能同时使用。")
        symbols = sorted(set(symbols))
        now = self.clock()
        prices, errors, issues = {}, {}, {}
        for symbol in symbols:
            candidates = self.cache.find(symbol, "last")
            if candidates:
                p = max(candidates, key=lambda p: p.as_of or p.session_date)
                if not refresh and (now - datetime.fromisoformat(p.retrieved_at)).total_seconds() <= 60:
                    prices[symbol] = p
        # A saved closing observation is immediately usable after the close.
        snapshots = self._close_snapshot(set(symbols), now)
        if not offline:
            pending = set(symbols) - prices.keys()
            fetched, errors, issues = self._fetch("quote", pending if refresh else pending - snapshots.keys())
            prices.update(fetched)
        for security, snapshot in snapshots.items():
            previous = prices.get(security)
            if previous is None or not previous.as_of or datetime.fromisoformat(previous.as_of) <= datetime.fromisoformat(snapshot.as_of):
                prices[security] = snapshot
        close_fallback = {}
        missing = {s for s in symbols if s not in prices and not self.cache.find(s, "last")}
        # Explicitly fetch the most recent completed close only if no snapshot is available.
        if missing and not offline:
            try:
                target = self.boundary_date(now.isoformat())
            except LedgerError:
                target = None
                try:
                    dates = self.calendar("SH")
                    target = max(d for d in dates if d < now.astimezone(SHANGHAI).date().isoformat())
                except (LedgerError, ValueError):
                    pass
            if target:
                closing = self.close_prices(missing, target)
                close_fallback = closing['prices']
                for symbol, failures in closing['errors_by_symbol'].items():
                    issues.setdefault(symbol, []).extend(failures)
        # Queries can return a snapshot newer than the clock read before the
        # request. Judge its age at response time, not before fetching it.
        now = self.clock()
        result = {}
        for symbol in symbols:
            p = prices.get(symbol)
            if p is None:
                candidates = self.cache.find(symbol, "last") or self.cache.find(symbol, "close")
                if candidates:
                    p = max(candidates, key=lambda p: p.as_of or p.session_date)
            if p is None and symbol in close_fallback:
                p = Price(**close_fallback[symbol])
            if p is None:
                continue
            age = (now - datetime.fromisoformat(p.as_of)).total_seconds() if p.as_of else None
            freshness = "unknown" if age is None else "current" if p.kind == "last" and 0 <= age <= 300 else "stale"
            result[symbol] = {**p.to_dict(), "freshness": freshness,
                              "degraded": freshness != "current", "errors": errors,
                              "age_seconds": max(0, int(age)) if age is not None else None,
                              "stale_days": max(0, (now.astimezone(SHANGHAI).date() -
                                                    datetime.fromisoformat(p.session_date).date()).days)}
            if p.provider == 'sina_snapshot':
                result[symbol]['quote_stage'] = 'closed'
        return {"prices": result, "missing": sorted(set(symbols) - result.keys()), "errors": errors,
                'errors_by_symbol': issues}
