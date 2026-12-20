"""Point-in-time universe for research, independent of the live tradable catalog."""
from collections import Counter
from datetime import datetime, timedelta, timezone

from strathive.core.rules import SHANGHAI, require
from strathive.data.indices import board, risk_warning
from .bars import day, number, symbol, window
from .evidence import classify, valid_reference


def removal(row):
    last = row.get('delist_date')
    if last and (row.get('source') == 'exchange_notice' or
                 (row.get('source') == 'baostock' and row['asset_type'] == 'stock')):
        return last
    return None


def last_session_bound(row):
    """Confirmed removal dates are exclusive. Legacy end dates remain inclusive."""
    last = row['delist_date']
    return last - timedelta(days=1) if removal(row) else last


def listing_state(row, date):
    if not row.get('list_date'):
        return 'unknown'
    if date < row['list_date']:
        return 'before_listing'
    if (last := last_session_bound(row)) and date > last:
        return 'delisted'
    return 'listed'


def observations(backend, frame):
    """Keep name/code changes after DuckLake expires old snapshots."""
    values = []
    for r in frame.iter_rows(named=True):
        if not r.get('fetched_at') or not r.get('name'):
            continue
        at = r['fetched_at']
        values.append(dict(symbol=r['symbol'], observed_on=at.astimezone(SHANGHAI).date(),
                           name=r['name'], prev_symbol=r.get('prev_symbol'), source=r['source'],
                           fetched_at=at, data_version='v1'))
    if values:
        backend.put('instrument_versions', backend.pl.DataFrame(values))


def asof(backend, session_date, securities=None, kind=None, offset=0, limit=100, snapshot=None):
    window(session_date, session_date, datetime.now(timezone.utc))
    date = day(session_date)
    require(kind in (None, 'stock', 'etf') and 0 <= offset and 1 <= limit <= 500, '目录分页或品种无效。')
    require(not securities or len(securities) <= 100, '最多查询 100 个证券。')
    wanted = set(map(symbol, securities or []))
    trading = bool(backend.sessions(session_date, session_date))
    with backend.reader(snapshot) as reader:
        frame = backend.lake.load('instruments', snapshot=reader.snapshot)
        found, counts = {}, Counter()
        for row in frame.iter_rows(named=True):
            sec = symbol(row['symbol'])
            if row['asset_type'] not in ('stock', 'etf') or (kind and row['asset_type'] != kind):
                continue
            if wanted and sec not in wanted:
                continue
            state = listing_state(row, date)
            counts[state] += 1
            if wanted or state == 'listed':
                found[sec] = row
        codes = sorted(found)[offset:offset+limit]
        output = []
        if codes:
            versions, profiles, bars, evidence = {}, {}, {}, {}
            for dataset, key, target in [('instrument_versions', 'observed_on', versions),
                                         ('etf_profiles', 'as_of_date', profiles)]:
                for row in reader.read(dataset, codes, end=session_date).iter_rows(named=True):
                    sec = symbol(row['symbol'])
                    if sec not in target or target[sec][key] < row[key]:
                        target[sec] = row
            for row in reader.read('daily_bars', codes, session_date, session_date).iter_rows(named=True):
                if number(row['volume']) > 0 or number(row['amount']) > 0:
                    bars[symbol(row['symbol'])] = row['source']
            for row in reader.read('session_evidence', codes, session_date, session_date).iter_rows(named=True):
                if valid_reference(backend.root, row):
                    evidence.setdefault(symbol(row['symbol']), []).append(row)
            veto = set()
            if evidence:
                for s, v, a in reader.read('minute_bars', sorted(evidence), session_date, session_date,
                                            ('symbol', 'volume', 'amount')).iter_rows():
                    if number(v) > 0 or number(a) > 0:
                        veto.add(symbol(s))
            for sec in codes:
                r = found[sec]
                asset = r['asset_type']
                state = listing_state(r, date)
                status = classify([session_date], evidence.get(sec, []), is_fund=asset == 'etf',
                                  traded=[session_date] if sec in bars or sec in veto else [])[session_date]
                profile = profiles.get(sec, {})
                version = versions.get(sec, {})
                if r.get('fetched_at') and r['fetched_at'].astimezone(SHANGHAI).date() <= date and not version:
                    version = r
                name = profile.get('name') or version.get('name')
                activity = ('non_trading_day' if not trading else state if state != 'listed' else status['state'])
                output.append(dict(symbol=sec, kind=asset, board=board(sec, asset),
                    listing_id=f"{sec}@{r['list_date']}" if r['list_date'] else None,
                    listed_on=r['list_date'], removed_on=removal(r), listing=state, activity=activity,
                    traded=activity == 'traded' if activity not in ('unknown', 'conflict') else None,
                    selectable=None, source=r['source'], name=name, name_observed_at=version.get('fetched_at'),
                    risk_warning=risk_warning(name, asset), previous_symbol=version.get('prev_symbol'),
                    tracking_index=profile.get('tracking_index_code'), tracking_as_of=profile.get('as_of_date'),
                    evidence=status['evidence'], daily_source=bars.get(sec)))
        return dict(session_date=session_date, snapshot=reader.snapshot, trading_day=trading, counts=dict(counts),
                    coverage='partial', basis='reconstructed', unknown=sorted(wanted - found.keys()),
                    total=len(found), offset=offset, next_offset=offset+limit if offset+limit < len(found) else None,
                    instruments=output)
