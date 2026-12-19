"""Compare a reviewed daily settlement against its pinned pre-write snapshot."""
import argparse
from calendar import monthrange
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from settle_daily import Backend, Daily, check, review, symbol, valid_reference, validate
from verify_repair import partitions


def audit(root, before, bundle):
    rows = list(review(bundle))
    b = Backend(dict(root=str(root), fetch_workers=1, memory_limit='1GB', threads=2))
    after = b.lake.snapshot()
    check(after == before + 1, 'expected exactly one publication')
    validate(b, rows, published=True)
    allowed = {}
    for gap, state, source, *_ in rows:
        if state != 'delisted':
            allowed[gap['symbol'], gap['session_date']] = (state, source)
    touched = defaultdict(set)
    for dataset, path in partitions(root, before, after):
        check(dataset in ('daily_bars', 'session_evidence'), dataset)
        touched[dataset].add(path.split('/')[0])
    print('partitions', dict(touched))
    changed = set()
    for dataset, periods in touched.items():
        bars = dataset == 'daily_bars'
        keys = ['symbol', 'trade_date'] + ([] if bars else ['source'])
        for p in sorted(periods):
            start, end = ((p + '-01', p + '-' + str(monthrange(*map(int, p.split('-')))[1]))
                          if bars else (p + '-01-01', p + '-12-31'))
            old, new = (b.lake.load(dataset, start=start, end=end, snapshot=v) for v in (before, after))
            check(new.n_unique(keys) == new.height, 'duplicate keys')
            check(not old.join(new, on=keys, how='anti').height, 'removed keys')
            if bars:
                check(new.height == old.height, 'unexpected insert')
            for row in new.join(old, on=old.columns, how='anti', nulls_equal=True).iter_rows(named=True):
                key = symbol(row['symbol']), str(row['trade_date'])
                check(key in allowed and key not in changed, key)
                state, source = allowed[key]
                if bars:
                    check(state == 'corrected' and row['source'] == 'galaxy', key)
                else:
                    check(source == row['source'] and state == row['state'] and valid_reference(root, row), key)
                changed.add(key)
    expected = {k for k in allowed if allowed[k][0] == 'corrected'}
    check(expected <= changed, 'missing correction')
    daily = Daily(b, datetime.now(timezone.utc))
    check(not daily.gaps(summary=True)['total'], 'remaining gap')
    print('replaced', len(expected), 'evidence changes', len(changed - expected))
    print(daily.report('2023-12-17', '2026-12-17'))
    print('rows', {s.dataset: s.rows for s in b.lake.summary()})
    check(after == b.lake.snapshot(), 'concurrent write')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('snapshot', type=int)
    parser.add_argument('bundle', type=Path)
    args = parser.parse_args()
    audit(args.root.resolve(), args.snapshot, args.bundle)
