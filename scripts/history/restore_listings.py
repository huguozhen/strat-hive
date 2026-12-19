"""Reviewed, insert-only historical ETF recovery. Run with the pinned component.
Input files contain public listing/removal notices, the frozen trading calendar,
per-code unadjusted Galaxy and BaoStock responses and targeted exchange reports.
No web requests and no access to the live trading directory.
"""
import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3

from strathive.data.history.bars import day, number, symbol, vendor_symbol
from strathive.data.history.daily import comparable
from strathive.data.history.evidence import archive
from strathive.data.history.galaxy import daily
from strathive.data.history.sync import writable, writer
from strathive.data.history.worker import Backend, placeholder


def check(condition, detail):
    if not condition:
        raise ValueError(detail)


def load(bundle, sessions, now):
    from cnequity.adapters.exchange import fund_quotes as funds
    from cnequity.domain.symbols import is_etf_symbol
    listings, prices, proofs = {}, {}, {}
    summary = {}
    for item in json.loads((bundle / 'manifest.json').read_bytes()):
        sec = symbol(item['symbol'])
        vendor = vendor_symbol(sec)
        code = vendor[:6]
        check(sec not in listings and is_etf_symbol(*vendor.split('.')), sec)
        first, end = item['list_date'], item['delist_date']
        for field, d in [('listing', first), ('removal', end)]:
            paper = (bundle / (code + item[field] + '.paper')).read_text()
            a = day(d)
            check(code in paper and (f'{a.year}年{a.month}月{a.day}日' in paper or a.strftime('%Y年%m月%d日') in paper),
                  (sec, field))
        listings[sec] = dict(symbol=vendor, exchange=sec[:2], name=item['name'], asset_type='etf',
                             list_date=day(first), delist_date=day(end), prev_symbol=None,
                             source='exchange_notice', data_version=item['removal'], fetched_at=now)
        dates = {d for d in sessions if first <= d < end}
        check(dates, sec)
        rows = json.loads((bundle / (sec + '.json')).read_bytes())
        bao = json.loads((bundle / 'hist' / (sec.lower() + '.json')).read_bytes())
        gx = {r['session']: r for r in rows}
        bs = {r['date']: r for r in bao}
        check(len(gx) == len(rows) and len(bs) == len(bao) and set(gx) <= dates, sec)
        count = Counter()
        for d in sorted(dates):
            k = sec, d
            stock = bs.get(d)
            if stock:
                check(stock['code'] == sec.lower() and stock['adjustflag'] == '3', k)
            if item.get('existing') and d not in item['review_dates']:
                count['existing'] += 1
                continue
            if d in gx:
                raw = gx[d]
                check(raw['code'] == vendor and raw['kline_time'][:10] == d and stock and stock['tradestatus'] == '1', k)
                bar = daily(raw, 'etf', now)
                check(comparable(bar, dict(stock, source='baostock_daily')), k)
                prices[k] = bar
                count['insert'] += 1
                continue
            if stock:
                check(stock['tradestatus'] in ('0', '1') and number(stock['amount']) == number(stock['volume']) == 0
                      and all(number(stock[f]) == number(stock['preclose']) > 0 for f in ('open','high','low','close')), k)
            report = bundle / 'proof' / f'{sec}-{d}.json'
            if item.get('halt_from', '9999') <= d:
                payload = (bundle / 'evidence' / (code + item['halt_notice'] + '.paper')).read_bytes()
                check('清算' in payload.decode() or '不再复牌' in payload.decode(), k)
                source, state = 'fund_halt_notice', item['halt_state']
                check(state in ('suspended', 'no_print'), k)
            elif stock and stock['tradestatus'] == '0':
                source, state = 'baostock_galaxy_fund', 'suspended'
                payload = json.dumps(dict(baostock=stock, galaxy=dict(symbol=sec, start=min(dates),
                                        end=max(dates), sessions=sorted(gx)))).encode()
            else:
                payload = report.read_bytes()
                check(vendor in funds.sse_no_print_symbols(payload, day(d), vendor), k)
                state, source = 'no_print', 'sse_fund_report'
            proofs[k] = (source, state, payload)
            count[state] += 1
        summary[sec] = dict(count)
    return listings, prices, proofs, summary


def inputs(bundle):
    files = [bundle / 'manifest.json']
    for row in json.loads(files[0].read_bytes()):
        s = row['symbol']
        files += [bundle / (s + '.json'), bundle / 'hist' / (s.lower() + '.json')]
        files.extend(bundle / (s[3:] + row[f] + '.paper') for f in ('listing', 'removal'))
        if 'halt_notice' in row:
            files.append(bundle / 'evidence' / (s[3:] + row['halt_notice'] + '.paper'))
    return files + sorted((bundle / 'proof').glob('*.json'))


def fingerprint(bundle, snapshot, start, end):
    digest = hashlib.sha256(f'{snapshot} {start} {end}'.encode())
    for path in inputs(bundle):
        digest.update(str(path.relative_to(bundle)).encode())
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def validate(b, listings, prices, proofs, start, end, published):
    with b.reader() as reader:
        codes = list(listings)
        ins = {symbol(r['symbol']): r for r in reader.read('instruments', codes).iter_rows(named=True)}
        check(all(r['asset_type'] == 'etf' and r['list_date'] == listings[s]['list_date']
                  and r['delist_date'] == (listings[s]['delist_date'] if published else None)
                  for s, r in ins.items()), 'listing changed')
        existing = {}
        for r in reader.read('daily_bars', codes, start, end).iter_rows(named=True):
            key = symbol(r['symbol']), str(r['trade_date'])
            check(key not in existing and key[0] in ins, key)
            if key in proofs:
                check(placeholder(r), key)
            existing[key] = r
        for k, row in prices.items():
            check((k in existing) == published, k)
            if published:
                check(all(existing[k][f] == row[f] for f in ('open','high','low','close','volume','amount','source')), k)
        sessions = b.sessions(start, end)
        for sec, r in listings.items():
            scope = {d for d in sessions if r['list_date'] <= day(d) < r['delist_date']}
            check(scope == {d for s, d in existing.keys() | prices.keys() | proofs.keys() if s == sec}, sec)
        if published:
            check(set(ins) == set(codes), 'missing instruments')
            check(b._exemptions(reader, proofs.keys()) == {k: v[1] for k, v in proofs.items()}, 'evidence mismatch')
        else:
            for r in reader.read('session_evidence', codes, start, end).iter_rows(named=True):
                check((symbol(r['symbol']), str(r['trade_date'])) not in proofs.keys() | prices.keys(), 'prior observation')
            check(not reader.read('minute_bars', codes, start, end).height, 'minute data needs review')
        return set(ins)


def publish(b, db, now, digest, listings, prices, proofs, prior):
    observations = []
    for (s, d), (source, state, payload) in proofs.items():
        name = vendor_symbol(s)
        request = dict(symbol=s, start=d, end=d, observations=[[name, d, state]])
        ref = archive(b.root, source, request, payload)
        observations.append(dict(symbol=name, trade_date=day(d), source=source, state=state,
                                 evidence_ref=ref, detail='historical_listing_review', fetched_at=now, data_version='v1'))
    with b.lake.write() as batch:
        for name, rows, nullable in [('instruments', list(listings.values()), 'prev_symbol'),
                                     ('daily_bars', list(prices.values()), 'pre_close'),
                                     ('session_evidence', observations, None)]:
            if not rows:
                continue
            frame = b.pl.DataFrame(rows)
            if nullable:
                frame = frame.with_columns(b.pl.col(nullable).cast(b.pl.String))
            check(batch.put(name, frame) == len(rows), name)
        revision = batch.commit(message='listing-recovery:' + digest).snapshot
    print('published', revision, flush=True)
    extras = Counter()
    records = []
    for s, d in prices.keys() | proofs.keys():
        if s not in prior:
            extras[d] += 1
        records.append((s, d, proofs[s, d][1] if (s, d) in proofs else ''))
    db.executemany("""INSERT INTO coverage(dataset,symbol,session_date,complete,reason)
        VALUES ('daily_bars',?,?,1,?) ON CONFLICT(dataset,symbol,session_date)
        DO UPDATE SET complete=1,reason=excluded.reason,gap_attempts=0""", records)
    for d, n in extras.items():
        db.execute("""UPDATE daily_check SET snapshot=?,detail=json_set(detail,
                   '$.expected',json_extract(detail,'$.expected')+?,
                   '$.covered',json_extract(detail,'$.covered')+?,'$.snapshot',?)
                   WHERE session_date=? AND kind='etf' AND state='complete'""", (revision,n,n,revision,d))


def run(args):
    b = Backend(dict(root=str(args.root.resolve()), fetch_workers=1, memory_limit='1GB', threads=2))
    now = datetime.now(timezone.utc)
    digest = fingerprint(args.bundle, args.snapshot, args.start, args.end)
    sessions = b.sessions(args.start, args.end)
    listings, prices, proofs, report = load(args.bundle, sessions, now)
    print('plan', digest, len(listings), len(prices), Counter(v[1] for v in proofs.values()), flush=True)
    check(not set(listings).intersection(b.universe()), 'live security')
    with writer(b.root, name='history-repair'), writer(b.root), sqlite3.connect(
            (b.root / 'strathive-sync.sqlite3').as_uri() + '?mode=rw', uri=True) as db:
        db.execute('BEGIN IMMEDIATE' if args.apply else 'BEGIN')
        check(not db.execute('SELECT 1 FROM daily_gap LIMIT 1').fetchone(), 'new issues require re-planning')
        if args.verify:
            validate(b, listings, prices, proofs, args.start, args.end, True)
            print('verified', b.lake.snapshot())
            return
        check(b.lake.snapshot() == args.snapshot, 'changed snapshot')
        prior = validate(b, listings, prices, proofs, args.start, args.end, False)
        print('prior', sorted(prior), flush=True)
        if args.apply:
            check(digest == args.apply == fingerprint(args.bundle, args.snapshot, args.start, args.end), 'changed inputs')
            writable(b.root, b.config)
            publish(b, db, now, digest, listings, prices, proofs, prior)
            validate(b, listings, prices, proofs, args.start, args.end, True)
    print('verified', b.lake.snapshot())


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('bundle', type=Path)
    parser.add_argument('--snapshot', type=int, required=True)
    parser.add_argument('--start', required=True)
    parser.add_argument('--end', required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--apply')
    mode.add_argument('--verify', action='store_true')
    run(parser.parse_args())
