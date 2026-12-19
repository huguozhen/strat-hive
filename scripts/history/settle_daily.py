"""Offline audit of a frozen daily_gap export and retained vendor responses.

Run in the pinned history environment. The default only verifies the input bundle.
A write additionally requires the frozen snapshot and matching preview digest.
"""
import argparse
from collections import Counter, defaultdict
import csv
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import sqlite3

from strathive.data.history.bars import day, normalize, number, symbol, vendor_symbol
from strathive.data.history.daily import Daily, comparable
from strathive.data.history.evidence import archive, valid_reference
from strathive.data.history.sync import writable, writer
from strathive.data.history.worker import Backend, placeholder


def check(test, context):
    if not test:
        raise ValueError(context)


def eastmoney(bundle, security, date):
    """Require an unadjusted response spanning this date. An empty response never counts."""
    code = security[3:]
    market = int(security.startswith('SH.'))
    compact = date.replace('-', '')
    windows, trades = [], set()
    for path in sorted((bundle / 'em').glob(security + '-*.json')):
        response = json.loads(path.read_bytes())
        q, data = response['params'], response['data']
        if not q['beg'] <= compact <= q['end']:
            continue
        check((data['code'], data['market'], q['secid'], q['klt'], q['fqt'])
              == (code, market, f'{market}.{code}', '101', '0'), path)
        dates = []
        for line in data['klines']:
            d, *values = line.split(',')
            check(q['beg'] <= day(d).strftime('%Y%m%d') <= q['end'], path)
            if d == date:
                trades.add(tuple(values[:6]))
            if number(values[4]) > 0 and number(values[5]) > 0:
                dates.append(d)
        if dates and min(dates) < date < max(dates):
            windows.append(response)
    check(len(trades) <= 1, security)
    return windows, next(iter(trades), None)


def review(bundle):
    from cnequity.adapters.exchange import fund_quotes as funds
    from cnequity.adapters.exchange.etf_profiles import _workbook_records

    gaps = json.loads((bundle / 'gaps.json').read_bytes())
    galaxy = json.loads((bundle / 'galaxy.json').read_bytes())
    removed = {'SZ.' + r['证券代码']: r['终止上市日期']
               for r in _workbook_records((bundle / 'delist-sz').read_bytes())}
    for market in ('1', '8'):
        for r in json.loads((bundle / f'delist-{market}-sh').read_bytes())['result']:
            removed['SH.' + r['A_STOCK_CODE']] = datetime.strptime(r['DELIST_DATE'], '%Y%m%d').date().isoformat()
    note = (bundle / '600190.html').read_text()
    check('600190' in note and '2025年7月25日对其予以摘牌' in note, 'missing removal notice')
    removed['SH.600190'] = '2025-07-25'
    seen = set()
    for gap in gaps:
        sec, d, kind = gap['symbol'], gap['session_date'], gap['kind']
        vendor, date = vendor_symbol(sec), day(d)
        key = sec + '-' + d
        check(key not in seen and kind in ('stock', 'etf'), key)
        seen.add(key)
        old = gap.get('old')
        candidate = galaxy.pop(key, None)
        payload = (bundle / 'bao' / (key.lower() + '.json')).read_bytes()
        rows = json.loads(payload)
        check(all(r['code'] == sec.lower() and r['adjustflag'] == '3' for r in rows), key)
        check(all(r['date'] == d for r in rows) or gap['end'], key)
        bao = rows[0] if rows else {}
        windows, trade = eastmoney(bundle, sec, d)
        check(bool(candidate) == bool(trade), key)
        prices = ('open', 'high', 'low', 'close')
        if kind == 'etf' and sec.startswith('SH.'):
            report = (bundle / 'sh' / (key[3:] + '.json')).read_bytes()
            absent = funds.sse_no_print_symbols(report, date, vendor)
            check((vendor in absent) == (candidate is None), key)
        if gap['end']:
            check(kind == 'stock' and not old and not candidate and gap['reason'] == 'source_absence_unconfirmed'
                  and removed.get(sec) == gap['ins']['delist_date'] == d
                  and rows and all(day(r['date']) < date for r in rows), key)
            state, source = 'delisted', 'exchange_delisting'
        elif candidate:
            check(gap['reason'] in ('source_conflict', 'missing_bar') and old and old['source'] == 'tdx_protocol'
                  and candidate['source'] == 'galaxy' and candidate['trade_date'] == d
                  and candidate['symbol'] == vendor and old['volume_unit'] == candidate['volume_unit']
                  and old['pre_close'] == candidate['pre_close'] and len(rows) == 1
                  and bao['tradestatus'] == '1' and comparable(candidate, dict(bao, source='baostock_daily'))
                  and number(candidate['amount']) > 0 and number(candidate['volume']) > 0, key)
            normalize(candidate, '1d', None)
            check(all(number(old[k]) == number(candidate[k]) == number(value)
                      for k, value in zip(('open', 'close', 'high', 'low'), trade[:4], strict=True)), key)
            if kind == 'etf':
                quote = json.loads(report)['result'][0]
                check(all(abs(number(quote[k.upper() + '_PRICE']) - number(candidate[k])) <= Decimal('.005')
                          for k in prices), key)
            state, source = 'corrected', 'galaxy+baostock_daily'
        else:
            check(not old or placeholder(old), key)
            check(gap['reason'] in ('missing_bar', 'source_absence_unconfirmed', 'conflicting_evidence'), key)
            if rows:
                check(len(rows) == 1 and bao['tradestatus'] in ('0', '1')
                      and number(bao['amount'] or 0) == number(bao['volume'] or 0) == 0
                      and all(number(bao[k]) == number(bao['preclose']) > 0 for k in prices), key)
            if kind == 'stock':
                check(bao.get('tradestatus') == '0', key)
                state, source = 'suspended', 'baostock_status'
            elif sec.startswith('SH.'):
                state, source, payload = 'no_print', 'sse_fund_report', report
            elif (bundle / 'sz' / (d + '.xlsx')).exists():
                payload = (bundle / 'sz' / (d + '.xlsx')).read_bytes()
                check(vendor in funds.no_print_symbols(payload, date), key)
                state, source = 'no_print', 'szse_fund_report'
            else:
                check(windows and bao.get('amount') and bao.get('volume'), key)
                state = 'suspended' if bao['tradestatus'] == '0' else 'no_print'
                source = 'baostock_eastmoney_fund'
                payload = json.dumps(dict(baostock=rows, eastmoney=windows), sort_keys=True).encode()
        yield gap, state, source, payload, candidate, bao, trade
    check(not galaxy, 'unmatched candidate')


def export(rows, path):
    with path.open('w', encoding='utf-8-sig', newline='') as out:
        table = csv.writer(out)
        table.writerow(['代码', '日期', '类型', '原问题', '结论', '依据', '原量', '核定量', '原额', '核定额',
                        'BaoStock成交额', '东财量折股或份', '东财额', '备注'])
        for g, state, source, _, candidate, bao, trade in rows:
            old, new = g.get('old', {}), candidate or {}
            key = g['symbol'], g['session_date']
            note = {('SH.600190', '2025-07-25'): '以上交所摘牌公告为准',
                    ('SH.560820', '2026-09-30'): '汇总量额非零，竞价开高低为空'}.get(key, '')
            if trade and abs(number(trade[4])*100 - number(new['volume'])) >= 100:
                note = '东财量差至少一手，采用银河与BaoStock一致的量'
            table.writerow([*key, g['kind'], g['reason'], state, source, old.get('volume'), new.get('volume'),
                            old.get('amount'), new.get('amount'), bao.get('amount'),
                            number(trade[4])*100 if trade else None, trade[5] if trade else None, note])


def plan_id(bundle, snapshot):
    digest = hashlib.sha256(str(snapshot).encode())
    for name in ('gaps.json', 'galaxy.json', '600190.html', 'delist-sz', 'delist-1-sh', 'delist-8-sh',
                 'bao', 'em', 'sh', 'sz'):
        path = bundle / name
        for file in sorted(path.iterdir()) if path.is_dir() else [path]:
            digest.update(str(file.relative_to(bundle)).encode())
            digest.update(hashlib.sha256(file.read_bytes()).digest())
    return digest.hexdigest()


def validate(backend, rows, *, published):
    codes = sorted({g['symbol'] for g, *_ in rows})
    expected = {(g['symbol'], g['session_date']): state for g, state, *_ in rows}
    dates = [d for _, d in expected]
    with backend.reader() as reader:
        bounds = backend.lifetime_on(reader, codes)
        actual = {}
        for row in reader.read('daily_bars', codes, min(dates), max(dates)).iter_rows(named=True):
            key = symbol(row['symbol']), str(row['trade_date'])
            if key in expected:
                check(key not in actual, key)
                actual[key] = json.loads(json.dumps(row, default=str))
        for gap, state, source, payload, candidate, *_ in rows:
            sec, d = key = gap['symbol'], gap['session_date']
            first, last = bounds[sec]
            check(first <= d and ((last < d) == (state == 'delisted')), key)
            want = candidate if published and candidate else gap.get('old')
            check(actual.get(key) == want, f'unexpected bar {key}')
        targets = {k: v for k, v in expected.items() if v in ('no_print', 'suspended')}
        if published:
            check(backend._exemptions(reader, targets.keys()) == targets, 'unverified exemption')
        else:
            for row in reader.read('session_evidence', codes, min(dates), max(dates)).iter_rows(named=True):
                key = symbol(row['symbol']), str(row['trade_date'])
                if key in targets and valid_reference(backend.root, row):
                    check(row['state'] == targets[key], key)
            for sec, d, vol, amt in reader.read('minute_bars', codes, min(dates), max(dates),
                                                ('symbol', 'trade_date', 'volume', 'amount')).iter_rows():
                if (symbol(sec), str(d)) in expected and expected[symbol(sec), str(d)] != 'corrected':
                    check(number(vol) == number(amt) == 0, (sec, d))


def publish(backend, rows, now, digest):
    evidence, bars = [], []
    for gap, state, source, payload, candidate, *_ in rows:
        sec, d = gap['symbol'], gap['session_date']
        if candidate:
            bars.append(dict(candidate, trade_date=day(d), fetched_at=datetime.fromisoformat(candidate['fetched_at'])))
        elif state != 'delisted':
            previous = gap.get('ev', {})
            if previous.get('source') == source and previous.get('state') == state and valid_reference(backend.root, previous):
                continue
            request = dict(symbol=sec, start=d, end=d, observations=[[vendor_symbol(sec), d, state]])
            ref = archive(backend.root, source, request, payload)
            evidence.append(dict(symbol=vendor_symbol(sec), trade_date=day(d), state=state, source=source,
                                 evidence_ref=ref, detail='reviewed_daily_gap', fetched_at=now, data_version='v1'))
    with backend.lake.write() as batch:
        for name, changes in [('session_evidence', evidence), ('daily_bars', bars)]:
            if changes:
                frame = backend.pl.DataFrame(changes)
                if name == 'daily_bars':
                    frame = frame.with_columns(backend.pl.col('pre_close').cast(backend.pl.String))
                check(batch.put(name, frame) == len(changes), name)
        revision = batch.commit(message='daily-evidence:' + digest).snapshot
    print('published', revision, len(evidence), len(bars), flush=True)
    return revision


def settle(daily, db, rows, revision):
    covered = defaultdict(list)
    for gap, state, *_ in rows:
        covered[gap['session_date']].append((gap['kind'], gap['symbol'], '' if state == 'corrected' else state))
    for d, cells in covered.items():
        removed = [sec for _, sec, reason in cells if reason == 'delisted']
        if removed:
            for observed, raw in db.execute("""SELECT observed_on,detail FROM daily_check
                      WHERE session_date=? AND kind='stock' AND state='partial'""", (d,)).fetchall():
                detail = json.loads(raw)
                detail['expected'] -= len(removed)
                check(detail['expected'] >= 0, d)
                db.execute("""UPDATE daily_check SET detail=? WHERE session_date=? AND kind='stock'
                              AND observed_on=?""", (json.dumps(detail), d, observed))
        daily.resolve_cells(db, d, cells, revision=revision)
        db.executemany("DELETE FROM coverage WHERE dataset='daily_bars' AND symbol=? AND session_date=?",
                       [(sec, d) for sec in removed])
    check(not db.execute('SELECT 1 FROM daily_gap LIMIT 1').fetchone(), 'unexpected remaining gap')


def run(args):
    bundle = args.bundle.resolve()
    digest = plan_id(bundle, args.snapshot)
    rows = list(review(bundle))
    check(rows and plan_id(bundle, args.snapshot) == digest, 'input changed')
    print('plan', digest, Counter(state for _, state, *_ in rows), flush=True)
    if args.csv:
        export(rows, args.csv)
    if not args.root:
        check(not args.apply, 'missing root')
        return
    root = args.root.resolve()
    check((root / 'strathive-sync.sqlite3').is_file(), root)
    backend = Backend(dict(root=str(root), fetch_workers=1, memory_limit='1GB', threads=2))
    now = datetime.now(timezone.utc)
    daily = Daily(backend, now)
    check(not args.apply or args.apply == digest, 'preview changed')
    with writer(root, name='history-repair'), writer(root), sqlite3.connect(
            (root / 'strathive-sync.sqlite3').as_uri() + '?mode=rw', uri=True) as db:
        db.row_factory = sqlite3.Row
        db.execute('BEGIN IMMEDIATE' if args.apply else 'BEGIN')
        current = [dict(r) for r in db.execute('SELECT * FROM daily_gap ORDER BY session_date,symbol')]
        revision = backend.lake.snapshot()
        if not current:
            validate(backend, rows, published=True)
            print('already settled', revision)
            return
        check(current == [{k: g[k] for k in current[0]} for g, *_ in rows], 'gap inventory changed')
        check(revision == args.snapshot, 'snapshot changed')
        validate(backend, rows, published=False)
        print('validated', revision, flush=True)
        if args.apply:
            writable(root, backend.config)
            revision = publish(backend, rows, now, digest)
            validate(backend, rows, published=True)
            settle(daily, db, rows, revision)
    print('remaining', daily.gaps(summary=True)['total'])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('bundle', type=Path)
    parser.add_argument('--snapshot', type=int, required=True)
    parser.add_argument('--csv', type=Path)
    parser.add_argument('--root', type=Path)
    parser.add_argument('--apply', metavar='PREVIEW_SHA256')
    run(parser.parse_args())
