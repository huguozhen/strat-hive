#!/usr/bin/env python3
"""Offline real-storage check in the isolated CNEquity interpreter; synthetic fixtures only."""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import tempfile

from strathive.data.history.worker import Backend, verify_version


def main():
    import polars as pl
    from cnequity.adapters.tdx_protocol.bars import _parse_bar_rows
    from strathive.data.history.bars import minute_ends
    version = verify_version()
    with tempfile.TemporaryDirectory(prefix='strathive-history-verify-') as temporary:
        config = {'root': temporary, 'fetch_workers': 2, 'threads': 2, 'memory_limit': '2GB',
                  'warn_gb': 20, 'pause_gb': 10}
        backend = Backend(config, create=True)
        # The official ETF list can contain securities absent from TDX. Exercise
        # that union and the raw directory frame's missing provenance offline.
        from unittest.mock import patch
        observed = date(2026, 11, 24)
        stock = pl.DataFrame([{'symbol': '000001.SZ', 'name': 'fixture stock', 'exchange': 'SZ', 'asset_type': 'stock',
                              'list_date': date(2020, 1, 1), 'delist_date': None}])
        profiles = pl.DataFrame([{'symbol': code, 'as_of_date': observed, 'name': 'fixture fund', 'exchange': market,
                                 'list_date': date(2020, 1, 1), 'source': 'offline_fixture'}
                                for code, market in [('510300.SH', 'SH'), ('159915.SZ', 'SZ')]])
        with patch('cnequity.adapters.tdx_protocol.client.fetch_instruments', return_value=stock), patch(
                'cnequity.adapters.exchange.etf_profiles.fetch_exchange_etf_profiles', return_value=(profiles, [])):
            backend.reference()
            original_reference = backend.lake.snapshot()
            assert stock.schema['delist_date'] == pl.Null
            assert backend.lake.load('instruments').schema['delist_date'] == pl.Date
            backend.reference()
            assert backend.lake.snapshot() == original_reference, 'all-null source date columns must compare idempotently against typed stored columns'
        # Compare every nullable date, preserve real corrections and reject bad values.
        for column in ('list_date', 'delist_date'):
            missing = stock.with_columns(pl.lit(None).alias(column))
            backend.put('instruments', missing)
            snapshot = backend.lake.snapshot()
            assert backend.put('instruments', missing) == snapshot
            dated = missing.with_columns(pl.lit(date(2020, 1, 1)).alias(column))
            backend.put('instruments', dated)
            assert backend.load('instruments', 'SZ.000001')[column][0] == date(2020, 1, 1)
            backend.put('instruments', missing)
            assert backend.load('instruments', 'SZ.000001')[column][0] is None
        snapshot = backend.lake.snapshot()
        try:
            backend.put('instruments', stock.with_columns(pl.lit('not-a-date').alias('delist_date')))
        except (pl.exceptions.SchemaError, pl.exceptions.InvalidOperationError):
            pass
        else:
            raise AssertionError('populated invalid dates must not be silently replaced with null')
        assert backend.lake.snapshot() == snapshot
        backend.put('instruments', stock)
        assert set(backend.universe()) == {'SZ.000001', 'SH.510300', 'SZ.159915'}
        assert backend.lake.load('etf_profiles')['fetched_at'].null_count() == 0
        backend.reference(['SH.510300', 'SZ.000001'])
        assert set(backend.lake.load('instruments')['asset_type']) == {'stock', 'etf'}
        now = datetime.now(timezone.utc)
        rows = [{'symbol': '510300.SH', 'trade_date': date(2026, 11, day),
                 'open': '3.123456789123', 'high': '3.2', 'low': '3.1', 'close': '3.15',
                 'volume': 100, 'amount': '313.123456789', 'source': 'offline_fixture',
                 'data_version': 'v2', 'fetched_at': now, 'volume_unit': 'units'} for day in (23, 24)]
        frame = pl.DataFrame(rows)
        # Exercise a bounded full-universe sync, including the reference refresh
        # that retry-only and explicit-security samples used to bypass.
        from strathive.data.history.sync import sync
        with patch('cnequity.adapters.tdx_protocol.client.fetch_instruments', return_value=stock), patch(
                'cnequity.adapters.exchange.etf_profiles.fetch_exchange_etf_profiles', return_value=(profiles, [])), patch(
                'cnequity.adapters.tdx_protocol.client.fetch_daily_bars', side_effect=lambda symbols, *a, **kw:
                    frame.with_columns(pl.lit(symbols[0]).alias('symbol'))):
            synced = sync(backend, config, {'datasets': ['daily_bars'], 'start': '2026-11-23',
                'end': '2026-11-24', 'max_batches': 1}, datetime.fromisoformat('2026-11-24T12:00:00+00:00'))
        assert synced['failed_batches'] == 0 and len(synced['batches']) == 1
        assert synced['batches'][0]['status'] == 'complete' and synced['pending_batches'] == 2
        original = backend.put('daily_bars', frame)
        assert backend.put('daily_bars', frame) == original, 'identical upsert must not duplicate or rewrite'
        refreshed = frame.with_columns(pl.lit(now + timedelta(seconds=1)).alias('fetched_at'))
        files_before_refresh = sorted((Path(temporary) / 'lake/data').rglob('*.parquet'))
        assert backend.put('daily_bars', refreshed) == original, 'a new fetch time alone must not rewrite historical partitions'
        assert sorted((Path(temporary) / 'lake/data').rglob('*.parquet')) == files_before_refresh
        tasks = [{'id': key, 'dataset': 'daily_bars', 'symbol': security, 'start': '2026-11-23', 'end': '2026-11-24'}
                 for key, security in [('fund', 'SH.510300'), ('stock', 'SZ.000001')]]
        stock_frame = frame.with_columns(pl.lit('000001.SZ').alias('symbol'), pl.lit('shares').alias('volume_unit'))
        receipts = backend.publish_many([(tasks[0], frame), (tasks[1], stock_frame)])
        assert receipts['fund']['revision'] == receipts['stock']['revision']
        absent = backend.query({'symbols': ['SZ.000001'], 'start': '2026-11-23', 'end': '2026-11-24', 'adjustment': 'hfq'})
        assert not absent['complete'] and absent['rows'] == []
        assert absent['coverage']['SZ.000001']['missing_factors'] == ['2026-11-23', '2026-11-24']
        factors = pl.DataFrame([{'symbol': '510300.SH', 'trade_date': date(2026, 11, day),
                                'adjust_type': 'hfq', 'factor': factor, 'source': 'offline_fixture',
                                'data_version': 'v1', 'fetched_at': now} for day, factor in ((23, '2'), (24, '4'))])
        backend.put('adj_factors', factors)
        with patch('cnequity.adapters.sina.adj_factors.fetch_adj_factor_series', return_value=pl.DataFrame({
                'trade_date': [date(2026, 11, 23), date(2026, 11, 24)], 'factor': [2.0, 4.0]})):
            fetched = backend.fetch({'dataset': 'adj_factors', 'symbol': 'SH.510300',
                                     'start': '2026-11-24', 'end': '2026-11-24'})
        assert fetched['trade_date'].to_list() == [date(2026, 11, 24)], 'factor refresh must not rewrite the full history'
        from strathive.core.rules import LedgerError
        try:
            backend.fetch({'dataset': 'adj_factors', 'symbol': 'SZ.159915',
                           'start': '2026-11-24', 'end': '2026-11-24'})
        except LedgerError as error:
            assert error.code == 'history_base_pending'
        else:
            raise AssertionError('uncollected base bars must postpone factors without charging gap attempts')
        request = {'symbols': ['SH.510300'], 'start': '2026-11-23', 'end': '2026-11-24'}
        raw = backend.query(request)
        assert raw['row_count'] == 2 and raw['complete']
        assert raw['rows'][0]['open'] == '3.123456789123'
        weekly = backend.query({**request, 'period': '1w', 'adjustment': 'qfq'})
        assert Decimal(weekly['rows'][0]['open']) == Decimal('3.123456789123') / 2
        assert not weekly['complete'], 'week is unfinished'
        minute = [{**rows[0], 'bar_time': datetime.fromisoformat(at).replace(tzinfo=None), 'frequency': '1m'}
                  for at in list(minute_ends('2026-11-23'))[:4]]
        backend.put('minute_bars', pl.DataFrame(minute))
        query = backend.query({**request, 'period': '5m'})
        assert not query['rows'][0]['complete'] and query['rows'][0]['base_count'] == 4
        file = str(Path(temporary) / 'bars.jsonl')
        exported = backend.query({**request, 'output': file})
        assert exported['row_count'] == len(Path(file).read_text().splitlines()) == 2
        assert json.loads(Path(file + '.manifest.json').read_text())['snapshot'] == exported['snapshot']
        revision = {**rows[0], 'close': '3.14'}
        backend.put('daily_bars', pl.DataFrame([revision]))
        assert backend.load('daily_bars', 'SH.510300', snapshot=original)['close'][0] == '3.15'
        assert backend.query(request)['rows'][0]['close'] == '3.14'
        with backend.lake.catalog(read_only=False) as catalog:
            catalog.merge_small_files()
        assert backend.load('daily_bars', 'SH.510300', snapshot=original)['close'][0] == '3.15'
        # Exercise the pinned vendor's daily boundary conversion, not a duplicated formula.
        decoded = _parse_bar_rows(pl.DataFrame([{'datetime': '2026-11-23', 'open': 3.1, 'high': 3.2,
                                  'low': 3.0, 'close': 3.15, 'volume': 2, 'amount': 623.5}]),
                                  '510300.SH', date(2026, 11, 23), date(2026, 11, 23))
        assert decoded[0]['volume'] == 200 and decoded[0]['amount'] == 623.5
        # Age the policy clock, not real files. Leased readers must survive expiry.
        backend.config['pause_gb'] = 10**9
        with backend.lake.catalog() as reader, reader.pin_snapshot(original):
            with patch('strathive.data.history.worker.datetime', wraps=datetime) as clock:
                clock.now.return_value = now + timedelta(days=8)
                maintained = backend.maintain(retain_days=7)
            assert maintained['expired_snapshots'] > 0 and maintained['pinned_snapshots_skipped']
            assert maintained['old_files_removed'] == 0, 'newly scheduled deletions must respect the grace period'
            assert backend.load('daily_bars', 'SH.510300', snapshot=original)['close'][0] == '3.15'
        with patch('strathive.data.history.worker.datetime', wraps=datetime) as clock:
            clock.now.return_value = now + timedelta(days=8)
            assert backend.maintain(retain_days=7)['expired_snapshots'] > 0
        # Zero grace is used only in this disposable fixture to exercise actual
        # deletion without a 24-hour test. The CLI enforces at least 24 hours.
        with backend.lake.catalog(read_only=False) as catalog:
            assert catalog.cleanup_old_files(grace_hours=0) > 0
        assert backend.query(request)['rows'][0]['close'] == '3.14'
        assert backend.query(request)['row_count'] == 2, 'snapshot expiry must keep the full latest history'
        backend.config['pause_gb'] = 10  # Restore the fixture threshold after simulating disk pressure.
        # Neither an observation before listing nor an unconfirmed flat TDX
        # row may become a research price, including in derived periods.
        backend.put('instruments', stock.with_columns(pl.lit(date(2026,11,24)).alias('list_date')))
        empty = stock_frame.with_columns(pl.lit('tdx_protocol').alias('source'),
                      pl.lit(0).alias('volume'), pl.lit('0').alias('amount'),
                      *(pl.lit('1').alias(k) for k in ('open','high','low','close')))
        backend.put('daily_bars', empty)
        for period in ('1d','1w'):
            result = backend.query({**request, 'symbols':['SZ.000001'], 'period':period})
            assert not result['rows'] and not result['complete']
            detail = result['coverage']['SZ.000001']
            assert detail['outside_listing'] == ['2026-11-23']
            assert [r['session_date'] for r in detail['gaps']] == ['2026-11-24']
        assert backend.load('daily_bars','SZ.000001').height == 2
        print(json.dumps({**version, 'checks': ['current_directory_union', 'batched_publication', 'decimal_storage', 'idempotent_upsert', 'raw_query', 'strict_adjustment',
              'adjust_before_aggregation', 'minute_gaps', 'complete_export', 'retained_revision', 'vendor_daily_units',
              'unchanged_fetch_no_snapshot', 'factor_refresh_bounds', 'factor_waits_for_base', 'leased_snapshot_retention',
              'low_space_cleanup', 'old_file_cleanup', 'latest_history_after_cleanup',
              'typed_null_reference_refresh', 'nullable_date_corrections', 'invalid_populated_date_rejected',
              'bounded_sync_after_reference_refresh', 'pre_listing_and_unconfirmed_placeholders'],
              'fixture': 'synthetic_offline_only', 'snapshots': backend.lake.snapshot()}, ensure_ascii=False))


if __name__ == '__main__':
    main()
