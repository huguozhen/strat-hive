"""Local evidence for minute replay and a bounded, restartable post-close queue."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import logging
import sqlite3

from strathive.core.rules import LedgerError
from strathive.data.history.bars import minute_ends
from strathive.data.minutes import regular, unit
from . import session as clock

log = logging.getLogger('strathive.intraday')


def signature(rows):
    return hashlib.sha256(json.dumps([
        [key, *(row[k] for k in ('open', 'high', 'low', 'close', 'volume', 'amount', 'source'))]
        for key, row in sorted(rows.items())]).encode()).hexdigest()


def reconcile(sec, date, frame, daily, closed=None):
    """Never infer a final price from the wall clock, a flat row count or missing prints."""
    issues = []
    if not frame or frame['session_date'] != date or frame['phase'] != 'closed':
        issues.append('phase')
    if not daily or daily.get('session') != date:
        issues.append('daily_unavailable')
    if issues:
        return dict(state='pending', issues=issues)
    price = Decimal(str(daily.get('close') or 0))
    if price <= 0 or Decimal(str(frame.get('last') or 0)) != price:
        issues.append('close')
    amount = Decimal(str(daily.get('amount') or 0))
    volume = Decimal(str(daily.get('volume') or 0))
    if min(amount, volume) <= 0:
        issues.append('no_activity')
    if volume != frame['volume'] or abs(amount - Decimal(frame['amount'])) > Decimal('0.50'):
        issues.append('book_totals')
    result = dict(price=str(price), session_date=date, as_of=frame['as_of'], source=frame['source'],
                  day_volume=str(volume), day_amount=str(amount), scope='price')
    if closed is not None:
        bars = regular(closed)
        expected = set(minute_ends(date))
        extra = [r['interval_start'][11:16] for r in closed.values() if not r['in_session']]
        if set(bars) != expected:
            issues.append('missing_minutes')
        if unit(sec) == 'units' and sorted(extra) != ['11:30', '15:00']:
            issues.append('fund_boundaries')
        elif unit(sec) != 'units' and extra:
            issues.append('unexpected_boundary')
        if bars and Decimal(bars[max(bars)]['close']) != price:
            issues.append('minute_close')
        dv = volume - sum(r['volume'] for r in bars.values())
        da = amount - sum(Decimal(r['amount']) for r in bars.values())
        if dv or abs(da) > Decimal('.50'):
            issues.append('minute_totals')
        result.update(scope='minutes', digest=signature(closed), regular=len(bars), extra=extra,
                      volume_difference=str(dv), amount_difference=str(da))
    return dict(result, state='pending' if issues else 'verified', issues=issues)


class CloseBook:
    def __init__(self, path, registered=(), valuation=()):
        self.path = path
        self.registered = set(registered)
        self.valuation = set(valuation)
        self.frozen = self.checked = self.purged = None
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS minute (id INTEGER PRIMARY KEY, symbol TEXT, day TEXT, received TEXT, body TEXT);
                CREATE INDEX IF NOT EXISTS by_session ON minute(day,symbol,received);
                CREATE TABLE IF NOT EXISTS review (day TEXT,symbol TEXT,minutes INT,hold TEXT,
                    due TEXT,attempts INT DEFAULT 0,result TEXT,PRIMARY KEY(day,symbol));
                CREATE TABLE IF NOT EXISTS decisions (day TEXT,symbol TEXT,checked TEXT,result TEXT);
            """)

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=3)
        try:
            with db:
                yield db
        finally:
            db.close()

    def record(self, rows):
        with self.db() as db:
            db.executemany('INSERT INTO minute(symbol,day,received,body) VALUES(?,?,?,?)',
                [(r['symbol'], r['session_date'], datetime.fromisoformat(r['received_at']).astimezone(timezone.utc).isoformat(),
                  json.dumps(r)) for r in rows])

    def read(self, sec, date, at):
        with self.db() as db:
            return [json.loads(r[0]) for r in db.execute(
                'SELECT body FROM minute WHERE day=? AND symbol=? AND received<=? ORDER BY received,id',
                (date, sec, at.astimezone(timezone.utc).isoformat()))]

    def status(self, sec, date, closed=None):
        with self.db() as db:
            row = db.execute('SELECT result,due FROM review WHERE day=? AND symbol=?', (date, sec)).fetchone()
        if not row:
            return None
        result = json.loads(row[0])
        if (closed is not None and result.get('digest') and result['digest'] != signature(closed)
                and result.get('state') == 'verified'):
            result.update(state='pending', issues=['changed_since_review'])
        return dict(result, next_review=row[1] or None)

    def report(self, date, codes):
        with self.db() as db:
            db.execute('BEGIN')
            items = []
            for sec in codes:
                row = db.execute('SELECT result,due FROM review WHERE day=? AND symbol=?', (date, sec)).fetchone()
                checks = [json.loads(r[0]) for r in db.execute(
                    'SELECT result FROM decisions WHERE day=? AND symbol=? ORDER BY rowid', (date, sec))]
                items.append(dict(symbol=sec, latest=json.loads(row[0]) if row else None,
                                  next_review=(row[1] or None) if row else None, decisions=checks))
        return dict(session_date=date, items=items)

    def freeze(self, date, demand):
        # Persist symbols only. Watch IDs, owners and their leases never transfer.
        minutes = set(demand['1m']) | self.registered
        prices = set(demand['snapshot']) | self.valuation
        manifest = [(s, int(s in minutes), ','.join(k for k in demand if s in demand[k]))
                    for s in sorted(minutes | prices) if s.startswith(('SH.', 'SZ.'))]
        if self.frozen == (date, manifest):
            return
        with self.db() as db:
            db.execute('DELETE FROM review WHERE day=? AND attempts=0', (date,))
            db.executemany('INSERT OR IGNORE INTO review(day,symbol,minutes,hold,due,result) VALUES(?,?,?,?,?,?)',
                [(date, s, m, kinds, clock.at(date, 15, 10).isoformat(),
                  json.dumps(dict(state='pending', issues=['awaiting_close']))) for s, m, kinds in manifest])
        self.frozen = date, manifest

    def custody(self, intraday, demand, capacity, now):
        local = clock.local(now)
        date, hm = str(local.date()), local.strftime('%H:%M')
        if self.purged != date:
            with self.db() as db:
                db.execute('DELETE FROM minute WHERE day<?', (str(local.date()-timedelta(days=7)),))
                for table in ('decisions', 'review'):
                    db.execute(f'DELETE FROM {table} WHERE day<?', (str(local.date()-timedelta(days=30)),))
            self.purged = date
        if not '14:55' <= hm < '15:08':
            return demand
        sessions, verified = intraday.sessions(now)
        if not verified or date not in sessions:
            return demand
        if hm < '15:00':
            self.freeze(date, demand)
            return demand
        result = {k:list(v) for k, v in demand.items()}
        with self.db() as db:
            for s, kinds in db.execute("SELECT symbol,hold FROM review WHERE day=? AND hold!='' ORDER BY symbol", (date,)):
                for k in kinds.split(','):
                    if s not in result[k] and len(result[k]) < capacity[k]:
                        result[k].append(s)
        return {k:sorted(v) for k,v in result.items()}

    def tick(self, intraday, now):
        intraday.cache.flush()
        local = clock.local(now)
        hm = local.strftime('%H:%M')
        if not ('15:10' <= hm < '19:00' or '08:45' <= hm < '09:10'):
            return
        if self.checked and local - self.checked < timedelta(seconds=3):
            return
        self.checked = local
        with self.db() as db:
            tasks = db.execute("""SELECT day,symbol,minutes,attempts FROM review
                WHERE due<>'' AND due<=? ORDER BY due,symbol LIMIT 5""", (local.isoformat(),)).fetchall()
        if not tasks:
            return
        date = tasks[0][0]
        tasks = [t for t in tasks if t[0] == date]
        frames, days, rows = {}, {}, {}
        error = 'source_unavailable'
        for adapter in intraday.adapters:
            if not hasattr(adapter, 'closing_batch'):
                continue
            try:
                frames, days, rows = adapter.closing_batch(date, [s for _,s,_,_ in tasks],
                                                           [s for _,s,m,_ in tasks if m])
                intraday.accept_bars([r for group in rows.values() for r in group])
                intraday.cache.flush()
            except (LedgerError, ArithmeticError, ValueError, KeyError, TypeError) as exc:
                error = getattr(exc, 'code', 'invalid_response')
            break
        for _, sec, minutes, attempts in tasks:
            closed = intraday.cache.closed_bars(sec, date) if minutes else None
            if sec in frames and sec in days:
                try:
                    result = reconcile(sec, date, frames[sec], days[sec], closed)
                except (ArithmeticError, ValueError, TypeError, KeyError):
                    result = dict(state='pending', issues=['invalid_response'])
            else:
                result = dict(state='pending', issues=[error])
            due = ''
            sessions, verified = intraday.sessions(now)
            following = next((d for d in sessions if d > date), None) if verified else None
            candidates = [clock.at(date, h, m) for h,m in [(15,15),(15,35),(16,30),(18,35)]]
            if result['state'] == 'verified':
                candidates.clear()
            if following:
                candidates.append(clock.at(following, 8, 45))
            if attempts < 5:
                due = next((d.isoformat() for d in candidates if d > local), '')
            result.update(checked_at=intraday.clock().isoformat(), attempt=attempts+1)
            payload = json.dumps(result)
            with self.db() as db:
                db.execute('INSERT INTO decisions VALUES(?,?,?,?)', (date,sec,result['checked_at'],payload))
                db.execute('UPDATE review SET due=?,attempts=attempts+1,result=? WHERE day=? AND symbol=?',
                           (due,payload,date,sec))
            if not due and result['state'] != 'verified':
                log.warning('close review pending %s %s %s', date, sec, result['issues'])
