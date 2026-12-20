"""Date-wide synchronization contract, without vendor packages or network."""
from datetime import datetime, timedelta, timezone
import json
import os
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from strathive import schedule
from strathive.cli import app
from strathive.core.rules import LedgerError
from strathive.data.history import daily
from strathive.data.history.daily_sources import parse_daily
from strathive.data.history.provider import History

NOW = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)
DATES = ('2026-11-25', '2026-11-26', '2026-11-27', '2026-11-30',
         '2026-12-01', '2026-12-02', '2026-12-03', '2026-12-04')
STOCK = 'SZ.000001'
ETF = 'SH.510300'


def fixture_row(session, kind, **fields):
    return {'code': 'sz.000001' if kind == 'stock' else 'sh.510300', 'date': session,
            'open': '10', 'high': '11', 'low': '9', 'close': '10.12', 'volume': '100',
            'amount': '1007.1234', 'adjustflag': '3', 'tradestatus': '1', **fields}


class Backend:
    def __init__(self, root):
        self.root = root
        self.config = {'root': str(root), 'warn_gb': 0, 'pause_gb': 0}
        self.pl = SimpleNamespace(DataFrame=list)
        self.lake = SimpleNamespace(snapshot=lambda: len(self.publications))
        self.halts, self.rows, self.factor_rows = {}, {}, {}
        self.publications = []
        self.crash = False
        current = root / 'current-symbols.json'
        current.write_text(json.dumps([STOCK, ETF]))
        os.utime(current, (NOW.timestamp(), NOW.timestamp()))

    def reference(self, *, lock):
        pass

    def sessions(self, start, end):
        return [d for d in DATES if start <= d <= end]

    def daily_universe(self, date):
        return {STOCK: 'stock', ETF: 'etf'}

    def daily_coverage(self, names, session):
        return ({s: self.rows[s, session] for s in names if (s, session) in self.rows},
                {s: self.halts[s, session] for s in names if (s, session) in self.halts and (s,session) not in self.rows})

    def put(self, dataset, rows, *, message):
        table = self.rows if dataset == 'daily_bars' else self.factor_rows
        for row in rows:
            code, market = row['symbol'].split('.')
            table[(f'{market}.{code}', str(row['trade_date']))] = row
        self.publications.append(message)
        if self.crash:
            raise KeyboardInterrupt
        return self.lake.snapshot()

    def record_bulk_halts(self, names, session, raw, now):
        for security in names:
            self.halts[security, session] = 'suspended'

    def repair_daily(self, securities, session):
        return {}

    def prefetch_daily_evidence(self, security, session):
        return None

    def factor_inputs(self, session, prior):
        symbols = {s for s, d in self.rows if d == session}
        return symbols, {k: r for k,r in self.factor_rows.items() if k[1] in (session, prior)}

    def factor_series(self, security):
        return (DATES[0], DATES[-1]), ('1.5', '2')

    def backfill_inventory(self, start, end):
        return {'daily_bars': len(self.rows)}

    def backfill_symbols(self, start, end):
        return {s for s, d in self.rows if start <= d <= end}

    def missing_factor_dates(self, securities, start, end):
        return {s: sorted(d for name,d in self.rows if s==name and start<=d<=end and (s,d) not in self.factor_rows)
                for s in securities}


@pytest.fixture
def upstream(tmp_path, monkeypatch):
    backend = Backend(tmp_path)
    calls = []

    def fetch(kind, session):
        calls.append((kind, session))
        return [] if kind == 'events' else [fixture_row(session, kind)]

    monkeypatch.setattr(daily, 'baostock', fetch)
    return backend, calls


def test_schedule_today_first_review_reads_previous_four_and_is_idempotent(upstream):
    backend, calls = upstream
    today = daily.run(backend, NOW, job='daily')
    assert today['complete'] and not today['review_complete']
    assert [name for name, _ in calls] == ['stock', 'etf']
    review = daily.run(backend, NOW, job='review')
    assert review['review_complete'] and 'verified_through' not in review
    assert len(calls) == 10
    assert {d for _, d in calls} == set(DATES[-5:])
    daily.run(backend, NOW, job='daily')
    daily.run(backend, NOW, job='review')
    assert len(calls) == len(backend.publications) == 10


def test_sdk_zero_placeholders_and_invalid_snapshot():
    session = DATES[-1]
    assert parse_daily([fixture_row(session, 'stock', tradestatus='0', volume='', amount='')],
                       session, 'stock', NOW)[1] == {STOCK}
    assert parse_daily([fixture_row(session, 'etf', volume='0', amount='0')],
                       session, 'etf', NOW)[2] == {ETF}
    with pytest.raises(LedgerError):
        parse_daily([fixture_row(DATES[-2], 'stock')], session, 'stock', NOW)


def test_partial_batch_retries_only_failed_class(upstream, monkeypatch):
    backend, calls = upstream
    original = daily.baostock

    def fetch(kind, date):
        if kind == 'etf':
            calls.append((kind, date))
            raise LedgerError('history_source_not_ready', 'no data yet')
        return original(kind, date)

    monkeypatch.setattr(daily, 'baostock', fetch)
    result = daily.run(backend, NOW, job='daily')
    assert not result['complete'] and result['failed_batches'] == 1
    assert (STOCK, DATES[-1]) in backend.rows and (ETF, DATES[-1]) not in backend.rows
    monkeypatch.setattr(daily, 'baostock', original)
    later = NOW + timedelta(minutes=10)
    assert daily.Daily(backend, later).daily(retry=True, maximum=1)['target_daily_complete']
    assert calls.count(('stock', DATES[-1])) == 1


def test_recovers_committed_data_from_staging_without_second_request(upstream):
    backend, calls = upstream
    key = (DATES[-1], DATES[-1], 'stock')
    backend.crash = True
    with pytest.raises(KeyboardInterrupt):
        daily.Daily(backend, NOW).check(key)
    backend.crash = False
    result = daily.Daily(backend, NOW + timedelta(minutes=1)).check(key)
    assert result['state'] == 'complete' and result['written'] == 0
    assert len(backend.publications) == len(calls) == 1


def test_verified_halt_and_confirmation_of_same_source_revision(upstream, monkeypatch):
    backend, calls = upstream
    session = DATES[-1]
    first = daily.Daily(backend, NOW)
    first.check((session, session, 'stock'))
    monkeypatch.setattr(daily, 'baostock', lambda kind,date: [fixture_row(date, kind, close='10.15')])
    check = daily.Daily(backend, NOW + timedelta(minutes=5))
    assert check.check(('2026-12-07', session, 'stock'))['state'] == 'partial'
    assert backend.rows[STOCK, session]['close'] == '10.12'
    assert check.check(('2026-12-08', session, 'stock'))['state'] == 'complete'
    assert backend.rows[STOCK, session]['close'] == '10.15'
    monkeypatch.setattr(daily, 'baostock', lambda kind,date:
                        [fixture_row(date, kind, tradestatus='0', amount='', volume='')])
    assert check.check((session, DATES[-2], 'stock'))['state'] == 'complete'
    assert (STOCK, DATES[-2]) in backend.halts and (STOCK, DATES[-2]) not in backend.rows


def test_factor_refresh_requires_event_anchor_and_reuses_unchanged(upstream, monkeypatch):
    backend, _ = upstream
    for current in (DATES[-2], DATES[-1]):
        daily.Daily(backend, NOW).check((current,current,'stock'))
    backend.factor_rows[(STOCK, DATES[-2])] = {'source': 'sina', 'factor': '1.5'}
    series_calls = []
    monkeypatch.setattr(backend, 'factor_series', lambda security: (series_calls.append(security) or ((DATES[0],), ('1.5',))))
    run = daily.Daily(backend, NOW)
    result,_ = run.factor_day(DATES[-1], 1, {}, float('inf'))
    assert result['complete'] and not series_calls
    monkeypatch.setattr(daily, 'baostock', lambda kind,date: [{'code': 'sz.000001', 'dividOperateDate': date}])
    result,_ = daily.Daily(backend, NOW + timedelta(days=1)).factor_day(DATES[-1], 1, {}, float('inf'), audit=True)
    assert not result['complete'] and result['pending_sample'] == [STOCK]


def test_backfill_inventory_and_fixed_cursor_are_restartable(upstream):
    backend, calls = upstream
    run = daily.Daily(backend, NOW)
    preview = run.backfill(start=DATES[-2])
    assert preview['trade_days'] == 2 and len(calls) == 0
    result = run.backfill(plan=preview['plan'], apply=True, maximum=2)
    assert result['dates_remaining'] == 1
    result = run.backfill(plan=preview['plan'], apply=True, maximum=2)
    assert result['complete'] and len(calls) == 4
    assert len(backend.factor_rows) == 4


def test_all_timer_overrides_and_each_manual_cli_entry(monkeypatch):
    calls = []
    monkeypatch.setattr(History, 'status', lambda self: {'initialized': True})
    monkeypatch.setattr(History, 'call', lambda self, action, **kwargs: calls.append((action, kwargs)) or {'complete': True})
    monkeypatch.setattr(schedule, 'enable', lambda name, options: calls.append((name, options)) or True)
    expected = ['15:45','17:45','17:55','18:25','18:20','18:50','20:15','08:15','03:40']
    runner = CliRunner()
    tokens = ['data', 'history', 'schedule']
    for name, at in zip(schedule.HISTORY_TASKS, expected, strict=True):
        tokens.extend([f'--{name}-at', at])
    assert runner.invoke(app, tokens).exit_code == 0
    for name, at in zip(schedule.HISTORY_TASKS, expected, strict=True):
        options = next(result for task, result in calls if task == f'strathive-history-{name}')
        assert options[f'{name}_at'] == at
        assert runner.invoke(app, ['data','history','run',name]).exit_code == 0
        if name == 'indices':
            assert calls[-1] == ('index_sync', {'request': {'symbols': None, 'start': None, 'scheduled': False}})
        else:
            assert calls[-1][1]['request']['job'] == name


def test_quote_uses_dated_closing_snapshot_without_waiting_for_realtime(tmp_path, monkeypatch):
    from strathive.data.service import Data

    (tmp_path / 'latest-close-snapshot.json').write_text(json.dumps({'session_date': DATES[-1], 'rows': [{
        'symbol': STOCK, 'session_date': DATES[-1], 'close': '10.20', 'quote_stage': 'closed',
        'as_of': '2026-12-04T15:00:00+08:00', 'retrieved_at': '2026-12-04T15:35:00+08:00'}]}))
    quote = Data(config={'providers': {}, 'history': {'root': str(tmp_path)}}, providers={}, clock=lambda: NOW)
    calls = []
    monkeypatch.setattr(quote, '_fetch', lambda mode, names: calls.append(names) or ({}, {}, {}))
    value = quote.quotes([STOCK])['prices'][STOCK]
    assert calls == [set()]
    assert value['kind'] == 'close' and value['quote_stage'] == 'closed'
    assert value['as_of'] == '2026-12-04T15:00:00+08:00'
    assert quote._close_snapshot({STOCK}, NOW + timedelta(days=1)) == {}


def test_repeated_successful_cohort_absence_defers_without_hiding_gap(upstream, monkeypatch):
    backend, _ = upstream
    names = {f'SZ.00000{index}': 'stock' for index in range(10)}
    monkeypatch.setattr(backend, 'daily_universe', lambda session: names)
    monkeypatch.setattr(daily, 'baostock', lambda kind, session: [
        fixture_row(session, kind, code=f'sz.00000{index}') for index in range(1,10)])
    session = DATES[-1]
    for observed in ('2026-12-04', '2026-12-07', '2026-12-08'):
        data = daily.Daily(backend, NOW)
        summary = data.check((observed, session, 'stock'))
        assert summary['state'] == 'partial' and summary['gaps'] == 1
    with data.journal() as db:
        assert db.execute('SELECT symbol,attempts,due_at FROM daily_gap').fetchall() == [('SZ.000000',3,'')]


def test_repair_checks_independent_evidence_before_tdx(upstream, monkeypatch):
    backend, _ = upstream
    session = DATES[-1]
    day_sync = daily.Daily(backend, NOW)
    with day_sync.journal() as db:
        db.execute("""INSERT INTO daily_gap(session_date,kind,symbol,reason,due_at)
                      VALUES (?,'etf',?,'source_absence_unconfirmed',?)""", (session, ETF, day_sync.stamp()))
    monkeypatch.setattr(backend, 'prefetch_daily_evidence',
                        lambda security, date: backend.halts.update({(security, date): 'no_print'}))
    def unexpected(*args):
        pytest.fail('Confirmed no-print sessions must not request a TDX bar')
    monkeypatch.setattr(backend, 'repair_daily', unexpected)
    day_sync.repair(session, maximum=12)
    with day_sync.journal() as db:
        assert db.execute('SELECT count(*) FROM daily_gap').fetchone() == (0,)


def test_reopening_exemptions_uses_the_coverage_key():
    import sqlite3
    db = sqlite3.connect(':memory:')
    db.execute('''CREATE TABLE coverage (dataset TEXT, symbol TEXT, session_date TEXT, complete INTEGER,
                  gap_attempts INTEGER, reason TEXT, evidence TEXT, PRIMARY KEY(dataset,symbol,session_date))''')
    plan = ' '.join(row[-1] for row in db.execute('EXPLAIN QUERY PLAN ' + daily.REOPEN_EXEMPTIONS, ('SH.600000', DATES[-1])))
    assert 'SCAN' not in plan and 'USING' in plan, plan
    db.executemany('INSERT INTO coverage VALUES (?,?,?,1,2,?,?)',
                   [(d, STOCK, DATES[-1], 'suspended', 'proof') for d in ('daily_bars', 'minute_bars', 'adj_factors')])
    db.execute(daily.REOPEN_EXEMPTIONS, (STOCK, DATES[-1]))
    assert dict(db.execute('SELECT dataset,complete FROM coverage')) == {'daily_bars': 1, 'minute_bars': 0, 'adj_factors': 0}


def test_worker_group_is_reaped_on_timeout(tmp_path):
    import subprocess, sys, time
    from strathive.data.history.provider import run_isolated
    marker = tmp_path / 'pid'
    code = ("import os,subprocess,sys,time;"
            "c=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']);"
            f"open({str(marker)!r},'w').write(str(c.pid));time.sleep(60)")
    with pytest.raises(subprocess.TimeoutExpired):
        run_isolated([sys.executable, '-c', code], env=os.environ, timeout=2)
    grandchild = int(marker.read_text())
    for _ in range(50):
        try:
            os.kill(grandchild, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        raise AssertionError('worker descendants survived the timeout')


def test_terminated_parent_takes_the_worker_with_it(tmp_path):
    import signal, subprocess, sys, time
    marker = tmp_path / 'pid'
    worker = tmp_path / 'worker.py'
    worker.write_text(f"import os,time\nopen({str(marker)!r},'w').write(str(os.getpid()))\ntime.sleep(60)\n")
    parent = tmp_path / 'parent.py'
    parent.write_text("import os,sys\nfrom strathive.data.history.provider import run_isolated\n"
                      f"run_isolated([sys.executable, {str(worker)!r}], env=os.environ, timeout=60)\n")
    process = subprocess.Popen([sys.executable, str(parent)], env={**os.environ, 'PYTHONPATH': 'src'})
    for _ in range(100):
        if marker.exists() and marker.read_text():
            break
        time.sleep(0.1)
    pid = int(marker.read_text())
    process.send_signal(signal.SIGTERM)
    process.wait(timeout=10)
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.1)
    raise AssertionError('worker outlived its terminated parent')


def seed_gaps(day_sync, rows):
    with day_sync.journal() as db:
        db.executemany("""INSERT INTO daily_gap(session_date,kind,symbol,reason,attempts,due_at,candidate,detail)
                          VALUES (?,?,?,?,?,?,?,?)""", rows)


@pytest.mark.parametrize('reason', ['source_absence_unconfirmed', 'source_conflict', 'conflicting_evidence', 'missing_bar'])
def test_every_gap_reason_stops_after_three_retries_and_keeps_its_reason(upstream, monkeypatch, reason):
    backend, _ = upstream
    session = DATES[-1]
    data = daily.Daily(backend, NOW)
    seed_gaps(data, [(session, 'stock', STOCK, reason, 0, data.stamp(), 'fp', '')])
    monkeypatch.setattr(backend, 'prefetch_daily_evidence', lambda *a: None)
    monkeypatch.setattr(backend, 'repair_daily', lambda *a: {})
    for expected in (1, 2, 3):
        with data.journal() as db:
            db.execute("UPDATE daily_gap SET due_at=?", (data.stamp(),))
        data.repair(session, maximum=12)
        with data.journal() as db:
            attempts, due = db.execute('SELECT attempts,due_at FROM daily_gap').fetchone()
        assert attempts == expected
    assert due == ''
    data.repair(session, maximum=12)
    with data.journal() as db:
        assert db.execute('SELECT reason,attempts FROM daily_gap').fetchall() == [(reason, 3)]


def test_gaps_summary_filters_and_keyset_pages(upstream, monkeypatch):
    backend, _ = upstream
    data = daily.Daily(backend, NOW)
    rows = [(DATES[-1 - i % 3], 'stock' if i % 2 else 'etf', f'SZ.{i:06}', 'missing_bar' if i % 4 else 'source_conflict',
             3 if i % 5 == 0 else 1, '' if i % 5 == 0 else data.stamp(), 'fp', '') for i in range(23)]
    seed_gaps(data, rows)
    total = data.gaps(summary=True)
    assert total['total'] == 23 and set(total['reasons']) == {'missing_bar', 'source_conflict'}
    assert sum(v['final'] for v in total['reasons'].values()) == len([r for r in rows if r[5] == ''])
    assert data.gaps(summary=True, state='final', kind='stock')['total'] == len([r for r in rows if r[5] == '' and r[1] == 'stock'])
    seen, cursor, pages = [], None, 0
    while True:
        page = data.gaps(reason='missing_bar', limit=4, cursor=cursor)
        pages += 1
        seen += [(r['session_date'], r['kind'], r['symbol']) for r in page['rows']]
        assert page['total'] == len([r for r in rows if r[3] == 'missing_bar'])
        cursor = page['next_cursor']
        if not cursor:
            break
    assert len(seen) == len(set(seen)) == page['total'] and pages == -(-page['total'] // 4)
    assert seen == sorted(seen, key=lambda k: (tuple(-ord(c) for c in k[0]), k[1], k[2]))
    with pytest.raises(LedgerError):
        data.gaps(cursor='not-a-cursor')
    with pytest.raises(LedgerError):
        data.gaps(limit=501)


def test_gap_values_are_recorded_and_old_rows_are_read_from_the_lake(upstream, monkeypatch):
    backend, _ = upstream
    session = DATES[-1]
    backend.rows[STOCK, session] = {'open': '10', 'high': '11', 'low': '9', 'close': '10', 'volume': '100',
                                    'amount': '1000', 'source': 'tdx_protocol'}
    monkeypatch.setattr(daily, 'baostock', lambda kind, date: [fixture_row(date, kind)] if kind == 'stock' else [])
    monkeypatch.setattr(backend, 'daily_universe', lambda date: {STOCK: 'stock'})
    data = daily.Daily(backend, NOW)
    assert data.check((session, session, 'stock'))['gaps'] == 1
    row = data.gaps()['rows'][0]
    assert row['reason'] == 'source_conflict' and row['old']['source'] == 'tdx_protocol'
    assert row['new']['close'] == '10.12' and row['new']['source'] == 'baostock_daily'
    # A row written before values were stored: old side comes from the lake.
    with data.journal() as db:
        db.execute("UPDATE daily_gap SET detail=''")
    old = data.gaps()['rows'][0]
    assert old['old']['close'] == '10' and old['new'] == 'unavailable' and old['candidate_fingerprint']


def test_report_counts_cells_gaps_and_unchecked_ranges(upstream, monkeypatch):
    backend, _ = upstream
    daily.run(backend, NOW, job='daily')
    daily.run(backend, NOW, job='review')
    data = daily.Daily(backend, NOW)
    seed_gaps(data, [(DATES[-1], 'stock', 'SZ.000009', 'missing_bar', 3, '', 'fp', '')])
    report = data.report(DATES[0], DATES[-1])
    assert report['window']['trading_days'] == len(DATES)
    # Only the five most recent days were checked.
    assert report['unchecked'] == {'days': 3, 'ranges': [[DATES[0], DATES[2]]]}
    assert report['kinds']['stock']['expected_cells'] == 5 and report['kinds']['etf']['expected_cells'] == 5
    assert report['kinds']['stock']['gap_cells'] == 1 and report['kinds']['stock']['covered_cells'] == 4
    assert report['kinds']['stock']['gaps'] == {'missing_bar': {'retrying': 0, 'final': 1}}
    assert report['total']['expected_cells'] == 10 and report['total']['completeness'] == 0.9
    assert report['by_year']['2026']['gap_cells'] == 1
    default = data.report()
    assert default['window']['end'] == DATES[-1] and default['window']['start'] == DATES[0]


def test_preopen_gate_is_the_target_day_and_exit_code_follows(upstream, monkeypatch):
    backend, _ = upstream
    daily.run(backend, NOW, job='daily')
    daily.run(backend, NOW, job='review')
    data = daily.Daily(backend, NOW)
    # An older day is left open; the target day is complete.
    with data.journal() as db:
        db.execute("UPDATE daily_check SET state='failed',due_at='9999' WHERE session_date=? AND kind='stock'", (DATES[-3],))
    ready = daily.run(backend, NOW, job='preopen')
    assert ready['complete'] and ready['warnings']['earlier_open_dates'] == [DATES[-3]]
    assert ready['warnings'] == {'earlier_open_dates': [DATES[-3]]}
    monkeypatch.setattr(History, 'call', lambda self, action, **kw: ready)
    assert CliRunner().invoke(app, ['data', 'history', 'run', 'preopen']).exit_code == 0
    monkeypatch.setattr(History, 'call', lambda self, action, **kw: {**ready, 'complete': False})
    assert CliRunner().invoke(app, ['data', 'history', 'run', 'preopen']).exit_code == 1


def test_legacy_queue_is_retired_when_collection_opens_the_journal(upstream):
    backend, _ = upstream
    from strathive.data.history.sync import Journal
    journal = Journal(backend.root)
    for dataset in ('daily_bars', 'adj_factors', 'minute_bars'):
        task = journal.add(dataset, STOCK, DATES[0], DATES[1], NOW.isoformat())
        journal.status(task, 'failed', {}, NOW.isoformat())
        journal.db.execute('INSERT INTO coverage(dataset,symbol,session_date,complete) VALUES (?,?,?,0)', (dataset, STOCK, DATES[0]))
    journal.db.commit()
    journal.close()
    data = daily.Daily(backend, NOW)
    with data.journal() as db:
        assert {r[0] for r in db.execute('SELECT dataset FROM batch')} == {'minute_bars'}
        assert {r[0] for r in db.execute('SELECT dataset FROM coverage')} == {'minute_bars'}


def test_scoped_daily_and_factor_sync_is_retired(monkeypatch):
    calls = []
    monkeypatch.setattr(History, 'call', lambda self, action, **kw: calls.append((action, kw)) or {'complete': True, 'failed_batches': 0})
    runner = CliRunner()
    for period in ('1d', 'factors', 'all'):
        result = runner.invoke(app, ['data', 'sync', '--period', period, '--security', 'SH.600000'])
        assert result.exit_code != 0 and 'backfill' in str(result.exception)
    assert not calls
    assert runner.invoke(app, ['data', 'sync', '--period', '1m', '--security', 'SH.600000']).exit_code == 0
    assert calls[-1][1]['request']['datasets'] == ['minute_bars']


@pytest.mark.parametrize(('volume', 'amount', 'state'), [
    ('2509947', '33643858.27', 'complete'),
    ('2510000', '33643858.27', 'complete'),
    ('2509947', '33643956.00', 'complete'),
    ('2510901', '33643856.00', 'partial'),
    ('2509947', '33646356.01', 'partial'),
])
def test_review_only_accepts_small_cross_source_differences(upstream, monkeypatch, volume, amount, state):
    backend, _ = upstream
    session = DATES[-1]
    old = {'source': 'tdx_protocol', 'open': '13.28', 'high': '13.58', 'low': '13.13', 'close': '13.55',
           'volume': '2509900', 'amount': '33643856.00'}
    backend.rows[STOCK, session] = old
    monkeypatch.setattr(daily, 'baostock', lambda kind, date: [fixture_row(
        date, kind, open='13.2800', high='13.58', low='13.13', close='13.55', volume=volume, amount=amount)])
    data = daily.Daily(backend, NOW)
    assert data.check((session, session, 'stock'))['state'] == state
    assert backend.rows[STOCK, session] == old and not backend.publications


@pytest.mark.parametrize(('old_volume', 'new_volume', 'old_amount', 'new_amount'), [
    ('2509900', '2509947', '33643856.00', '33643858.27'),
    ('6565800', '6565866', '67752368.0', '67752363.8'),
    ('4374500', '4374524', '37317928.0', '37317925.64'),
    ('87066400', '87066500', '174260320.0', '174260319.0'),
    ('793900', '793940', '2479484.00', '2479483.60'),
    ('200000', '200921', '410000', '412005'),
])
def test_issue_21_reported_pairs_match_in_both_directions(old_volume, new_volume, old_amount, new_amount):
    old = {'source': 'tdx_protocol', 'open': '10', 'high': '11', 'low': '9', 'close': '10.12',
           'volume': old_volume, 'amount': old_amount}
    new = {**old, 'source': daily.BAO, 'open': '10.0000', 'volume': new_volume, 'amount': new_amount}
    assert daily.comparable(old, new) and daily.comparable(new, old)
    assert not daily.comparable({**old, 'volume': '10000'}, {**new, 'volume': '10101'})
    assert not daily.comparable({**old, 'volume': '0'}, {**new, 'volume': '1'})
    assert not daily.comparable({**old, 'volume': '200001'}, {**new, 'volume': '200040'})
    assert not daily.comparable({**old, 'source': 'other'}, new)


def test_fill_keeps_verified_price_conflict(upstream, monkeypatch):
    backend, _ = upstream
    session = DATES[-1]
    backend.rows[STOCK, session] = {'source': 'tdx_protocol', 'open': '10', 'high': '11', 'low': '9',
                                    'close': '10', 'volume': '100', 'amount': '1000'}
    data = daily.Daily(backend, NOW)
    data.check((session, session, 'stock'))
    previous = data.gaps(reason='source_conflict')['rows'][0]
    plan = data.backfill(start=session)['plan']
    assert data.backfill(plan=plan, apply=True)['gaps'] == 1
    assert data.gaps(reason='source_conflict')['rows'] == [previous]


def test_backfill_stops_on_transport_error_and_resumes_same_plan(upstream, monkeypatch):
    backend, calls = upstream
    fetch = daily.baostock
    monkeypatch.setattr(daily, 'sleep', lambda _: None)

    def transport_error(kind, date):
        if kind == 'etf':
            calls.append((kind, date))
            raise LedgerError('history_source_failed', 'transport error')
        return fetch(kind, date)

    monkeypatch.setattr(daily, 'baostock', transport_error)
    data = daily.Daily(backend, NOW)
    plan = data.backfill(start=DATES[-2], full_review=True)['plan']
    first = data.backfill(plan=plan, apply=True)
    assert first['dates_remaining'] == 2 and first['cursor'] is None and first['failed_batches'] == 1
    assert calls == [('stock', DATES[-1]), ('etf', DATES[-1]), ('etf', DATES[-1])]
    during = daily.Daily(backend, NOW + timedelta(minutes=1)).backfill(plan=plan, apply=True)
    assert during['dates_remaining'] == 2 and during['cursor'] is None
    assert during['retry_at'] == first['retry_at']
    assert len(calls) == 3
    monkeypatch.setattr(daily, 'baostock', fetch)
    after = daily.Daily(backend, NOW + timedelta(minutes=11)).backfill(plan=plan, apply=True)
    assert after['complete'] and calls.count(('stock', DATES[-1])) == 1


def test_backfill_repairs_cooldown_failures_behind_saved_cursor(upstream):
    backend, calls = upstream
    data = daily.Daily(backend, NOW)
    plan = data.backfill(start=DATES[-2], full_review=True)['plan']
    with data.journal() as db:
        db.execute('UPDATE daily_backfill SET cursor=? WHERE id=?', (DATES[-2], plan))
        db.executemany("INSERT INTO daily_check(observed_on,session_date,kind,state,detail) VALUES (?,?,?,'failed',?)",
                       [(f'backfill:{plan}', session, kind, '{"code":"history_source_cooldown"}')
                        for session in DATES[-2:] for kind in ('stock', 'etf')])
    assert data.backfill(plan=plan)['dates_remaining'] == 2
    result = data.backfill(plan=plan, apply=True)
    assert result['complete'] and result['dates_remaining'] == 0 and len(calls) == 4
    assert data.report(*DATES[-2:])['unchecked']['days'] == 0


def test_upgrade_settles_rounding_gaps_and_queues_only_missing_evidence(upstream):
    backend, calls = upstream
    data = daily.Daily(backend, NOW)
    first, last = DATES[-2:]
    old = {'source': 'tdx_protocol', 'open': '13.28', 'high': '13.58', 'low': '13.13', 'close': '13.55',
           'volume': '2509900', 'amount': '33643856.00'}
    new = {**old, 'source': daily.BAO, 'open': '13.2800', 'volume': '2510000', 'amount': '33643956.00'}
    different_price = {**new, 'close': '13.54'}
    backend.rows[STOCK, first] = old
    detail = json.dumps({'expected': 1, 'covered': 0, 'gaps': 1})
    with data.journal() as db:
        db.execute('PRAGMA user_version=3')  # v0.2.7 already ran the first conflict migration.
        db.executemany('INSERT INTO daily_check(observed_on,session_date,kind,state,detail) VALUES (?,?,?,?,?)',
                       [(last, first, 'stock', 'partial', detail), (last, first, 'etf', 'complete', '{}'),
                        (last, last, 'stock', 'partial', detail), (last, last, 'etf', 'partial', detail)])
    seed_gaps(data, [
        (first, 'stock', STOCK, 'source_conflict', 3, '', daily.fingerprint(new),
         json.dumps({'old': old, 'new': new})),
        (last, 'stock', STOCK, 'source_conflict', 0, data.stamp(), daily.fingerprint(different_price),
         json.dumps({'old': old, 'new': different_price})),
        (last, 'etf', ETF, 'source_conflict', 2, data.stamp(), daily.fingerprint(new), ''),
    ])
    data.recover_source_conflicts()
    data.recover_source_conflicts()
    assert calls == backend.publications == []
    assert backend.rows[STOCK, first] == old
    assert data.gaps(summary=True)['total'] == 2
    with data.journal() as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == 4
        assert db.execute("SELECT complete FROM coverage WHERE session_date=? AND symbol=?",
                          (first, STOCK)).fetchone() == (1,)
        assert db.execute("SELECT state FROM daily_check WHERE session_date=? AND kind='stock'", (first,)).fetchone() == ('complete',)
    assert [(job[1], job[2]) for job in data._work(last, retry=True)] == [(last, 'etf')]


def test_small_baostock_revision_still_requires_confirmation(upstream, monkeypatch):
    backend, _ = upstream
    session = DATES[-1]
    data = daily.Daily(backend, NOW)
    data.check((session, session, 'stock'))
    monkeypatch.setattr(daily, 'baostock',
                        lambda kind, date: [fixture_row(date, kind, amount='1007.13')])
    assert data.check(('2026-12-05', session, 'stock'))['state'] == 'partial'
    assert data.gaps()['rows'][0]['reason'] == 'pending_revision'
    assert data.check(('2026-12-06', session, 'stock'))['state'] == 'complete'


def test_manual_retry_honors_larger_batch_budget_and_prefers_unchecked(upstream):
    backend, calls = upstream
    target = DATES[-1]
    data = daily.Daily(backend, NOW)
    with data.journal() as db:
        db.execute("""INSERT INTO daily_check(observed_on,session_date,kind,state,detail)
                    VALUES (?,?,'stock','partial',?)""",
                   (DATES[-2], DATES[-2], '{"expected":1}'))
        db.executemany("INSERT INTO daily_check(observed_on,session_date,kind,state) VALUES (?,?,?,'pending')",
                       [(target, session, kind) for session in DATES for kind in ('stock', 'etf')])
    result = daily.run(backend, NOW, job='retry', maximum=15)
    checked = [call for call in calls if call[0] != 'events']
    assert len(checked) == 15 and checked[:2] == [('stock', target), ('etf', target)]
    assert ('stock', DATES[-2]) not in checked
    work = result['daily_work']
    assert work['elapsed_seconds'] >= 0
    assert {key: value for key, value in work.items() if key != 'elapsed_seconds'} == {
        'eligible': 16, 'attempted': 15, 'remaining': 1, 'stop_reason': 'batch_limit', 'baostock_requests': 15,
        'time_budget_seconds': 480,
    }
    assert result['continuation_needed']


@pytest.mark.parametrize(('minutes', 'attempted', 'stop'), [
    (None, 20, 'deadline'),
    (12, 25, 'batch_limit'),
])
def test_manual_retry_time_budget_changes_work_done(upstream, monkeypatch, minutes, attempted, stop):
    from datetime import date

    backend, _ = upstream
    target = DATES[-1]
    now = 0

    def fetch(kind, session):
        nonlocal now
        if kind == 'events':
            return []
        now += 25
        return [fixture_row(session, kind)]

    monkeypatch.setattr(daily, 'monotonic', lambda: now)
    monkeypatch.setattr(daily, 'baostock', fetch)
    dates = [(date.fromisoformat(target) - timedelta(days=i)).isoformat() for i in range(15)]
    data = daily.Daily(backend, NOW)
    with data.journal() as db:
        db.executemany("INSERT INTO daily_check(observed_on,session_date,kind,state) VALUES (?,?,?,'pending')",
                       [(target, session, kind) for session in dates for kind in ('stock', 'etf')])
    options = {'time_budget_minutes': minutes} if minutes is not None else {}
    work = daily.run(backend, NOW, job='retry', maximum=25, **options)['daily_work']
    assert work['attempted'] == attempted and work['remaining'] == 30 - attempted
    assert work['stop_reason'] == stop and work['time_budget_seconds'] == (minutes or 8) * 60


def test_retry_time_budget_cli_is_manual_only(monkeypatch):
    sent = []
    monkeypatch.setattr(History, 'call', lambda self, action, **kw: sent.append(kw['request']) or {'complete': True})
    runner = CliRunner()
    command = ['data', 'history', 'run']
    assert runner.invoke(app, [*command, 'retry', '--time-budget-minutes', '30']).exit_code == 0
    assert sent[0]['time_budget_minutes'] == 30
    for options in (['retry', '--scheduled', '--time-budget-minutes', '30'],
                    ['preopen', '--time-budget-minutes', '30'],
                    ['retry', '--time-budget-minutes', '121']):
        assert runner.invoke(app, [*command, *options]).exit_code != 0
    assert len(sent) == 1


def test_final_conflict_stays_final_on_a_changed_batch_observation(upstream, monkeypatch):
    backend, calls = upstream
    session = DATES[-1]
    old = parse_daily([fixture_row(session, 'stock')], session, 'stock', NOW)[0][STOCK]
    backend.rows[STOCK, session] = old
    data = daily.Daily(backend, NOW)
    seed_gaps(data, [(session, 'stock', STOCK, 'pending_revision', 3, '', 'old-candidate', '')])
    monkeypatch.setattr(daily, 'baostock', lambda kind, date: [fixture_row(date, kind, close='10.20')])
    for observation in ('2026-12-05', '2026-12-06'):
        assert data.check((observation, session, 'stock'))['state'] == 'partial'
    assert backend.rows[STOCK, session] == old
    gap = data.gaps()['rows'][0]
    assert gap['state'] == 'final' and gap['attempts'] == 3
    # A subsequent observation without this security must retain the conflict evidence.
    key = ('2026-12-07', session, 'stock')
    data.reconcile(key, {STOCK}, {}, set(), set(), [fixture_row(session, 'stock', code='sh.600519')])
    assert data.gaps()['rows'][0] == gap
    monkeypatch.setattr(daily, 'baostock', lambda *args: pytest.fail('final revision scheduled a market request'))
    monkeypatch.setattr(backend, 'repair_daily', lambda *args: pytest.fail('final cell scheduled a targeted request'))
    data.repair(session, maximum=12)
    assert not data.daily(session, retry=True)['continuation_needed']
    assert data.gaps()['rows'][0] == gap


def test_normal_batch_can_fill_final_missing_cell(upstream):
    backend, calls = upstream
    session = DATES[-1]
    data = daily.Daily(backend, NOW)
    seed_gaps(data, [(session, 'stock', STOCK, 'source_absence_unconfirmed', 3, '', '', '')])
    assert data.check((session, session, 'stock'))['state'] == 'complete'
    assert calls == [('stock', session)] and (STOCK, session) in backend.rows
    assert not data.gaps()['rows']


def test_final_only_backfill_remains_incomplete_but_stops_scheduling(upstream):
    backend, calls = upstream
    session = DATES[-1]
    data = daily.Daily(backend, NOW)
    plan = data.backfill(start=session)['plan']
    with data.journal() as db:
        db.executemany("""INSERT INTO daily_check(observed_on,session_date,kind,state)
                          VALUES (?,?,?,'partial')""", [(f'backfill:{plan}', session, kind) for kind in ('stock', 'etf')])
    seed_gaps(data, [(session, 'stock', STOCK, 'source_absence_unconfirmed', 3, '', '', '')])
    result = data.backfill(plan=plan, apply=True)
    assert not result['complete'] and not result['continuation_needed'] and result['gaps'] == 1
    assert result['dates_remaining'] == 0 and data.resume_backfill() is None
    assert calls == []


def test_new_fill_plan_does_not_fetch_to_chase_final_cells(upstream):
    backend, calls = upstream
    session = DATES[-1]
    data = daily.Daily(backend, NOW)
    seed_gaps(data, [(session, kind, security, 'source_absence_unconfirmed', 3, '', '', '')
                     for kind, security in [('stock', STOCK), ('etf', ETF)]])
    plan = data.backfill(start=session)['plan']
    result = data.backfill(plan=plan, apply=True)
    assert calls == [] and result['gaps'] == 2 and result['dates_remaining'] == 0
    assert not result['complete'] and not result['continuation_needed']


def test_explicit_bulk_retry_cannot_requeue_an_unresolved_final_cell(upstream):
    backend, _ = upstream
    session = DATES[-1]
    data = daily.Daily(backend, NOW)
    seed_gaps(data, [(session, 'etf', ETF, 'source_absence_unconfirmed', 0, '', '', '')])
    data.repair(session, maximum=12, deferred=True)
    assert data.gaps(state='final')['rows'][0]['attempts'] == 1


def test_final_conflict_without_saved_comparison_does_not_enqueue_review(upstream):
    backend, calls = upstream
    session = DATES[-1]
    data = daily.Daily(backend, NOW)
    seed_gaps(data, [(session, 'etf', ETF, 'source_conflict', 3, '', '', '')])
    data.recover_source_conflicts()
    assert data._work(session, retry=True) == []
    with data.journal() as db:
        db.execute("""INSERT INTO daily_check(observed_on,session_date,kind,state)
                      VALUES (?,?,'etf','pending')""", (session + '~source-review', session))
    data.recover_source_conflicts()
    assert data._work(session, retry=True) == []
    assert data.gaps(state='final')['total'] == 1 and calls == []


def test_retry_cell_attempts_only_selected_final_cell(upstream, monkeypatch):
    backend, _ = upstream
    session = DATES[-1]
    data = daily.Daily(backend, NOW)
    seed_gaps(data, [(session, kind, security, 'source_absence_unconfirmed', 3, '', '', '')
                     for kind, security in [('stock', STOCK), ('etf', ETF)]])
    evidence, requests = [], []
    monkeypatch.setattr(backend, 'prefetch_daily_evidence', lambda *key: evidence.append(key))

    def fetch(securities, date):
        requests.append((securities, date))
        return parse_daily([fixture_row(date, 'stock')], date, 'stock', NOW)[0] if len(requests) > 1 else {}

    monkeypatch.setattr(backend, 'repair_daily', fetch)
    first = data.retry_cell(security=STOCK, session=session)
    assert not first['complete'] and first['state'] == 'final'
    assert data.gaps(state='final')['total'] == 2
    second = data.retry_cell(security=STOCK, session=session)
    assert second['complete'] and second['written'] == 1
    assert evidence == [(STOCK, session)] * 2 and requests == [([STOCK], session)] * 2
    assert [gap['symbol'] for gap in data.gaps(state='final')['rows']] == [ETF]


def test_retry_cell_accepts_verified_halt_without_fetching_bars(upstream, monkeypatch):
    backend, _ = upstream
    session = DATES[-1]
    data = daily.Daily(backend, NOW)
    seed_gaps(data, [(session, 'stock', STOCK, 'source_absence_unconfirmed', 3, '', '', '')])
    monkeypatch.setattr(backend, 'prefetch_daily_evidence', lambda *key: backend.halts.update({key: 'suspended'}))
    monkeypatch.setattr(backend, 'repair_daily', lambda *args: pytest.fail('verified halt fetched bars'))
    result = data.retry_cell(security=STOCK, session=session)
    assert result['complete'] and result['state'] == 'not_expected' and result['reason'] == 'suspended'
    assert not data.gaps()['rows'] and not backend.publications


def test_retry_cell_keeps_a_conflict_if_same_source_only_repeats_its_own_value(upstream, monkeypatch):
    backend, _ = upstream
    session = DATES[-1]
    data = daily.Daily(backend, NOW)
    bao = parse_daily([fixture_row(session, 'stock')], session, 'stock', NOW)[0][STOCK]
    tdx = {**bao, 'source': 'tdx_protocol', 'close': '10.10'}
    backend.rows[STOCK, session] = tdx
    seed_gaps(data, [(session, 'stock', STOCK, 'source_conflict', 3, '', daily.fingerprint(bao), '')])
    monkeypatch.setattr(backend, 'repair_daily', lambda *_: {STOCK: tdx})
    assert not data.retry_cell(security=STOCK, session=session)['complete']
    assert data.gaps(state='final')['total'] == 1 and not backend.publications


def test_retry_cell_exposes_new_disagreement_in_the_day_receipt(upstream, monkeypatch):
    backend, _ = upstream
    session = DATES[-1]
    data = daily.Daily(backend, NOW)
    assert data.check((session, session, 'stock'))['state'] == 'complete'
    old = backend.rows[STOCK, session]
    monkeypatch.setattr(backend, 'repair_daily',
                        lambda *_: {STOCK: {**old, 'source': 'tdx_protocol', 'close': '10.20'}})
    result = data.retry_cell(security=STOCK, session=session)
    assert not result['complete'] and result['old']['close'] == old['close']
    assert backend.rows[STOCK, session] == old
    assert data.gaps(state='final')['rows'][0]['new']['close'] == '10.20'
    with data.journal() as db:
        assert db.execute('SELECT state FROM daily_check').fetchone() == ('partial',)


def test_fill_cell_validates_and_requires_explicit_replacement(upstream):
    backend, calls = upstream
    session = DATES[-1]
    data = daily.Daily(backend, NOW)
    seed_gaps(data, [(session, 'stock', STOCK, 'source_absence_unconfirmed', 3, '', '', '')])
    with data.journal() as db:
        db.execute("""INSERT INTO daily_check(observed_on,session_date,kind,state,detail)
                      VALUES (?,?,'stock','partial','{"expected":1,"covered":0,"gaps":1}')""", (session, session))
    values = {name: fixture_row(session, 'stock')[name] for name in daily.VALUE_FIELDS}
    args = {'security': STOCK, 'session': session, 'source': 'exchange statement'}
    with pytest.raises(LedgerError):
        data.fill_cell(**args, values={**values, 'volume': 0, 'amount': 0})
    assert not backend.publications and data.gaps(state='final')['total'] == 1
    assert data.fill_cell(**args, values=values)['written'] == 1
    assert data.fill_cell(**args, values=values)['written'] == 0
    amended = {**values, 'close': '10.20'}
    refusal = data.fill_cell(**args, values=amended)
    assert not refusal['complete'] and refusal['old']['close'] == '10.12' and refusal['new']['close'] == '10.20'
    assert data.fill_cell(**args, values=amended, replace=True)['written'] == 1
    assert backend.rows[STOCK, session]['source'] == 'manual:exchange statement'
    assert not data.gaps()['rows'] and calls == []
    with data.journal() as db:
        assert db.execute('SELECT state FROM daily_check').fetchone() == ('complete',)
        assert db.execute("SELECT complete FROM coverage WHERE dataset='daily_bars'").fetchone() == (1,)


def test_history_cell_cli_uses_exact_worker_actions(monkeypatch):
    calls = []

    def handle(self, action, *, request):
        calls.append((action, request))
        return {'complete': action == 'retry_cell'}

    monkeypatch.setattr(History, 'call', handle)
    runner = CliRunner()
    prefix = ['data', 'history']
    key = ['--security', '000001.SZ', '--session', DATES[-1]]
    assert runner.invoke(app, [*prefix, 'retry-cell', *key]).exit_code == 0
    result = runner.invoke(app, [*prefix, 'fill-cell', *key, '--open', '10.0', '--high', '11',
                                 '--low', '9', '--close', '10', '--volume', '100', '--amount', '1000',
                                 '--source', 'exchange statement', '--replace'])
    assert result.exit_code == 1
    assert calls[0] == ('retry_cell', {'security': STOCK, 'session': DATES[-1]})
    assert calls[1][0] == 'fill_cell' and calls[1][1]['values']['open'] == '10.0'
    assert calls[1][1]['replace'] and calls[1][1]['source'] == 'exchange statement'


def test_zero_placeholder_with_evidence_and_later_trade(tmp_path, monkeypatch):
    backend = Backend(tmp_path)
    session = DATES[-1]
    old = dict(fixture_row(session, 'stock'), volume=0, amount='0', source='tdx_protocol')
    monkeypatch.setattr(backend, 'daily_coverage', lambda *_: ({STOCK: old}, {STOCK: 'suspended'}))
    run = daily.Daily(backend, NOW)
    key = (session, session, 'stock')
    with run.journal() as db:
        db.execute("INSERT INTO daily_check(observed_on,session_date,kind,state) VALUES (?,?,?,'running')", key)
    assert run.reconcile(key, {STOCK}, {}, {STOCK}, set(), None)['state'] == 'complete'
    assert run.reconcile(key, {STOCK}, {}, set(), set(), None, scan_only=True)['state'] == 'complete'
    new = dict(fixture_row(session, 'stock'), source=daily.BAO)
    assert run.reconcile(key, {STOCK}, {STOCK: new}, set(), set(), None)['state'] == 'partial'


def test_galaxy_amount_rounding_does_not_reopen_daily_gap():
    row = dict(fixture_row(DATES[-1], 'etf'), source='galaxy', amount='1000')
    bao = dict(row, source=daily.BAO, amount='1000.50')
    assert daily.comparable(bao, row)
    for changes in (dict(close='9.99'), dict(volume='101'), dict(amount='1000.501')):
        assert not daily.comparable(row, dict(bao, **changes))
