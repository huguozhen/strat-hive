#!/usr/bin/env python3
"""Audit a repair window before maintenance expires its snapshots. No upstream calls.

Run in the pinned history environment with StratHive importable. Only partitions
touched by the writes are compared. A concurrent unrelated commit, expired
snapshot or unaccounted change fails the audit instead of yielding a false pass.
"""
import argparse
from calendar import monthrange
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date
import json
from pathlib import Path
import sqlite3

from strathive.data.history import repair
from strathive.data.history.bars import symbol
from strathive.data.history.worker import Backend


def check(value, message):
    if not value:
        raise ValueError(message)


def partitions(root, before, after):
    path = root / 'lake' / 'catalog.sqlite'
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        db.execute('BEGIN')
        check(not db.execute('SELECT 1 FROM ducklake_delete_file WHERE begin_snapshot > ? AND begin_snapshot <= ?',
                             (before, after)).fetchone(), 'unexpected delete file')
        return db.execute('''SELECT DISTINCT t.table_name, f.path
            FROM ducklake_data_file f JOIN ducklake_table t USING(table_id)
            WHERE (f.begin_snapshot > ? AND f.begin_snapshot <= ?)
               OR (f.end_snapshot > ? AND f.end_snapshot <= ?)''', (before, after, before, after)).fetchall()


def compare(backend, plan, results, after, sessions):
    """Confirm the retained rows are byte-for-value equal, then check every new key."""
    from duckdb import CatalogException

    before = plan['snapshot']
    changed = defaultdict(set)
    for dataset, path in partitions(backend.root, before, after):
        check(dataset in ('daily_bars', 'index_bars'), 'unrelated dataset changed')
        prefix = path.split('/')[0]
        date.fromisoformat(prefix + ('-01-01' if dataset == 'index_bars' else '-01'))
        changed[dataset].add(prefix)
    expected = {}
    outcomes = Counter()
    for i, item in enumerate(plan['items']):
        state = results.get(str(i), {})
        outcomes[(item['action'], state.get('state', 'held' if item['action'] not in repair.EXECUTABLE else 'pending'))] += 1
        if item['kind'] == 'index':
            for session in sessions:
                if item['start'] <= session <= item['end']:
                    expected['index_bars', item['symbol'], session] = item['action']
        elif item['action'] == 'missing' and state.get('written') == 1:
            expected['daily_bars', item['symbol'], item['start']] = 'missing'
    added = {}
    for dataset, periods in changed.items():
        for period in sorted(periods):
            start = period + ('-01-01' if len(period) == 4 else '-01')
            first = date.fromisoformat(start)
            end = period + ('-12-31' if len(period) == 4 else f'-{monthrange(first.year, first.month)[1]}')
            new = backend.lake.load(dataset, snapshot=after, start=start, end=end)
            try:
                old = backend.lake.load(dataset, snapshot=before, start=start, end=end)
            except CatalogException as exc:
                if f'Table with name {dataset} does not exist at version {before}!' not in str(exc):
                    raise
                old = new.clear()
            keys = ['symbol', 'trade_date']
            delta = new.join(old.select(keys), on=keys, how='anti')
            retained = new.join(old.select(keys), on=keys, how='semi')
            check(old.sort(keys).equals(retained.sort(keys)), f'old values changed in {dataset} {period}')
            for row in delta.iter_rows(named=True):
                key = dataset, symbol(row['symbol']), str(row['trade_date'])
                check(key in expected and key not in added, f'unplanned or duplicate insert {key}')
                check(expected[key] in ('index', 'missing', 'publisher'), f'unverified identity {key}')
                source = 'cnindex' if expected[key] == 'publisher' else 'galaxy'
                check(row['source'] == source, f'unexpected source {key}')
                added[key] = source
    for i, item in enumerate(plan['items']):
        receipt = results.get(str(i), {})
        if receipt.get('written'):
            count = sum(s == item['symbol'] and item['start'] <= d <= item['end'] for _, s, d in added)
            check(count == receipt['written'], f'receipt disagrees with inserted count at {i}')
    return added, {f'{a}/{s}': n for (a, s), n in outcomes.items()}


def audit(backend, ident):
    folder, plan = repair.read_plan(backend.root, ident)
    after = backend.lake.snapshot()
    sessions = backend.sessions(plan['start'], plan['end'])
    results = repair.progress(folder)
    added, states = compare(backend, plan, results, after, sessions)
    check(after == backend.lake.snapshot() and results == repair.progress(folder), 'concurrent change')
    return dict(before=plan['snapshot'], after=after, states=states,
                added=dict(Counter(t for t, s, d in added)), by_source=dict(Counter(added.values())))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('plan')
    args = parser.parse_args()
    backend = Backend(dict(root=str(args.root.resolve()), fetch_workers=1, memory_limit='1GB', threads=2))
    print(json.dumps(audit(backend, args.plan), sort_keys=True))
