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
    assert review['review_complete'] and review['verified_through'] == DATES[-1]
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
    expected = ['15:45','17:45','17:55','18:25','18:20','20:15','08:15','03:40']
    runner = CliRunner()
    tokens = ['data', 'history', 'schedule']
    for name, at in zip(schedule.HISTORY_TASKS, expected, strict=True):
        tokens.extend([f'--{name}-at', at])
    assert runner.invoke(app, tokens).exit_code == 0
    for name, at in zip(schedule.HISTORY_TASKS, expected, strict=True):
        options = next(result for task, result in calls if task == f'strathive-history-{name}')
        assert options[f'{name}_at'] == at
        assert runner.invoke(app, ['data','history','run',name]).exit_code == 0
        assert calls[-1][1]['request']['job'] == name


def test_quote_uses_dated_closing_snapshot_without_waiting_for_realtime(tmp_path, monkeypatch):
    from strathive.data.service import Data

    (tmp_path / 'latest-close-snapshot.json').write_text(json.dumps({'session_date': DATES[-1], 'rows': [{
        'symbol': STOCK, 'session_date': DATES[-1], 'close': '10.20', 'quote_stage': 'closed',
        'as_of': '2026-12-04T15:00:00+08:00', 'retrieved_at': '2026-12-04T15:35:00+08:00'}]}))
    quote = Data(config={'providers': {}, 'history': {'root': str(tmp_path)}}, providers={}, clock=lambda: NOW)
    calls = []
    monkeypatch.setattr(quote, '_fetch', lambda mode, names: calls.append(names) or ({}, {}))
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
