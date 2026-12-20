"""Galaxy first for new mainland stock and ETF rows. No candidate comparison."""
from datetime import datetime
from itertools import batched

from strathive.core.rules import SHANGHAI, LedgerError, require
from . import galaxy, migration
from .bars import normalize, number, symbol, vendor_symbol
from .daily_sources import parse_daily, sina_snapshot


def collect(b, names, session, now):
    """Each response is bounded by the existing owner. Stop on a transport failure."""
    rows, errors = {}, {}
    for batch in batched(sorted(names), 50):
        try:
            raw = galaxy.query(getattr(b, 'gateway', None), list(batch), session, session)
        except Exception as exc:
            errors['batch'] = getattr(exc, 'code', 'source_failed')
            break
        for item in raw:
            sec = symbol(item['code'])
            try:
                rows[sec] = galaxy.daily(item, names[sec], now)
            except (KeyError, ValueError, TypeError, LedgerError):
                errors[sec] = 'invalid_bar'
    return rows, errors


def daily(run, key, names, rule):
    _, session, kind = key
    b = run.backend
    old, excused = b.daily_coverage(names, session)
    needed = names - old.keys() - excused.keys()
    selected = {sec:kind for sec in needed if migration.applies(rule,sec)}
    rows, errors = collect(b,selected,session,run.now)
    # Galaxy day K has no exchange pre-close. BaoStock's date-wide endpoint
    # supplies this field, suspension evidence and missing bars only.
    raw, backup, suspended, invalid = None, {}, set(), set()
    if needed:
        try:
            raw = run._bao(kind,session)
            backup, suspended, invalid = parse_daily(raw,session,kind,run.now)
        except Exception as exc:
            if not rows:
                raise
            errors['reference'] = getattr(exc,'code','source_failed')
    for sec,row in rows.items():
        row['data_version'] = f"route-{rule['revision']}"
        price = backup.get(sec,{}).get('pre_close')
        if price:
            try:
                if number(price)>0:
                    row['pre_close'] = str(price)
            except LedgerError:
                pass
    fallback = {s:backup[s] for s in (needed & backup.keys()) - rows.keys()}
    report = dict(selected='galaxy', requested=len(selected), received=len(rows),
                  fallback=len(fallback), errors=errors, retained=len(names)-len(needed))
    return run.reconcile(key,names,{**fallback,**rows},suspended - rows.keys(),invalid - rows.keys(),raw,
                         preserve_existing=True,trial=(rule,report))


def snapshot(b, names, session, now):
    rules = {kind:migration.primary(b.root,'daily',kind,session) for kind in migration.KINDS}
    selected = {s:k for s,k in names.items() if migration.applies(rules.get(k),s)}
    rows, errors = collect(b,selected,session,now)
    close = datetime.fromisoformat(session+'T15:00:00').replace(tzinfo=SHANGHAI)
    result = {s:dict(normalize(row,'1d',None), as_of=close.isoformat(), quote_stage='closed')
              for s,row in rows.items()}
    missing = {s:k for s,k in names.items() if s not in result}
    if missing:
        try:
            result.update(sina_snapshot(missing,session,b.native,now))
        except Exception:
            if not result:
                raise
            errors['snapshot'] = 'fallback_unavailable'
    return result, errors


def steps(b, codes, session):
    """SDK builds a market-wide HDF even for short lists. Project one date once."""
    from strathive.sources.gateway import rpc
    if not codes:
        return {}, None
    try:
        require(b.gateway,'共享会话不可用。','source_unavailable')
        args = dict(codes=[vendor_symbol(s) for s in sorted(codes)], start=session, end=session)
        response = rpc(*b.gateway,'factor_market',110,args)
        require(not getattr(response,'errors',None),'银河因子查询异常。','source_failed')
        values = {}
        for row in response:
            sec = symbol(row['code'])
            require(row['session']==session and sec in codes and sec not in values,
                    '银河因子响应日期、代码或唯一性异常。','invalid_history_data')
            try:
                value = number(row['step'])
                if value>0:
                    values[sec] = value
            except LedgerError:
                pass
        return values, None
    except Exception as exc:
        return {}, getattr(exc,'code','source_failed')
