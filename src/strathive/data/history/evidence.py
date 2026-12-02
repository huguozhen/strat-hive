"""Independent session evidence; imports of vendor libraries stay lazy."""
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from functools import lru_cache
import base64
import hashlib
import json
from pathlib import Path
import re

from strathive.core.rules import LedgerError
from .bars import day, number, symbol, vendor_symbol

SOURCES = {'baostock_status', 'sse_fund_report', 'szse_fund_report'}
EXCUSED = {'suspended', 'no_print'}


def archive(root, source, request, payload):
    """Content-addressed observations, separate from K lines and their retention."""
    content = json.dumps({'format': 1, 'source': source, 'request': request,
                          'payload': base64.b64encode(payload).decode()}, sort_keys=True).encode()
    digest = hashlib.sha256(content).hexdigest()
    directory = Path(root) / 'evidence'
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / (digest + '.json')
    # Complete bytes become visible together; identical observations are reused.
    from tempfile import NamedTemporaryFile
    import os
    with NamedTemporaryFile(dir=directory, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    return digest


@lru_cache(maxsize=64)
def _proof(path, reference, mtime_ns, size):
    content = Path(path).read_bytes()
    if hashlib.sha256(content).hexdigest() != reference:
        return None
    record = json.loads(content)
    return {k: record[k] for k in ('format', 'source', 'request')}


def valid_reference(root, row):
    reference = row.get('evidence_ref', '')
    if row.get('source') not in SOURCES or not re.fullmatch('[0-9a-f]{64}', reference):
        return False
    try:
        path = Path(root) / 'evidence' / (reference + '.json')
        stat = path.stat()
        proof = _proof(str(path), reference, stat.st_mtime_ns, stat.st_size)
        if proof is None:
            return False
        request = proof['request']
        session = str(row['trade_date'])
        return (proof['format'] == 1
                and proof['source'] == row['source'] and request['start'] <= session <= request['end']
                and (request.get('symbol') is None or symbol(request['symbol']) == symbol(row['symbol']))
                and [vendor_symbol(row['symbol']), session, row['state']] in request.get('observations', []))
    except (OSError, ValueError, KeyError, TypeError):
        return False


def classify(sessions, observations, *, traded=(), is_fund=False):
    """Only explicit, allowed evidence excuses a whole session. Conflicts fail closed."""
    grouped = defaultdict(list)
    for row in observations:
        if row.get('source') in SOURCES:
            grouped[str(row['trade_date'])].append(row)
    result = {}
    for session in sessions:
        rows = grouped[session]
        states = {r['state'] for r in rows if r['state'] in {'suspended', 'no_print', 'traded'}}
        # Stock statuses are not fund evidence, and fund reports never prove a halt.
        states = {r['state'] for r in rows if r['state'] in states and (
            (not is_fund and r['source'] == 'baostock_status' and r['state'] != 'no_print')
            or (is_fund and r['source'] in {'sse_fund_report', 'szse_fund_report'} and r['state'] != 'suspended'))}
        if session in traded:
            states.add('traded')
        state = ('conflict' if 'traded' in states and states & EXCUSED else
                 'traded' if 'traded' in states else
                 'suspended' if 'suspended' in states else 'no_print' if 'no_print' in states else 'unknown')
        result[session] = {'session_date': session, 'state': state, 'not_expected': state in EXCUSED,
                           'evidence': [{k: (r[k].isoformat() if hasattr(r.get(k), 'isoformat') else r.get(k))
                                        for k in ('source', 'fetched_at', 'evidence_ref', 'detail')}
                                        for r in rows]}
    return result


class Collector:
    """Bounded, gap-only reads; a worker shares same-day SZSE reports across funds."""
    def __init__(self, backend):
        self.backend = backend
        self.remaining = backend.config.get('evidence_requests', 100)
        self.responses = {}

    def collect(self, security, sessions, *, is_fund, previous=(), refresh=False):
        if not sessions or not self.backend.config.get('evidence_enabled', True):
            return [], []
        source = ('sse_fund_report' if security.startswith('SH.') else 'szse_fund_report') if is_fund else 'baostock_status'
        now = datetime.now(timezone.utc)
        cached = {str(r['trade_date']) for r in previous if r['source'] == source and (
            (r['state'] != 'unknown' and valid_reference(self.backend.root, r)) or
            (r['state'] == 'unknown' and now - r['fetched_at'] < timedelta(days=1)))}
        wanted = sorted(set(sessions) - (set() if refresh else cached))
        results, failures = [], []
        groups = [wanted] if source == 'baostock_status' and wanted else [[d] for d in wanted]
        for dates in groups:
            key = (source, None if source == 'szse_fund_report' else security, dates[0], dates[-1])
            if self.remaining <= 0 and key not in self.responses:
                failures.append({'source': source, 'code': 'evidence_budget_exhausted'})
                break
            try:
                if key not in self.responses:
                    self.remaining -= 1
                    self.responses[key] = self.fetch(source, security, dates[0], dates[-1])
                response = self.responses[key]
                if isinstance(response, Exception):
                    raise response
                payload, states = response
                request = {'symbol': None if source == 'szse_fund_report' else security,
                           'start': dates[0], 'end': dates[-1],
                           'observations': [[s, d, value] for (s, d), value in sorted(states.items())]}
                reference = archive(self.backend.root, source, request, payload)
                for session in dates:
                    results.append({'symbol': vendor_symbol(security), 'trade_date': day(session),
                        'state': states.get((vendor_symbol(security), session), 'unknown'),
                        'source': source, 'evidence_ref': reference,
                        'detail': 'source_observation' if (vendor_symbol(security), session) in states else 'no_session_record',
                        'fetched_at': now, 'data_version': 'v1'})
            except Exception as exc:
                self.responses[key] = exc
                failures.append({'source': source, 'code': 'evidence_source_failed', 'message': str(exc)})
                for session in dates:
                    # Do not replace a previously valid observation on transport failure.
                    if session not in cached:
                        results.append({'symbol': vendor_symbol(security), 'trade_date': day(session),
                            'state': 'unknown', 'source': source, 'evidence_ref': '', 'detail': 'source_failed',
                            'fetched_at': now, 'data_version': 'v1'})
        return results, failures

    def fetch(self, source, security, start, end):
        if source == 'baostock_status':
            from cnequity.adapters.baostock.st_history import fetch_st_history
            frame, failed = fetch_st_history([vendor_symbol(security)], day(start), day(end), config=self.backend.native)
            if failed:
                raise ValueError('历史交易状态来源未完成请求。')
            rows = frame.to_dicts()
            states = {}
            for row in rows:
                if symbol(row['symbol']) != security or not start <= str(row['trade_date']) <= end:
                    raise ValueError('历史交易状态返回请求外身份或日期。')
                state = row['status']
                if type(row['is_trading']) is not bool or (state, row['is_trading']) not in {('suspended', False), ('normal', True)}:
                    raise ValueError('历史交易状态字段矛盾。')
                key = (row['symbol'], str(row['trade_date']))
                value = 'suspended' if state == 'suspended' else 'traded'
                if key in states and states[key] != value:
                    raise ValueError('历史交易状态含冲突记录。')
                states[key] = value
            return json.dumps(rows, default=str, sort_keys=True).encode(), states
        from cnequity.adapters.exchange import fund_quotes as funds
        from cnequity.adapters.exchange.daily_quotes import _client
        from cnequity.adapters.exchange.etf_profiles import _workbook_records
        session = day(start)
        shanghai = source == 'sse_fund_report'
        params = funds.sse_parameters(vendor_symbol(security), session) if shanghai else funds.parameters(session)
        response = _client().get(funds.SSE_URL if shanghai else funds.URL, params=params,
                                headers={'Referer': funds.SSE_REFERER if shanghai else funds.REFERER},
                                impersonate='chrome', timeout=20)
        response.raise_for_status()
        payload = response.content
        if shanghai:
            absent = funds.sse_no_print_symbols(payload, session, vendor_symbol(security))
            rows = json.loads(payload)['result']
            # The strict no-print parser above validates identity and daily frequency.
            row = rows[0]
            traded = (all(number(row[k]) > 0 for k in ('OPEN_PRICE', 'HIGH_PRICE', 'LOW_PRICE', 'CLOSE_PRICE'))
                      and (number(row['TRADE_VOL']) > 0 or number(row['TRADE_AMT']) > 0))
            state = 'no_print' if absent else 'traded' if traded else 'unknown'
            return payload, {(vendor_symbol(security), start): state}
        records = _workbook_records(payload)
        if len(records) == 1 and records[0].get('交易日期') == '没有找到符合条件的数据！':
            return payload, {}  # explicit empty report, not evidence of no trading
        absent = funds.no_print_symbols(payload, session)
        states = {(s, start): 'no_print' for s in absent}
        for row in records:
            code = str(row['证券代码'])
            try:
                positive = number(str(row.get('成交金额(元)', '')).replace(',', '')) > 0
            except LedgerError:
                continue
            if re.fullmatch(r'\d{6}', code) and positive:
                states[(code + '.SZ', start)] = 'traded'
        return payload, states
