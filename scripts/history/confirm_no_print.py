"""Attach verified SSE reports or cross-checked fund evidence to existing zero TDX bars without rewriting prices.

Prepare a private directory of SH.######-YYYY-MM-DD.json reports. Preview
against a pinned snapshot, then pass the digest from that exact preview.
"""
import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3

from strathive.data.history.bars import day, symbol, vendor_symbol, number
from strathive.data.history.evidence import archive, valid_reference
from strathive.data.history.sync import writable, writer
from strathive.data.history.worker import Backend, placeholder
from verify_repair import check, partitions


def corroborate(record, sec, date):
    """Flat unadjusted BaoStock status plus two independent in-range observations.
    Missing days alone never prove a suspension or the absence of an auction print.
    """
    b, g, tx = record['bao'], record['galaxy'], record['tx']
    check(b['code'] == sec.lower() and b['date'] == date and b['adjustflag'] == '3', (sec, date))
    check(b['tradestatus'] in ('0','1') and number(b['amount']) == number(b['volume']) == 0, (sec, date))
    check(all(number(b[f]) == number(b['preclose']) > 0 for f in ('open','high','low','close')), (sec,date))
    start, end = g['start'], g['end']
    check(day(start) < day(date) < day(end), date)
    vendor = vendor_symbol(sec)
    param = ','.join((sec.replace('.', '').lower(), 'day', start, end, '640', ''))
    check(tx['query'] == 'https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param='+param, sec)
    check(all(r['code'] == vendor and r['kline_time'][:10] == r['session'] for r in g['rows']), sec)
    for dates in ([r['session'] for r in g['rows']], [r[0] for r in tx['rows']]):
        check(len(dates) == len(set(dates)) and dates and start <= min(dates) < date < max(dates) <= end
              and date not in dates, (sec, date))
    return 'baostock_galaxy_fund', 'suspended' if b['tradestatus']=='0' else 'no_print', number(b['preclose'])


def reports(folder):
    from cnequity.adapters.exchange.fund_quotes import sse_no_print_symbols
    rows = {}
    digest = hashlib.sha256()
    for file in sorted(folder.glob('*.json')):
        check(re.fullmatch(r'SH\.5\d{5}-\d{4}-\d{2}-\d{2}\.json', file.name), file.name)
        sec, date = file.stem.split('-', 1)
        vendor = vendor_symbol(sec)
        payload = file.read_bytes()
        record = json.loads(payload)
        if 'bao' in record:
            source, state, price = corroborate(record, sec, date)
        else:
            check(vendor in sse_no_print_symbols(payload, day(date), vendor), file.name)
            source, state, price = 'sse_fund_report', 'no_print', None
        rows[sec,date] = (source, state, price, payload)
        digest.update(file.name.encode())
        digest.update(hashlib.sha256(payload).digest())
    check(rows, 'empty bundle')
    return rows, digest.hexdigest()


def validate(b, rows, version):
    keys = set(rows)
    codes = sorted({s for s,d in keys})
    dates = sorted({d for s,d in keys})
    sessions = set(b.sessions(dates[0], dates[-1]))
    check(set(dates) <= sessions, 'not an exchange session')
    with b.reader(version) as reader:
        spans = b.lifetime_on(reader, codes)
        for s,d in keys:
            check(s in spans and spans[s][0] <= d <= spans[s][1], (s,d))
        for name in ('minute_bars', 'session_evidence', 'daily_bars'):
            matches = Counter()
            for row in reader.read(name, codes, dates[0], dates[-1]).iter_rows(named=True):
                key = symbol(row['symbol']), str(row['trade_date'])
                if key not in keys:
                    continue
                check(name == 'daily_bars' and placeholder(row), (key, name))
                price = rows[key][2]
                check(price is None or price == number(row['close']), key)
                matches[key] += 1
            if name == 'daily_bars':
                check(matches == Counter(keys), 'missing or duplicate placeholders')


def audit(b, rows, before):
    after = before+1
    check(b.lake.snapshot() == after, 'changed snapshot')
    check({table for table,_ in partitions(b.root, before, after)} == {'session_evidence'}, 'unrelated changes')
    keys = ['symbol', 'trade_date', 'source']
    old, new = (b.lake.load('session_evidence', snapshot=i) for i in (before, after))
    check(old.sort(keys).equals(new.join(old.select(keys), on=keys, how='semi').sort(keys)), 'previous evidence changed')
    additions = new.join(old.select(keys), on=keys, how='anti')
    check(additions.height == len(rows), 'unexpected addition count')
    found = set()
    for row in additions.iter_rows(named=True):
        key = symbol(row['symbol']), str(row['trade_date'])
        check(key in rows and key not in found and row['source'] == rows[key][0] and
              row['state'] == rows[key][1] and valid_reference(b.root, row), key)
        found.add(key)
    print('verified', after, len(found), 'new supporting records, all other datasets unchanged')


def run(args):
    b = Backend(dict(root=str(args.root.resolve()), fetch_workers=1, memory_limit='1GB', threads=2))
    rows, digest = reports(args.bundle)
    version = args.snapshot
    token = hashlib.sha256(f'{version} {digest}'.encode()).hexdigest()
    print('evidence', len(rows), 'bundle', digest, 'plan', token, flush=True)
    if args.verify:
        return audit(b, rows, version)
    with writer(b.root, name='history-repair'), writer(b.root), sqlite3.connect(
            (b.root / 'strathive-sync.sqlite3').as_uri()+'?mode=rw', uri=True) as db:
        db.execute('BEGIN IMMEDIATE' if args.apply else 'BEGIN')
        check(b.lake.snapshot() == version, 'changed snapshot')
        check(not db.execute('SELECT 1 FROM daily_gap LIMIT 1').fetchone(), 'unexpected daily gap')
        validate(b, rows, version)
        for s,d in rows:
            prior = db.execute("""SELECT complete,reason FROM coverage
                 WHERE dataset='daily_bars' AND symbol=? AND session_date=?""", (s,d)).fetchone()
            check(prior in (None,(1,''),(1,None)), (s,d,prior))
        print('validated existing prices and receipts', flush=True)
        if not args.apply:
            return
        check(token == args.apply, 'different evidence or snapshot')
        writable(b.root, b.config)
        inserts = []
        now = datetime.now(timezone.utc)
        for (s,d), (source,state,price,payload) in rows.items():
            vendor = vendor_symbol(s)
            request = dict(symbol=s, start=d, end=d, observations=[[vendor,d,state]])
            ref = archive(b.root, source, request, payload)
            inserts.append(dict(symbol=vendor, trade_date=day(d), source=source, state=state,
                                detail='reviewed_zero_bar', fetched_at=now, evidence_ref=ref, data_version='v1'))
        with b.lake.write() as batch:
            check(batch.put('session_evidence', b.pl.DataFrame(inserts)) == len(rows), 'write count')
            check(batch.commit(message='fund-evidence:'+token).snapshot == version+1, 'unexpected snapshot')
        db.executemany("""INSERT INTO coverage(dataset,symbol,session_date,complete,reason)
            VALUES('daily_bars',?,?,1,?) ON CONFLICT(dataset,symbol,session_date)
            DO UPDATE SET complete=1,reason=excluded.reason,gap_attempts=0""", [(s,d,item[1]) for (s,d),item in rows.items()])
        audit(b, rows, version)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('bundle', type=Path)
    parser.add_argument('--snapshot', type=int, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--apply')
    mode.add_argument('--verify', action='store_true')
    run(parser.parse_args())
