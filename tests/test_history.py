"""Historical behavior tests run without CNEquity or outbound market requests."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from strathive import settings
from strathive.cli import app
from strathive.core.rules import LedgerError
from strathive.data.history.bars import (adjusted, aggregate, coverage, minute_ends, normalize,
                                        period_bounds, symbol, vendor_symbol, window)
from strathive.data.history.provider import History, configuration
from strathive.data.history.sync import sync, writer
from strathive.data.history.worker import export
from strathive.data.service import Data

NOW = datetime.fromisoformat('2026-11-24T12:00:00+00:00')


def raw(session='2026-11-23', at=None, **kwargs):
    return {'symbol': '510300.SH', 'trade_date': session, 'open': '3.123456789123',
            'high': '3.2', 'low': '3.1', 'close': '3.15', 'volume': 100, 'amount': '313.123456789',
            'source': 'tdx_protocol', 'data_version': 'v2', 'fetched_at': NOW.isoformat(),
            'volume_unit': 'units', **({'bar_time': at} if at else {}), **kwargs}


def minute_rows(session='2026-11-23'):
    return [normalize(raw(session, at), '1m', 3) for at in minute_ends(session)]


def test_base_fields_precision_and_units():
    row = normalize(raw(), '1d', 3)
    assert row['symbol'] == 'SH.510300'
    assert row['open'] == '3.123456789123'
    assert row['amount'] == '313.123456789'
    assert row['volume'] == 100 and row['volume_unit'] == 'units'
    assert Decimal(row['amount']) != Decimal(row['close']) * row['volume']
    assert row['interval_start'] == row['interval_end'] == '2026-11-23'
    assert row['revision'] == 3
    assert vendor_symbol('SH.000001') == '000001.SH'
    assert symbol('000001.SZ') == 'SZ.000001'


@pytest.mark.parametrize('kwargs', [{'amount': None}, {'volume': '1.2'}, {'low': '4'}, {'open': 'NaN'},
                                     {'close': '0'}, {'volume': 0}, {'amount': '0'}, {'source': 'mock'}, {'fetched_at': '2026-11-24T12:00:00'}])
def test_bad_bars_rejected(kwargs):
    with pytest.raises((LedgerError, ValueError)):
        normalize(raw(**kwargs), '1d', 1)


def test_date_boundaries_and_market_identifiers():
    for value in ('000001', 'BJ.430001', 'SH.1'):
        with pytest.raises(LedgerError):
            symbol(value)
    with pytest.raises(LedgerError):
        window('2026-11-25', '2026-11-25', NOW)
    with pytest.raises(LedgerError):
        window('2026-11-24', '2026-11-23', NOW)
    assert window('2026-11-23', '2026-11-24', NOW)[1].isoformat() == '2026-11-24'


@pytest.mark.parametrize('period,count', [('5m', 48), ('15m', 16), ('30m', 8), ('60m', 4)])
def test_minute_buckets_do_not_cross_lunch(period, count):
    rows = aggregate(minute_rows(), period, ['2026-11-23'])
    assert len(rows) == count
    assert all(r['complete'] for r in rows)
    assert all(not (r['interval_start'][11:16] < '12:00' < r['interval_end'][11:16]) for r in rows)
    assert rows[0]['interval_start'].endswith('09:30:00+08:00')
    assert rows[-1]['interval_end'].endswith('15:00:00+08:00')
    assert sum(r['volume'] for r in rows) == 24000
    assert sum(Decimal(r['amount']) for r in rows) == Decimal('313.123456789') * 240


def test_missing_minutes_and_unfinished_bucket_remain_visible():
    rows = minute_rows()[:3]
    assert coverage(rows, ['2026-11-23'], '1m')[0]['missing_count'] == 237
    bucket = aggregate(rows, '5m', ['2026-11-23'])[0]
    assert not bucket['complete'] and bucket['base_count'] == 3 and bucket['expected_count'] == 5
    with pytest.raises(LedgerError):
        normalize(raw(at='2026-11-23T12:00:00'), '1m', 1)


@pytest.mark.parametrize('period,last', [('1w', '2026-11-29'), ('1mo', '2026-11-30'), ('1q', '2026-12-31')])
def test_calendar_aggregation_marks_partial_periods(period, last):
    rows = [normalize(raw(), '1d', 1), normalize(raw('2026-11-24'), '1d', 1)]
    result = aggregate(rows, period, ['2026-11-23', '2026-11-24', '2026-11-25'])[0]
    assert result['interval_end'] == last
    assert result['base_count'] == 2 and not result['complete']
    assert period_bounds('2024-02-29', '1mo')[1].isoformat() == '2024-02-29'


def test_adjust_before_aggregation_and_reject_factor_holes():
    rows = [normalize(raw('2026-11-23', close='3.2'), '1d', 1), normalize(raw('2026-11-24'), '1d', 1)]
    factors = {'2026-11-23': '2', '2026-11-24': '4'}
    converted, missing = adjusted(rows, factors, 'qfq', '4')
    assert not missing
    weekly = aggregate(converted, '1w', ['2026-11-23', '2026-11-24'])[0]
    assert Decimal(weekly['open']) == Decimal(rows[0]['open']) / 2
    assert weekly['high'] == '3.2' and weekly['close'] == '3.15'
    assert rows[0]['open'] == '3.123456789123'
    assert adjusted(rows, {}, 'hfq') == ([], ['2026-11-23', '2026-11-24'])
    assert adjusted(rows, factors, 'qfq')[0] == []
    assert adjusted(rows, factors, 'hfq')[0][1]['close'] == '12.60'


class Backend:
    def __init__(self, sessions=None):
        self.dates = sessions or ['2026-11-23', '2026-11-24']
        self.calls, self.rows, self.fail, self.interrupt = [], set(), False, False
    def reference(self, explicit=None):
        pass
    def universe(self):
        return ['SH.510300']
    def sessions(self, start, end):
        return [d for d in self.dates if start <= d <= end]
    def fetch(self, task):
        self.calls.append(task.copy())
        if self.fail:
            raise RuntimeError('source unavailable')
        return self.sessions(task['start'], task['end'])
    def publish(self, task, data):
        if self.interrupt:
            raise KeyboardInterrupt()
        for session in data:
            self.rows.add((task['dataset'], task['symbol'], session))
        return {'rows_received': len(data), 'revision': 1, 'gaps': []}


def config(tmp_path):
    return {**configuration({'history': {}}), 'root': str(tmp_path / 'lake')}


def test_idempotence_failed_batches_and_exact_retry(tmp_path):
    backend, cfg = Backend(), config(tmp_path)
    request = {'symbols': ['SH.510300'], 'datasets': ['daily_bars'], 'start': '2026-11-23', 'end': '2026-11-24'}
    assert sync(backend, cfg, request, NOW)['complete']
    assert sync(backend, cfg, request, NOW)['complete']
    assert len(backend.rows) == 2
    backend.fail = True
    assert not sync(backend, cfg, request, NOW)['complete']
    backend.fail = False
    assert sync(backend, cfg, {'retry_only': True}, NOW)['complete']
    assert backend.calls[-1]['start'] == '2026-11-23'
    count = len(backend.calls)
    assert sync(backend, cfg, {'retry_only': True}, NOW)['batches'] == []
    assert len(backend.calls) == count


def test_interruption_resumes_and_no_implicit_minute_universe(tmp_path):
    backend, cfg = Backend(), config(tmp_path)
    request = {'datasets': ['minute_bars', 'adj_factors']}
    assert sync(backend, cfg, request, NOW)['batches'] == []
    assert backend.calls == []
    request = {'symbols': ['SH.510300'], 'datasets': ['daily_bars'], 'start': '2026-11-23', 'end': '2026-11-24'}
    backend.interrupt = True
    with pytest.raises(KeyboardInterrupt):
        sync(backend, cfg, request, NOW)
    backend.interrupt = False
    assert sync(backend, cfg, {'retry_only': True}, NOW)['complete']


def test_trading_day_window_and_revision_lookback(tmp_path):
    dates = [(NOW.date() - timedelta(days=i)).isoformat() for i in range(200, -1, -1)]
    backend, cfg = Backend(dates), config(tmp_path)
    cfg['minute_symbols'] = ['SH.510300']
    result = sync(backend, cfg, {'datasets': ['minute_bars', 'adj_factors']}, NOW)
    assert result['complete']
    assert backend.calls[0]['start'] == dates[-60]
    assert backend.calls[1]['start'] == dates[-60]
    backend.calls.clear()
    sync(backend, cfg, {'datasets': ['minute_bars', 'adj_factors']}, NOW)
    assert backend.calls[0]['start'] == dates[-2]
    assert backend.calls[1]['start'] == dates[-5]


def test_single_writer_and_low_space_do_not_touch_ledger(tmp_path):
    cfg = config(tmp_path)
    with writer(cfg['root']):
        with pytest.raises(LedgerError) as exc:
            sync(Backend(), cfg, {'retry_only': True}, NOW)
        assert exc.value.code == 'history_busy'
    cfg['pause_gb'] = 10**9
    with pytest.raises(LedgerError) as exc:
        sync(Backend(), cfg, {}, NOW)
    assert exc.value.code == 'history_low_space'
    assert not settings.ledger_path().exists()


@pytest.mark.parametrize('suffix', ['jsonl', 'csv'])
def test_atomic_complete_export_and_failure_cleanup(tmp_path, suffix):
    target = tmp_path / ('bars.' + suffix)
    rows = minute_rows()
    with export(str(target)) as emit:
        for row in rows:
            emit(row)
        emit.manifest = {'row_count': len(rows), 'snapshot': 3}
    assert len(target.read_text().splitlines()) == len(rows) + (suffix == 'csv')
    assert json.loads(Path(str(target) + '.manifest.json').read_text())['row_count'] == 240
    with pytest.raises(LedgerError):
        with export(str(target)):
            pass
    broken = tmp_path / ('broken.' + suffix)
    with pytest.raises(RuntimeError):
        with export(str(broken)) as emit:
            emit(rows[0])
            raise RuntimeError('interrupted')
    assert not broken.exists() and not Path(str(broken) + '.manifest.json').exists()
    assert not list(tmp_path.glob('.history-*'))


def test_history_cli_missing_backend_and_independent_ledger(tmp_path):
    runner = CliRunner()
    ledger = tmp_path / 'ledger.db'
    status = runner.invoke(app, ['--db', str(ledger), 'data', 'status'])
    assert status.exit_code == 0
    assert not json.loads(status.output)['data']['history']['installed']
    query = runner.invoke(app, ['--db', str(ledger), 'data', 'bars', '--security', 'SH.510300', '--start', '2026-11-23', '--end', '2026-11-24'])
    assert query.exit_code == 1
    assert query.exception.code == 'history_backend_unavailable'
    assert not ledger.exists()
    result = runner.invoke(app, ['data', 'history', 'configure', '--minute-security', '510300.SH'])
    assert result.exit_code == 0, result.output
    assert settings.settings()['history']['minute_symbols'] == ['SH.510300']
    assert settings.settings()['selection']['quote'] == []
    assert 'cnequity' in settings.settings()['selection']['close']
    assert runner.invoke(app, ['data', 'history', 'clear-minute-list']).exit_code == 0
    assert settings.settings()['history']['minute_symbols'] == []


def test_historical_closes_do_not_copy_to_quote_cache(tmp_path):
    class HistoryProvider:
        def close_prices(self, symbols, session_date):
            return [{'symbol': s, 'price': '3.15', 'kind': 'close', 'provider': 'cnequity', 'as_of': None,
                     'session_date': session_date, 'retrieved_at': NOW.isoformat()} for s in symbols]
    data = Data(config={'providers': {}, 'selection': {'close': ['cnequity']}},
                providers={'cnequity': HistoryProvider()}, clock=lambda: NOW)
    assert data.close_prices(['SH.510300'], '2026-11-23')['prices']['SH.510300']['price'] == '3.15'
    assert data.cache.find('SH.510300', 'close') == []


def test_reference_failure_is_reported_and_retry_replans(tmp_path):
    backend, cfg = Backend(), config(tmp_path)
    def unavailable(explicit=None):
        raise RuntimeError('directory offline')
    backend.reference = unavailable
    request = {'symbols': ['SH.510300'], 'datasets': ['daily_bars'], 'start': '2026-11-23', 'end': '2026-11-24'}
    with pytest.raises(RuntimeError):
        sync(backend, cfg, request, NOW)
    assert History(cfg).status()['pending_plans'] == 1
    backend.reference = lambda explicit=None: None
    result = sync(backend, cfg, {'retry_only': True}, NOW)
    assert result['complete'] and result['recovered_plans'][0]['complete']
    assert len(backend.rows) == 2 and History(cfg).status()['pending_plans'] == 0


def test_interrupted_plan_transaction_recovers_without_partial_tasks(tmp_path, monkeypatch):
    from strathive.data.history.sync import Journal

    backend, cfg = Backend(), config(tmp_path)
    request = {'symbols': ['SH.510300', 'SZ.000001'], 'datasets': ['daily_bars'],
               'start': '2026-11-23', 'end': '2026-11-24'}
    add = Journal.add

    def interrupt_after_insert(self, *args, **kwargs):
        add(self, *args, **kwargs)
        raise KeyboardInterrupt

    with monkeypatch.context() as interrupted:
        interrupted.setattr(Journal, 'add', interrupt_after_insert)
        with pytest.raises(KeyboardInterrupt):
            sync(backend, cfg, request, NOW)
    status = History(cfg).status()
    assert status['pending_plans'] == 1 and status['batches'] == {}
    assert not backend.calls
    result = sync(backend, cfg, {'retry_only': True}, NOW)
    assert result['complete'] and len(backend.calls) == 2
    assert History(cfg).status()['pending_plans'] == 0


def test_interrupted_receipts_replay_from_running_batch(tmp_path, monkeypatch):
    from strathive.data.history.sync import Journal

    backend, cfg = Backend(), config(tmp_path)
    request = {'symbols': ['SH.510300', 'SZ.000001'], 'datasets': ['daily_bars'],
               'start': '2026-11-23', 'end': '2026-11-24'}
    status = Journal.status

    def interrupt_second_receipt(self, task, state, *args, **kwargs):
        if task['symbol'] == 'SZ.000001' and state == 'complete':
            raise KeyboardInterrupt
        return status(self, task, state, *args, **kwargs)

    with monkeypatch.context() as interrupted:
        interrupted.setattr(Journal, 'status', interrupt_second_receipt)
        with pytest.raises(KeyboardInterrupt):
            sync(backend, cfg, request, NOW)
    assert len(backend.rows) == 4
    assert History(cfg).status()['batches'] == {'running': 2}
    journal = Journal(cfg['root'])
    try:
        assert journal.db.execute('SELECT count(*) FROM coverage').fetchone()[0] == 0
    finally:
        journal.close()
    assert sync(backend, cfg, {'retry_only': True}, NOW)['complete']
    assert len(backend.rows) == 4


def test_partial_coverage_is_not_success_and_older_gaps_survive(tmp_path):
    backend, cfg = Backend(), config(tmp_path)
    original = backend.publish
    def partial(task, data):
        return {**original(task, data), 'gaps': [{'session_date': '2026-11-23', 'missing_count': 1}]}
    backend.publish = partial
    request = {'symbols': ['SH.510300'], 'datasets': ['daily_bars'], 'start': '2026-11-23', 'end': '2026-11-24'}
    assert not sync(backend, cfg, request, NOW)['complete']
    backend.publish = original
    backend.dates.append('2026-11-25')
    later = NOW + timedelta(days=1)
    request.update(start='2026-11-25', end='2026-11-25')
    assert sync(backend, cfg, request, later)['complete']
    assert backend.calls[-1]['start'] == '2026-11-23'
    assert backend.calls[-1]['end'] == '2026-11-25'


def test_factors_wait_for_all_base_publications_with_odd_batch(tmp_path):
    backend, cfg = Backend(), config(tmp_path)
    original = backend.fetch
    def fetch(task):
        if task['dataset'] == 'adj_factors':
            assert ('daily_bars', 'SH.510300', '2026-11-24') in backend.rows
        return original(task)
    backend.fetch = fetch
    assert sync(backend, cfg, {'symbols': ['SH.510300'], 'datasets': ['daily_bars', 'adj_factors'],
                              'start': '2026-11-23', 'end': '2026-11-24'}, NOW)['complete']


def test_configure_preserves_venv_interpreter_symlink(tmp_path):
    target = tmp_path / 'base-python'
    target.write_text('')
    interpreter = tmp_path / 'venv' / 'bin' / 'python'
    interpreter.parent.mkdir(parents=True)
    interpreter.symlink_to(target)
    result = CliRunner().invoke(app, ['data', 'history', 'configure', '--python', str(interpreter)])
    assert result.exit_code == 0
    assert settings.settings()['history']['python'] == str(interpreter)


def test_daily_and_minute_retries_stay_in_selected_scope(tmp_path):
    backend, cfg = Backend(), config(tmp_path)
    cfg['minute_symbols'] = ['SH.510300']
    backend.fail = True
    request = {'symbols': ['SH.510300'], 'datasets': ['minute_bars'], 'start': '2026-11-23', 'end': '2026-11-24'}
    sync(backend, cfg, request, NOW)
    backend.fail = False
    backend.calls.clear()
    sync(backend, cfg, {**request, 'datasets': ['daily_bars']}, NOW)
    assert {t['dataset'] for t in backend.calls} == {'daily_bars'}
    assert History(cfg).status()['batches']['failed'] == 1


def test_schedule_uses_current_python_xdg_and_beijing_time(tmp_path, monkeypatch):
    from strathive import schedule
    calls = []
    monkeypatch.setattr(schedule.subprocess, 'run', lambda args, **kw: calls.append(args))
    monkeypatch.setattr(schedule, 'command', lambda: ['/test/python', '-m', 'strathive'])
    assert schedule.enable('strathive-history-minute')
    root = Path(settings.config_dir()).parent / 'systemd' / 'user'
    service = (root / 'strathive-history-minute.service').read_text()
    timer = (root / 'strathive-history-minute.timer').read_text()
    assert '"/test/python" "-m" "strathive" data history run minute --scheduled' in service
    assert 'XDG_DATA_HOME=' in service and 'TimeoutStartSec=86400' in service
    assert '18:15:00 Asia/Shanghai' in timer and 'Persistent=true' in timer
    assert calls[-1][-1] == 'strathive-history-minute.timer'


def test_zero_volume_and_amount_do_not_invent_a_missing_bar():
    row = normalize(raw(volume=0, amount='0'), '1d', 1)
    assert row['volume'] == 0 and row['amount'] == '0'
    assert coverage([], ['2026-11-23'], '1d')[0]['missing_count'] == 1
    assert coverage([row], ['2026-11-23'], '1d') == []


def test_persistent_source_gaps_stop_automatic_retries(tmp_path):
    backend, cfg = Backend(), config(tmp_path)
    original = backend.publish
    def partial(task, data):
        return {**original(task, data), 'gaps': [{'session_date': '2026-11-23', 'missing_count': 1}]}
    backend.publish = partial
    request = {'symbols': ['SH.510300'], 'datasets': ['daily_bars'], 'start': '2026-11-23', 'end': '2026-11-24'}
    assert not sync(backend, cfg, request, NOW)['complete']
    for _ in range(2):
        sync(backend, cfg, {'retry_only': True}, NOW)
    count = len(backend.calls)
    sync(backend, cfg, {'retry_only': True}, NOW)
    assert len(backend.calls) == count, 'Persistent source gaps must not trigger infinite automatic retries'


def test_schedule_accepts_custom_times_and_timeout(tmp_path, monkeypatch):
    from strathive import schedule
    monkeypatch.setattr(History, 'status', lambda self: {'initialized': True})
    monkeypatch.setattr(History, 'call', lambda *args, **kwargs: {})
    monkeypatch.setattr(schedule.subprocess, 'run', lambda *args, **kwargs: None)
    result = CliRunner().invoke(app, ['data', 'history', 'schedule', '--daily-at', '17:30',
        '--minute-at', '18:30', '--retry-at', '22:00', '--timeout-hours', '24'])
    assert result.exit_code == 0, result.output
    directory = Path(settings.config_dir()).parent / 'systemd' / 'user'
    for name, at in [('daily', '17:30'), ('minute', '18:30'), ('retry', '22:00')]:
        assert f'{at}:00 Asia/Shanghai' in (directory / f'strathive-history-{name}.timer').read_text()
        assert 'TimeoutStartSec=86400' in (directory / f'strathive-history-{name}.service').read_text()
    assert settings.settings()['history']['timeout_seconds'] == 86400
    assert CliRunner().invoke(app, ['data', 'history', 'schedule']).exit_code == 0
    assert '17:30:00' in (directory / 'strathive-history-daily.timer').read_text()


def test_bounded_backfill_advances_past_completed_symbols(tmp_path):
    backend, cfg = Backend(), config(tmp_path)
    backend.universe = lambda: ['SH.510300', 'SZ.000001', 'SZ.159915']
    request = {'datasets': ['daily_bars'], 'max_batches': 1}
    for index in range(3):
        result = sync(backend, cfg, request, NOW)
        assert len(result['batches']) == 1
        assert result['continuation_needed'] == (index < 2)
    assert len({t['symbol'] for t in backend.calls}) == 3


def test_failed_only_keeps_partial_work_and_failures_retryable(tmp_path):
    backend, cfg = Backend(), config(tmp_path)
    original = backend.publish
    def partial(task, data):
        return {**original(task, data), 'gaps': [{'session_date': '2026-11-23', 'missing_count': 1}]}
    backend.publish = partial
    scope = {'datasets': ['daily_bars'], 'start': '2026-11-23', 'end': '2026-11-24'}
    sync(backend, cfg, {**scope, 'symbols': ['SH.510300']}, NOW)
    backend.fail = True
    sync(backend, cfg, {**scope, 'symbols': ['SZ.000001']}, NOW)
    count = len(backend.calls)
    for _ in range(4):
        sync(backend, cfg, {'retry_only': True, 'retry_status': 'failed'}, NOW)
    assert len(backend.calls) == count + 4
    assert {t['symbol'] for t in backend.calls[count:]} == {'SZ.000001'}
    backend.fail, backend.publish = False, original
    assert not sync(backend, cfg, {'retry_only': True, 'retry_status': 'failed'}, NOW)['complete']
    assert History(cfg).status()['batches']['partial'] == 1


def test_deferred_gaps_remain_visible_and_can_be_reopened(tmp_path):
    backend, cfg = Backend(), config(tmp_path)
    original = backend.publish
    backend.publish = lambda task, data: {**original(task, data), 'gaps': [{'session_date': '2026-11-23', 'missing_count': 1}]}
    request = {'symbols': ['SH.510300'], 'datasets': ['daily_bars'], 'start': '2026-11-23', 'end': '2026-11-24'}
    for _ in range(3):
        result = sync(backend, cfg, request, NOW)
    assert not result['complete'] and result['deferred_batches'] == 1
    count = len(backend.calls)
    sync(backend, cfg, request, NOW)
    # A new refresh may check the non-missing date, never the closed old gap.
    assert all(t['start'] > '2026-11-23' for t in backend.calls[count:])
    backend.publish = original
    assert sync(backend, cfg, {'retry_only': True, 'retry_status': 'deferred'}, NOW)['complete']
    assert History(cfg).status()['batches'].get('deferred', 0) == 0


def test_old_journal_is_upgraded_without_losing_pending_work(tmp_path):
    import sqlite3
    cfg = config(tmp_path)
    root = Path(cfg['root'])
    root.mkdir()
    with sqlite3.connect(root / 'strathive-sync.sqlite3') as db:
        db.executescript('''CREATE TABLE batch (id TEXT PRIMARY KEY, dataset TEXT, symbol TEXT,
          start TEXT, end TEXT, status TEXT, detail TEXT, updated_at TEXT);
          CREATE TABLE coverage (dataset TEXT, symbol TEXT, session_date TEXT, complete INTEGER,
          PRIMARY KEY(dataset,symbol,session_date));''')
        db.executemany('INSERT INTO batch VALUES (?,?,?,?,?,?,?,?)', [
            ('old', 'minute_bars', 'SH.510300', '2026-11-23', '2026-11-24', 'partial', '{}', NOW.isoformat()),
            ('legacy', 'daily_bars', 'SH.510300', '2026-11-23', '2026-11-24', 'running', '{}', NOW.isoformat()),
            ('factors', 'adj_factors', 'SH.510300', '2026-11-23', '2026-11-24', 'failed', '{}', NOW.isoformat())])
        db.executemany('INSERT INTO coverage VALUES (?,?,?,?)', [
            ('daily_bars', 'SH.510300', '2026-11-23', 0), ('adj_factors', 'SH.510300', '2026-11-23', 0),
            ('daily_bars', 'SH.510300', '2026-11-24', 1), ('minute_bars', 'SH.510300', '2026-11-23', 0)])
    result = sync(Backend(), cfg, {'retry_only': True}, NOW)
    assert result['complete'] and [b['id'] for b in result['batches']] == ['old']
    assert History(cfg).status()['batches'] == {'complete': 1}
    with sqlite3.connect(root / 'strathive-sync.sqlite3') as db:
        # The per-security daily/factor queue and its open receipts are gone; proven receipts stay.
        assert {r[0] for r in db.execute('SELECT id FROM batch')} == {'old'}
        assert db.execute("SELECT dataset,complete FROM coverage WHERE dataset<>'minute_bars' ORDER BY dataset").fetchall() == [('daily_bars', 1)]
        assert db.execute('PRAGMA user_version').fetchone()[0] == 2


def test_running_batches_of_a_dead_process_are_replayed(tmp_path):
    from strathive.data.history.sync import Journal
    cfg = config(tmp_path)
    Path(cfg['root']).mkdir()
    journal = Journal(cfg['root'])
    task = journal.add('minute_bars', 'SH.510300', '2026-11-23', '2026-11-24', NOW.isoformat())
    journal.status(task, 'running', {}, NOW.isoformat())
    journal.close()
    assert History(cfg).status()['batches'] == {'running': 1}
    result = sync(Backend(), cfg, {'retry_only': True}, NOW)
    assert result['complete'] and result['batches'][0]['id'] == task['id']
    assert History(cfg).status()['batches'] == {'complete': 1}


def test_scheduled_sync_waits_for_writer_then_runs(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    backend, cfg = Backend(), config(tmp_path)
    started = Event()
    request = {'symbols': ['SH.510300'], 'datasets': ['daily_bars'], 'scheduled': True}
    def run():
        started.set()
        return sync(backend, cfg, request, NOW)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with writer(cfg['root']):
            result = pool.submit(run)
            assert started.wait(1)
            assert not result.done()
        assert result.result(timeout=5)['complete']


def test_completed_only_clamps_intraday_end_and_today_only_skips(tmp_path):
    backend, cfg = Backend(), config(tmp_path)
    intraday = datetime.fromisoformat('2026-11-24T02:00:00+00:00')
    request = {'symbols': ['SH.510300'], 'datasets': ['daily_bars'], 'start': '2026-11-23',
               'end': '2026-11-24', 'completed_only': True}
    result = sync(backend, cfg, request, intraday)
    assert result['effective_end'] == '2026-11-23'
    assert backend.calls[-1]['end'] == '2026-11-23'
    assert sync(backend, cfg, {**request, 'start': '2026-11-24'}, intraday)['skipped'] == 'no_completed_sessions'


def test_source_error_offers_installed_strathive_commands(tmp_path):
    backend, cfg = Backend(), config(tmp_path)
    def failed(task):
        raise RuntimeError('TDX fetch failed: timed out (check the source with cne sources probe --only tdx_protocol)')
    backend.fetch = failed
    result = sync(backend, cfg, {'symbols': ['SH.510300'], 'datasets': ['daily_bars']}, NOW)
    message = result['batches'][0]['message']
    assert 'cne sources' not in message
    assert 'timed out' in message and 'strathive data history doctor' in message
    assert '--retry-status failed' in message


def test_clean_staging_works_after_uninstall_and_keeps_recent_or_external_files(tmp_path):
    import os
    import time
    cfg = config(tmp_path)
    settings.save({'history': {**cfg, 'enabled': False}})
    staging = Path(cfg['root']) / 'lake' / 'staging'
    old, recent = staging / 'old', staging / 'recent'
    for directory in (old, recent):
        directory.mkdir(parents=True)
        (directory / 'part.parquet').write_bytes(b'abandoned')
    past = time.time() - 25 * 3600
    for path in (old / 'part.parquet', old):
        os.utime(path, (past, past))
    external = tmp_path / 'external'
    external.mkdir()
    (staging / 'link').symlink_to(external, target_is_directory=True)
    result = CliRunner().invoke(app, ['data', 'history', 'clean-staging'])
    assert result.exit_code == 0, result.output
    assert not old.exists() and recent.exists() and external.exists()
    assert json.loads(result.output)['data']['staging_directories_removed'] == 1


def test_cli_separates_factors_and_reports_failed_scheduled_runs(monkeypatch):
    calls = []
    def call(self, action, **kwargs):
        calls.append(kwargs['request'])
        return {'complete': kwargs['request']['maximum'] is None, 'continuation_needed': True, 'failed_batches': 0}
    monkeypatch.setattr(History, 'call', call)
    runner = CliRunner()
    result = runner.invoke(app, ['data', 'sync', '--period', '1d', '--without-factors', '--max-batches', '12'])
    assert result.exit_code == 0, result.output
    assert calls[-1]['job'] == 'daily-review' and calls[-1]['maximum'] == 12
    result = runner.invoke(app, ['data', 'sync', '--period', '1d'])
    assert result.exit_code == 0
    assert calls[-1]['job'] == 'daily-all'
    monkeypatch.setattr(History, 'call', lambda *a, **kw: {'complete': False, 'failed_batches': 1})
    assert runner.invoke(app, ['data', 'sync', '--scheduled']).exit_code == 1


def test_invalid_schedule_does_not_change_configuration(monkeypatch):
    monkeypatch.setattr(History, 'status', lambda self: {'initialized': True})
    before = settings.settings()
    result = CliRunner().invoke(app, ['data', 'history', 'schedule', '--daily-at', '25:00'])
    assert isinstance(result.exception, LedgerError)
    assert settings.settings() == before


def test_all_history_units_are_stopped_on_component_uninstall(monkeypatch):
    from strathive import schedule
    directory = Path(settings.config_dir()).parent / 'systemd' / 'user'
    directory.mkdir(parents=True)
    for task in schedule.HISTORY_TASKS:
        for extension in ('service', 'timer'):
            (directory / f'strathive-history-{task}.{extension}').touch()
    calls = []
    monkeypatch.setattr(schedule.subprocess, 'run', lambda args, **kw: calls.append(args))
    schedule.disable_history()
    assert 'strathive-history-factors.timer' in calls[0]
    assert 'strathive-history-maintain.service' in calls[1]
    assert not list(directory.iterdir())


def test_plan_recovery_respects_total_batch_limit(tmp_path):
    backend, cfg = Backend(), config(tmp_path)
    backend.universe = lambda: ['SH.510300', 'SZ.000001', 'SZ.159915']
    backend.reference = lambda explicit=None: (_ for _ in ()).throw(RuntimeError('offline'))
    with pytest.raises(RuntimeError):
        sync(backend, cfg, {'datasets': ['daily_bars']}, NOW)
    backend.reference = lambda explicit=None: None
    result = sync(backend, cfg, {'retry_only': True, 'max_batches': 1}, NOW)
    assert len(backend.calls) == 1
    assert result['pending_batches'] == 2 and result['continuation_needed']
    sync(backend, cfg, {'retry_only': True, 'max_batches': 1}, NOW)
    assert len({t['symbol'] for t in backend.calls}) == 2


def test_new_base_data_reopens_deferred_factor_dates(tmp_path):
    from strathive.data.history.sync import Journal
    cfg = config(tmp_path)
    Path(cfg['root']).mkdir()
    journal = Journal(cfg['root'])
    try:
        factor = journal.add('adj_factors', 'SH.510300', '2026-11-23', '2026-11-24', NOW.isoformat())
        for _ in range(3):
            journal.record(factor, ['2026-11-23', '2026-11-24'], {'2026-11-23'})
        journal.status(factor, 'deferred', {}, NOW.isoformat())
        base = journal.add('daily_bars', 'SH.510300', '2026-11-23', '2026-11-24', NOW.isoformat())
        journal.record(base, ['2026-11-23', '2026-11-24'], set())
        assert '2026-11-23' not in journal.covered('adj_factors', 'SH.510300')
        journal.record(factor, ['2026-11-23', '2026-11-24'], {'2026-11-23'})
        journal.record(base, ['2026-11-23', '2026-11-24'], set())
        assert journal.db.execute("SELECT gap_attempts FROM coverage WHERE dataset='adj_factors' AND session_date='2026-11-23'").fetchone()[0] == 1
    finally:
        journal.close()


def test_status_reports_open_receipts_without_a_reason(tmp_path):
    from strathive.data.history.sync import Journal
    cfg = config(tmp_path)
    Path(cfg['root']).mkdir()
    journal = Journal(cfg['root'])
    journal.db.executemany('INSERT INTO coverage(dataset,symbol,session_date,complete,reason) VALUES (?,?,?,?,?)', [
        ('minute_bars', 'SH.510300', '2026-11-23', 0, ''), ('minute_bars', 'SH.510300', '2026-11-24', 0, ''),
        ('minute_bars', 'SH.510500', '2026-11-24', 0, 'missing_bar'), ('daily_bars', 'SH.510300', '2026-11-24', 1, 'suspended'),
        ('daily_bars', 'SH.510300', '2026-11-23', 1, '')])
    journal.db.commit()
    journal.close()
    status = History(cfg).status()
    assert status['unclassified_gaps'] == 2
    assert status['coverage_reasons'] == {'missing_bar': 1, 'suspended': 1}
