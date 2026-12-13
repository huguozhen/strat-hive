"""Bounded date-wide BaoStock requests and dated Sina snapshots."""
from contextlib import contextmanager
from datetime import datetime
import fcntl
from itertools import batched
import json
import os
from pathlib import Path
import re
import socket
import ssl
import subprocess
import sys
import tempfile

from strathive.core.rules import LedgerError, SHANGHAI, require
from .bars import day, normalize, number, symbol, vendor_symbol

KINDS = ('stock', 'etf')
METHODS = {'stock': 'query_daily_history_k_AStock', 'etf': 'query_daily_history_k_ETF',
           'events': 'query_daily_adjust_factor', 'status': 'query_history_k_data_plus',
           'instruments': 'query_stock_basic', 'index': 'query_history_k_data_plus'}
BAO = 'baostock_daily'
VALUE_FIELDS = ('open', 'high', 'low', 'close', 'volume', 'amount')
QUOTE = re.compile(r'^var hq_str_(sh|sz)(\d{6})="([^"]*)";?$')


@contextmanager
def bao_connection():
    # Shared by all history roots for this installation, including legacy evidence.
    root = Path(os.environ.get('XDG_DATA_HOME') or Path.home() / '.local' / 'share') / 'strathive'
    root.mkdir(parents=True, exist_ok=True)
    with (root / 'history-baostock.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise LedgerError('history_source_busy', 'BaoStock 已有请求，稍后续跑。') from exc
        yield


def _child(kind, session, response, security=None, end=None):
    """One connection and one endpoint. The parent kills a stuck SDK reader."""
    import baostock as sdk
    socket.setdefaulttimeout(20)
    result = sdk.login()
    rows = []
    if result.error_code == '0':
        method = getattr(sdk, METHODS[kind])
        if kind == 'status':
            result = method(security, 'date,tradestatus', start_date=session,
                            end_date=end, frequency='d', adjustflag='3')
        elif kind == 'index':
            result = method(security, 'date,code,open,high,low,close,preclose,volume,amount', start_date=session,
                            end_date=end, frequency='d')
        elif kind == 'instruments':
            result = method()
        else:
            result = method(session)
        while result.error_code == '0' and result.next():
            rows.append(dict(zip(result.fields, result.get_row_data(), strict=True)))
    # Exit closes the connection even if the exchange has already dropped it.
    Path(response).write_text(json.dumps({'code': result.error_code, 'rows': rows}), encoding='utf-8')


def baostock(kind, session, *, security=None, end=None):
    with _temp_response() as response, bao_connection():
        args = [session, str(response), *([security, end] if security else [])]
        try:
            subprocess.run([sys.executable, '-I', str(Path(__file__).with_name('entry.py')), '--baostock', kind, *args],
                           capture_output=True, timeout=60, check=True)
            result = json.loads(response.read_text(encoding='utf-8'))
        except subprocess.TimeoutExpired as exc:
            raise LedgerError('history_source_timeout', 'BaoStock 请求超过 60 秒。') from exc
        except (OSError, ValueError, subprocess.CalledProcessError) as exc:
            raise LedgerError('history_source_failed', 'BaoStock 子进程未返回可读结果。') from exc
    code = result['code']
    if code in {'10001011', '10002012'}:
        raise LedgerError('history_source_limited', f'BaoStock 访问受限（{code}）。')
    require(code == '0', f'BaoStock 请求失败（{code}）。', 'history_source_failed')
    return result['rows']


@contextmanager
def _temp_response():
    with tempfile.TemporaryDirectory(prefix='strathive-baostock-') as temp:
        yield Path(temp) / 'response.json'


def parse_daily(rows, session, kind, now):
    """Reject structural corruption and preserve individually invalid securities as gaps."""
    bars, suspended, invalid = {}, set(), set()
    seen = set()
    require(bool(rows), 'BaoStock 当日截面尚不可用。', 'history_source_not_ready')
    for raw in rows:
        security = symbol(raw['code'])
        require(raw['date'] == session and raw['adjustflag'] == '3' and security not in seen,
                'BaoStock 按日截面包含重复证券、错误日期或复权行情。', 'invalid_history_data')
        seen.add(security)
        if kind == 'stock' and raw.get('tradestatus') == '0':
            if number(raw.get('volume') or 0) == number(raw.get('amount') or 0) == 0:
                suspended.add(security)
                continue
        try:
            require(raw.get('tradestatus') == '1', '交易状态不明确。', 'invalid_history_data')
            row = {'symbol': vendor_symbol(security), 'trade_date': day(session),
                   **{key: raw[key] for key in VALUE_FIELDS},
                   'pre_close': raw.get('preclose') or None, 'source': BAO, 'data_version': 'v1',
                   'volume_unit': 'units' if kind == 'etf' else 'shares', 'fetched_at': now}
            checked = normalize(row, '1d', None)
            require(checked['volume'] > 0 and number(checked['amount']) > 0,
                    '零量额占位须用交易状态或交易所报表核实。', 'invalid_history_data')
            if row['pre_close'] is not None:
                row['pre_close'] = str(number(row['pre_close']))
            row.update({key: checked[key] for key in VALUE_FIELDS})
            bars[security] = row
        except (LedgerError, KeyError, ArithmeticError):
            invalid.add(security)
    return bars, suspended, invalid


def event_symbols(rows, session):
    names = set()
    for row in rows:
        require(row['dividOperateDate'] == session, 'BaoStock 因子事件日期错误。', 'invalid_history_data')
        try:
            names.add(symbol(row['code']))
        except LedgerError:
            if not re.fullmatch(r'bj\.\d{6}', row.get('code', ''), re.IGNORECASE):
                raise
    return names


def sina_snapshot(names, session, native, now):
    import httpx
    from cnequity.domain.rate_limit import source_request

    rows = {}
    codes = [item[:2].lower() + item[3:] for item in sorted(names)]
    with httpx.Client(verify=ssl.create_default_context(), timeout=8,
                      headers={'Referer': 'https://finance.sina.com.cn/'}) as client:
        for group in batched(codes, 800):
            with source_request(native, 'sina'):
                response = client.get('https://hq.sinajs.cn/list=' + ','.join(group))
                response.raise_for_status()
            for line in response.content.decode('gb18030').splitlines():
                if not line.strip():
                    continue
                found = QUOTE.fullmatch(line.strip())
                require(found, '新浪快照格式错误。', 'invalid_history_data')
                market, code, payload = found.groups()
                security = f'{market.upper()}.{code}'
                fields = payload.split(',')
                if len(fields) < 32 or fields[30] != session or security not in names:
                    continue
                try:
                    at = datetime.fromisoformat(f'{fields[30]}T{fields[31]}').replace(tzinfo=SHANGHAI)
                    if at > now or (at.hour, at.minute) < (15, 0):
                        continue
                    raw = dict(zip(VALUE_FIELDS, (fields[i] for i in (1, 4, 5, 3, 8, 9)), strict=True))
                    raw.update(symbol=vendor_symbol(security), trade_date=session, fetched_at=now,
                               data_version='v1', source='sina_snapshot')
                    raw['volume_unit'] = 'units' if names[security] == 'etf' else 'shares'
                    rows[security] = {**normalize(raw, '1d', None), 'as_of': at.isoformat(), 'quote_stage': 'closed'}
                except (LedgerError, ValueError):
                    continue
    require(bool(rows), '新浪尚无对应交易日的收盘快照。', 'history_source_not_ready')
    return rows
