"""Frozen, bounded repairs. No new database tables and no automatic historical reinitialization."""
from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import json
import re

from strathive.core.rules import LedgerError, require
from strathive.data.indices import MAJOR
from . import galaxy, index_bars
from .bars import day, symbol, window
from .daily import Daily, comparable, recorded_conflict, same_values
from .sync import writable, writer

RULES = 'gap-v1'
EXECUTABLE = {'extend', 'index', 'compare', 'missing', 'local_match', 'exempt'}
DISPUTED = {'source_conflict', 'pending_revision', 'conflicting_evidence'}


def digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()


def matches(old, new):
    return same_values(old, new) or comparable(old, new)


def classify(gap, old, exemption):
    if old and old['source'].startswith('manual:'):
        return 'protected'
    if gap['reason'] == 'conflicting_evidence':
        return 'needs_evidence'
    if gap['reason'] in DISPUTED:
        pair = recorded_conflict(gap.get('detail'), gap['candidate'])
        if not old or not pair or not same_values(old, pair[0]):
            return 'needs_evidence'
        if matches(old, pair[1]):
            return 'local_match'
    if exemption and not old:
        return 'exempt'
    return 'compare' if old else 'missing'


def daily_targets(daily, start, end, selected):
    with daily.readonly() as db:
        rows = [dict(r) for r in db.execute("""SELECT * FROM daily_gap WHERE session_date BETWEEN ? AND ?
                ORDER BY session_date DESC,kind,symbol""", (start, end)) if not selected or r['symbol'] in selected]
    result = []
    for gap, old, excuse in daily.backend.repair_cells(rows):
        result.append(dict(kind=gap['kind'], symbol=gap['symbol'], start=gap['session_date'], end=gap['session_date'],
                           reason=gap['reason'], final=not gap['due_at'], action=classify(gap, old, excuse),
                           before=digest([gap, old, excuse])))
    return result


def index_targets(backend, sessions, selected):
    directory, uncovered = index_bars.directory(backend)
    stored = defaultdict(set)
    try:
        frame = backend.lake.load('index_bars', columns=('symbol', 'trade_date'), start=sessions[0], end=sessions[-1])
        for security, date in frame.iter_rows():
            stored[symbol(security)].add(str(date))
    except Exception as exc:
        if 'does not exist' not in str(exc):
            raise
    last = index_bars.last_run(backend.root) or {}
    failed = set(last.get('failed_symbols', ()))
    gaps = index_bars.Lake(backend).gaps()
    output = []
    targets = sorted(directory, key=lambda s: (s not in MAJOR, -len(directory[s]['tracking_etfs']), s))
    for security in targets:
        if selected and security not in selected:
            continue
        have = stored[security]
        for dates in index_bars.missing_ranges(sessions, have):
            reason = ('never_stored' if not have else 'prefix_unverified' if dates[-1] < min(have)
                      else 'behind' if dates[0] > max(have) else 'internal')
            action = 'index' if security.startswith(('SH.', 'SZ.')) else 'mapping' if security.startswith('CSI.') else 'publisher'
            output.append(dict(kind='index', symbol=security, start=dates[0], end=dates[-1], days=len(dates),
                               reason=reason, last_failed=security in failed, action=action,
                               final=sum(gaps.get(security, {}).get(d, 0) >= index_bars.RETRIES for d in dates)))
    return output, len(uncovered)


def preview(backend, now, scope='all', start=None, end=None, securities=None):
    require(scope in ('daily', 'index', 'all'), 'scope 须为 daily、index 或 all。')
    daily = Daily(backend, now)
    end = daily.last_session(end)
    base = day(end)
    start = start or base.replace(year=base.year-3, day=min(28, base.day) if base.month == 2 else base.day).isoformat()
    window(start, end, now)
    require(securities is None or bool(securities), '显式空清单不扩为全库。')
    selected = set(map(symbol, securities or []))
    items, uncovered = [], None
    with writer(backend.root):
        if scope != 'daily':
            items, uncovered = index_targets(backend, backend.sessions(start, end), selected)
        if scope != 'index':
            items.extend(daily_targets(daily, start, end, selected))
        plan = dict(rules=RULES, start=start, end=end, scope=scope, securities=sorted(selected),
                    uncovered_directory=uncovered, snapshot=backend.lake.snapshot(), items=items)
        ident = digest(plan)
        folder = backend.root / 'repairs' / ident
        folder.mkdir(parents=True, mode=0o700, exist_ok=True)
        index_bars.save(folder / 'plan.json', plan)
    return summary(plan, ident)


def summary(plan, ident):
    items = plan['items']
    return {k: v for k, v in plan.items() if k != 'items'} | dict(
        plan=ident, targets=len(items), actions=dict(Counter(t['action'] for t in items)),
        reasons=dict(Counter(t['reason'] for t in items)),
        max_queries=sum(t['action'] in ('index', 'compare', 'missing') for t in items),
        index_symbols=len({t['symbol'] for t in items if t['kind'] == 'index'}),
        sample=items[:5])


def read_plan(root, ident):
    require(isinstance(ident, str) and re.fullmatch('[0-9a-f]{64}', ident), '计划标识无效。')
    folder = root / 'repairs' / ident
    try:
        plan = json.loads((folder / 'plan.json').read_text())
    except (OSError, ValueError) as exc:
        raise LedgerError('not_found', '找不到修复计划。') from exc
    require(plan['rules'] == RULES and digest(plan) == ident, '计划已变更，请重新预览。')
    return folder, plan


def progress(folder):
    path = folder / 'results.json'
    return json.loads(path.read_text()) if path.is_file() else {}


def index_apply(backend, item, route, now, folder, key):
    store = index_bars.Lake(backend)
    code, first, end = item['symbol'], item['start'], item['end']
    expected = backend.sessions(first, end)
    require(len(expected) == item['days'], '日历已更新。', 'plan_changed')
    if store.dates(code, first, end):
        return {'state': 'changed'}
    rows = galaxy.levels(route, code, first, end, now)
    if not rows:
        return {'state': 'empty'}
    require(all('invalid' not in r and str(r['trade_date']) in expected for r in rows),
            '指数候选未通过日历或价格核对。', 'invalid_history_data')
    covered = {str(r['trade_date']) for r in rows}
    with writer(backend.root):
        if store.dates(code, first, end) or backend.sessions(first, end) != expected:
            return {'state': 'changed'}
        archive(folder, key, rows, backend)
        store.write(code, rows, f'repair:{folder.name}:{key}')
        gaps = store.gaps()
        if code in gaps:
            gaps[code] = {d: n for d, n in gaps[code].items() if d not in covered}
            if not gaps[code]:
                del gaps[code]
            store.save_gaps(gaps)
        return {'state': 'filled' if len(covered) == len(expected) else 'partial', 'written': len(covered),
                'source': 'galaxy', 'snapshot': backend.lake.snapshot(), 'first': min(covered), 'last': max(covered),
                'missing': sorted(set(expected) - covered)}


def archive(folder, key, rows, backend, **extra):
    payload = dict(snapshot_before=backend.lake.snapshot(), rows=rows, **extra)
    index_bars.save(folder / f'{key}.json', json.loads(json.dumps(payload, default=str)))


def checked_cells(backend, db, targets):
    """Re-read fingerprints both before external requests and under the final write lock."""
    gaps, by_cell, checked = [], {}, {}
    for key, item in targets.items():
        cell = (item['start'], item['kind'], item['symbol'])
        row = db.execute('SELECT * FROM daily_gap WHERE (session_date,kind,symbol)=(?,?,?)', cell).fetchone()
        if row:
            gaps.append(dict(row))
            by_cell[cell] = key
    for gap, old, excuse in backend.repair_cells(gaps):
        key = by_cell[gap['session_date'], gap['kind'], gap['symbol']]
        item = targets[key]
        if digest([gap, old, excuse]) == item['before'] and classify(gap, old, excuse) == item['action']:
            checked[key] = gap, old, excuse
    return checked


def daily_batch(backend, targets, route, folder):
    """Publish only the approved empty keys. A disagreement can close in favor of an old value, never overwrite it."""
    from contextlib import closing, ExitStack
    import sqlite3
    daily = Daily(backend, datetime.now(timezone.utc))
    with daily.readonly() as db:
        cells = checked_cells(backend, db, targets)
    result = {key: {'state': 'changed'} for key in targets}
    if not cells:
        return result
    dates = [targets[k]['start'] for k in cells]
    calendar = set(backend.sessions(min(dates), max(dates)))
    queries = defaultdict(list)
    approved = {}
    for key in cells:
        item = targets[key]
        if item['action'] in ('compare', 'missing'):
            if item['start'] not in calendar or not backend.repair_eligible(item):
                result[key] = {'state': 'outside_directory'}
            else:
                queries[item['start']].append(key)
        else:
            approved[key] = None
    for date, group in queries.items():
        codes = [targets[key]['symbol'] for key in group]
        try:
            rows = galaxy.query(route, codes, date, date)
        except LedgerError as exc:
            if exc.code not in ('market_permission_denied', 'not_found', 'invalid_history_data'):
                raise
            for key in group:
                result[key] = {'state': exc.code}
            continue
        by_code = {symbol(r['code']): r for r in rows}
        for key in group:
            item = targets[key]
            raw = by_code.get(item['symbol'])
            if not raw:
                result[key] = {'state': 'empty'}
                continue
            try:
                candidate = galaxy.daily(raw, item['kind'], datetime.now(timezone.utc))
            except LedgerError as exc:
                result[key] = {'state': exc.code}
                continue
            gap, old, _ = cells[key]
            if old and (old['source'] == candidate['source'] or not matches(old, candidate)):
                archive(folder, key, [candidate], backend, gap=gap, original=old)
                result[key] = {'state': 'disputed'}
            else:
                approved[key] = candidate
    if not approved:
        return result
    with ExitStack() as stack:
        locks = {f"history-date-{targets[k]['start']}-{targets[k]['kind']}" for k in approved}
        for lock in sorted(locks):
            stack.enter_context(writer(backend.root, name=lock))
        stack.enter_context(writer(backend.root))
        db = stack.enter_context(closing(sqlite3.connect((backend.root / 'strathive-sync.sqlite3').as_uri()+'?mode=rw',
                                                         uri=True)))
        db.row_factory = sqlite3.Row
        db.execute('BEGIN IMMEDIATE')
        current = checked_cells(backend, db, {k: targets[k] for k in approved})
        additions, settled = [], defaultdict(list)
        for key, (gap, old, excuse) in current.items():
            candidate = approved[key]
            new = candidate is not None and not old
            archive(folder, key, [candidate] if candidate else [], backend, gap=gap, original=old)
            if new:
                additions.append(candidate)
            settled[gap['session_date']].append((gap['kind'], gap['symbol'], excuse or ''))
            result[key] = {'state': 'filled' if new else 'exempt' if excuse else 'confirmed',
                           'written': int(new), 'source': 'galaxy' if candidate else 'local'}
        if additions:
            backend.put('daily_bars', backend.pl.DataFrame(additions), message=f'repair:{folder.name}:{min(current)}')
        snapshot = backend.lake.snapshot()
        for date, covered in settled.items():
            daily.resolve_cells(db, date, covered, revision=snapshot)
        db.commit()
        for key in current:
            result[key]['snapshot'] = snapshot
    return result


def apply(backend, route, plan, maximum=5, actions=None, expected_processed=None):
    require(1 <= maximum <= 50, '每批最多 50 个目标。')
    folder, data = read_plan(backend.root, plan)
    require(actions is None or bool(actions), '显式空动作不扩为全部。')
    selected = set(actions or EXECUTABLE)
    require(selected <= EXECUTABLE, '不支持的修复动作。')
    writable(backend.root, backend.config)
    batch = []
    with writer(backend.root, name='history-repair'):
        done = progress(folder)
        require(expected_processed is None or expected_processed == len(done),
                '计划进度已变化，请先查看回执。', 'revision_conflict')
        pending = [(str(i), t) for i, t in enumerate(data['items'])
                   if str(i) not in done and t['action'] in selected][:maximum]
        if data['scope']=='extend':
            from .extension import execute
            require(maximum<=5,'扩展每批最多五个证券日。')
            for key, item in pending:
                try:
                    result = execute(backend,item,data['period'],folder,key)
                except LedgerError as exc:
                    if exc.code in ('source_busy','history_busy','source_timeout','source_unavailable','source_failed'):
                        raise
                    result = dict(state=exc.code)
                done[key] = dict(**result,at=datetime.now(timezone.utc).isoformat())
                batch.append({'target':item,**done[key]})
                index_bars.save(folder/'results.json',done)
            pending = []
        daily = {k: t for k, t in pending if t['kind'] != 'index'}
        for key, item in pending:
            if key in daily:
                continue
            try:
                result = index_apply(backend, item, route, datetime.now(timezone.utc), folder, key)
            except LedgerError as exc:
                if exc.code not in ('market_permission_denied', 'not_found', 'invalid_history_data', 'plan_changed'):
                    raise
                result = {'state': exc.code}
            done[key] = dict(**result, at=datetime.now(timezone.utc).isoformat())
            batch.append({'target': item, **done[key]})
            index_bars.save(folder / 'results.json', done)
        if daily:
            for key, result in daily_batch(backend, daily, route, folder).items():
                done[key] = dict(**result, at=datetime.now(timezone.utc).isoformat())
                batch.append({'target': daily[key], **done[key]})
            index_bars.save(folder / 'results.json', done)
    return dict(plan=plan, batch=batch, processed=len(done), states=dict(Counter(v['state'] for v in done.values())),
                written=sum(v.get('written', 0) for v in done.values()),
                remaining=sum(t['action'] in selected and str(i) not in done for i,t in enumerate(data['items'])))


def quality(root, *, security=None, plan=None, offset=0, limit=30):
    """Public quality metadata. Do not expose raw upstream errors, local paths, credentials or account data."""
    import sqlite3
    from contextlib import closing
    require(0 <= offset and 1 <= limit <= 100, 'offset 或 limit 超出范围。')
    code = symbol(security) if security else None
    if plan is not None:
        folder, data = read_plan(root, plan)
        done = progress(folder)
        items = []
        counts = Counter()
        for i, target in enumerate(data['items']):
            if code and target['symbol'] != code:
                continue
            outcome = done.get(str(i), {})
            state = outcome.get('state', 'pending' if target['action'] in EXECUTABLE else 'held')
            counts[state] += 1
            items.append({k: v for k, v in target.items() if k != 'before'} |
                         {k: v for k, v in outcome.items() if k != 'missing'} | {'state': state})
        return dict(plan=plan, snapshot=data['snapshot'], rules=data['rules'], scope=data['scope'],
                    period=data.get('period'), total=len(items), states=dict(counts),
                    processed=len(done), targets=items[offset:offset+limit],
                    next_offset=offset+limit if offset+limit < len(items) else None)
    journal = root / 'strathive-sync.sqlite3'
    require(journal.is_file(), '历史库尚未就绪。', 'history_backend_unavailable')
    clause, args = (' WHERE symbol=?', [code]) if code else ('', [])
    with closing(sqlite3.connect(journal.as_uri() + '?mode=ro', uri=True, timeout=2)) as db:
        db.row_factory = sqlite3.Row
        db.execute('BEGIN')
        require(db.execute("SELECT 1 FROM sqlite_master WHERE name='daily_gap'").fetchone(),
                '尚无历史日线任务。', 'history_backend_unavailable')
        counts = dict(db.execute(f'SELECT reason,count(*) FROM daily_gap{clause} GROUP BY reason', args))
        page = [dict(r) for r in db.execute(f"""SELECT session_date,kind,symbol,reason,attempts,due_at='' AS final
                FROM daily_gap{clause} ORDER BY session_date DESC,kind,symbol LIMIT ? OFFSET ?""",
                (*args, limit, offset))]
    last = index_bars.last_run(root) or {}
    indices = {k: last[k] for k in ('finished_at', 'end', 'targets', 'written', 'failed', 'failed_by_code',
                                     'uncovered', 'incomplete', 'complete') if k in last}
    if code:
        indices['failed_last_run'] = code in last.get('failed_symbols', []) if last else None
    plans = sorted((root / 'repairs').glob('*/plan.json'), key=lambda p: p.stat().st_mtime, reverse=True)
    return dict(daily_gaps=counts, total=sum(counts.values()), items=page,
                next_offset=offset+limit if offset+limit < sum(counts.values()) else None,
                last_index_run=indices, recent_plans=[p.parent.name for p in plans[:10]])
