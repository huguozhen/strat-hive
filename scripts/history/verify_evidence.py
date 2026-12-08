#!/usr/bin/env python3
"""Real DuckLake and pinned source parsers, synthetic offline observations only."""
from datetime import date, datetime
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

from strathive.data.history.daily import BAO, Daily, fingerprint, observed_values
from strathive.data.history.evidence import Collector
from strathive.data.history.sync import Journal, sync
from strathive.data.history.worker import Backend, verify_version


DATES = ['2026-11-23', '2026-11-24', '2026-11-25', '2026-11-26', '2026-11-27']
NOW = datetime.fromisoformat('2026-11-27T12:00:00+00:00')


def verify_conflict_upgrade(backend, pl):
    """Exercise the v0.2.7 journal marker and stored decimal values together."""
    session, security = DATES[-1], 'SZ.000001'
    backend.put('daily_bars', pl.DataFrame([{
        'symbol': '000001.SZ', 'trade_date': date.fromisoformat(session), 'open': '2.00',
        'high': '2.06', 'low': '1.98', 'close': '2.01', 'volume': 87066400, 'amount': '174260320.0',
        'source': 'tdx_protocol', 'fetched_at': NOW, 'data_version': 'fixture', 'volume_unit': 'shares',
    }]))
    snapshot = backend.lake.snapshot()
    bars, _ = backend.daily_coverage({security}, session)
    old = observed_values(bars[security])
    new = {**old, 'source': BAO, 'volume': '87066500', 'amount': '174260319.0'}
    daily = Daily(backend, NOW)
    with daily.journal() as db:
        db.execute('PRAGMA user_version=3')
        db.executemany('INSERT INTO daily_check(observed_on,session_date,kind,state,detail) VALUES (?,?,?,?,?)',
                       [(session, session, 'stock', 'partial', '{"expected":1,"gaps":1}'),
                        (session, session, 'etf', 'complete', '{"expected":1,"gaps":0}')])
        db.execute('''INSERT INTO daily_gap(session_date,kind,symbol,reason,candidate,detail)
                      VALUES (?, 'stock', ?, 'source_conflict', ?, ?)''',
                   (session, security, fingerprint(new), json.dumps({'old': old, 'new': new})))
    daily.recover_source_conflicts()
    assert daily.gaps(summary=True)['total'] == 0
    with daily.journal() as db:
        assert db.execute("SELECT state FROM daily_check WHERE session_date=? AND kind='stock'",
                          (session,)).fetchone() == ('complete',)
    assert backend.lake.snapshot() == snapshot
    bars, _ = backend.daily_coverage({security}, session)
    assert observed_values(bars[security]) == old


def verify_manual_fill(backend):
    session, security = DATES[-1], 'SZ.000002'
    daily = Daily(backend, NOW)
    with daily.journal() as db:
        db.execute("""INSERT INTO daily_gap(session_date,kind,symbol,reason)
                      VALUES (?,'stock',?,'source_absence_unconfirmed')""", (session, security))
    options = {'security': security, 'session': session, 'source': 'offline verification',
               'values': {'open': '2.00', 'high': '2.06', 'low': '1.98',
                          'close': '2.01', 'volume': '100', 'amount': '201.00'}}
    with patch.object(backend, 'daily_universe', return_value={security: 'stock'}):
        filled = daily.fill_cell(**options)
        assert filled['written'] == 1 and daily.fill_cell(**options)['written'] == 0
    assert daily.gaps(security=security)['total'] == 0
    bars, _ = backend.daily_coverage({security}, session)
    assert observed_values(bars[security])['source'] == 'manual:offline verification'
    assert backend.lake.snapshot() == filled['snapshot']


def main():
    import polars as pl
    from cnequity.adapters.exchange import fund_quotes as funds
    version = verify_version()

    class Fixture(Backend):
        def sessions(self, start, end):
            return [d for d in DATES if start <= d <= end]
        def reference(self, explicit=None):
            pass
        def fetch(self, task, *, base_dates=None):
            if task['dataset'] == 'adj_factors':
                return super().fetch(task, base_dates=base_dates)
            if task['dataset'] == 'minute_bars':
                return pl.DataFrame()
            return pl.DataFrame([{'symbol': task['symbol'][3:] + '.' + task['symbol'][:2],
                'trade_date': date.fromisoformat(d), 'open': '3.1', 'high': '3.2', 'low': '3.0', 'close': '3.15',
                'volume': 100, 'amount': '315', 'source': 'offline_fixture', 'fetched_at': NOW,
                'data_version': 'fixture', 'volume_unit': 'shares' if task['symbol'] == 'SZ.000001' else 'units'}
                for d in DATES if d != DATES[1] and task['start'] <= d <= task['end']])

    requests = []
    def get(url, *, params, **kwargs):
        requests.append((url, params))
        if url == funds.URL:
            from io import BytesIO
            from openpyxl import Workbook
            workbook = Workbook()
            sheet = workbook.active
            sheet.append(['交易日期', '证券代码', '前收', '今收', '成交金额(元)'])
            sheet.append([params['txtBeginDate'], '159915', '3', '3', '0'])
            sheet.append([params['txtBeginDate'], '159919', '3', '3', '100'])
            content = BytesIO()
            workbook.save(content)
            return SimpleNamespace(content=content.getvalue(), raise_for_status=lambda: None)
        # Match the official Shanghai response's required identity and auction fields.
        row = {'SEC_CODE': params['SEC_CODE'], 'TX_DATE': params['TX_DATE'].replace('-', ''), 'DATE_TYPE': 'D',
               'OPEN_PRICE': '0', 'HIGH_PRICE': '0', 'LOW_PRICE': '0', 'CLOSE_PRICE': '100',
               'TRADE_AMT': '0', 'TRADE_VOL': '0', 'CHANGE_PRICE': '0'}
        payload = json.dumps({'sqlId': funds.SSE_SQL_ID, 'result': [row]}).encode()
        return SimpleNamespace(content=payload, raise_for_status=lambda: None)

    def stock(kind, start, *, security, end):
        assert kind == 'status'
        requests.append(('baostock_status', security))
        return [{'date': d, 'tradestatus': '0' if d == DATES[1] else '1'}
                for d in DATES if start <= d <= end]

    with tempfile.TemporaryDirectory(prefix='strathive-evidence-verify-') as root, patch(
            'cnequity.adapters.exchange.daily_quotes._client', return_value=SimpleNamespace(get=get)), patch(
            'strathive.data.history.daily_sources.baostock', side_effect=stock):
        cfg = {'root': root, 'fetch_workers': 2, 'threads': 2, 'memory_limit': '2GB',
               'warn_gb': 0, 'pause_gb': 0, 'evidence_requests': 10}
        backend = Fixture(cfg, create=True)
        scopes = ['SZ.000001', 'SH.511650', 'SZ.159915']
        request = {'symbols': scopes, 'datasets': ['daily_bars'], 'start': DATES[0], 'end': DATES[-1]}
        # An existing lake/journal with unresolved historical gaps must be recoverable.
        cfg['evidence_enabled'] = False
        assert not sync(backend, cfg, request, NOW)['complete']
        old_snapshot = backend.lake.snapshot()
        cfg['evidence_enabled'] = True
        backend.config['evidence_enabled'] = True
        daily = Daily(backend, NOW)
        for kind, names in [('stock', {scopes[0]}), ('etf', set(scopes[1:]))]:
            key = (DATES[-1], DATES[1], kind)
            with daily.journal() as db:
                db.execute("INSERT INTO daily_check(observed_on,session_date,kind,state) VALUES (?,?,?,'running')", key)
            result = daily.reconcile(key, names, {}, set(), set(), None)
            assert result['state'] == 'partial' and result['gaps'] == len(names)
        with patch.object(backend, 'repair_daily', return_value={}) as fetch_bars:
            daily.repair(DATES[-1], maximum=10)
            fetch_bars.assert_not_called()
        assert daily.gaps(summary=True)['total'] == 0
        with daily.journal() as db:
            assert db.execute("SELECT DISTINCT state FROM daily_check").fetchall() == [('complete',)]
        assert len(requests) == 3
        with backend.reader(old_snapshot) as reader:
            old = backend._query({'symbols': scopes, 'start': DATES[0], 'end': DATES[-1]}, reader)
            assert not old['complete'], 'old snapshots must not borrow newer evidence'
        raw_request = {'symbols': scopes, 'start': DATES[0], 'end': DATES[-1]}
        raw = backend.query(raw_request)
        assert raw['complete'] and raw['row_count'] == 12
        weekly = backend.query({**raw_request, 'period': '1w'})
        assert weekly['complete'] and all(r['expected_count'] == r['base_count'] == 4 for r in weekly['rows'])
        idle_request = {'symbols': scopes, 'start': DATES[1], 'end': DATES[1]}
        assert backend.query(idle_request)['complete'] and backend.query(idle_request)['row_count'] == 0
        assert not backend.query({**idle_request, 'period': '1w'})['complete'], 'a requested fragment is not a whole week'
        # No factor or minute row is invented for an independently excused day.
        assert sync(backend, cfg, {**request, 'start': DATES[1], 'end': DATES[1],
                                 'datasets': ['minute_bars', 'adj_factors']}, NOW)['complete']
        assert backend.query({**idle_request, 'period': '5m', 'adjustment': 'qfq'})['complete']
        before = len(requests)
        assert sync(backend, cfg, request, NOW)['complete']
        assert len(requests) == before, 'confirmed historical evidence must be reused'
        # Exact positive amount is trading evidence even if published volume rounds to zero.
        def rounded_volume(url, **kwargs):
            result = get(url, **kwargs)
            payload = json.loads(result.content)
            payload['result'][0].update(OPEN_PRICE='100.001', HIGH_PRICE='100.0', LOW_PRICE='100.0',
                                         CLOSE_PRICE='100.001', TRADE_AMT='0.37', TRADE_VOL='0.0')
            return SimpleNamespace(content=json.dumps(payload).encode(), raise_for_status=lambda: None)
        with patch('cnequity.adapters.exchange.daily_quotes._client', return_value=SimpleNamespace(get=rounded_volume)):
            _, states = Collector(backend).fetch('sse_fund_report', 'SH.511650', DATES[1], DATES[1])
            assert states[('511650.SH', DATES[1])] == 'traded'
        journal = Journal(root)
        try:
            assert journal.excused_dates('daily_bars', 'SZ.000001') == {DATES[1]}
            assert journal.db.execute("SELECT count(*) FROM coverage WHERE reason='no_print' AND complete=1").fetchone()[0] > 0
            assert not journal.pending()
        finally:
            journal.close()
        # A single actual trade invalidates a whole-day excuse for either bar frequency.
        minute = {'symbol': '000001.SZ', 'trade_date': date.fromisoformat(DATES[1]),
            'bar_time': datetime.fromisoformat(DATES[1] + 'T09:31:00'), 'frequency': '1m',
            'open': '3.1', 'high': '3.2', 'low': '3.0', 'close': '3.15', 'volume': 100, 'amount': '315',
            'source': 'offline_fixture', 'fetched_at': NOW, 'data_version': 'fixture', 'volume_unit': 'shares'}
        backend.put('minute_bars', pl.DataFrame([minute]))
        conflict = backend.query({'symbols': ['SZ.000001'], 'start': DATES[1], 'end': DATES[1], 'period': '5m'})
        assert not conflict['complete'] and conflict['coverage']['SZ.000001']['gaps'][0]['missing_count'] == 239
        assert conflict['coverage']['SZ.000001']['gaps'][0]['reason'] == 'conflicting_evidence'
        # Integrity failure makes the result unknown; it never becomes a halt by omission.
        row = backend.load('session_evidence', 'SH.511650').to_dicts()[0]
        proof = Path(root) / 'evidence' / (row['evidence_ref'] + '.json')
        proof.write_bytes(b'corrupt fixture')
        broken = backend.query({'symbols': ['SH.511650'], 'start': DATES[1], 'end': DATES[1]})
        assert not broken['complete'] and not broken['coverage']['SH.511650']['not_expected']
        # Repair the proof in a publication batch. Both receipts must see the
        # newer evidence snapshot even though the bar snapshot did not change.
        before_repair = backend.lake.snapshot()
        tasks = [{'id': security, 'symbol': security, 'dataset': 'daily_bars',
                  'start': DATES[1], 'end': DATES[1]} for security in ('SH.511650', 'SZ.159915')]
        repaired = backend.publish_many([(task, pl.DataFrame()) for task in tasks])
        assert all(receipt['not_expected'][0]['state'] == 'no_print' and receipt['revision'] > before_repair
                   for receipt in repaired.values()), repaired
        verify_conflict_upgrade(backend, pl)
        verify_manual_fill(backend)
        print(json.dumps({**version, 'fixture': 'synthetic_offline_only', 'checks': [
            'historical_receipt_reassessment', 'stock_halt', 'fund_no_auction_print', 'source_parser_identity',
            'snapshot_consistency', 'no_fake_bars', 'weekly_aggregation', 'partial_week', 'strict_adjustment',
            'minute_exemption', 'evidence_cache', 'journal_reconciliation', 'actual_trade_veto', 'proof_integrity',
            'szse_report_parser', 'rounded_volume_positive_amount', 'batch_receipts_repin_after_evidence',
            'v027_source_conflict_recovery', 'manual_daily_cell_fill'],
            'source_calls': len(requests)}, ensure_ascii=False))


if __name__ == '__main__':
    main()
