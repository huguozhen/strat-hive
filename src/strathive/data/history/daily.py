"""Date-wide collection, reconciliation and restartable historical plans."""
from base64 import urlsafe_b64decode, urlsafe_b64encode
from collections import defaultdict
from hashlib import sha256
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from itertools import batched, groupby
import json
import sqlite3
import sys
from time import monotonic, sleep
from uuid import uuid4

from strathive.core.rules import LedgerError, SHANGHAI, require
from .bars import day, normalize, number, symbol, vendor_symbol, window
from .daily_sources import BAO, KINDS, VALUE_FIELDS, baostock, event_symbols, parse_daily, sina_snapshot
from .maintenance import staged_response_name
from .sync import Journal, space, writable, writer

REVIEW_DAYS = 5
RETRY_BATCHES = 12
MANUAL_RETRY_LIMIT = 100
DAILY_TIME_BUDGET_MINUTES = 8
MANUAL_RETRY_MAX_MINUTES = 120
CHECKED = ('complete', 'partial')
COOLDOWN = 'history_source_cooldown'
SOURCE_CONFLICTS_REVIEWED = 4
TDX_LOT = 100
SOURCE_ROUNDING_FRACTION = Decimal('0.005')

SCHEMA = '''
CREATE TABLE IF NOT EXISTS daily_check (
    observed_on TEXT, session_date TEXT, kind TEXT,
    state TEXT, attempts INTEGER DEFAULT 0, due_at TEXT DEFAULT '',
    snapshot INTEGER, detail TEXT DEFAULT '{}',
    PRIMARY KEY(observed_on,session_date,kind));
CREATE INDEX IF NOT EXISTS day_check_work ON daily_check(state,due_at,session_date);
CREATE INDEX IF NOT EXISTS day_check_latest ON daily_check(session_date,kind,observed_on);
CREATE TABLE IF NOT EXISTS daily_gap (
    session_date TEXT, kind TEXT, symbol TEXT, reason TEXT,
    attempts INTEGER DEFAULT 0, due_at TEXT DEFAULT '', candidate TEXT DEFAULT '', detail TEXT DEFAULT '',
    PRIMARY KEY(session_date,kind,symbol));
CREATE INDEX IF NOT EXISTS day_gap_work ON daily_gap(due_at, session_date);
CREATE TABLE IF NOT EXISTS daily_backfill (
    id TEXT PRIMARY KEY, start TEXT, end TEXT, cursor TEXT, mode TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS daily_backfill_active (plan_id TEXT PRIMARY KEY, last_run TEXT);
CREATE TABLE IF NOT EXISTS daily_backfill_factor (
    plan_id TEXT, symbol TEXT, state TEXT, detail TEXT, PRIMARY KEY(plan_id,symbol));
CREATE TABLE IF NOT EXISTS factor_check (
    session_date TEXT PRIMARY KEY, complete INTEGER, checked_at TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS history_source_state (
    source TEXT PRIMARY KEY, retry_at TEXT, error TEXT);
'''

# The primary key leads with dataset. A `dataset<>` predicate cannot use it and
# scans the whole journal once per security, which stalls a long-lived journal.
REOPEN_EXEMPTIONS = ("UPDATE coverage SET complete=0,reason='',gap_attempts=0,evidence='' "
                     "WHERE dataset IN ('minute_bars','adj_factors') AND symbol=? AND session_date=? "
                     "AND reason IN ('suspended','no_print')")


def progress(key, stage, started=None):
    """Phase lines on stderr, so a long run is distinguishable from a stuck one."""
    took = f' ({monotonic() - started:.1f}s)' if started is not None else ''
    print(f'daily_check {key[1]} {key[2]}: {stage}{took}', file=sys.stderr, flush=True)


def observed_values(row):
    """Readable record of one side of a disagreement."""
    return {**{key: str(number(row[key])) for key in VALUE_FIELDS}, 'source': row.get('source')}


def same_values(first, second):
    return all(number(first[key]) == number(second[key]) for key in VALUE_FIELDS)


def comparable(first, second):
    sources = {first.get('source'), second.get('source')}
    if sources == {'galaxy', BAO}:
        return (all(number(first[k]) == number(second[k]) for k in VALUE_FIELDS[:5])
                and abs(number(first['amount']) - number(second['amount'])) <= Decimal('0.50'))
    if sources != {'tdx_protocol', BAO}:
        return False
    if any(number(first[key]) != number(second[key]) for key in VALUE_FIELDS[:4]):
        return False
    tdx, bao = (first, second) if first['source'] == 'tdx_protocol' else (second, first)
    tdx_volume, bao_volume = number(tdx['volume']), number(bao['volume'])
    tdx_amount, bao_amount = number(tdx['amount']), number(bao['amount'])
    if min(tdx_volume, bao_volume, tdx_amount, bao_amount) <= 0 or tdx_volume % TDX_LOT:
        return False
    # CNEquity stores TDX volume in shares/units, with only whole-lot precision.
    # Issue #21 measured differences up to 921 shares/units and CNY 2,005.
    volume_tolerance = min(1_000, max(TDX_LOT, max(tdx_volume, bao_volume) * SOURCE_ROUNDING_FRACTION))
    amount_tolerance = min(2_500, max(1, max(tdx_amount, bao_amount) * SOURCE_ROUNDING_FRACTION))
    return abs(tdx_volume - bao_volume) <= volume_tolerance and abs(tdx_amount - bao_amount) <= amount_tolerance


def fingerprint(row):
    values = [str(number(row[key]).normalize()) for key in VALUE_FIELDS]
    return sha256(json.dumps(values).encode()).hexdigest()


def recorded_conflict(payload, candidate):
    try:
        detail = json.loads(payload or '{}')
        old, new = detail.get('old'), detail.get('new')
        if isinstance(old, dict) and isinstance(new, dict) and fingerprint(new) == candidate:
            fingerprint(old)
            if old.get('source') and new.get('source') == BAO:
                return old, new
    except (ValueError, KeyError, TypeError, LedgerError, AttributeError):
        pass
    return None


def capacity_state(db):
    """Read summaries only. Also used by status when the component is offline."""
    db.row_factory = sqlite3.Row
    latest = db.execute("SELECT MAX(substr(observed_on,1,10)) FROM daily_check WHERE observed_on NOT LIKE 'backfill:%'").fetchone()[0]
    checks = [dict(row) for row in db.execute('''
      SELECT session_date,kind,state,attempts,due_at,snapshot,detail
      FROM daily_check WHERE substr(observed_on,1,10)=? AND observed_on=(SELECT MAX(d.observed_on) FROM daily_check d WHERE d.session_date=daily_check.session_date AND d.kind=daily_check.kind AND d.observed_on NOT LIKE 'backfill:%') ORDER BY session_date DESC, kind''', (latest,))]
    for row in checks:
        row['detail'] = json.loads(row['detail'])
    return {'collector': BAO, 'latest_run': latest, 'checks': checks,
            'gaps': dict(db.execute('SELECT reason,COUNT(*) FROM daily_gap GROUP BY reason')),
            'gaps_final': dict(db.execute("SELECT reason,COUNT(*) FROM daily_gap WHERE due_at='' GROUP BY reason")),
            'gap_sample': [dict(row) for row in db.execute('''
                SELECT session_date,kind,symbol,reason,attempts,due_at FROM daily_gap
                ORDER BY session_date DESC,kind,symbol LIMIT 100''')],
            'backfills': [dict(row) for row in db.execute('''SELECT p.*, a.last_run,
                (SELECT COUNT(DISTINCT c.session_date) FROM daily_check c
                 WHERE c.observed_on='backfill:'||p.id AND c.state IN ('pending','running','failed')) AS unfinished_check_days,
                (SELECT COUNT(*) FROM daily_backfill_factor f WHERE f.plan_id=p.id AND f.state='partial') AS factor_gaps
                FROM daily_backfill p LEFT JOIN daily_backfill_active a ON a.plan_id=p.id ORDER BY p.created_at DESC''')],
            'factors': [dict(row) for row in db.execute(
                'SELECT * FROM factor_check ORDER BY session_date DESC LIMIT 5')],
            'source_state': [dict(row) for row in db.execute('SELECT * FROM history_source_state')]}


class Daily:
    def __init__(self, backend, now):
        self.backend = backend
        self.root = backend.root
        self.config = backend.config
        self.now = now.astimezone(timezone.utc)
        self.clock = self.now.astimezone(SHANGHAI)
        self.reference_warning = None
        self.source_pause = None
        self.bao_requests = 0
        self.started = monotonic()

    @contextmanager
    def journal(self):
        with writer(self.root, wait=True):
            journal = Journal(self.root)
            try:
                journal.db.executescript(SCHEMA)
                if 'detail' not in {r[1] for r in journal.db.execute('PRAGMA table_info(daily_gap)')}:
                    journal.db.execute("ALTER TABLE daily_gap ADD COLUMN detail TEXT DEFAULT ''")
                journal.retire_legacy()
                yield journal.db
                journal.db.commit()
            finally:
                journal.close()

    def stamp(self, seconds=0):
        return (self.now + timedelta(seconds=seconds)).isoformat()

    def reference(self):
        scope = self.root / 'current-symbols.json'
        try:
            fresh = datetime.fromtimestamp(scope.stat().st_mtime, SHANGHAI).date() >= self.clock.date()
        except FileNotFoundError:
            fresh = False
        if fresh:
            return
        try:
            with writer(self.root, name='history-reference'):
                self.backend.reference(lock=True)
        except Exception as exc:
            require(scope.is_file(), '首次同步需要取得沪深证券目录。', 'history_reference_failed')
            self.reference_warning = str(exc)

    def last_session(self, requested=None, *, before_today=False):
        today = self.clock.date()
        cutoff = today
        if before_today or (self.clock.hour, self.clock.minute) < (15, 5):
            cutoff -= timedelta(days=1)
        if requested:
            require(day(requested) <= cutoff, '请选择已收盘的交易日。', 'history_session_unfinished')
            require(self.backend.sessions(requested, requested), '指定日期不是交易日。')
            return requested
        dates = self.backend.sessions(str(cutoff - timedelta(days=40)), str(cutoff))
        require(dates, '历史日历无法确定最近交易日。', 'history_calendar_gap')
        return dates[-1]

    def plan_daily(self, end):
        dates = self.backend.sessions(str(day(end) - timedelta(days=40)), end)[-REVIEW_DAYS:]
        with self.journal() as db:
            db.executemany('INSERT OR IGNORE INTO daily_check(observed_on,session_date,kind,state) VALUES (?,?,?,\'pending\')',
                           [(end, session, kind) for session in dates for kind in KINDS])
            # Recover missed sessions between runs, without invoking the history backfill.
            previous = db.execute("SELECT MAX(observed_on) FROM daily_check WHERE observed_on<? AND observed_on NOT LIKE 'backfill:%'", (end,)).fetchone()[0]
            missed = self.backend.sessions(previous, dates[0])[:-1] if previous and previous < dates[0] else []
            db.executemany('INSERT OR IGNORE INTO daily_check(observed_on,session_date,kind,state) VALUES (?,?,?,\'pending\')',
                           [(session, session, kind) for session in missed if session != previous for kind in KINDS])
        return dates

    def _work(self, end, *, retry=False, include_waiting=False):
        with self.journal() as db:
            query = '''
                SELECT c.observed_on,c.session_date,c.kind,c.state
                FROM daily_check c WHERE c.state IN ('pending','running','failed')
                AND c.session_date<=?
                AND c.observed_on NOT LIKE 'backfill:%'
                AND c.observed_on=(SELECT MAX(n.observed_on) FROM daily_check n
                    WHERE n.session_date=c.session_date AND n.kind=c.kind AND n.observed_on NOT LIKE 'backfill:%')
            '''
            params = [end]
            if not include_waiting:
                query += " AND (c.state='running' OR c.due_at<=?)"
                params.append(self.stamp())
            if not retry:
                query += ' AND substr(c.observed_on,1,10)=?'
                params.append(end)
            query += ' ORDER BY (c.session_date=?) DESC'
            if retry:
                query += """, EXISTS(SELECT 1 FROM daily_check n WHERE n.session_date=c.session_date
                    AND n.kind=c.kind AND n.state IN ('complete','partial'))"""
            query += ', c.session_date DESC, c.kind DESC'
            params.append(end)
            return db.execute(query, params).fetchall()

    def source_stamp(self, seconds=0):
        return self.stamp(int(monotonic() - self.started) + seconds)

    def cooldown(self):
        with self.journal() as db:
            row = db.execute("SELECT retry_at,error FROM history_source_state WHERE source='baostock' AND retry_at>?",
                             (self.source_stamp(),)).fetchone()
        return {'retry_at': row[0], 'source_error': row[1]} if row else None

    def _error(self, key, exc):
        code = getattr(exc, 'code', 'history_source_failed')
        # Cool down across workers and scheduled invocations when the transport fails.
        failed = code in ('history_source_failed', 'history_source_timeout', 'history_source_limited')
        message = str(exc)
        state = 'pending' if code == COOLDOWN else 'failed'
        with self.journal() as db:
            if failed:
                retry_at = self.source_stamp(3600 if code == 'history_source_limited' else 600)
                db.execute("""INSERT INTO history_source_state VALUES ('baostock',?,?)
                    ON CONFLICT(source) DO UPDATE SET retry_at=excluded.retry_at,error=excluded.error
                    WHERE history_source_state.retry_at < excluded.retry_at""", (retry_at, code))
                retry_at, source_error = db.execute(
                    "SELECT retry_at,error FROM history_source_state WHERE source='baostock'").fetchone()
                self.source_pause = {'retry_at': retry_at, 'source_error': source_error}
            due = self.source_pause['retry_at'] if code == COOLDOWN or failed else self.stamp(120)
            db.execute('''UPDATE daily_check SET state=?,due_at=?,detail=?,attempts=attempts-?
                          WHERE (observed_on,session_date,kind)=(?,?,?)''',
                       (state, due, json.dumps({'code': code, 'message': message}), int(code == COOLDOWN), *key))
        return {'session_date': key[1], 'kind': key[2], 'state': state, 'code': code, 'message': message}

    def _bao(self, kind, session):
        self.source_pause = self.cooldown()
        require(not self.source_pause, 'BaoStock 暂停请求，已保留待补范围。', COOLDOWN)
        self.bao_requests += 1
        try:
            return baostock(kind, session)
        except LedgerError as exc:
            if exc.code not in ('history_source_timeout', 'history_source_failed'):
                raise
            sleep(2)
            self.source_pause = self.cooldown()
            require(not self.source_pause, 'BaoStock 暂停请求，已保留待补范围。', COOLDOWN)
            self.bao_requests += 1
            return baostock(kind, session)

    def check(self, key, *, verify_existing=True):
        _, session, kind = key
        try:
            with writer(self.root, name=f'history-date-{session}-{kind}'):
                return self._check(key, verify_existing=verify_existing)
        except LedgerError as exc:
            if exc.code != 'history_busy':
                raise
            return {'session_date': session, 'kind': kind, 'state': 'busy', 'code': exc.code}

    def _check(self, key, *, verify_existing):
        observed, session, kind = key
        with self.journal() as db:
            saved = db.execute('SELECT state,detail FROM daily_check WHERE (observed_on,session_date,kind)=(?,?,?)', key).fetchone()
            if saved and saved[0] in CHECKED:
                return {'session_date': session, 'kind': kind, 'state': saved[0], **json.loads(saved[1]), 'reused': True}
            db.execute('''INSERT INTO daily_check(observed_on,session_date,kind,state,attempts) VALUES (?,?,?,'running',1)
                       ON CONFLICT(observed_on,session_date,kind) DO UPDATE SET state='running',attempts=attempts+1''', key)
        try:
            started = monotonic()
            names = {s for s, category in self.backend.daily_universe(session).items() if category == kind}
            progress(key, f'证券范围 {len(names)}', started)
            require(bool(names), '尚无可验证的证券范围。', 'history_reference_failed')
            from . import migration, primary
            rule = migration.primary(self.root,'daily',kind,session)
            if rule:
                return primary.daily(self,key,names,rule)
            if not verify_existing:
                result = self.reconcile(key, names, {}, set(), set(), None, scan_only=True)
                if result is not None:
                    return result
            staging = self.root / 'sync-staging'
            staging.mkdir(exist_ok=True)
            path = staging / staged_response_name(key)
            if path.is_file():
                payload = json.loads(path.read_text(encoding='utf-8'))
                observed_at = datetime.fromisoformat(payload['fetched_at'])
                raw = payload['rows']
            else:
                started = monotonic()
                raw = self._bao(kind, session)
                observed_at = self.now
                progress(key, f'BaoStock 返回 {len(raw)} 行', started)
            bars, suspended, invalid = parse_daily(raw, session, kind, observed_at)
            if not path.exists():
                stage = path.with_suffix('.tmp')
                stage.write_text(json.dumps({'fetched_at': observed_at.isoformat(), 'rows': raw}), encoding='utf-8')
                stage.replace(path)
            started = monotonic()
            selected, trial = migration.compare_daily(self.backend, key, bars, self.now)
            result = self.reconcile(key, names, selected, suspended, invalid, raw,
                                    preserve_existing=not verify_existing, trial=trial, original=bars)
            progress(key, f"核对完成 {result['state']}", started)
            path.unlink(missing_ok=True)
            return result
        except Exception as exc:
            return self._error(key, exc)

    def reconcile(self, key, names, bars, suspended, invalid, raw, *, scan_only=False, preserve_existing=False,
                  trial=None, original=None):
        observed, session, kind = key
        with self.journal() as db:
            if trial:
                from .migration import route
                if route(self.root, 'daily', kind, session) != trial[0]:
                    require(original is not None, '采集时路由变化，保留原批次。','revision_conflict')
                    bars = original
                    trial[1].update(state='held', selected=BAO, issues={'batch':'route_changed'})
            # When recovery races another job, compare to the latest committed rows under the writer lock.
            existing, excused = self.backend.daily_coverage(names, session)
            previous = {s: (reason, candidate, due_at) for s, reason, candidate, due_at in db.execute(
                'SELECT symbol,reason,candidate,due_at FROM daily_gap WHERE session_date=? AND kind=?', (session, kind))}
            if scan_only:
                final = {security for security, (_, _, due_at) in previous.items() if due_at == ''}
                if names - existing.keys() - excused.keys() - final:
                    return None
            changes, gaps, positive, details, preserved = [], {}, set(), {}, set()
            for security in sorted(names):
                old, new = existing.get(security), bars.get(security)
                if new and (not old or same_values(old, new) or comparable(old, new)):
                    positive.add(security)
                    if not old:
                        changes.append(new)
                    continue
                if not new and security in excused:
                    continue
                if (scan_only or preserve_existing) and old:
                    (preserved if security in previous else positive).add(security)
                    continue
                if new and old:
                    digest = fingerprint(new)
                    reason, candidate, due_at = previous.get(security, (None, None, None))
                    if old['source'] == BAO and reason == 'pending_revision' and candidate == digest and due_at:
                        positive.add(security)
                        changes.append({**new, 'pre_close': new['pre_close'] or old.get('pre_close')})
                    else:
                        gaps[security] = ('pending_revision' if old['source'] == BAO else 'source_conflict', digest)
                        details[security] = {'old': observed_values(old), 'new': observed_values(new)}
                elif security in suspended and not old:
                    continue
                elif security in suspended and old:
                    gaps[security] = ('conflicting_evidence', '')
                    details[security] = {'old': observed_values(old), 'new': None, 'note': '数据源标记停牌，但库内已有行情'}
                elif security in previous and previous[security][2] == '':
                    preserved.add(security)
                else:
                    gaps[security] = ('missing_bar' if old else 'source_absence_unconfirmed', '')
                    if old:
                        details[security] = {'old': observed_values(old), 'new': None, 'note': '数据源本日无该证券行情'}
            if changes:
                writable(self.root, self.config)
                self.backend.put('daily_bars', self.backend.pl.DataFrame(changes),
                                 message=f'daily:{observed}:{session}:{kind}')
            if suspended & names and self.config.get('evidence_enabled', True):
                acceptable = (suspended & names) - existing.keys() - bars.keys()
                if acceptable:
                    self.backend.record_bulk_halts(acceptable, session, raw, self.now)
            # Reload evidence for new exemptions and remove exemptions revoked by trades.
            _, verified = self.backend.daily_coverage(names - positive, session) if names - positive else ({}, {})
            for security in names - positive - gaps.keys() - preserved - verified.keys():
                gaps[security] = ('source_absence_unconfirmed', '')
            open_gaps = gaps.keys() | preserved
            covered = (positive | verified.keys()) - open_gaps
            if raw is not None and not preserve_existing and (len(bars.keys() & names) + len(suspended & names)) < len(names)*0.9:
                # An entire missing market or a short result must be fetched as a cohort again.
                state = 'failed'
            else:
                state = 'failed' if self.reference_warning else 'partial' if open_gaps else 'complete'
            progress(key, f'已写入 {len(changes)} 行，缺口 {len(open_gaps)}，更新核对记录')
            revision = self.backend.lake.snapshot()
            # A newly proven trade invalidates a whole-day exemption for every dataset.
            db.executemany(REOPEN_EXEMPTIONS, [(s, session) for s in positive])
            records = [(s, 'daily_bars', session, int(s in covered), verified.get(s, ''), 0) for s in covered]
            db.executemany('''INSERT INTO coverage(symbol,dataset,session_date,complete,reason,gap_attempts)
                VALUES (?,?,?,?,?,?) ON CONFLICT(dataset,symbol,session_date) DO UPDATE SET
                complete=1,reason=excluded.reason,gap_attempts=0''', records)
            db.executemany('''DELETE FROM daily_gap WHERE (session_date,kind,symbol)=(?,?,?)''',
                           [(session, kind, s) for s in covered])
            db.executemany('''INSERT INTO daily_gap(session_date,kind,symbol,reason,due_at,candidate,detail) VALUES (?,?,?,?,?,?,?)
                ON CONFLICT(session_date,kind,symbol) DO UPDATE SET
                reason=excluded.reason,candidate=excluded.candidate,detail=excluded.detail,
                attempts=CASE WHEN daily_gap.due_at='' OR
                    (daily_gap.reason=excluded.reason AND daily_gap.candidate=excluded.candidate)
                    THEN daily_gap.attempts ELSE 0 END,
                due_at=CASE WHEN daily_gap.due_at='' OR
                    (daily_gap.reason=excluded.reason AND daily_gap.candidate=excluded.candidate)
                    THEN daily_gap.due_at ELSE excluded.due_at END''',
                [(session, kind, s, reason, self.stamp(120 if reason == 'pending_revision' else 0), candidate,
                  json.dumps(details[s], ensure_ascii=False) if s in details else '')
                 for s, (reason, candidate) in gaps.items()])
            if raw is not None and state != 'failed':
                # Successful date-wide observations count even if every targeted
                # K-line fallback expresses an empty result as a source exception.
                limit = self.config.get('gap_retry_limit', 3)
                db.execute('''UPDATE daily_gap SET attempts=attempts+1,
                                      due_at=CASE WHEN attempts+1>=? THEN '' ELSE due_at END
                    WHERE session_date=? AND kind=? AND reason='source_absence_unconfirmed' AND due_at<>'' ''',
                    (limit, session, kind))
            # Align the old receipts without reopening their broad historical requests.
            db.execute('''UPDATE batch SET status='complete'
                WHERE dataset='daily_bars' AND status IN ('pending','running','failed','partial','deferred')
                AND start=? AND end=? AND EXISTS (SELECT 1 FROM coverage c
                    WHERE c.dataset=batch.dataset AND c.symbol=batch.symbol AND c.session_date=? AND c.complete=1)''',
                (session, session, session))
            detail = {'expected': len(names), 'covered': len(covered), 'written': len(changes),
                      'gaps': len(open_gaps), 'invalid_rows': len(invalid & names), 'outside_directory': len((bars.keys() | suspended | invalid) - names),
                      'reference_warning': self.reference_warning, 'snapshot': revision}
            if trial:
                detail['migration'] = dict(revision=trial[0]['revision'], **trial[1])
                detail['migration']['published'] = sorted(symbol(row['symbol']) for row in changes
                                                          if row['source']=='galaxy')
            db.execute('''UPDATE daily_check SET state=?,due_at=?,snapshot=?,detail=?
                       WHERE (observed_on,session_date,kind)=(?,?,?)''',
                       (state, self.stamp(600) if state == 'failed' else '', revision, json.dumps(detail), *key))
            if state in CHECKED and not observed.startswith('backfill:'):
                db.execute("""UPDATE daily_check SET state=?,due_at='',snapshot=?,detail=?
                              WHERE session_date=? AND kind=? AND observed_on LIKE 'backfill:%'
                              AND state IN ('failed','pending')""",
                           (state, revision, json.dumps(detail), session, kind))
            return {'session_date': session, 'kind': kind, 'state': state, **detail}

    def daily(self, session=None, *, retry=False, preopen=False, maximum=RETRY_BATCHES, phase=None, deferred=False,
              time_budget_minutes=DAILY_TIME_BUDGET_MINUTES):
        writable(self.root, self.config)
        self.reference()
        target = self.last_session(session, before_today=preopen)
        self.recover_source_conflicts()
        if not retry or preopen:
            self.plan_daily(target)
        jobs = self._work(target, retry=retry or preopen)
        if phase:
            jobs = [job for job in jobs if (job[1] == target) == (phase == 'today')]
        results = []
        started = monotonic()
        requests_before = self.bao_requests
        time_budget_seconds = time_budget_minutes * 60
        deadline = started + time_budget_seconds
        self.source_pause = self.cooldown() if jobs or retry else None
        from . import migration
        for observed, date, kind, _ in jobs[:maximum]:
            if monotonic() >= deadline:
                break
            if self.source_pause and not migration.primary(self.root,'daily',kind,date):
                continue
            results.append(self.check((observed, date, kind)))
        if (retry or preopen) and not self.source_pause and monotonic() < deadline:
            self.repair(target, maximum=min(50, max(RETRY_BATCHES, maximum)), deferred=deferred, deadline=deadline)
        remaining = max(0, len(jobs) - sum(result['state'] in CHECKED for result in results))
        stop = ('source_cooldown' if self.source_pause else 'deadline' if remaining and monotonic() >= deadline
                else 'batch_limit' if remaining and len(results) == maximum
                else 'pending_checks' if remaining else 'queue_drained')
        with self.journal() as db:
            detail = capacity_state(db)
            detail['collector'] = migration.sources(self.root,target)['daily_bars']
            retrying_gaps = db.execute("SELECT 1 FROM daily_gap WHERE session_date<=? AND due_at<>'' LIMIT 1",
                                       (target,)).fetchone()
            target_states = db.execute('''SELECT c.kind,c.state FROM daily_check c WHERE c.session_date=?
              AND c.observed_on=(SELECT MAX(n.observed_on) FROM daily_check n WHERE n.kind=c.kind AND n.session_date=c.session_date
               AND n.observed_on NOT LIKE 'backfill:%')''', (target,)).fetchall()
            ok = len(target_states)==2 and all(r['state']=='complete' for r in target_states)
            factors_ready = bool(db.execute('SELECT 1 FROM factor_check WHERE session_date=? AND complete=1', (target,)).fetchone())
            checked = [r for r in detail['checks'] if r['session_date'] != target]
            review_ok = bool(checked) and all(r['state']=='complete' for r in checked)
            if phase == 'review':
                ok = review_ok
        waiting = self._work(target, retry=retry or preopen, include_waiting=True)
        if phase:
            waiting = [job for job in waiting if (job[1] == target) == (phase == 'today')]
        return {**detail, 'target': target, 'complete': ok and (not preopen or factors_ready),
                'target_daily_complete': ok, 'target_factors_complete': factors_ready,
                'results': results, 'failed_batches': sum(r['state']=='failed' for r in results),
                'daily_work': {'eligible': len(jobs), 'attempted': len(results),
                               'remaining': remaining, 'stop_reason': stop,
                               'baostock_requests': self.bao_requests - requests_before,
                               'time_budget_seconds': time_budget_seconds,
                               'elapsed_seconds': round(monotonic() - started, 2)},
                'review_complete': review_ok,
                'continuation_needed': bool(waiting or retrying_gaps), **(self.source_pause or {}),
                **space(self.root, self.config)}

    def recover_source_conflicts(self):
        """Re-evaluate stored pairs once and queue dates that need fresh evidence."""
        with self.journal() as db:
            # A v0.2.8 upgrade could queue a date solely to retry a final gap.
            db.execute("""DELETE FROM daily_check AS c
                WHERE c.observed_on LIKE '%~source-review' AND c.state IN ('pending','failed')
                AND NOT EXISTS (SELECT 1 FROM daily_gap g
                    WHERE (g.session_date,g.kind)=(c.session_date,c.kind) AND g.due_at<>'')""")
            if db.execute('PRAGMA user_version').fetchone()[0] >= SOURCE_CONFLICTS_REVIEWED:
                return
            rows = db.execute("""SELECT session_date,kind,symbol,candidate,detail,due_at FROM daily_gap
                                 WHERE reason='source_conflict' ORDER BY session_date,kind""").fetchall()
            for (session, kind), group in groupby(rows, key=lambda row: row[:2]):
                equivalents = {}
                needs_check = False
                for _, _, security, candidate, payload, due_at in group:
                    pair = recorded_conflict(payload, candidate)
                    if pair is None:
                        needs_check |= bool(due_at)
                    elif comparable(*pair):
                        equivalents[security] = (pair[0], due_at)
                if equivalents:
                    bars, _ = self.backend.daily_coverage(equivalents.keys(), session)
                    resolved = {security for security, (old, _) in equivalents.items()
                                      if security in bars and bars[security]['source'] == old['source']
                                      and same_values(bars[security], old)}
                    needs_check |= any(equivalents[security][1] for security in equivalents.keys() - resolved)
                    db.executemany('DELETE FROM daily_gap WHERE (session_date,kind,symbol)=(?,?,?)',
                                   [(session, kind, security) for security in resolved])
                    db.executemany("""INSERT INTO coverage(dataset,symbol,session_date,complete,reason)
                        VALUES ('daily_bars',?,?,1,'') ON CONFLICT(dataset,symbol,session_date)
                        DO UPDATE SET complete=1,reason='',gap_attempts=0""",
                                   [(security, session) for security in resolved])
                    if resolved:
                        self._settle(db, session, kind)
                if needs_check:
                    previous = db.execute("""SELECT observed_on,state FROM daily_check WHERE session_date=? AND kind=?
                        AND observed_on NOT LIKE 'backfill:%' ORDER BY observed_on DESC LIMIT 1""", (session, kind)).fetchone()
                    if not previous or previous[1] in CHECKED:
                        observed = (previous[0] if previous else session) + '~source-review'
                        db.execute("""INSERT OR IGNORE INTO daily_check(observed_on,session_date,kind,state)
                                      VALUES (?,?,?,'pending')""", (observed, session, kind))
            db.execute(f'PRAGMA user_version={SOURCE_CONFLICTS_REVIEWED}')

    @contextmanager
    def readonly(self):
        """Reports must not wait for, or be blocked by, a running collection."""
        path = self.root / 'strathive-sync.sqlite3'
        require(path.is_file(), '历史同步记录尚未建立。', 'history_not_initialized')
        db = sqlite3.connect(f'{path.as_uri()}?mode=ro', uri=True)
        db.row_factory = sqlite3.Row
        try:
            yield db
        finally:
            db.close()

    def report(self, start=None, end=None):
        """Completeness of the daily history, from the check receipts and remaining gaps."""
        end = end or self.last_session()
        if not start:
            last_day = day(end)
            start = last_day.replace(year=last_day.year - 3, day=min(last_day.day, 28) if last_day.month == 2 else last_day.day).isoformat()
        sessions = self.backend.sessions(start, end)
        require(bool(sessions), '窗口内没有交易日。')
        first, last = sessions[0], sessions[-1]
        with self.readonly() as db:
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            require('daily_check' in tables, '尚未采集过按交易日的日线。', 'history_not_initialized')
            best = {}
            for row in db.execute("""SELECT session_date,kind,state,detail FROM daily_check
                    WHERE session_date BETWEEN ? AND ? ORDER BY rowid""", (first, last)):
                key = (row['session_date'], row['kind'])
                finished = row['state'] in ('complete', 'partial')
                if finished or key not in best or best[key][0] not in ('complete', 'partial'):
                    best[key] = (row['state'], json.loads(row['detail'] or '{}'))
            columns = {r[1] for r in db.execute('PRAGMA table_info(daily_gap)')}
            gap_rows = db.execute(f"""SELECT kind,reason,due_at='' AS final,substr(session_date,1,4) AS year,COUNT(*) AS n
                FROM daily_gap WHERE session_date BETWEEN ? AND ? GROUP BY kind,reason,final,year""", (first, last)).fetchall()
            factors = (db.execute('SELECT COUNT(*) FROM factor_check WHERE complete=1 AND session_date BETWEEN ? AND ?',
                                  (first, last)).fetchone()[0] if 'factor_check' in tables else 0)
        gaps_by = defaultdict(int)
        distribution = defaultdict(lambda: {'retrying': 0, 'final': 0})
        for row in gap_rows:
            gaps_by[row['kind'], row['year']] += row['n']
            distribution[row['kind'], row['reason']]['final' if row['final'] else 'retrying'] += row['n']
        kinds = defaultdict(lambda: defaultdict(lambda: {'days': 0, 'expected': 0}))
        unchecked, index = [], {session: number for number, session in enumerate(sessions)}
        for session in sessions:
            states = [best.get((session, kind), ('missing', {}))[0] for kind in KINDS]
            if not all(state in ('complete', 'partial') for state in states):
                if unchecked and unchecked[-1][2] == index[session] - 1:
                    unchecked[-1][1], unchecked[-1][2] = session, index[session]
                else:
                    unchecked.append([session, session, index[session]])
            for kind in KINDS:
                state, detail = best.get((session, kind), ('missing', {}))
                if state in ('complete', 'partial'):
                    cell = kinds[kind][session[:4]]
                    cell['days'] += 1
                    cell['expected'] += detail.get('expected', 0)

        def summary(parts):
            expected = sum(c['expected'] for c in parts)
            return expected, sum(c['days'] for c in parts)
        result = {'window': {'start': first, 'end': last, 'trading_days': len(sessions)}, 'kinds': {}, 'by_year': {}}
        for kind in KINDS:
            expected, days = summary(kinds[kind].values())
            gaps = sum(n for (k, _), n in gaps_by.items() if k == kind)
            result['kinds'][kind] = {'checked_days': days, 'expected_cells': expected, 'gap_cells': gaps,
                                     'covered_cells': expected - gaps,
                                     'completeness': round((expected - gaps) / expected, 6) if expected else None,
                                     'gaps': {reason: states for (k, reason), states in sorted(distribution.items()) if k == kind}}
        for year in sorted({y for kind in KINDS for y in kinds[kind]}):
            expected = sum(kinds[kind][year]['expected'] for kind in KINDS if year in kinds[kind])
            gaps = sum(n for (_, y), n in gaps_by.items() if y == year)
            result['by_year'][year] = {'expected_cells': expected, 'gap_cells': gaps,
                                       'completeness': round((expected - gaps) / expected, 6) if expected else None}
        total_expected = sum(v['expected_cells'] for v in result['kinds'].values())
        total_gaps = sum(v['gap_cells'] for v in result['kinds'].values())
        result['total'] = {'expected_cells': total_expected, 'gap_cells': total_gaps,
                           'completeness': round((total_expected - total_gaps) / total_expected, 6) if total_expected else None}
        result['unchecked'] = {'days': sum(index[r[1]] - index[r[0]] + 1 for r in unchecked),
                               'ranges': [[r[0], r[1]] for r in unchecked]}
        result['factors'] = {'complete_days': factors, 'trading_days': len(sessions)}
        return result

    def gaps(self, *, reason=None, kind=None, state=None, security=None, start=None, end=None,
             limit=50, cursor=None, summary=False):
        """Counts per category, or one keyset page of the exact cells."""
        require(state in (None, 'retrying', 'final'), 'state 为 retrying 或 final。')
        require(kind in (None, *KINDS), 'kind 为 stock 或 etf。')
        require(type(limit) is int and 1 <= limit <= 500, 'limit 须在 1 到 500 之间。')
        where, params = ['1=1'], []
        for column, value in (('reason', reason), ('kind', kind), ('symbol', security)):
            if value:
                where.append(f'{column}=?')
                params.append(value)
        if start:
            where.append('session_date>=?')
            params.append(start)
        if end:
            where.append('session_date<=?')
            params.append(end)
        if state:
            where.append("due_at=''" if state == 'final' else "due_at<>''")
        clause = ' AND '.join(where)
        with self.readonly() as db:
            columns = {r[1] for r in db.execute('PRAGMA table_info(daily_gap)')}
            detail = 'detail' if 'detail' in columns else "'' AS detail"
            if summary:
                rows = db.execute(f"""SELECT reason,kind,due_at='' AS final,COUNT(*) AS n FROM daily_gap
                    WHERE {clause} GROUP BY reason,kind,final""", params).fetchall()
                counts = defaultdict(lambda: {'total': 0, 'retrying': 0, 'final': 0, 'kinds': {}})
                for row in rows:
                    entry = counts[row['reason']]
                    entry['total'] += row['n']
                    entry['final' if row['final'] else 'retrying'] += row['n']
                    entry['kinds'][row['kind']] = entry['kinds'].get(row['kind'], 0) + row['n']
                return {'total': sum(v['total'] for v in counts.values()), 'reasons': dict(sorted(counts.items()))}
            total = db.execute(f'SELECT COUNT(*) FROM daily_gap WHERE {clause}', params).fetchone()[0]
            if cursor:
                try:
                    session, key_kind, key_symbol = json.loads(urlsafe_b64decode(cursor.encode()))
                except Exception as exc:
                    raise LedgerError('invalid_input', '无效的分页游标。') from exc
                clause += ' AND (session_date<? OR (session_date=? AND (kind>? OR (kind=? AND symbol>?))))'
                params += [session, session, key_kind, key_kind, key_symbol]
            page = db.execute(f"""SELECT session_date,kind,symbol,reason,attempts,due_at,candidate,{detail} FROM daily_gap
                WHERE {clause} ORDER BY session_date DESC,kind,symbol LIMIT ?""", (*params, limit + 1)).fetchall()
        more, page = len(page) > limit, page[:limit]
        rows = []
        for row in page:
            item = {'session_date': row['session_date'], 'kind': row['kind'], 'symbol': row['symbol'],
                    'reason': row['reason'], 'attempts': row['attempts'],
                    'state': 'retrying' if row['due_at'] else 'final', 'due_at': row['due_at'] or None}
            if row['detail']:
                item.update(json.loads(row['detail']))
            elif row['candidate']:
                item['candidate_fingerprint'] = row['candidate']
            rows.append(item)
        # Rows from before values were recorded: read the stored side from the lake, for this page only.
        pending = defaultdict(list)
        for item in rows:
            if 'old' not in item and item['reason'] in ('source_conflict', 'conflicting_evidence', 'missing_bar', 'pending_revision'):
                pending[item['session_date']].append(item)
        for session, items in pending.items():
            old, _ = self.backend.daily_coverage({item['symbol'] for item in items}, session)
            for item in items:
                if item['symbol'] in old:
                    item['old'] = observed_values(old[item['symbol']])
                    item['new'] = 'unavailable' if item['reason'] != 'missing_bar' else None
        last = page[-1] if more else None
        return {'total': total, 'rows': rows,
                'next_cursor': urlsafe_b64encode(json.dumps([last['session_date'], last['kind'], last['symbol']]).encode()).decode()
                if last else None}

    def snapshot(self, session=None):
        self.reference()
        target = self.last_session(session)
        require((self.clock.hour, self.clock.minute) >= (15, 30) or target < self.clock.date().isoformat(),
                '收盘快照须在北京时间 15:30 后采集。', 'history_session_unfinished')
        require(target == self.last_session(), '实时快照只支持最近已收盘的交易日。')
        require(self.clock.date().isoformat() != target or (self.clock.hour, self.clock.minute) >= (15, 30),
                '收盘快照尚未就绪。', 'history_session_unfinished')
        names = self.backend.daily_universe(target)
        from . import primary, migration
        errors = {}
        if any(migration.primary(self.root,'daily',k,target) for k in KINDS):
            rows, errors = primary.snapshot(self.backend,names,target,self.now)
        else:
            rows = sina_snapshot(names, target, self.backend.native, self.now)
        sources = {r.get('source','sina_snapshot') for r in rows.values()}
        path = self.root / 'latest-close-snapshot.json'
        with writer(self.root, wait=True):
            temp = path.with_suffix('.tmp')
            temp.write_text(json.dumps({'session_date': target, 'observed_at': self.stamp(), 'rows': list(rows.values())},
                                       ensure_ascii=False), encoding='utf-8')
            temp.replace(path)
        return {'session_date': target, 'source': next(iter(sources)) if len(sources)==1 else 'mixed',
                'errors': errors, 'rows': len(rows),
                'expected': len(names), 'missing': sorted(set(names) - rows.keys()), 'output': str(path),
                'complete': len(rows) == len(names)}

    def cell_key(self, security, session):
        security = symbol(security)
        self.last_session(session)
        kind = self.backend.daily_universe(session).get(security)
        require(kind in KINDS, '该证券不在指定交易日的日线目录范围内。')
        return session, kind, security

    def repair_bars(self, names, session, old):
        from . import migration, primary
        rules = {k:migration.primary(self.root,'daily',k,session) for k in KINDS}
        if not any(rules.values()):
            return self.backend.repair_daily(names,session)
        universe = self.backend.daily_universe(session)
        wanted = {s:universe[s] for s in names if s not in old and migration.applies(rules.get(universe.get(s)),s)}
        result, _ = primary.collect(self.backend,wanted,session,self.now)
        missing = sorted(set(names)-result.keys())
        if missing:
            try:
                result.update(self.backend.repair_daily(missing,session))
            except Exception:
                if not result:
                    raise
        return result

    def retry_cell(self, *, security, session):
        session, kind, security = self.cell_key(security, session)
        key = (session, kind, security)
        result = {'session_date': session, 'kind': kind, 'symbol': security}
        with writer(self.root, name=f'history-date-{session}-{kind}'):
            existing, excused = self.backend.daily_coverage({security}, session)
            candidate, error = None, None
            try:
                if not existing and not excused:
                    self.backend.prefetch_daily_evidence(security, session)
                    _, excused = self.backend.daily_coverage({security}, session)
                if not excused:
                    candidate = self.repair_bars([security],session,existing).get(security)
                    if candidate and not number(candidate['volume']):
                        candidate = None
            except Exception as exc:
                error = {'code': getattr(exc, 'code', 'history_source_failed'), 'message': str(exc)}
            with self.journal() as db:
                saved = db.execute("""SELECT reason,due_at FROM daily_gap
                    WHERE (session_date,kind,symbol)=(?,?,?)""", key).fetchone()
                existing, excused = self.backend.daily_coverage({security}, session)
                old = existing.get(security)
                reason = excused.get(security) if candidate is None else None
                if reason:
                    self.resolve_cells(db, session, [(kind, security, reason)])
                    return {**result, 'state': 'not_expected', 'complete': True, 'written': 0, 'reason': reason}
                if candidate and not old:
                    self.backend.put('daily_bars', self.backend.pl.DataFrame([candidate]),
                                     message=f'daily-retry-cell:{session}:{security}')
                    self.resolve_cells(db, session, [(kind, security, '')])
                    return {**result, 'state': 'complete', 'complete': True, 'written': 1}
                if candidate and old:
                    matches = same_values(old, candidate) or comparable(old, candidate)
                    if matches and (not saved or saved[0] not in ('source_conflict', 'conflicting_evidence', 'pending_revision')
                                    or old['source'] != candidate['source'] and saved[0] == 'source_conflict'):
                        self.resolve_cells(db, session, [(kind, security, '')])
                        return {**result, 'state': 'complete', 'complete': True, 'written': 0}
                    if not matches:
                        detail = {'old': observed_values(old), 'new': observed_values(candidate)}
                        if not saved:
                            db.execute("""INSERT INTO daily_gap(session_date,kind,symbol,reason,detail)
                                          VALUES (?,?,?,'source_conflict',?)""",
                                       (*key, json.dumps(detail, ensure_ascii=False)))
                            self._settle(db, session, kind, include_complete=True)
                        return {**result, **detail, 'state': 'retrying' if saved and saved[1] else 'final',
                                'reason': 'source_conflict', 'complete': False, 'written': 0}
                return {**result, 'state': ('retrying' if saved[1] else 'final') if saved else 'unconfirmed',
                        'reason': saved[0] if saved else 'source_absence_unconfirmed',
                        'complete': False, 'written': 0, **(error or {})}

    def fill_cell(self, *, security, session, values, source, replace=False):
        session, kind, security = self.cell_key(security, session)
        source = source.strip()
        require(bool(source), '请提供人工补录的数据来源。')
        row = {'symbol': vendor_symbol(security), 'trade_date': day(session),
               **{name: values[name] for name in VALUE_FIELDS},
               'volume_unit': 'units' if kind == 'etf' else 'shares', 'source': f'manual:{source}',
               'fetched_at': self.now, 'data_version': 'v1'}
        checked = normalize(row, '1d', None)
        require(checked['volume'] > 0, '人工补录须提供有成交的日线，停牌或无竞价请用证据核对。')
        row.update({name: checked[name] for name in VALUE_FIELDS})
        result = {'session_date': session, 'kind': kind, 'symbol': security}
        with writer(self.root, name=f'history-date-{session}-{kind}'), self.journal() as db:
            existing, _ = self.backend.daily_coverage({security}, session)
            old = existing.get(security)
            changed = not old or not same_values(old, row)
            if old and changed and not replace:
                return {**result, 'state': 'conflict', 'complete': False, 'written': 0,
                        'old': observed_values(old), 'new': observed_values(row),
                        'message': '已有行情与输入不同。核对两侧行情后可用 --replace 确认更正。'}
            if changed:
                row['pre_close'] = old.get('pre_close') if old else None
                self.backend.put('daily_bars', self.backend.pl.DataFrame([row]),
                                 message=f'daily-fill-cell:{session}:{security}')
            self.resolve_cells(db, session, [(kind, security, '')])
            return {**result, 'state': 'complete', 'complete': True, 'written': int(changed),
                    'snapshot': self.backend.lake.snapshot(), 'source': row['source'] if changed else old['source']}

    def repair(self, end, *, maximum, deferred=False, deadline=float('inf')):
        """Retry exact outstanding keys. Only pending same-source revisions need another full response."""
        from .sync import source_message

        deadline = min(deadline, monotonic() + 120)
        with self.journal() as db:
            revisions = db.execute("""SELECT DISTINCT session_date,kind FROM daily_gap
                WHERE reason='pending_revision' AND (due_at<>'' AND due_at<=? OR due_at='' AND ?) AND session_date<=?
                ORDER BY session_date DESC LIMIT ?""", (self.stamp(), deferred, end, min(maximum, 2))).fetchall()
        for session, kind in revisions:
            if self.source_pause or monotonic() >= deadline:
                return
            self.check((f'{end}~{self.now.isoformat()}', session, kind))
        if self.source_pause:
            return
        with self.journal() as db:
            gaps = db.execute("""SELECT session_date,kind,symbol,reason,attempts,candidate,due_at FROM daily_gap
                WHERE (due_at<>'' AND due_at<=? OR due_at='' AND ?) AND session_date<=? AND reason<>'pending_revision'
                ORDER BY (session_date=?) DESC, due_at, session_date LIMIT ?""",
                (self.stamp(), deferred, end, end, maximum)).fetchall()
        groups = defaultdict(list)
        for session, *cell in gaps:
            groups[session].append(tuple(cell))
        current_cells = """SELECT kind,symbol,reason,attempts,candidate,due_at FROM daily_gap WHERE session_date=?"""
        for session, members in groups.items():
            for batch in batched(members, 12):
                if monotonic() >= deadline:
                    return
                with self.journal() as db:
                    current = set(db.execute(current_cells, (session,)))
                batch = [cell for cell in batch if cell in current]
                if not batch:
                    continue
                names = {member[1] for member in batch}
                old, excused = self.backend.daily_coverage(names, session)
                for _, security, reason, *_ in batch:
                    if monotonic() >= deadline:
                        break
                    if security not in old and security not in excused and reason != 'source_conflict':
                        self.backend.prefetch_daily_evidence(security, session)
                _, excused = self.backend.daily_coverage(names, session)
                remaining = sorted(names - excused.keys())
                try:
                    bars = self.repair_bars(remaining,session,old) if remaining and monotonic()<deadline else {}
                    source_error = bool(remaining and monotonic()>=deadline and not bars)
                except Exception as exc:
                    bars, source_error = {}, source_message(exc)
                with self.journal() as db:
                    current = set(db.execute(current_cells, (session,)))
                    old, excused = self.backend.daily_coverage(names, session)
                    changed = []
                    covered = []
                    for cell in batch:
                        if cell not in current:
                            continue
                        kind, security, reason, attempts, digest, due_at = cell
                        candidate = bars.get(security)
                        if security in excused and not candidate:
                            covered.append((kind, security, excused[security]))
                        elif candidate and (security not in old or reason == 'source_conflict' and digest == fingerprint(candidate)):
                            if security in old and not candidate.get('pre_close') and old[security].get('pre_close'):
                                candidate = {**candidate, 'pre_close': old[security]['pre_close']}
                            changed.append(candidate)
                            covered.append((kind, security, ''))
                        else:
                            used = attempts + int(not source_error)
                            # Every reason stops after the retry limit and keeps its final reason.
                            due = ('' if not due_at or used >= self.config.get('gap_retry_limit', 3)
                                   else self.stamp(7*86400 if used >= 3 else 86400 if used else 1800))
                            db.execute('UPDATE daily_gap SET attempts=?,due_at=? WHERE (session_date,kind,symbol)=(?,?,?)',
                                       (used, due, session, kind, security))
                    if changed:
                        self.backend.put('daily_bars', self.backend.pl.DataFrame(changed),
                                         message=f'daily-repair:{session}')
                    self.resolve_cells(db, session, covered)

    def resolve_cells(self, db, session, covered, *, revision=None):
        for kind, security, reason in covered:
            if not reason:
                db.execute(REOPEN_EXEMPTIONS, (security, session))
            db.execute('DELETE FROM daily_gap WHERE (session_date,kind,symbol)=(?,?,?)', (session, kind, security))
            db.execute("""INSERT INTO coverage(dataset,symbol,session_date,complete,reason)
                       VALUES ('daily_bars',?,?,1,?) ON CONFLICT(dataset,symbol,session_date)
                       DO UPDATE SET complete=1,reason=excluded.reason,gap_attempts=0""", (security, session, reason))
        for kind in {item[0] for item in covered}:
            self._settle(db, session, kind, revision=revision)

    def _settle(self, db, session, kind, *, include_complete=False, revision=None):
        remaining = db.execute('SELECT COUNT(*) FROM daily_gap WHERE session_date=? AND kind=?',
                               (session, kind)).fetchone()[0]
        for observed, state, payload in db.execute('SELECT observed_on,state,detail FROM daily_check WHERE session_date=? AND kind=?',
                                                   (session, kind)).fetchall():
            if state != 'partial' and not (include_complete and state == 'complete'):
                continue
            detail = json.loads(payload)
            if detail.get('reference_warning'):
                continue
            revision = self.backend.lake.snapshot() if revision is None else revision
            detail.update(gaps=remaining, covered=max(0, detail['expected']-remaining), snapshot=revision)
            db.execute('UPDATE daily_check SET state=?,snapshot=?,detail=? WHERE (observed_on,session_date,kind)=(?,?,?)',
                       ('partial' if remaining else 'complete', revision, json.dumps(detail), observed, session, kind))

    def factors(self, session=None, *, maximum=100, dates=None):
        """Reuse an immediately preceding verified factor. Refresh exceptions and audit a rotating sample."""
        self.reference()
        target = dates[-1] if dates else self.last_session(session)
        dates = dates or self.backend.sessions(str(day(target) - timedelta(days=40)), target)[-REVIEW_DAYS:]
        deadline = monotonic() + 5*60
        budget = maximum
        results = []
        series_cache = {}
        for current in dates:
            if monotonic() >= deadline:
                break
            result, used = self.factor_day(current, budget, series_cache, deadline, audit=current == target)
            results.append(result)
            budget -= used
        status = next((r for r in results if r['session_date']==target), {})
        return {'target': target, 'complete': bool(status.get('complete')),
                'results': results, 'requests': maximum-budget,
                'continuation_needed': len(results)<len(dates) or any(not r['complete'] for r in results)}

    def factor_day(self, session, budget, series_cache, deadline, *, audit=False):
        from bisect import bisect_right

        with self.journal() as db:
            saved = db.execute('SELECT complete,checked_at,detail FROM factor_check WHERE session_date=?', (session,)).fetchone()
        if saved and saved[0] and (not audit or saved[1][:10] >= self.stamp()[:10]):
            return {**json.loads(saved[2]), 'reused': True}, 0
        if session == self.clock.date().isoformat() and (self.clock.hour, self.clock.minute) < (18, 0):
            return {'session_date': session, 'complete': False, 'event_error': '当天因子预计 18:00 后入库。'}, 0
        from . import migration, primary
        rules = {k:migration.primary(self.root,'factor',k,session) for k in KINDS}
        complete_scope = all(r and r.get('scope')=='all' for r in rules.values())
        try:
            events = set() if complete_scope else event_symbols(self._bao('events', session), session)
        except Exception as exc:
            return {'session_date': session, 'complete': False, 'event_error': str(exc)}, 0
        previous_dates = self.backend.sessions(str(day(session)-timedelta(days=40)), session)[:-1]
        prior = previous_dates[-1] if previous_dates else session
        bars, factors = self.backend.factor_inputs(session, prior)
        current = {s:r for (s,d),r in factors.items() if d==session}
        universe = self.backend.daily_universe(session) if any(rules.values()) else {}
        selected = {s for s in bars if migration.applies(rules.get(universe.get(s)),s)}
        fresh = selected - current.keys()
        steps, error = primary.steps(self.backend,fresh,session)
        fallback = fresh - steps.keys()
        # Exchange reference prices provide an anchored fallback on an outage.
        ratios = {}
        if fallback and prior!=session:
            today = self.backend.daily_coverage(fallback,session)[0]
            yesterday = self.backend.daily_coverage(fallback,prior)[0]
            for s in fallback:
                try:
                    ratio = number(yesterday[s]['close']) / number(today[s]['pre_close'])
                    if ratio>0:
                        ratios[s] = ratio
                except (LedgerError,KeyError,ArithmeticError):
                    continue
        known_events = set(json.loads(saved[2]).get('events', ())) if saved else set()
        events.difference_update(selected)
        events.update(s for s in selected & current.keys() if s in known_events)
        audit_symbols = sorted(bars)
        offset = (day(session).toordinal()*12) % max(1, len(audit_symbols))
        audit_names = set((audit_symbols*2)[offset:offset+12]) if audit else set()
        updates, pending, errors = [], [], []
        used = 0
        for security in sorted(bars):
            old = current.get(security)
            previous = factors.get((security, prior)) if prior!=session else None
            if security in selected:
                if old:
                    continue
                step = steps.get(security,ratios.get(security))
                if step is not None and previous:
                    value = number(previous['factor']) * step
                    source = 'galaxy' if security in steps else 'reference_ratio'
                    if step!=1:
                        events.add(security)
                    rule = rules[universe[security]]
                    updates.append(dict(symbol=vendor_symbol(security),trade_date=day(session),adjust_type='hfq',
                                        factor=str(value),source=source,
                                        data_version=f"route-{rule['revision']}",fetched_at=self.now))
                    continue
            must_refresh = (security in selected or (security in events and security not in known_events)
                            or security in audit_names or security in series_cache)
            if old and not must_refresh:
                continue
            if not must_refresh and previous:
                value, source = previous['factor'], previous['source']
            else:
                try:
                    if security not in series_cache:
                        if used >= budget or monotonic()>=deadline:
                            pending.append(security)
                            continue
                        used += 1
                        series_cache[security] = self.backend.factor_series(security)
                    epochs, values = series_cache[security]
                    index = bisect_right(epochs, session)-1
                    if index < 0 or (security in events and session not in epochs):
                        pending.append(security)
                        continue
                    value, source = values[index], 'sina'
                    if previous and (security in selected or previous['source'] in ('galaxy','reference_ratio','sina_ratio')):
                        anchor = bisect_right(epochs, prior)-1
                        if anchor < 0:
                            pending.append(security)
                            continue
                        value = number(previous['factor'])*number(value)/number(values[anchor])
                        source = 'sina_ratio'
                    if old and old['source'] != source:
                        pending.append(security)
                        continue
                except Exception as exc:
                    pending.append(security)
                    if len(errors)<10:
                        errors.append({'symbol': security, 'message': str(exc)})
                    continue
            if not old or number(old['factor']) != number(value):
                updates.append({'symbol': vendor_symbol(security), 'trade_date': day(session), 'adjust_type': 'hfq',
                                'factor': str(number(value)), 'source': source, 'data_version': 'v1', 'fetched_at': self.now})
        detail = {'session_date': session, 'complete': bool(bars) and not pending,
                  'bars': len(bars), 'written': len(updates), 'pending': len(pending),
                  'pending_sample': pending[:20], 'events': sorted((events & bars)-set(pending)), 'errors': errors}
        if any(rules.values()):
            detail['primary'] = dict(requested=len(fresh),received=len(steps),error=error,
                                     galaxy=sum(r['source']=='galaxy' for r in updates),
                                     fallback=sum(r['source']!='galaxy' for r in updates if symbol(r['symbol']) in fresh))
        with self.journal() as db:
            require(rules=={k:migration.primary(self.root,'factor',k,session) for k in KINDS},
                    '因子采集期间路由变化，请重试。','revision_conflict')
            if updates:
                self.backend.put('adj_factors', self.backend.pl.DataFrame(updates),
                                 message=f'factor:{session}')
            db.execute('INSERT OR REPLACE INTO factor_check VALUES (?,?,?,?)',
                       (session, int(detail['complete']), self.stamp(), json.dumps(detail)))
        return detail, used

    def backfill(self, *, plan=None, start=None, end=None, apply=False, full_review=False, maximum=20, background=False):
        self.reference()
        with self.journal() as db:
            saved = db.execute('SELECT * FROM daily_backfill WHERE id=?', (plan,)).fetchone() if plan else None
        if plan:
            require(saved, '未找到指定回刷计划。')
            require(not start and not end and not full_review, '续跑使用计划中固定的窗口和模式。')
            identifier, start, end, cursor, mode, _ = saved
        else:
            end = self.last_session(end)
            point = day(end)
            earliest = point.replace(year=point.year-3, day=min(point.day, 28) if point.month==2 else point.day)
            start = start or str(earliest)
            window(start, end, self.now)
            require(day(start)>=earliest, '首次回刷范围最多三年。')
            identifier, cursor, mode = uuid4().hex, '', 'review' if full_review else 'fill'
        dates = self.backend.sessions(start, end)
        require(dates, '计划窗口没有已完成交易日。')
        with self.journal() as db:
            db.execute('INSERT OR IGNORE INTO daily_backfill VALUES (?,?,?,?,?,?)',
                       (identifier, start, end, cursor, mode, self.stamp()))
            todo = self.backfill_work(db, identifier, dates)
        if not apply:
            inventory = self.backend.backfill_inventory(start, end)
            return {'plan': identifier, 'start': start, 'end': end, 'mode': mode, 'trade_days': len(dates),
                    'dates_remaining': len(todo), 'max_daily_requests': sum(map(len, todo.values())),
                    'selected': [dates[0], dates[-1]], 'inventory': inventory, 'preview': True}
        self.recover_source_conflicts()
        with self.journal() as db:
            db.execute('INSERT OR REPLACE INTO daily_backfill_active VALUES (?,?)', (identifier, self.stamp()))
        self.source_pause = self.cooldown() if todo else None
        results = []
        deadline = monotonic() + (120 if background else 12*60)
        for session, kinds in todo.items():
            if len(results) + len(kinds) > maximum or monotonic() >= deadline or self.source_pause:
                break
            for kind in kinds:
                if self.source_pause or monotonic() >= deadline:
                    break
                results.append(self.check((f'backfill:{identifier}', session, kind), verify_existing=mode=='review'))
                if results[-1]['state'] not in CHECKED:
                    break
            if results and results[-1]['state'] not in CHECKED:
                break
        with self.journal() as db:
            remaining = self.backfill_work(db, identifier, dates)
            dates_left = len(remaining)
            cursor = ''
            for session in reversed(dates):
                if session in remaining:
                    break
                cursor = session
            db.execute('UPDATE daily_backfill SET cursor=? WHERE id=?', (cursor, identifier))
            owed, retrying = db.execute("""SELECT COUNT(*),COUNT(NULLIF(due_at,''))
                FROM daily_gap WHERE session_date BETWEEN ? AND ?""", (start, end)).fetchone()
            failed = db.execute("SELECT COUNT(*) FROM daily_check WHERE observed_on=? AND state='failed'", (f'backfill:{identifier}',)).fetchone()[0]
        factors_left = self.backfill_factors(identifier, start, end, maximum, deadline) if not dates_left else None
        if not dates_left and not failed:
            self.adopt_legacy(identifier, start, end, factors=not factors_left)
        complete = not (dates_left or owed or failed or factors_left)
        continuation = bool(dates_left or retrying or failed or factors_left)
        if not continuation:
            with self.journal() as db:
                db.execute('DELETE FROM daily_backfill_active WHERE plan_id=?', (identifier,))
        return {'plan': identifier, 'start': start, 'end': end, 'mode': mode, 'cursor': cursor or None,
                'dates_remaining': dates_left, 'factor_symbols_remaining': factors_left, 'gaps': owed,
                'failed_batches': failed, 'results': results, 'complete': complete,
                'continuation_needed': continuation, **(self.source_pause or {})}

    def backfill_work(self, db, plan, dates):
        # Derive work from receipts, including failures a pre-0.2.6 cursor skipped.
        checked = set(db.execute("""SELECT session_date,kind FROM daily_check WHERE observed_on=?
                                    AND state IN ('complete','partial')""", (f'backfill:{plan}',)))
        return {session: kinds for session in reversed(dates)
                if (kinds := [kind for kind in KINDS if (session, kind) not in checked])}

    def resume_backfill(self):
        with self.journal() as db:
            item = db.execute('SELECT plan_id FROM daily_backfill_active ORDER BY last_run LIMIT 1').fetchone()
        if item:
            return self.backfill(plan=item[0], apply=True, maximum=12, background=True)
        return None

    def adopt_legacy(self, plan, start, end, *, factors):
        with self.journal() as db:
            scope = ('pending','running','failed','partial','deferred')
            db.execute('''UPDATE batch SET status='replanned'
              WHERE start>=? AND end<=? AND status IN (?,?,?,?,?) AND dataset='daily_bars'
                AND (EXISTS(SELECT 1 FROM coverage c WHERE c.symbol=batch.symbol AND c.dataset='daily_bars'
                    AND c.session_date BETWEEN batch.start AND batch.end)
                  OR EXISTS(SELECT 1 FROM daily_gap g WHERE g.symbol=batch.symbol
                    AND g.session_date BETWEEN batch.start AND batch.end))''', (start,end,*scope))
            if factors:
                db.execute('''UPDATE batch SET status='replanned'
                  WHERE start>=? AND end<=? AND status IN (?,?,?,?,?) AND dataset='adj_factors'
                  AND EXISTS(SELECT 1 FROM daily_backfill_factor f WHERE f.plan_id=? AND f.symbol=batch.symbol
                             AND f.state='complete')''', (start,end,*scope,plan))

    def backfill_factors(self, plan, start, end, maximum, deadline):
        from bisect import bisect_right

        symbols = set(self.backend.daily_universe(end))
        symbols.update(self.backend.backfill_symbols(start, end))
        with self.journal() as db:
            settled = {row[0] for row in db.execute(
                "SELECT symbol FROM daily_backfill_factor WHERE plan_id=? AND state='complete'", (plan,))}
            failed = {row[0] for row in db.execute(
                "SELECT symbol FROM daily_backfill_factor WHERE plan_id=? AND state='partial'", (plan,))}
        todo = sorted(symbols-settled, key=lambda s: (s in failed,s))
        for group in batched(todo[:maximum], 20):
            if monotonic() >= deadline:
                break
            needed = self.backend.missing_factor_dates(group, start, end)
            updates, outcomes = [], []
            for security in group:
                if monotonic() >= deadline:
                    break
                dates = needed[security]
                still_missing = len(dates)
                error = None
                if dates:
                    try:
                        epochs, values = self.backend.factor_series(security)
                        for session in dates:
                            index = bisect_right(epochs, session) - 1
                            if index >= 0:
                                still_missing -= 1
                                updates.append({'symbol': vendor_symbol(security), 'trade_date': day(session),
                                                'adjust_type': 'hfq', 'factor': str(number(values[index])),
                                                'source': 'sina', 'data_version': 'v1', 'fetched_at': self.now})
                    except Exception as exc:
                        error = str(exc)
                outcomes.append((plan, security, 'partial' if still_missing else 'complete',
                                 json.dumps({'missing': still_missing, 'error': error})))
            with self.journal() as db:
                if updates:
                    self.backend.put('adj_factors', self.backend.pl.DataFrame(updates),
                                     message=f'factor-backfill:{plan}')
                db.executemany('INSERT OR REPLACE INTO daily_backfill_factor VALUES (?,?,?,?)', outcomes)
            settled.update(item[1] for item in outcomes if item[2]=='complete')
        return len(symbols-settled)


def run(backend, now, *, job, session=None, maximum=None, scheduled=False, deferred=False,
        time_budget_minutes=None):
    from .sync import sync

    require(not deferred or job == 'retry' and not scheduled, '仅手动 retry 支持 --include-deferred。')
    if time_budget_minutes is not None:
        require(job == 'retry' and not scheduled, '仅手动 retry 支持 --time-budget-minutes。')
        require(type(time_budget_minutes) is int and 1 <= time_budget_minutes <= MANUAL_RETRY_MAX_MINUTES,
                f'日线耗时预算须为 1 至 {MANUAL_RETRY_MAX_MINUTES} 分钟。')
    daily = Daily(backend, now)
    limit = 100 if job == 'factors' else RETRY_BATCHES
    budget = min(maximum, limit) if maximum is not None else limit
    if job == 'snapshot':
        return daily.snapshot(session)
    if job == 'factors':
        result = daily.factors(session, maximum=budget)
        if scheduled and result.get('target'):
            from .migration import observe_factors
            target = result['target']
            days = backend.sessions(str(day(target)-timedelta(days=40)), target)
            if len(days)>1:
                result['migration'] = observe_factors(backend,target,days[-2])
        return result
    if job == 'minute':
        return sync(backend, backend.config,
                    {'scheduled': scheduled, 'datasets': ['minute_bars'], 'max_batches': maximum,
                     'end': session, 'completed_only': True}, now)
    if job == 'diagnose':
        daily.reference()
        target = daily.last_session(session)
        sources = {}
        for kind in (*KINDS, 'events'):
            start = monotonic()
            try:
                data = daily._bao(kind, target)
                if kind == 'events':
                    event_symbols(data, target)
                else:
                    parse_daily(data, target, kind, now)
                sources[kind] = {'rows': len(data), 'seconds': round(monotonic()-start, 3), 'ok': True}
            except Exception as exc:
                sources[kind] = {'error': str(exc), 'seconds': round(monotonic()-start, 3), 'ok': False}
        return {'target': target, 'collector': BAO, 'reference_warning': daily.reference_warning,
                'sources': sources, 'complete': all(s['ok'] for s in sources.values())}
    if job == 'maintain':
        days = backend.config.get('schedule', {}).get('retain_days', 7)
        return backend.maintain(retain_days=days, scheduled=scheduled)
    require(job in ('daily', 'review', 'retry', 'preopen', 'daily-all', 'daily-review', 'all', 'all-raw'), '未知历史任务。')
    phase = {'daily': 'today', 'review': 'review'}.get(job)
    daily_budget = min(maximum, MANUAL_RETRY_LIMIT) if job == 'retry' and not scheduled and maximum is not None else budget
    result = daily.daily(session, retry=job in ('retry', 'preopen'), preopen=job=='preopen', maximum=daily_budget,
                         phase=phase, deferred=deferred, time_budget_minutes=time_budget_minutes or DAILY_TIME_BUDGET_MINUTES)
    if job in ('all', 'all-raw'):
        result['minute_sync'] = run(backend, now, job='minute', session=session, maximum=maximum, scheduled=scheduled)
    if job in ('daily-all', 'all'):
        result['factor_sync'] = daily.factors(result['target'], maximum=maximum or 100)
    if job in ('retry', 'preopen'):
        target = result['target']
        result['factor_retry'] = daily.factors(target, maximum=min(100, budget))
        result['target_factors_complete'] = result['factor_retry']['complete']
        if job == 'preopen':
            # The gate is the target day. Older holes are reported, not fatal.
            result['complete'] = bool(result['target_daily_complete'] and result['target_factors_complete'])
            earlier = sorted(r['session_date'] for r in result.get('checks', [])
                             if r['session_date'] < target and r['state'] != 'complete')
            result['warnings'] = {'earlier_open_dates': sorted(set(earlier))}
        else:
            if backend.config.get('minute_symbols'):
                result['minute_retry'] = sync(backend, backend.config,
                    {'scheduled': scheduled, 'retry_only': True, '_datasets': ['minute_bars'], 'max_batches': budget}, now)
            if scheduled and not daily.source_pause:
                result['backfill'] = daily.resume_backfill()
    return result
