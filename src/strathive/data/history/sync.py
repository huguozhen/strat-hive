"""Resumable historical batches; SQLite contains work receipts, never prices."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
import fcntl
import json
import re
from pathlib import Path
import shutil
import sqlite3
import uuid

from strathive.core.rules import LedgerError, SHANGHAI, require
from .bars import day, window


def source_message(error):
    message = re.sub(r'\s*\(check the source with cne[^)]*\)', '', str(error))
    return message + '；检查 strathive data history doctor，然后用 strathive data sync --retry-only --retry-status failed 补跑失败范围。'


@contextmanager
def writer(root, *, wait=False, name='strathive-writer'):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    with (root / (name + '.lock')).open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError as exc:
            raise LedgerError('history_busy', '历史库已有同步／维护任务。') from exc
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def space(root, config):
    path = Path(root)
    while not path.exists():
        path = path.parent
    free = shutil.disk_usage(path).free
    return {'free_bytes': free, 'warning': free < config.get('warn_gb', 20) * 10**9,
            'writes_paused': free < config.get('pause_gb', 10) * 10**9}


def writable(root, config):
    require(not space(root, config)['writes_paused'], '剩余空间低于历史写入阈值。', 'history_low_space')


class Journal:
    def __init__(self, root):
        self.path = Path(root) / 'strathive-sync.sqlite3'
        self.db = sqlite3.connect(self.path)
        self.db.executescript('''
          CREATE TABLE IF NOT EXISTS batch (
            id TEXT PRIMARY KEY, dataset TEXT, symbol TEXT, start TEXT, end TEXT,
            status TEXT, detail TEXT, updated_at TEXT);
          CREATE TABLE IF NOT EXISTS planning (id TEXT PRIMARY KEY, request TEXT);
          CREATE TABLE IF NOT EXISTS coverage (
            dataset TEXT, symbol TEXT, session_date TEXT, complete INTEGER,
            PRIMARY KEY(dataset,symbol,session_date));
        ''')
        # Additive receipt migration: existing prices and pending work are retained.
        for table, column in (('batch', 'attempts'), ('coverage', 'gap_attempts')):
            if column not in {r[1] for r in self.db.execute(f'PRAGMA table_info({table})')}:
                self.db.execute(f'ALTER TABLE {table} ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0')
        columns = {r[1] for r in self.db.execute('PRAGMA table_info(coverage)')}
        for name in ('reason', 'evidence'):
            if name not in columns:
                self.db.execute(f"ALTER TABLE coverage ADD COLUMN {name} TEXT NOT NULL DEFAULT ''")
        self.db.commit()

    def close(self):
        self.db.close()

    def pending(self, mode='unfinished'):
        states = {'unfinished': ('pending', 'running', 'failed', 'partial'),
                  'failed': ('failed',), 'deferred': ('deferred',)}[mode]
        return [dict(zip(('id', 'dataset', 'symbol', 'start', 'end'), r)) for r in self.db.execute(
            f"SELECT id,dataset,symbol,start,end FROM batch WHERE status IN ({','.join('?' for _ in states)}) ORDER BY CASE WHEN status IN ('pending','running') THEN 0 ELSE 1 END,updated_at,rowid", states)]

    def add(self, dataset, symbol, first, last, now, *, commit=True):
        task = dict(id=uuid.uuid4().hex, dataset=dataset, symbol=symbol, start=first, end=last)
        self.db.execute('INSERT INTO batch (id,dataset,symbol,start,end,status,detail,updated_at) VALUES (?,?,?,?,?,?,?,?)',
                        (*task.values(), 'pending', '{}', now))
        if commit:
            self.db.commit()
        return task

    def status(self, task, status, detail, now, *, commit=True):
        self.db.execute("UPDATE batch SET status=?,detail=?,updated_at=?,attempts=attempts+? WHERE id=?",
                        (status, json.dumps(detail, ensure_ascii=False), now, int(status == 'running'), task['id']))
        if commit:
            self.db.commit()

    def covered(self, dataset, symbol, limit=3):
        """Dates already examined, including disclosed gaps with exhausted retries."""
        return {r[0] for r in self.db.execute("SELECT session_date FROM coverage WHERE dataset=? AND symbol=? AND (complete=1 OR (gap_attempts>=? AND reason NOT IN ('missing_bar','conflicting_evidence')))",
                                             (dataset, symbol, limit))}

    def deferred_dates(self, dataset, symbol, limit):
        return {r[0] for r in self.db.execute("SELECT session_date FROM coverage WHERE dataset=? AND symbol=? AND complete=0 AND gap_attempts>=? AND reason NOT IN ('missing_bar','conflicting_evidence')",
                                             (dataset, symbol, limit))}

    def excused_dates(self, dataset, symbol):
        return {r[0] for r in self.db.execute("SELECT session_date FROM coverage WHERE dataset=? AND symbol=? AND complete=1 AND reason IN ('suspended','no_print')",
                                             (dataset, symbol))}

    def record(self, task, sessions, missing, not_expected=(), *, count_attempt=True, gap_reasons=None, commit=True):
        gap_reasons = gap_reasons or {}
        exemptions = {r['session_date']: r for r in not_expected if r['state'] in ('suspended', 'no_print') and r['not_expected']}
        previously_excused = {r[0] for r in self.db.execute("""SELECT session_date FROM coverage
            WHERE dataset IN ('daily_bars','minute_bars','adj_factors') AND symbol=?
            AND session_date BETWEEN ? AND ? AND reason IN ('suspended','no_print')""",
            (task['symbol'], task['start'], task['end']))}
        revoked = (set(sessions) & previously_excused) - exemptions.keys()
        if revoked:
            # A new trade or a corrected/invalid proof revokes the whole-day
            # exemption for daily bars, minute bars and factors together.
            self.db.executemany("UPDATE coverage SET complete=0,gap_attempts=0,reason='',evidence='' WHERE dataset IN ('daily_bars','minute_bars','adj_factors') AND symbol=? AND session_date=? AND reason IN ('suspended','no_print')",
                                [(task['symbol'], d) for d in revoked])
            self.db.execute("""UPDATE batch SET status='partial' WHERE symbol=? AND status IN ('complete','deferred')
                AND EXISTS (SELECT 1 FROM coverage c WHERE c.dataset=batch.dataset AND c.symbol=batch.symbol
                    AND c.session_date BETWEEN batch.start AND batch.end AND c.complete=0)""", (task['symbol'],))
        newly_present = set(sessions) - missing - exemptions.keys() - {r[0] for r in self.db.execute(
            "SELECT session_date FROM coverage WHERE dataset=? AND symbol=? AND complete=1 AND reason=''",
            (task['dataset'], task['symbol']))}
        if task['dataset'] in ('daily_bars', 'minute_bars'):
            # A factor date with no base bar could previously have exhausted retries.
            # Newly arriving base data makes it eligible again; routine refreshes do not.
            self.db.executemany("DELETE FROM coverage WHERE dataset='adj_factors' AND symbol=? AND session_date=? AND complete=0",
                                [(task['symbol'], d) for d in newly_present])
        self.db.executemany('''INSERT INTO coverage (dataset,symbol,session_date,complete,gap_attempts,reason,evidence) VALUES (?,?,?,?,?,?,?)
            ON CONFLICT(dataset,symbol,session_date) DO UPDATE SET complete=excluded.complete,
              gap_attempts=CASE WHEN excluded.complete=1 THEN 0 ELSE coverage.gap_attempts+excluded.gap_attempts END,
              reason=excluded.reason,evidence=excluded.evidence''',
                            [(task['dataset'], task['symbol'], d, int(d not in missing), int(d in missing and count_attempt),
                              exemptions[d]['state'] if d in exemptions else gap_reasons.get(d, '') if d in missing else '',
                              json.dumps(exemptions[d]['evidence']) if d in exemptions else '') for d in sessions])
        self.db.execute('''UPDATE batch SET status='complete' WHERE status='deferred' AND dataset=? AND symbol=?
            AND NOT EXISTS (SELECT 1 FROM coverage c WHERE c.dataset=batch.dataset AND c.symbol=batch.symbol
                AND c.session_date BETWEEN batch.start AND batch.end AND c.complete=0)''',
                        (task['dataset'], task['symbol']))
        if commit:
            self.db.commit()


def _sync(backend, config, request, now):
    """Vendor calls run in at most two lanes; validated writes stay serial."""
    root = config['root']
    with writer(root, wait=request.get('scheduled', False)):
        writable(root, config)
        journal = Journal(root)
        try:
            limit = config.get('gap_retry_limit', 3)
            allowed = None
            end = None
            if request.get('retry_only'):
                tasks = [t for t in journal.pending(request.get('retry_status', 'unfinished'))
                         if t['dataset'] in request.get('_datasets', ('daily_bars', 'minute_bars', 'adj_factors'))]
                if request.get('_datasets'):
                    allowed = {key: {t['symbol'] for t in tasks if t['dataset'] == key} for key in request['_datasets']}
            else:
                # Refresh only required reference datasets; never invoke bare cne init/run.
                plan_id = request.get('_plan_id') or uuid.uuid4().hex
                journal.db.execute('INSERT OR REPLACE INTO planning VALUES (?,?)', (plan_id, json.dumps(request)))
                journal.db.commit()
                requested_datasets = request.get('datasets', ['daily_bars', 'adj_factors', 'minute_bars'])
                if set(requested_datasets) <= {'minute_bars', 'adj_factors'} and 'minute_bars' in requested_datasets and not request.get('symbols') and not config.get('minute_symbols'):
                    journal.db.execute('DELETE FROM planning WHERE id=?', (plan_id,))
                    journal.db.commit()
                    return {'complete': True, 'batches': [], 'pending_batches': len(journal.pending()), 'skipped': 'empty_minute_watchlist', **space(root, config)}
                scope = request.get('symbols') or (config.get('minute_symbols', []) if 'daily_bars' not in requested_datasets and 'minute_bars' in requested_datasets else None)
                backend.reference(scope)
                end = request.get('end') or now.astimezone(SHANGHAI).date().isoformat()
                today = now.astimezone(SHANGHAI)
                if request.get('end') and end == today.date().isoformat() and today.strftime('%H:%M') < '15:05' and not (request.get('scheduled') or request.get('completed_only')):
                    raise LedgerError('history_session_unfinished', '盘后批量同步须等待北京时间 15:05；使用 --completed-only 仅采已完成日期，或 --end 指定之前的交易日。')
                if end == today.date().isoformat() and today.strftime('%H:%M') < '15:05':
                    end = (day(end) - timedelta(days=1)).isoformat()
                if request.get('scheduled') or request.get('completed_only'):
                    dates = backend.sessions((day(end) - timedelta(days=30)).isoformat(), end)
                    require(bool(dates), '日历无法确定已完成交易日。', 'history_calendar_gap')
                    end = dates[-1]
                    if request.get('start') and request['start'] > end:
                        journal.db.execute('DELETE FROM planning WHERE id=?', (plan_id,))
                        journal.db.commit()
                        return {'complete': True, 'batches': [], 'effective_end': end, 'skipped': 'no_completed_sessions', **space(root, config)}
                daily_start = request.get('start') or day(end).replace(year=day(end).year - 3,
                                            day=min(day(end).day, 28) if day(end).month == 2 else day(end).day).isoformat()
                window(daily_start, end, now)
                datasets = request.get('datasets', ['daily_bars', 'adj_factors', 'minute_bars'])
                require(set(datasets) <= {'daily_bars', 'adj_factors', 'minute_bars'}, '仅同步日线、因子与 1 分钟线。')
                tasks = []
                daily_symbols = request.get('symbols') or (backend.universe() if 'daily_bars' in datasets or datasets == ['adj_factors'] else [])
                minute_symbols = request.get('symbols') or config.get('minute_symbols', [])
                factor_symbols = sorted(set(daily_symbols) | set(minute_symbols if 'minute_bars' in datasets else []))
                allowed = {dataset: set(minute_symbols if dataset == 'minute_bars' else factor_symbols if dataset == 'adj_factors' else daily_symbols) for dataset in datasets}
                tasks = [t for t in journal.pending() if t['dataset'] in allowed and t['symbol'] in allowed[t['dataset']]]
                first_task = {}
                for task in tasks:
                    first_task.setdefault((task['dataset'], task['symbol']), task)
                backlog = {r[0] for r in journal.db.execute("SELECT id FROM batch WHERE status IN ('pending','running')")}
                resuming = any(t['id'] in backlog for t in tasks)
                minute_start = daily_start
                for dataset in datasets:
                    symbols = minute_symbols if dataset == 'minute_bars' else factor_symbols if dataset == 'adj_factors' else daily_symbols
                    if not symbols:
                        continue
                    if dataset == 'minute_bars' and not request.get('start'):
                        dates = backend.sessions((day(end) - timedelta(days=730)).isoformat(), end)
                        count = config.get('minute_days', 60)
                        require(len(dates) >= count, '日历不足以换算分钟回填交易日。', 'history_calendar_gap')
                        start = dates[-count]
                        minute_start = start
                    else:
                        start = minute_start if dataset == 'adj_factors' and 'daily_bars' not in datasets and 'minute_bars' in datasets else daily_start
                    sessions = backend.sessions(start, end)
                    refresh = sessions[-(2 if dataset == 'minute_bars' else 5):]
                    for security in sorted(set(symbols)):
                        closed = journal.deferred_dates(dataset, security, limit)
                        owed = set(sessions) - journal.covered(dataset, security, limit)
                        if not resuming:
                            owed.update(set(refresh) - closed - journal.excused_dates(dataset, security))
                        if owed:
                            task = first_task.get((dataset, security))
                            if task is not None:
                                task['start'], task['end'] = min(task['start'], min(owed)), max(task['end'], max(owed))
                                journal.db.execute('UPDATE batch SET start=?,end=? WHERE id=?', (task['start'], task['end'], task['id']))
                            else:
                                task = journal.add(dataset, security, min(owed), max(owed), now.isoformat(), commit=False)
                                tasks.append(task)
                                first_task[dataset, security] = task
                # The earlier planning receipt survives an interrupted transaction.
                # All queued tasks become durable together before fetching begins.
                journal.db.execute('DELETE FROM planning WHERE id=?', (plan_id,))
                journal.db.commit()
            results = []
            # Old pending work precedes newly created refresh work, so bounded runs
            # advance through the universe instead of refreshing its first symbols forever.
            tasks.sort(key=lambda t: t['dataset'] == 'adj_factors')
            excluded = set(request.get('_exclude_batches', []))
            tasks = [t for t in tasks if t['id'] not in excluded]
            maximum = request.get('max_batches')
            if maximum is not None:
                require(type(maximum) is int and maximum > 0, 'max_batches 须为正整数。')
                tasks = tasks[:maximum]
            # Each source call returns either data or an exception; one symbol must not cancel others.
            def fetch(task):
                try:
                    return backend.fetch(task), None
                except Exception as exc:
                    return None, exc
            # Keep factors after base bars, including retries interrupted between the two commits.
            tasks.sort(key=lambda t: (t['dataset'] == 'adj_factors', t['dataset'], t['symbol']))
            workers = config.get('fetch_workers', 2)
            with ThreadPoolExecutor(max_workers=workers) as pool:
                # Submit in bounded batches rather than buffering a whole-market minute sweep.
                stages = [[t for t in tasks if t['dataset'] != 'adj_factors'],
                          [t for t in tasks if t['dataset'] == 'adj_factors']]
                size = config.get('write_batch_size', 100)
                batches = [stage[offset:offset + size] for stage in stages for offset in range(0, len(stage), size)]
                # Separate datasets so each publication rewrites a partition only once for
                # many securities. One-symbol commits amplify retained backfill revisions.
                batches = [part for batch in batches for dataset in ('daily_bars', 'minute_bars', 'adj_factors')
                           if (part := [t for t in batch if t['dataset'] == dataset])]
                for batch in batches:
                    with journal.db:
                        for task in batch:
                            journal.status(task, 'running', {}, now.isoformat(), commit=False)
                    fetched = (backend.fetch_batch(batch, pool) if hasattr(backend, 'fetch_batch')
                               else list(pool.map(fetch, batch)))
                    valid = [(task, data) for task, (data, error) in zip(batch, fetched) if error is None]
                    published = {}
                    if valid and hasattr(backend, 'publish_many'):
                        writable(root, config)
                        published = backend.publish_many(valid)
                    # The lake has published before any coverage receipt commits.
                    # A task-level savepoint rolls back partial receipt writes.
                    journal.db.execute('BEGIN')
                    for task, (data, error) in zip(batch, fetched):
                        journal.db.execute('SAVEPOINT receipt')
                        try:
                            if error:
                                raise error
                            writable(root, config)
                            receipt = published.get(task['id']) if published else backend.publish(task, data)
                            if isinstance(receipt, Exception):
                                raise receipt
                            sessions = backend.sessions(task['start'], task['end'])
                            missing = receipt['gaps']
                            journal.record(task, sessions, {r['session_date'] for r in missing}, receipt.get('not_expected', []),
                                           gap_reasons={r['session_date']: r.get('reason', '') for r in missing}, commit=False)
                            closed = journal.deferred_dates(task['dataset'], task['symbol'], limit)
                            state = ('deferred' if all(r['session_date'] in closed for r in missing) else 'partial') if missing else 'complete'
                            if missing:
                                reasons = sorted({r.get('reason', 'source_absence_unconfirmed') for r in missing})
                                receipt = {**receipt, 'gap_reason': reasons[0] if len(reasons) == 1 else 'mixed',
                                           'automatic_retry': state != 'deferred', 'gap_retry_limit': limit}
                            journal.status(task, state, receipt, now.isoformat(), commit=False)
                            results.append({**task, 'status': state, **receipt})
                        except Exception as exc:
                            journal.db.execute('ROLLBACK TO receipt')
                            code = exc.code if isinstance(exc, LedgerError) else 'history_source_failed'
                            detail = {'error': code, 'message': source_message(exc) if code == 'history_source_failed' else str(exc)}
                            state = 'pending' if code == 'history_base_pending' else 'failed'
                            journal.status(task, state, detail, now.isoformat(), commit=False)
                            results.append({**task, 'status': state, **detail})
                            if code == 'history_low_space':
                                journal.db.commit()
                                raise
                        journal.db.execute('RELEASE receipt')
                    journal.db.commit()
            in_scope = lambda t: allowed is None or (t['dataset'] in allowed and t['symbol'] in allowed[t['dataset']])
            pending = [t for t in journal.pending() if in_scope(t)]
            deferred = [t for t in journal.pending('deferred') if in_scope(t)]
            return {'complete': not pending and not deferred and all(r['status'] == 'complete' for r in results),
                    'batches': results, 'pending_batches': len(pending), 'deferred_batches': len(deferred),
                    'failed_batches': sum(r['status'] == 'failed' for r in results),
                    'continuation_needed': bool(pending), 'effective_end': end, **space(root, config)}
        except LedgerError as exc:
            if exc.code in ('invalid_input', 'history_session_unfinished') and not request.get('retry_only'):
                journal.db.rollback()
                journal.db.execute('DELETE FROM planning WHERE id=?', (plan_id,))
                journal.db.commit()
            raise
        finally:
            journal.close()


def sync(backend, config, request, now):
    """Also recover requests interrupted while preparing their reference data/scope."""
    planning = []
    if request.get('retry_only'):
        with writer(config['root'], wait=request.get('scheduled', False)):
            journal = Journal(config['root'])
            try:
                if request.get('retry_status', 'unfinished') != 'deferred' and not request.get('_datasets'):
                    planning = list(journal.db.execute('SELECT id,request FROM planning ORDER BY rowid'))
            finally:
                journal.close()
    recovered, failures = [], []
    for plan_id, payload in planning:
        try:
            recovery = {**json.loads(payload), '_plan_id': plan_id, 'scheduled': request.get('scheduled', False)}
            if request.get('max_batches') is not None:
                recovery['max_batches'] = max(1, request['max_batches'] - sum(len(r['batches']) for r in recovered))
            recovered.append(_sync(backend, config, recovery, now))
            if request.get('max_batches') and sum(len(r['batches']) for r in recovered) >= request['max_batches']:
                break
        except Exception as exc:
            failures.append({'plan_id': plan_id, 'message': str(exc)})
    remaining = None if not request.get('max_batches') else request['max_batches'] - sum(len(r['batches']) for r in recovered)
    if remaining is not None and remaining <= 0:
        with writer(config['root'], wait=request.get('scheduled', False)):
            journal = Journal(config['root'])
            try:
                pending, deferred = len(journal.pending()), len(journal.pending('deferred'))
                plans_left = journal.db.execute('SELECT count(*) FROM planning').fetchone()[0]
                result = {'complete': not pending and not deferred and not plans_left, 'batches': [],
                          'pending_batches': pending, 'deferred_batches': deferred, 'pending_plans': plans_left,
                          'continuation_needed': bool(pending or plans_left), 'failed_batches': 0, **space(config['root'], config)}
            finally:
                journal.close()
    else:
        excluded = [b['id'] for r in recovered for b in r['batches']]
        result = _sync(backend, config, {**request, '_exclude_batches': excluded,
                                       **({'max_batches': remaining} if remaining is not None else {})}, now)
    if planning:
        result['recovered_plans'] = recovered
        result['planning_failures'] = failures
        result['failed_batches'] += sum(r.get('failed_batches', 0) for r in recovered)
        result['complete'] = result['complete'] and not failures and all(r['complete'] for r in recovered)
    return result


def classify_gaps(backend, config, request, now):
    """Reassess receipts from stored bars and source evidence, without fetching bars."""
    maximum = request.get('max_batches', 100)
    require(type(maximum) is int and maximum > 0, 'max_batches 须为正整数。')
    with writer(config['root']):
        writable(config['root'], config)
        journal = Journal(config['root'])
        try:
            tasks = []
            selected = set(request.get('symbols') or [])
            for row in journal.db.execute('SELECT id,dataset,symbol,start,end,status FROM batch ORDER BY updated_at,rowid'):
                task = dict(zip(('id', 'dataset', 'symbol', 'start', 'end', 'previous_status'), row))
                task['original_start'], task['original_end'] = task['start'], task['end']
                if selected and task['symbol'] not in selected:
                    continue
                if request.get('start'):
                    task['start'] = max(task['start'], request['start'])
                if request.get('end'):
                    task['end'] = min(task['end'], request['end'])
                if task['start'] > task['end']:
                    continue
                # Revisit previously exempted receipts on explicit refresh too.
                relevant = journal.db.execute('''SELECT 1 FROM coverage WHERE dataset=? AND symbol=?
                    AND session_date BETWEEN ? AND ? AND (complete=0 OR (? AND reason!='')) LIMIT 1''',
                    (task['dataset'], task['symbol'], task['start'], task['end'], bool(request.get('refresh')))).fetchone()
                if relevant or task['previous_status'] != 'complete':
                    tasks.append(task)
            results = []
            for task in tasks[:maximum]:
                try:
                    receipt = backend.review(task, refresh=request.get('refresh', False))
                    sessions = backend.sessions(task['start'], task['end'])
                    missing = {r['session_date'] for r in receipt['gaps']}
                    journal.record(task, sessions, missing, receipt.get('not_expected', []), count_attempt=False,
                                   gap_reasons={r['session_date']: r.get('reason', '') for r in receipt['gaps']})
                    closed = journal.deferred_dates(task['dataset'], task['symbol'], config.get('gap_retry_limit', 3))
                    state = ('complete' if not missing else 'failed' if task['previous_status'] == 'failed' else
                             'deferred' if missing <= closed else 'partial')
                    # A narrowed reassessment cannot complete a batch with holes outside it.
                    checked = {r[0] for r in journal.db.execute('''SELECT session_date FROM coverage
                        WHERE dataset=? AND symbol=? AND complete=1 AND session_date BETWEEN ? AND ?''',
                        (task['dataset'], task['symbol'], task['original_start'], task['original_end']))}
                    remaining = set(backend.sessions(task['original_start'], task['original_end'])) - checked
                    if state == 'complete' and remaining:
                        state = task['previous_status'] if task['previous_status'] != 'complete' else 'partial'
                    journal.status(task, state, receipt, now.isoformat())
                    results.append({**task, 'status': state, **receipt})
                except Exception as exc:
                    results.append({**task, 'status': 'failed', 'error': str(exc)})
            return {'complete': len(results) == len(tasks) and all(r['status'] == 'complete' for r in results), 'batches': results,
                    'reviewed_batches': len(results), 'remaining_batches': max(0, len(tasks) - len(results)),
                    'failed_batches': sum(r['status'] == 'failed' for r in results),
                    'evidence_failures': [f for r in results for f in r.get('evidence_failures', [])],
                    'bars_fetched': False, **space(config['root'], config)}
        finally:
            journal.close()
