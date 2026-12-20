"""Bounded, explicit history extension. Reuses repair plans, receipts and locks."""
from collections import Counter
from datetime import datetime, timezone

from strathive.core.rules import LedgerError, require
from strathive.data.indices import is_index
from . import galaxy, index_bars
from .bars import day, symbol, window
from .daily import Daily
from .minutes import materialize, verified_day
from .sync import writer, writable

DATASETS = {'1d':'daily_bars', '1m':'minute_bars'}


def inventory(b, codes, period, start, end):
    from .repair import digest
    sessions = set(b.sessions(start, end))
    require(sessions, '没有已知交易日。','history_calendar_gap')
    dataset = DATASETS[period]
    targets, counts = [], Counter()
    with b.reader() as reader:
        spans = b.lifetime_on(reader,codes)
        listing = {symbol(r['symbol']):r for r in reader.read('instruments',codes).iter_rows(named=True)}
        for sec in codes:
            info = listing.get(sec)
            require(info and info['asset_type'] in ('stock','etf') and info['list_date'],
                    '历史身份或上市日期待核实。','history_reference_failed')
            first,last = spans[sec]
            active = {d for d in sessions if first<=d<=last}
            counts['outside_listing'] += len(sessions-active)
            seen = Counter(str(r[0]) for r in reader.read(dataset,[sec],start,end,('trade_date',)).iter_rows())
            counts['stored'] += len(active & seen.keys())
            if period=='1m':
                counts['partial_retained'] += sum(seen[d]!=240 for d in active & seen.keys())
            absent = active - seen.keys()
            # Conflicting or unresolved observations belong to the original repair workflow.
            evidence = {str(r[0]) for r in reader.read('session_evidence',[sec],start,end,('trade_date',)).iter_rows()}
            counts['evidence_retained'] += len(absent & evidence)
            for d in sorted(absent - evidence):
                targets.append(dict(symbol=sec,kind=info['asset_type'],start=d,end=d,
                                    action='extend',reason='empty_security_day',before=digest(info)))
        return targets,dict(counts),reader.snapshot


def preview(b, now, securities, period, start, end):
    from .repair import RULES, digest, summary
    require(period in DATASETS and 1<=len(securities)<=10,'每次最多 10 只股票或 ETF，周期 1d 或 1m。')
    first,last = window(start,end,now)
    require((last-first).days <= (365 if period=='1d' else 90), '请分段预览。')
    codes = sorted(set(map(symbol,securities)))
    require(not any(is_index(s) for s in codes),'本批暂不扩展指数。')
    require(end<=Daily(b,now).last_session(),'只能补已收盘交易日。')
    items, counts, snapshot = inventory(b,codes,period,start,end)
    plan = dict(rules=RULES,scope='extend',securities=codes,period=period,start=start,end=end,
                snapshot=snapshot,items=items,retained=counts)
    ident = digest(plan)
    folder = b.root/'repairs'/ident
    with writer(b.root,name='history-repair'):
        folder.mkdir(mode=0o700,parents=True,exist_ok=True)
        index_bars.save(folder/'plan.json',plan)
    return summary(plan,ident) | dict(max_queries=len(items)*(2 if period=='1m' else 1),
                                      registration_changed=False,adjustment='none')


def execute(b, item, period, folder, key):
    from .repair import archive
    sec,d = item['symbol'],item['start']
    dataset = DATASETS[period]
    def unchanged():
        rows,_,_ = inventory(b,[sec],period,d,d)
        return rows==[item]
    if not unchanged():
        return dict(state='changed')
    now = datetime.now(timezone.utc)
    if period=='1d':
        raw = galaxy.query(b.gateway,[sec],d,d)
        if not raw:
            return dict(state='empty')
        rows = [galaxy.daily(raw[0],item['kind'],now)]
    else:
        raw,regular = verified_day(b,sec,d,now)
        rows = materialize(b.root,sec,d,raw,regular,now,regular)
    with writer(b.root,name=f"history-date-{d}-{item['kind']}"), Daily(b,now).journal() as db:
        if not unchanged():
            return dict(state='changed')
        if db.execute('SELECT 1 FROM daily_gap WHERE session_date=? AND symbol=?',(d,sec)).fetchone():
            return dict(state='needs_repair')
        writable(b.root,b.config)
        frame = b.pl.DataFrame(rows)
        b.validate(dict(symbol=sec,dataset=dataset,start=d,end=d),frame,sessions=[d])
        archive(folder,key,rows,b)
        revision = b.put(dataset,frame,message=f'extend:{folder.name}:{key}')
        db.execute("""INSERT INTO coverage(dataset,symbol,session_date,complete,reason)
            VALUES(?,?,?,1,'') ON CONFLICT(dataset,symbol,session_date) DO UPDATE SET
            complete=1,reason='',gap_attempts=0""",(dataset,sec,d))
        return dict(state='filled',written=len(rows),source='galaxy',snapshot=revision)
