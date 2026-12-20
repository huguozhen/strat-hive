"""Read unadjusted K lines through the local owner only. No SDK or credentials in history."""
from datetime import datetime, timedelta

from strathive.core.rules import SHANGHAI, LedgerError, require
from strathive.data.indices import MAJOR, is_index
from strathive.sources.gateway import rpc
from .bars import day, minute_ends, normalize, number, symbol, vendor_symbol
from .daily_sources import VALUE_FIELDS


def query(route, securities, start, end, period='1d'):
    require(route, '银河历史补查需要运行中的共享会话网关。', 'source_unavailable')
    codes = [vendor_symbol(s) for s in securities]
    rows = rpc(*route, 'history_kline', 25, dict(codes=codes, start=start, end=end, period=period))
    if getattr(rows, 'errors', None):
        raise LedgerError(rows.errors[0]['code'], '银河查询异常，保留原缺口。')
    seen = set()
    for row in rows:
        at = datetime.fromisoformat(row['kline_time'])
        local = at if at.tzinfo is None else at.astimezone(SHANGHAI)
        key = (row['code'], local.date() if period == '1d' else local)
        require(key not in seen and row['code'] in codes and start <= str(local.date()) <= end,
                '银河返回重复数据或超出指定范围。', 'invalid_history_data')
        seen.add(key)
        row['session'] = str(local.date())
    return rows


def daily(raw, kind, now):
    row = {'symbol': raw['code'], 'trade_date': day(raw['session']), 'pre_close': None,
           **{k: raw[k] for k in VALUE_FIELDS}, 'source': 'galaxy', 'data_version': 'v1',
           'volume_unit': 'units' if kind == 'etf' else 'shares', 'fetched_at': now}
    checked = normalize(row, '1d', None)
    require(checked['volume'] > 0, '零量不能单独证明成交或停牌。', 'invalid_history_data')
    return {**row, **{k: checked[k] for k in VALUE_FIELDS}}


def levels(route, security, start, end, now):
    from .index_bars import record, checked
    require(is_index(security) and security.startswith(('SH.', 'SZ.')), '指数尚无已验证的交易所代码。',
            'index_mapping_required')
    result = []
    for raw in query(route, [security], start, end):
        result.append(checked(raw['session'], lambda: record(security, raw['session'], raw, raw.get('volume'),
                                                             raw.get('amount'), 'source_native', 'galaxy', now)))
    return result


def sample(route, securities, sessions):
    """Small read-only test. Galaxy labels minutes by start, including on historical days."""
    securities = sorted(set(map(symbol, securities or MAJOR)))
    require(0 < len(securities) <= 8 and all(is_index(s) and s.startswith(('SH.', 'SZ.')) for s in securities),
            '一次最多八个沪深指数。')
    output = []
    for session in sorted({sessions[i] for i in (-1, -min(len(sessions), 30), -min(len(sessions), 60))}):
        expected = {str((datetime.fromisoformat(t) - timedelta(minutes=1)).time()) for t in minute_ends(session)}
        for security in securities:
            result = {'symbol': security, 'session': session}
            output.append(result)
            try:
                rows = query(route, [security], session, session, '1m')
                got = set()
                for row in rows:
                    at = datetime.fromisoformat(row['kline_time'])
                    if at.tzinfo:
                        at = at.astimezone(SHANGHAI)
                    got.add(str(at.time()))
                    o, h, low, c = [number(row[k]) for k in VALUE_FIELDS[:4]]
                    require(0 < low <= min(o, c) <= max(o, c) <= h, '指数分钟价格异常。', 'invalid_history_data')
                result.update(rows=len(rows), missing=len(expected - got), extra=len(got - expected),
                              amount_rows=sum(r.get('amount') is not None for r in rows),
                              volume_rows=sum(r.get('volume') is not None for r in rows))
            except LedgerError as exc:
                result['error'] = exc.code
                if exc.code in ('source_unavailable', 'source_busy', 'source_timeout', 'history_busy'):
                    return output
    return output
