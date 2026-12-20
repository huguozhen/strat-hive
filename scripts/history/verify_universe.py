"""Read-only cross-check of the reconstructed universe, independent of sync receipts."""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path

from strathive.data.history.bars import day, symbol, vendor_symbol
from strathive.data.history.evidence import classify, valid_reference
from strathive.data.history.worker import Backend


def audit(b, start, end):
    version = b.lake.snapshot()
    sessions = b.sessions(start, end)
    spans = {vendor_symbol(s): (kind, first, last) for s, kind, first, last in b.daily_spans()}
    evidence = defaultdict(list)
    for row in b.lake.load('session_evidence', start=start, end=end, snapshot=version).iter_rows(named=True):
        if valid_reference(b.root, row):
            evidence[row['symbol'], row['trade_date']].append(row)
    minute_trades = set()
    if any(t.dataset == 'minute_bars' and t.rows for t in b.lake.summary()):
        with b.reader(version) as reader:
            for s, d, v, a in reader.read('minute_bars', sorted({symbol(s) for s, d in evidence}), start, end,
                                          ('symbol', 'trade_date', 'volume', 'amount')).iter_rows():
                if v or float(a):
                    minute_trades.add((s, d))
    counts, problems = defaultdict(Counter), defaultdict(list)
    for year in sorted({s[:4] for s in sessions}):
        block = [s for s in sessions if s.startswith(year)]
        table = b.lake.load('daily_bars', start=block[0], end=block[-1], snapshot=version,
                            columns=['symbol','trade_date','volume','amount'])
        groups = table.partition_by("trade_date", as_dict=True)
        for d, table_day in groups.items():
            if str(d[0]) not in block:
                problems['off_calendar'].append([str(d[0]),table_day.height])
        for date in block:
            d = day(date)
            universe = {s: kind for s, (kind, a, z) in spans.items() if (not a or a <= d) and (not z or d <= z)}
            rows = groups.get((d,))
            traded = {}
            if rows is not None:
                for s, _, v, a in rows.iter_rows():
                    if s in traded:
                        problems['duplicate'].append([s, date])
                    traded[s] = bool(v or float(a))
            for s in traded.keys() - universe.keys():
                problems['outside_positive' if traded[s] else 'outside_placeholder'].append([s, date])
            for s, kind in universe.items():
                key = s, d
                if traded.get(s) and key not in evidence:
                    counts[kind]['traded'] += 1
                    continue
                state = classify([date], evidence.get(key, []), is_fund=kind=='etf',
                                 traded=[date] if traded.get(s) or key in minute_trades else [])[date]
                reason = state['state'] if state['not_expected'] or state['state']=='conflict' else (
                    'traded' if traded.get(s) else 'zero_unverified' if s in traded else 'missing')
                counts[kind][reason] += 1
                if reason not in ('traded','suspended','no_print'):
                    problems[reason].append([s,date])
    if version != b.lake.snapshot():
        raise RuntimeError('concurrent write')
    return dict(snapshot=version, sessions=len(sessions), securities=len(spans), counts=counts,
                problems={k: [len(v), v[:8]] for k,v in problems.items()})


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('start')
    parser.add_argument('end')
    args = parser.parse_args()
    backend = Backend(dict(root=str(args.root.resolve()), fetch_workers=1, memory_limit='1GB', threads=2))
    print(json.dumps(audit(backend, args.start, args.end), sort_keys=True))
