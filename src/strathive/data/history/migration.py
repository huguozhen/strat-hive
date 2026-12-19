"""Versioned incremental routes. Published history stays on its original source."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import logging
from pathlib import Path
from tempfile import NamedTemporaryFile

from strathive.core.rules import SHANGHAI, LedgerError, require
from strathive.data.indices import is_index
from . import galaxy
from .bars import day, number, symbol
from .daily import comparable, observed_values
from .sync import writer, writable

log = logging.getLogger(__name__)
DATASETS = ('daily', 'minute', 'factor')
KINDS = ('stock', 'etf')
OBSERVATIONS = 10


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with NamedTemporaryFile('w', dir=path.parent, delete=False) as stream:
        json.dump(value, stream, sort_keys=True, default=str)
    Path(stream.name).replace(path)


def policy(root):
    try:
        return json.loads((root / 'migration' / 'routes.json').read_text())
    except FileNotFoundError:
        return dict(revision=0, history=[])


def route(root, dataset, kind, date):
    try:
        entries = policy(root)['history']
    except (OSError, ValueError, KeyError):
        log.exception('unreadable migration policy, retaining legacy route')
        return None
    for item in reversed(entries):
        if (item['dataset'], item['kind']) == (dataset, kind) and item['start'] <= date:
            return item if item['mode'] != 'legacy' and date <= item['end'] else None
    return None


def folder(root, rule):
    return root / 'migration' / str(rule['revision'])


def status(root, revision=None):
    data = policy(root)
    require(revision is None or 1 <= revision <= data['revision'], '未知路由版本。')
    selected = {}
    for rule in data['history']:
        if revision is None or rule['revision'] == revision:
            selected[rule['dataset'],rule['kind']] = rule
    output = []
    for rule in selected.values():
        base = folder(root, rule)
        checks = [json.loads(p.read_text()) for p in sorted(base.glob('*.json'))[-100:]]
        output.append(dict(rule, observations=checks, total_records=len(list(base.glob('*.json')))))
    today = datetime.now(SHANGHAI).date().isoformat()
    return dict(revision=data['revision'], routes=output, minimum_sessions=0,
                indices='unchanged', factor_publication=sources(root,today)['adj_factors'],
                automatic_promotion=False)


def primary(root, dataset, kind, session):
    rule = route(root,dataset,kind,session)
    return rule if rule and rule['mode']=='galaxy' else None


def applies(rule, code):
    return bool(rule and (rule.get('scope')=='all' or code in rule['securities']))


def sources(root, session):
    result = {}
    for dataset,key,old in [('daily','daily_bars','baostock_daily'), ('factor','adj_factors','sina'),
                            ('minute','minute_bars','tdx_protocol')]:
        groups = [primary(root,dataset,kind,session) for kind in KINDS]
        full = all(r and r.get('scope')=='all' for r in groups)
        result[key] = 'galaxy' if full else 'mixed' if any(groups) else old
    result['snapshots'] = {'galaxy':'galaxy','mixed':'mixed'}.get(result['daily_bars'],'sina_snapshot')
    return result


def change(b, now, dataset, kind, mode, start, expected_revision, securities=None, approved=False):
    whole = dataset == kind == 'all'
    require((whole or (dataset in DATASETS and kind in KINDS)) and mode in ('shadow','galaxy','legacy'),
            '不支持的增量路由。')
    require(not whole or (mode!='shadow' and not securities), '全量路由不可带名单或试用。')
    require(mode!='galaxy' or approved is True, '正式启用需人工确认。')
    require(mode!='galaxy' or getattr(b,'gateway',None), '银河共享网关未配置。','source_unavailable')
    today = now.astimezone(SHANGHAI).date()
    require(day(start) >= today and (day(start) > today or now.astimezone(SHANGHAI).hour < 9 or mode=='legacy'),
            '增量边界须为尚未开盘的交易日。')
    require(b.sessions(start,start) == [start], '边界不在本地交易日历。')
    codes = sorted(set(map(symbol, securities or [])))
    if mode == 'shadow' or (codes and mode == 'galaxy'):
        require(0 < len(codes) <= (12 if dataset=='factor' else 50), '需显式指定 1 至 50 只证券，因子最多 12 只。')
        universe = b.daily_universe(start)
        require(all(not is_index(s) and universe.get(s)==kind for s in codes), '证券超出指定品种或在市范围。')
        if dataset=='minute':
            require(set(codes) <= set(b.config['minute_symbols']), '仅限登记分钟证券。')
    else:
        require(not codes, '回退按整个品种执行。')
    end = '9999-12-31'
    if mode == 'shadow':
        days = b.sessions(start,str(day(start)+timedelta(days=40)))[:OBSERVATIONS]
        end = days[-1]
    with writer(b.root):
        writable(b.root,b.config)
        data = policy(b.root)
        require(expected_revision == data['revision'], '路由已变化，请重新读取。', 'revision_conflict')
        snapshot = b.lake.snapshot()
        groups = [(d,k) for d in DATASETS for k in KINDS] if whole else [(dataset,kind)]
        changes = []
        for dataset,kind in groups:
            data['revision'] += 1
            item = dict(revision=data['revision'], dataset=dataset, kind=kind, mode=mode, start=start,
                        end=end, securities=codes, scope='list' if codes else 'all',
                        baseline=snapshot, at=now.isoformat())
            changes.append(item)
            data['history'].append(item)
        save(b.root/'migration'/'routes.json',data)
    return dict(revision=data['revision'],routes=changes) if whole else changes[0]


def record(b, rule, session, matched, issues, evidence, *, suffix='', **details):
    """The summary becomes visible only after the candidate has been archived."""
    base = folder(b.root,rule)
    key = session+suffix+'.json'
    payload = base/'candidates'/key
    save(payload,evidence)
    result = dict(session=session, matched=sorted(matched), issues=issues,
                  state='matched' if matched and not issues else 'held',
                  digest=hashlib.sha256(payload.read_bytes()).hexdigest(),
                  at=datetime.now(timezone.utc).isoformat(), **details)
    save(base/key,result)
    return result


def failure(b, rule, session, exc, suffix=''):
    code = getattr(exc,'code','candidate_unavailable')
    try:
        return record(b,rule,session,[],{'batch':code},{},suffix=suffix)
    except OSError:
        log.exception('could not archive source failure')
        return dict(session=session,state='held',issues={'batch':code})


def compare_daily(b, key, bars, now):
    observed, session, kind = key
    if observed != session:
        return bars, None
    rule = route(b.root,'daily',kind,session)
    if not rule or rule['mode']!='shadow':
        return bars, None
    try:
        codes = rule['securities']
        raw = galaxy.query(b.gateway,codes,session,session)
        candidates = {symbol(r['code']): galaxy.daily(r,kind,now) for r in raw}
        matched, issues = [], {}
        for s in codes:
            if s not in bars or s not in candidates:
                issues[s] = 'reference_missing' if s not in bars else 'candidate_missing'
            elif comparable(bars[s],candidates[s]):
                matched.append(s)
            else:
                issues[s] = 'source_conflict'
        proof = dict(galaxy=raw, baostock={s:observed_values(bars[s]) for s in codes if s in bars})
        report = record(b,rule,session,matched,issues,proof,selected='baostock_daily')
        return bars, (rule,report)
    except Exception as exc:
        return bars, (rule,failure(b,rule,session,exc))


def factor_event(sec, session, previous_close, reference, step, prior):
    """Only calculate a candidate on the existing local anchor, never stitch levels."""
    ratio = number(previous_close) / number(reference)
    actual = number(step)
    require(min(ratio,actual,number(prior))>0,'因子倍率或锚点无效。')
    delta = abs(actual/ratio-1)*10000
    isolated = sec=='SH.513100' and session in ('2026-11-09','2026-11-19')
    return dict(state='held' if isolated or delta>Decimal('0.01') else 'matched',
                reference_step=str(ratio), galaxy_step=str(actual), delta_bp=str(delta),
                event=abs(ratio-1)>Decimal('1e-8'), candidate=None if isolated or delta>Decimal('0.01')
                else str(number(prior)*actual))


def observe_factors(b, session, prior):
    from strathive.sources.gateway import rpc
    from .bars import vendor_symbol
    from itertools import batched
    rules = [route(b.root,'factor',kind,session) for kind in KINDS]
    rules = [r for r in rules if r and r['mode']=='shadow' and not (folder(b.root,r)/(session+'.json')).exists()]
    if not rules:
        return []
    results, steps = [], {}
    try:
        require(b.gateway, '共享会话不可用。','source_unavailable')
        # The vendor regenerates a wide HDF file per invocation. Combine kinds
        # within the 12-symbol limit, with a bounded budget including cold login.
        for batch in batched([vendor_symbol(s) for r in rules for s in r['securities']],12):
            response = rpc(*b.gateway,'factor_steps',90,dict(codes=list(batch),start=session,end=session))
            require(not getattr(response,'errors',None),'银河因子不可用。','source_unavailable')
            steps.update({symbol(r['code']):r['step'] for r in response if r['session']==session})
    except Exception as exc:
        return [failure(b,r,session,exc) for r in rules]
    for rule in rules:
        try:
            codes = rule['securities']
            with b.reader() as reader:
                def values(dataset):
                    return {(symbol(r['symbol']),str(r['trade_date'])):r for r in
                            reader.read(dataset,codes,prior,session).iter_rows(named=True)}
                bars, factors = values('daily_bars'), values('adj_factors')
            proof, issues, matched = {}, {}, []
            for s in codes:
                try:
                    base = factors[s,prior]['factor']
                    result = factor_event(s,session,bars[s,prior]['close'],bars[s,session]['pre_close'],steps[s],base)
                    result['local_step'] = str(number(factors[s,session]['factor'])/number(base))
                    result['anchor'] = str(base)
                    proof[s] = result
                    if result['state']=='matched':
                        matched.append(s)
                    else:
                        issues[s]='event_disagreement'
                except (KeyError, LedgerError, ArithmeticError, TypeError, ValueError):
                    issues[s]='missing_anchor_or_reference'
            results.append(record(b,rule,session,matched,issues,proof,
                                  events={s:r for s,r in proof.items() if r['event'] or r['state']=='held'}))
        except Exception as exc:
            results.append(failure(b,rule,session,exc))
    return results
