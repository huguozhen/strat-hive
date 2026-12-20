"""Investment application's L0 port. The local provider and loopback adapter share valuation policy."""
from datetime import date, datetime, timedelta
import json
import time
from typing import Protocol

import httpx

from strathive import settings
from strathive.core.rules import LedgerError, SHANGHAI, require
from strathive.data.models import Price, utcnow


class MarketData(Protocol):
    def boundary_date(self, effective_at: str) -> str: ...
    def capabilities(self) -> dict: ...
    def clock(self) -> datetime: ...
    def references(self) -> list: ...
    def instruments(self, query: str) -> dict: ...
    def calendar(self, market: str) -> list[str]: ...
    def quotes(self, symbols, refresh=False, offline=False) -> dict: ...
    def close_prices(self, symbols, session_date: str) -> dict: ...
    def recent_prices(self, symbols, at: str) -> dict: ...


def boundary_date(data, effective_at):
    at = datetime.fromisoformat(effective_at).astimezone(SHANGHAI)
    dates = data.calendar("SH")
    day = at.date().isoformat()
    require(bool(dates) and dates[0] <= day <= dates[-1], "交易日历未覆盖生效日期。", "source_unavailable")
    if day in dates:
        require(not ("09:15" <= at.strftime("%H:%M") < "15:00"), "期初和持仓交接须在盘前或盘后生效。")
    before = day if at.hour >= 15 or day not in dates else (at.date() - timedelta(days=1)).isoformat()
    available = [value for value in dates if value <= before]
    require(bool(available), "交易日历未覆盖生效日期。", "source_unavailable")
    return available[-1]


def eligible_tick(price, instant):
    if price.kind != 'last' or not price.as_of:
        return False
    observed = datetime.fromisoformat(price.as_of)
    return (price.session_date == instant.astimezone(SHANGHAI).date().isoformat()
            == observed.astimezone(SHANGHAI).date().isoformat()
            and 0 <= (instant - observed).total_seconds() <= 300)


def configured(catalog=None):
    path = settings.config_dir() / 'data-link.json'
    try:
        link = json.loads(path.read_text())
    except FileNotFoundError:
        from strathive.data.service import Data
        return Data(catalog=catalog)
    return Loopback(link['port'], link['token'])


class Loopback:
    clock = staticmethod(utcnow)
    boundary_date = boundary_date

    def __init__(self, port, token, *, transport=None):
        self.http = httpx.Client(base_url=f'http://127.0.0.1:{int(port)}',
                                 headers={'Authorization': 'Bearer ' + token}, trust_env=False,
                                 transport=transport, timeout=httpx.Timeout(25, connect=1, pool=2))
        self._directory = (0, [])

    def request(self, route, timeout=25, **arguments):
        try:
            response = self.http.post(route, json=arguments, timeout=httpx.Timeout(timeout, connect=1, pool=2))
            body = response.json()
            if isinstance(body, dict) and 'error' in body:
                raise LedgerError(body['error']['code'], body['error']['message'])
            response.raise_for_status()
            if body['version'] == 1:
                return body['result']
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            pass
        raise LedgerError('source_unavailable', 'Data 服务暂时不可用或协议不兼容。')

    def capabilities(self):
        return self.request('/spi/v1/capabilities', timeout=2)

    def status(self):
        return self.request('/admin/status')

    def instruments(self, query):
        return self.request('/spi/v1/instruments', query=query)

    def references(self):
        # Only use this snapshot for ledger writes. An outage must not block existing instruments.
        expiry, rows = self._directory
        if expiry <= time.monotonic():
            try:
                rows = self.request('/spi/v1/references', timeout=3)
                require(isinstance(rows, list) and all(isinstance(r, dict) and
                        {'symbol','name','full_name','kind','market','code','active'} <= r.keys() for r in rows),
                        '目录无效', 'source_unavailable')
            except LedgerError:
                return []
            self._directory = (time.monotonic()+60, rows)
        return rows

    def calendar(self, market):
        days = self.request('/spi/v1/calendar', market=market)
        try:
            if days and days == sorted({date.fromisoformat(day).isoformat() for day in days}):
                return days
        except (ValueError, TypeError):
            pass
        raise LedgerError('source_unavailable', '交易日历无效。')

    def _batch(self, operation, symbols, **options):
        symbols = sorted(set(symbols))
        prices, errors, issues = {}, {}, {}
        if symbols:
            try:
                result = self.request('/spi/v1/'+operation, symbols=symbols, **options)
                rows = result['prices']
                errors, issues = result.get('errors', {}), result.get('errors_by_symbol', {})
                if not all(isinstance(d, dict) for d in (rows, errors, issues)):
                    raise TypeError
            except (LedgerError, TypeError, KeyError, AttributeError) as exc:
                errors, issues, rows = {'data': getattr(exc, 'code', 'invalid_market_data')}, {}, {}
            now = self.clock()
            for symbol in symbols:
                if symbol not in rows:
                    continue
                try:
                    row = rows[symbol]
                    p = Price(**{k: row[k] for k in Price.__dataclass_fields__})
                    if (p.symbol != symbol or not p.provider or not isinstance(p.price, str)
                            or date.fromisoformat(p.session_date) > now.astimezone(SHANGHAI).date()
                            or datetime.fromisoformat(p.retrieved_at) > now
                            or (p.as_of and datetime.fromisoformat(p.as_of).astimezone(SHANGHAI).date().isoformat() != p.session_date)):
                        raise ValueError
                    if operation == 'close_prices' and (p.kind != 'close' or p.session_date != options['session_date']):
                        raise ValueError
                    if operation == 'recent_prices' and not eligible_tick(p, datetime.fromisoformat(options['at'])):
                        raise ValueError
                    if operation == 'quotes':
                        state = row['freshness']
                        if state not in ('current','stale','unknown'):
                            raise ValueError
                        if state == 'current' and not eligible_tick(p, now):
                            row = {**row, 'freshness': 'stale', 'degraded': True}
                    prices[symbol] = row
                except (KeyError, ValueError, TypeError, OverflowError):
                    issues[symbol] = [{'symbol': symbol, 'code': 'invalid_market_data'}]
        return dict(prices=prices, missing=sorted(set(symbols)-prices.keys()), errors=errors, errors_by_symbol=issues)

    def quotes(self, symbols, refresh=False, offline=False):
        require(not (refresh and offline), '--refresh 与 --offline 不能同时使用。')
        return self._batch('quotes', symbols, refresh=refresh, offline=offline)

    def close_prices(self, symbols, session_date):
        return self._batch('close_prices', symbols, session_date=session_date)

    def recent_prices(self, symbols, at):
        return self._batch('recent_prices', symbols, at=at)
