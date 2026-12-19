"""Compare the complete changed partitions of one historical listing repair."""
import argparse
from calendar import monthrange
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from restore_listings import load, check, Backend, symbol
from verify_repair import partitions


def audit(b, bundle, start, end, before):
    after = before + 1
    listings, prices, proofs, _ = load(bundle, b.sessions(start, end), datetime.now(timezone.utc))
    changed = defaultdict(set)
    for dataset, path in partitions(b.root, before, after):
        check(dataset in ('instruments', 'daily_bars', 'session_evidence'), dataset)
        changed[dataset].add(path.split('/')[0] if dataset != 'instruments' else '')
    expected = {'daily_bars': prices, 'session_evidence': proofs}
    check(set(changed) == {'instruments', *expected}, changed)
    for dataset, periods in changed.items():
        added = set()
        retained = 0
        for prefix in sorted(periods):
            args = {}
            if prefix:
                if len(prefix) == 4:
                    args = dict(start=prefix+'-01-01', end=prefix+'-12-31')
                else:
                    days = monthrange(*map(int, prefix.split('-')))[1]
                    args = dict(start=prefix+'-01', end=f'{prefix}-{days}')
            old, new = (b.lake.load(dataset, snapshot=v, **args) for v in (before, after))
            if dataset == 'instruments':
                old_codes = {symbol(s) for s in old['symbol']}
                check(old_codes & listings.keys() == {'SZ.159528'}, 'unexpected existing security')
                check(new.height == old.height+len(listings)-1, 'unexpected insert count')
                for frame in (old, new):
                    check(frame['symbol'].n_unique() == frame.height, 'duplicate')
                def excluded(frame):
                    return frame.filter(~b.pl.col('symbol').is_in([r['symbol'] for r in listings.values()])).sort('symbol')
                check(excluded(old).equals(excluded(new)), 'unrelated identity changed')
                check({symbol(s) for s in new['symbol']} == old_codes | listings.keys(), 'new codes')
                print(dataset, old.height, new.height)
                continue
            keys = ['symbol', 'trade_date']
            retained_rows = new.join(old.select(keys), on=keys, how='semi')
            check(old.sort(keys+['source']).equals(retained_rows.sort(keys+['source'])), (dataset, prefix))
            retained += old.height
            for row in new.join(old.select(keys), on=keys, how='anti').iter_rows(named=True):
                key = symbol(row['symbol']), str(row['trade_date'])
                check(key in expected[dataset] and key not in added, key)
                check(row['source'] == ('galaxy' if dataset == 'daily_bars' else proofs[key][0]), key)
                added.add(key)
        if dataset in expected:
            check(added == expected[dataset].keys(), dataset)
            print(dataset, 'unchanged', retained, 'added', len(added))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('bundle', type=Path)
    parser.add_argument('--snapshot', type=int, required=True)
    parser.add_argument('--start', required=True)
    parser.add_argument('--end', required=True)
    args = parser.parse_args()
    backend = Backend(dict(root=str(args.root.resolve()), fetch_workers=1, memory_limit='1GB', threads=2))
    audit(backend, args.bundle, args.start, args.end, args.snapshot)
