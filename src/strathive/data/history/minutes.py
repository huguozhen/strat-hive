"""Bounded, gap-only minute backfill via the shared owner, never a second login."""
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import json

from strathive.core.rules import SHANGHAI, LedgerError, require
from strathive.data.indices import is_index
from strathive.data.minutes import regular, missing_intervals, unit
from strathive.data.intraday.galaxy import bar
from strathive.data.intraday.models import bar as validated
from . import galaxy
from .bars import day, minute_ends, vendor_symbol
from .evidence import archive


def normalized(raw, sec, date, received):
    expected = set(minute_ends(date))
    rows = {}
    for record in raw:
        row = validated(bar(record, received.isoformat()))
        end = row['interval_end']
        require(row['symbol'] == sec and row['session_date'] == date and end not in rows,
                '分钟代码、日期或区间重复。', 'invalid_history_data')
        require(end in expected or (unit(sec) == 'units' and row['interval_start'][11:19] in ('11:30:00','15:00:00')),
                '分钟标签超出已核实范围。', 'invalid_history_data')
        rows[end] = row
    result = regular(rows)
    # Galaxy reports the closing prints in separate records. Leave the
    # corresponding minute open for retry when the print has not arrived.
    if unit(sec) == 'units':
        for end, row in list(result.items()):
            if end[11:16] in ('11:30', '15:00') and 'boundary' not in row:
                del result[end]
    return result


def supplement(backend, task, primary, *, load_tdx=None):
    sec = task['symbol']
    require(sec.startswith(('SZ.', 'SH.')), '缺少可验证的沪深分钟代码。', 'index_mapping_required')
    first, last = task['start'], task['end']
    require(sec in backend.config.get('minute_symbols', []), '银河分钟补查须先登记。')
    sessions = backend.expected_sessions(sec, first, last)
    existing = backend.load('minute_bars', sec, first, last)
    # A second source must never overwrite existing or manual minutes.
    saved = {t for t in existing['bar_time']}
    from . import migration
    from .bars import number
    kind = 'etf' if unit(sec)=='units' else 'stock'
    rules = {d:migration.route(backend.root,'minute',kind,d) for d in sessions} if not is_index(sec) else {}
    existing_days = {str(t.date()) for t in saved}
    targets = {d for d,r in rules.items() if d not in existing_days and migration.applies(r,sec)
               and r['mode']=='galaxy'}
    changes, selected = [], set()
    if targets:
        with backend.reader() as reader:
            exempt = backend._exemptions(reader,{(sec,d) for d in targets})
        for date in sorted(targets):
            if (sec,date) in exempt:
                selected.add(date)
                continue
            try:
                received = datetime.now(timezone.utc)
                raw = galaxy.query(backend.gateway,[sec],date,date,'1m')
                rows = normalized(raw,sec,date,received)
                require(set(rows)==set(minute_ends(date)), '分钟网格不完整。','minute_grid_incomplete')
                changes.extend(materialize(backend.root,sec,date,raw,rows,received,rows))
                selected.add(date)
            except Exception as exc:
                task['source_error'] = getattr(exc,'code','source_failed')
                if task['source_error'] in ('source_busy','history_busy','source_timeout','source_unavailable'):
                    break
    if load_tdx and set(sessions)-selected:
        try:
            primary = load_tdx()
        except Exception:
            task['fallback_error'] = 'tdx_unavailable'
    if primary.height:
        if selected:
            primary = primary.filter(~backend.pl.col('trade_date').is_in([day(d) for d in selected]))
        if saved:
            primary = primary.filter(~backend.pl.col('bar_time').is_in(sorted(saved)))
    covered = defaultdict(set)
    for f in (existing, primary):
        if f.height:
            for t in f['bar_time']:
                covered[str(t.date())].add(t.replace(tzinfo=SHANGHAI).isoformat())
    with backend.reader() as reader:
        exemptions = {} if is_index(sec) else backend._exemptions(reader, {(sec,d) for d in sessions if not covered[d]})
    for date in sessions:
        if date in targets:
            # Never publish an incomplete backup as a new primary day.
            if date not in selected and primary.height and covered[date]!=set(minute_ends(date)):
                primary = primary.filter(backend.pl.col('trade_date')!=day(date))
            continue
        rule = rules.get(date)
        if (rule and rule['mode']=='shadow' and sec in rule['securities']
                and date not in existing_days and (sec,date) not in exemptions):
            try:
                received = datetime.now(timezone.utc)
                raw, rows = verified_day(backend,sec,date,received,check_five=rule['mode']=='shadow')
                reference = [r for r in primary.iter_rows(named=True) if str(r['trade_date'])==date]
                differences = [r['bar_time'].strftime('%H:%M') for r in reference
                               if number(r['close'])!=number(rows[r['bar_time'].replace(tzinfo=SHANGHAI).isoformat()]['close'])]
                migration.record(backend,rule,date,[sec],{},dict(raw=raw,tdx=reference),suffix='-'+sec,
                                 compared=len(reference),close_differences=len(differences),
                                 auction_difference='14:57' in differences, native_5m=rule['mode']=='shadow')
            except Exception as exc:
                migration.failure(backend,rule,date,exc,'-'+sec)
        needed = set(minute_ends(date)) - covered[date]
        if not needed:
            continue
        if (sec, date) in exemptions:
            continue
        try:
            raw = galaxy.query(backend.gateway, [sec], date, date, '1m')
            received = datetime.now(timezone.utc)
            regulars = normalized(raw, sec, date, received)
        except LedgerError as exc:
            if not changes and not primary.height:
                raise
            task['source_error'] = exc.code
            break
        if not regulars:
            continue
        changes.extend(materialize(backend.root,sec,date,raw,regulars,received,needed & regulars.keys()))
    if not changes:
        return primary
    frame = backend.pl.DataFrame(changes)
    if primary.is_empty():
        return frame
    return backend.pl.concat([primary, frame], how='diagonal_relaxed')


def report(backend, offset=0, limit=10):
    require(offset >= 0 and 1 <= limit <= 20, '分钟报告每页最多 20 个代码。')
    symbols = backend.config.get('minute_symbols', [])
    count = backend.config.get('minute_days', 60)
    now = datetime.now(SHANGHAI)
    end = now.date() - timedelta(days=int(now.strftime('%H:%M') < '15:10'))
    sessions = backend.sessions(str(end - timedelta(days=max(730, count*2))), str(end))[-count:]
    require(bool(sessions), '没有已完成交易日。', 'history_calendar_gap')
    output = []
    with backend.reader() as reader:
        codes = symbols[offset:offset+limit]
        spans = backend.lifetime_on(reader, codes) if codes else {}
        for sec in codes:
            first, last = spans.get(sec, ('', '9999'))
            dates = [d for d in sessions if first <= d <= last]
            actual, sources = defaultdict(set), set()
            for d, t, src in reader.read('minute_bars', [sec], sessions[0], sessions[-1],
                                         ('trade_date','bar_time','source')).iter_rows():
                actual[str(d)].add(t.replace(tzinfo=SHANGHAI).isoformat())
                sources.add(src)
            absent = {(sec, d) for d in dates if not actual.get(d)}
            exemptions = {} if is_index(sec) else backend._exemptions(reader, absent)
            gaps = []
            for d in dates:
                missing = set(minute_ends(d)) - actual.get(d, set())
                if missing and (sec, d) not in exemptions:
                    gaps.append(dict(session_date=d, missing=len(missing), intervals=missing_intervals(missing)))
            output.append(dict(symbol=sec, target_days=len(dates), complete_days=len(dates)-len(exemptions)-len(gaps),
                               earliest=min(actual, default=None), gaps=gaps, sources=sorted(sources),
                               excused=[dict(session_date=d, reason=v) for (_, d), v in exemptions.items()],
                               blocker='index_mapping_required' if not sec.startswith(('SH.', 'SZ.')) else
                                       'incomplete_or_unavailable' if gaps else None))
        return dict(snapshot=reader.snapshot, registered=len(symbols), window_days=count, calendar_days=len(sessions),
                    start=sessions[0], end=sessions[-1], items=output,
                    next_offset=offset+limit if offset+limit < len(symbols) else None)


def verified_day(backend, sec, date, received, *, check_five=False):
    """Require an entire security-day and matching unadjusted totals before switching."""
    from decimal import Decimal
    from .bars import aggregate, number
    raw = galaxy.query(backend.gateway, [sec], date, date, '1m')
    rows = normalized(raw, sec, date, received)
    require(set(rows)==set(minute_ends(date)), '分钟不完整或边界缺失。','minute_grid_incomplete')
    values = [rows[t] for t in sorted(rows)]
    day_rows = galaxy.query(backend.gateway,[sec],date,date)
    require(len(day_rows)==1,'缺少日线。','daily_unavailable')
    full = day_rows[0]
    active = [r for r in values if r['volume']]
    require(active and number(full['open'])==number(active[0]['open'])
            and number(full['close'])==number(values[-1]['close'])
            and number(full['low'])==min(number(r['low']) for r in active)
            and number(full['high'])==max(number(r['high']) for r in active)
            and number(full['volume'])==sum(r['volume'] for r in values)
            and abs(number(full['amount'])-sum(number(r['amount']) for r in values))<=Decimal('0.50'),
            '日汇总不符。','minute_day_mismatch')
    if check_five:
        native = galaxy.query(backend.gateway,[sec],date,date,'5m')
        groups = aggregate([dict(r,retrieved_at=r['received_at']) for r in values],'5m',[date])
        require(len(native)==len(groups)==48,'原生五分钟覆盖不足。','native_grid_incomplete')
        for row, bucket in zip(sorted(native,key=lambda r:r['kline_time']),groups,strict=True):
            require(row['kline_time'][:19]==bucket['interval_start'][:19]
                    and all(number(row[k])==number(bucket[k]) for k in ('open','high','low','close','volume'))
                    and abs(number(row['amount'])-number(bucket['amount']))<=Decimal('0.005'),
                    '五分钟核对失败。','native_grid_mismatch')
    return raw,rows


def materialize(root, sec, date, raw, rows, received, ends):
    reference = archive(root,'galaxy_1m',dict(symbol=sec,start=date,end=date),
                        json.dumps(raw,sort_keys=True).encode())
    return [dict(symbol=vendor_symbol(sec), trade_date=day(date), frequency='1m',
                 bar_time=datetime.fromisoformat(end).replace(tzinfo=None),
                 **{k: rows[end][k] for k in ('open','high','low','close','amount','volume')},
                 source='galaxy', data_version='1m:'+reference, volume_unit=unit(sec), fetched_at=received)
            for end in sorted(ends)]
