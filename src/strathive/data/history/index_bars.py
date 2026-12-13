"""Index daily levels in the history library.

Coverage is every index tracked by a listed ETF in the latest exchange fund directory, plus the realtime
majors. Exchange-disseminated indices (SH.000xxx, SZ.399xxx) come from BaoStock; indices only their publisher
disseminates come from the publisher: CSI.xxxxxx from China Securities Index, CNI.xxxxxx from CNI. Hang Seng
and other foreign publishers stay uncovered. Levels are index points and never adjusted. Publishers' older
rows can carry a close only: those rows keep open/high/low empty and say close_only, nothing is filled in."""
from datetime import timedelta
import json
import os
from decimal import Decimal, localcontext
import time

from strathive.core.rules import SHANGHAI, LedgerError, require
from strathive.data.indices import MAJOR, index_symbol
from .bars import day, number, period_bounds, symbol, vendor_symbol

DATASET = 'index_bars'
GAPS = 'index-gaps.json'   # {symbol: {session: misses}} for sessions a source skipped
RETRIES = 3
FIRST = '2016-01-01'
SOURCES = {'SH': 'baostock_index', 'SZ': 'baostock_index', 'CSI': 'csindex', 'CNI': 'cnindex'}
CSI_URL = 'https://www.csindex.com.cn/csindex-home/perf/index-perf'
CNI_URL = 'https://hq.cnindex.com.cn/market/market/getIndexDailyDataWithDataFormat'
HUNDRED_MILLION = Decimal(100_000_000)


def directory(backend):
    """{symbol: {name, tracking_etfs}} plus tracking codes no source covers."""
    found = {s: {'name': n, 'tracking_etfs': []} for s, n in MAJOR.items()}
    uncovered = {}
    try:
        profiles = backend.lake.load('etf_profiles')
    except Exception as exc:  # no directory before the first reference refresh
        if 'does not exist' not in str(exc):
            raise
        profiles = None
    if profiles is not None and not profiles.is_empty():
        latest = profiles.sort('as_of_date').group_by('symbol').last()
        for row in latest.iter_rows(named=True):
            code = row.get('tracking_index_code')
            if not code:
                continue
            target, etf = index_symbol(code), symbol(row['symbol'])
            if target is None:
                uncovered.setdefault(str(code), {'name': row.get('tracking_index_name'), 'tracking_etfs': []})['tracking_etfs'].append(etf)
                continue
            entry = found.setdefault(target, {'name': row.get('tracking_index_name'), 'tracking_etfs': []})
            entry['name'] = entry['name'] or row.get('tracking_index_name')
            entry['tracking_etfs'].append(etf)
    for entry in (*found.values(), *uncovered.values()):
        entry['tracking_etfs'].sort()
    return found, uncovered


def stored(backend):
    """{symbol: (first, last, last_source)} of stored index levels."""
    try:
        frame = backend.lake.load(DATASET, columns=('symbol', 'trade_date', 'source'))
    except Exception as exc:  # no table before the first index write
        if 'does not exist' not in str(exc):
            raise
        return {}
    if frame.is_empty():
        return {}
    pl = backend.pl
    spans = frame.sort('trade_date').group_by('symbol').agg(
        first=pl.col('trade_date').min(), last=pl.col('trade_date').max(), source=pl.col('source').last())
    return {symbol(r['symbol']): (str(r['first']), str(r['last']), r['source']) for r in spans.iter_rows(named=True)}


def listing(backend):
    found, uncovered = directory(backend)
    spans = stored(backend)
    gaps = Lake(backend).gaps()
    rows = [{'symbol': s, 'name': e['name'], 'tracking_etfs': e['tracking_etfs'], 'source': SOURCES[s.split('.')[0]],
             'first_date': spans.get(s, (None, None, None))[0], 'last_date': spans.get(s, (None, None, None))[1],
             'pending_gaps': sorted(d for d, a in gaps.get(s, {}).items() if a < RETRIES),
             'final_gaps': sorted(d for d, a in gaps.get(s, {}).items() if a >= RETRIES)}
            for s, e in sorted(found.items())]
    return {'indices': rows,
            'uncovered': [{'code': c, **e, 'reason': 'no_supported_publisher'} for c, e in sorted(uncovered.items())]}


def level(value):
    if value is None or value == '':
        return None
    result = number(value)
    require(result > 0, '指数点位须为正。', 'invalid_history_data')
    return str(result)


def record(security, session, prices, volume, amount, unit, source, now):
    """One checked row. Either a full OHLC bar or a close-only level; never a partial bar."""
    open_, high, low, close = (level(prices.get(k)) for k in ('open', 'high', 'low', 'close'))
    require(close is not None, '指数收盘点位缺失。', 'invalid_history_data')
    if None in (open_, high, low):
        open_ = high = low = None
    else:
        values = [number(v) for v in (open_, high, low, close)]
        require(values[2] <= min(values[0], values[3]) <= max(values[0], values[3]) <= values[1],
                '指数 OHLC 区间无效。', 'invalid_history_data')
    if volume is not None:
        volume = number(volume)
        require(volume >= 0 and volume == int(volume), '指数成交量无效。', 'invalid_history_data')
        volume = int(volume)
    if amount is not None:
        require(number(amount) >= 0, '指数成交额无效。', 'invalid_history_data')
        amount = str(number(amount))
    return {'symbol': vendor_symbol(security), 'trade_date': day(session), 'open': open_, 'high': high, 'low': low,
            'close': close, 'pre_close': None, 'volume': volume, 'amount': amount, 'volume_unit': unit,
            'frequency': '1d', 'source': source, 'data_version': 'v1', 'fetched_at': now}


def from_baostock(security, first, end, now):
    from .daily_sources import baostock
    market, code = security.split('.')
    result = []
    for raw in baostock('index', first, security=f'{market.lower()}.{code}', end=end):
        require(symbol(raw['code']) == security, 'BaoStock 指数行情证券不符。', 'invalid_history_data')
        if not raw.get('close'):
            continue
        row = record(security, raw['date'], raw, raw.get('volume') or None, raw.get('amount') or None,
                     'source_native', SOURCES[market], now)
        row['pre_close'] = level(raw.get('preclose'))
        result.append(row)
    return result


def from_csindex(client, security, first, end, now):
    code = security.split('.')[1]
    response = client.get(CSI_URL, params={'indexCode': code, 'startDate': first.replace('-', ''),
                                           'endDate': end.replace('-', '')})
    response.raise_for_status()
    payload = response.json()
    require(str(payload.get('code')) == '200', '中证指数行情请求失败。', 'history_source_failed')
    result = []
    for raw in payload.get('data') or ():
        require(raw.get('indexCode') == code, '中证指数行情代码不符。', 'invalid_history_data')
        session = f"{raw['tradeDate'][:4]}-{raw['tradeDate'][4:6]}-{raw['tradeDate'][6:]}"
        value = raw.get('tradingValue')
        # Turnover is published in units of 100 million yuan, rounded to 0.01.
        amount = None if value is None else number(value) * HUNDRED_MILLION
        result.append(record(security, session, raw, raw.get('tradingVol'), amount, 'shares', 'csindex', now))
    return result


def from_cnindex(client, security, first, end, now):
    code = security.split('.')[1]
    response = client.get(CNI_URL, params={'indexCode': code, 'startDate': first, 'endDate': end, 'frequency': 'day'})
    response.raise_for_status()
    payload = response.json()
    require(str(payload.get('code')) == '200', '国证指数行情请求失败。', 'history_source_failed')
    data = payload.get('data') or {}
    require(data.get('indexCode') in (None, code), '国证指数行情代码不符。', 'invalid_history_data')
    names = data.get('item') or []
    require({'timestamp', 'current', 'open', 'high', 'low', 'amount'} <= set(names), '国证指数行情字段变化。',
            'invalid_history_data')
    result = []
    for values in data.get('data') or ():
        raw = dict(zip(names, values))
        prices = {'open': raw['open'], 'high': raw['high'], 'low': raw['low'], 'close': raw['current']}
        amount = None if raw['amount'] is None else number(raw['amount']) * HUNDRED_MILLION
        # CNI's volume unit is not stated; keep turnover only.
        result.append(record(security, raw['timestamp'], prices, None, amount, 'unavailable', 'cnindex', now))
    return result


def source_order(security, last_source):
    """Sources to try in order. The one that served this index before goes first on every run: BaoStock lacks
    some exchange-coded indices (e.g. CSI-run 399xxx) that only their publisher has."""
    market = security.split('.')[0]
    if market not in ('SH', 'SZ'):
        return [SOURCES[market]]
    order = ['baostock_index', 'csindex', 'cnindex']
    if last_source in order:
        order.remove(last_source)
        order.insert(0, last_source)
    return order


def fetch_levels(security, first, end, expected, order, fetchers, now):
    """Rows of the first source with any rows on the expected sessions, and the errors met on the way."""
    import httpx
    sessions, errors = set(expected), []
    for source in order:
        try:
            found = fetchers[source](security, first, end, now)
        except LedgerError as exc:
            errors.append(exc.code)
            if exc.code in ('history_source_limited', 'history_source_busy'):
                break
            continue
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            errors.append('history_source_failed')
            continue
        found = [r for r in found if r['trade_date'].isoformat() in sessions]
        if found:
            return found, errors
    return [], errors


class Lake:
    """The history library as index sync needs it; tests substitute an in-memory one."""
    def __init__(self, backend):
        self.backend = backend

    def directory(self):
        return directory(self.backend)

    def spans(self):
        return stored(self.backend)

    def sessions(self, first, end):
        return self.backend.sessions(first, end)

    def dates(self, security, first, end):
        try:
            frame = self.backend.lake.load(DATASET, where=self.backend.pl.col('symbol') == vendor_symbol(security),
                                           start=day(first), end=day(end))
        except Exception as exc:  # no table before the first index write
            if 'does not exist' not in str(exc):
                raise
            return set()
        return {str(d) for d in frame['trade_date']}

    def write(self, security, rows, message):
        pl = self.backend.pl
        self.backend.put(DATASET, pl.DataFrame(rows, schema=schema(pl), orient='row'), message=message)

    def gaps(self):
        try:
            return json.loads((self.backend.root / GAPS).read_text(encoding='utf-8'))
        except (FileNotFoundError, ValueError):
            return {}

    def save_gaps(self, gaps):
        path = self.backend.root / GAPS
        temporary = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
        temporary.write_text(json.dumps(gaps, sort_keys=True), encoding='utf-8')
        os.replace(temporary, path)


def sync(backend, request, now):
    """Append missing index levels through the last completed session; resumable by design."""
    import httpx
    import ssl
    from .sync import writer

    with writer(backend.root, wait=request.get('scheduled', False)), \
            httpx.Client(verify=ssl.create_default_context(), timeout=30, headers={'User-Agent': 'Mozilla/5.0'}) as client:
        fetchers = {'baostock_index': from_baostock,
                    'csindex': lambda *a: (from_csindex(client, *a), time.sleep(0.3))[0],
                    'cnindex': lambda *a: (from_cnindex(client, *a), time.sleep(0.3))[0]}
        return run(Lake(backend), request, now, fetchers)


def run(store, request, now, fetchers):
    """Fetch from the earliest pending gap or the day after the last stored one, whichever is earlier.

    A session missing while the source answered for the range is pending: it is fetched again on later runs
    until it arrives or has been missed RETRIES times, after which it is final (it stays a gap in queries and
    no longer blocks completion). A source failure is not evidence and does not count as an attempt."""
    found, uncovered = store.directory()
    targets = sorted({symbol(s) for s in request.get('symbols') or found})
    local = now.astimezone(SHANGHAI)
    end = local.date() - timedelta(days=0 if local.strftime('%H:%M') >= '15:30' else 1)
    recent = store.sessions((end - timedelta(days=30)).isoformat(), end.isoformat())
    require(bool(recent), '日历无法确定已完成交易日。', 'history_calendar_gap')
    end = recent[-1]
    spans = store.spans()
    gaps = store.gaps()
    start_default = request.get('start') or FIRST
    written, current, failed, incomplete, finalized = [], [], {}, {}, {}
    try:
        for security in targets:
            pending = gaps.get(security, {})
            open_gaps = sorted(d for d, attempts in pending.items() if attempts < RETRIES)
            resume = (day(spans[security][1]) + timedelta(days=1)).isoformat() if security in spans else start_default
            first = min([resume, *open_gaps])
            expected = store.sessions(first, end) if first <= end else []
            if not expected:
                current.append(security)
                continue
            rows, errors = fetch_levels(security, first, end, expected,
                                        source_order(security, spans.get(security, (None,) * 3)[2]), fetchers, now)
            if not rows:
                failed[security] = errors[-1] if errors else 'history_source_empty'
                if {'history_source_limited', 'history_source_busy'} & set(errors):
                    break
                continue
            store.write(security, rows, f'index_bars {security} {first}..{end}')
            have = store.dates(security, first, end) | {r['trade_date'].isoformat() for r in rows}
            begin = first if security in spans else min(r['trade_date'].isoformat() for r in rows)
            missing = [d for d in expected if d >= begin and d not in have]
            kept = {d: a for d, a in pending.items() if a >= RETRIES}  # final gaps stay on record
            for d in missing:
                attempts = pending.get(d, 0) + 1
                kept[d] = attempts
                if attempts == RETRIES:
                    finalized.setdefault(security, []).append(d)
            gaps[security] = kept
            if not kept:
                gaps.pop(security, None)
            still_open = [d for d in missing if kept[d] < RETRIES]
            if still_open:
                incomplete[security] = still_open
            written.append({'symbol': security, 'start': first, 'end': end, 'rows': len(rows),
                            'source': rows[0]['source'],
                            'filled_gaps': sorted(d for d in open_gaps if d in have)})
    finally:
        store.save_gaps(gaps)
    return {'end': end, 'targets': len(targets), 'written': written, 'current': len(current), 'failed': failed,
            'incomplete': incomplete, 'final_gaps': finalized,
            'complete': not failed and not incomplete and len(written) + len(current) == len(targets),
            'uncovered': sorted(uncovered)}


def schema(pl):
    text = pl.String
    return {'symbol': text, 'trade_date': pl.Date, 'open': text, 'high': text, 'low': text, 'close': text,
            'pre_close': text, 'volume': pl.Int64, 'amount': text, 'volume_unit': text, 'frequency': text, 'source': text,
            'data_version': text, 'fetched_at': pl.Datetime(time_zone='UTC')}


def view(row, revision):
    session = str(row['trade_date'])
    close_only = row['open'] is None
    return {'symbol': symbol(row['symbol']), 'session_date': session, 'period': '1d', 'adjustment': 'none',
            'currency': 'CNY', 'amount_unit': 'CNY', 'unit': 'index_points', 'volume_unit': row['volume_unit'],
            'source': row['source'], 'retrieved_at': str(row['fetched_at']), 'data_version': row['data_version'],
            'revision': revision, **{k: row[k] for k in ('open', 'high', 'low', 'close', 'amount')},
            'pre_close': row.get('pre_close'),
            'volume': row['volume'],
            'close_only': close_only, 'interval_start': session, 'interval_end': session, 'complete': True}


def query(reader, security, start, end):
    """Stored index levels as daily rows (never adjusted)."""
    rows = reader.one(DATASET, security, start, end).sort('trade_date').to_dicts()
    return [view(r, reader.snapshot) for r in rows]


def aggregate(rows, period, sessions):
    """Calendar periods from daily levels; a period with any close-only day is close-only as a whole."""
    if period == '1d':
        return rows
    groups = {}
    for row in rows:
        first, last = period_bounds(row['session_date'], period)
        groups.setdefault((first.isoformat(), last.isoformat()), []).append(row)
    result = []
    with localcontext() as context:
        context.prec = 50
        for (first, last), values in sorted(groups.items()):
            close_only = any(r['close_only'] for r in values)
            expected = {d for d in sessions if first <= d <= last}
            volumes = [r['volume'] for r in values]
            amounts = [r['amount'] for r in values]
            result.append({**values[0], 'interval_start': first, 'interval_end': last, 'period': period,
                           'open': None if close_only else values[0]['open'], 'close': values[-1]['close'],
                           'high': None if close_only else str(max(number(r['high']) for r in values)),
                           'low': None if close_only else str(min(number(r['low']) for r in values)),
                           'volume': None if None in volumes else sum(volumes),
                           'amount': None if None in amounts else str(sum((number(a) for a in amounts), Decimal(0))),
                           'close_only': close_only, 'source': sorted({r['source'] for r in values}),
                           'retrieved_at': max(r['retrieved_at'] for r in values), 'base_count': len(values),
                           'expected_count': len(expected),
                           'complete': expected <= {r['session_date'] for r in values}})
    return result
