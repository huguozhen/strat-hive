"""Incremental routes and legacy fallback, without any upstream login."""
import csv
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from strathive.core.rules import LedgerError
from strathive.data.history import galaxy, migration as m, daily
from strathive.data.history.daily_sources import parse_daily
from test_history_daily import Backend, NOW, DATES, STOCK, ETF, fixture_row

START = DATES[0]
EARLY = NOW - timedelta(days=12)


def test_legacy_shadow_promotion_and_rollback(tmp_path,monkeypatch):
    b = Backend(tmp_path)
    b.gateway = ('test','test')
    calls = []
    monkeypatch.setattr(daily,'baostock',lambda kind,d:[fixture_row(d,kind,preclose='10')])
    def get(route,codes,start,end):
        calls.append((codes,start))
        return [dict(fixture_row(start,'stock'),code='000001.SZ',session=start,amount='1007.45')]
    monkeypatch.setattr(galaxy,'query',get)
    assert m.status(tmp_path)['revision']==0
    m.change(b,EARLY,'daily','stock','shadow',START,0,[STOCK])
    with pytest.raises(LedgerError,match='路由已变化'):
        m.change(b,EARLY,'daily','stock','legacy',START,0)
    daily.Daily(b,NOW).check((START,START,'stock'))
    assert b.rows[STOCK,START]['source']=='baostock_daily'
    with pytest.raises(LedgerError,match='人工'):
        m.change(b,EARLY,'daily','stock','galaxy',DATES[1],1,[STOCK])
    m.change(b,EARLY,'daily','stock','galaxy',DATES[1],1,[STOCK],True)
    result=daily.Daily(b,NOW).check((DATES[1],DATES[1],'stock'))
    assert result['state']=='complete' and b.rows[STOCK,DATES[1]]['source']=='galaxy'
    assert b.rows[STOCK,DATES[1]]['pre_close']=='10'
    daily.Daily(b,NOW).check((DATES[1],START,'stock'))
    daily.Daily(b,NOW).check((DATES[1],DATES[1],'etf'))
    assert b.rows[ETF,DATES[1]]['source']=='baostock_daily'
    m.change(b,EARLY,'daily','stock','legacy',DATES[2],2)
    daily.Daily(b,NOW).check((DATES[2],DATES[2],'stock'))
    assert b.rows[STOCK,DATES[2]]['source']=='baostock_daily'
    assert b.rows[STOCK,DATES[1]]['source']=='galaxy' and len(calls)==2


@pytest.mark.parametrize('problem',['absent','provider_failure','price','quantity','precision'])
def test_invalid_candidates_never_published(tmp_path,monkeypatch,problem):
    b=Backend(tmp_path)
    b.gateway=('test','test')
    rule=dict(revision=1,dataset='daily',kind='stock',mode='shadow',start=START,end='9999',securities=[STOCK])
    m.save(tmp_path/'migration'/'routes.json',dict(revision=1,history=[rule]))
    bars=parse_daily([fixture_row(START,'stock')],START,'stock',NOW)[0]
    def query(*a):
        if problem=='absent':
            return []
        if problem=='provider_failure':
            raise LedgerError('source_busy','test')
        changes={'price':{'close':'10.13'},'quantity':{'volume':'101'},'precision':{'amount':'1007.624'}}
        return [dict(fixture_row(START,'stock'),code='000001.SZ',session=START,**changes[problem])]
    monkeypatch.setattr(galaxy,'query',query)
    result,(_,receipt)=m.compare_daily(b,(START,START,'stock'),bars,NOW)
    assert result is bars and receipt['state']=='held'


def test_factor_event_replay_and_quarantine():
    fixture=Path(__file__).parents[1]/'docs/F001-data-service/星耀数智数据质量/events.csv'
    events,isolated,legacy_missed=0,[],0
    with fixture.open(encoding='utf-8-sig') as f:
        for row in csv.DictReader(f):
            sec=galaxy.symbol(row['代码'])
            item=m.factor_event(sec,row['日期'],row['前收盘'],row['当日昨收'],row['银河单次因子'],'2')
            if item['state']=='held':
                isolated.append((sec,row['日期']))
                assert item['candidate'] is None
            else:
                assert item['event']
                events+=1
                assert Decimal(item['candidate'])==Decimal(row['银河单次因子'])*2
                legacy_missed+=int(row['类别']=='ETF' and Decimal(row['新浪倍率'])==1)
    assert events==36 and legacy_missed==9
    assert isolated==[('SH.513100','2026-11-09'),('SH.513100','2026-11-19')]


def test_factors_share_a_single_call_and_fail_closed(tmp_path,monkeypatch):
    from strathive.sources import gateway
    b=Backend(tmp_path)
    b.gateway=('owner','fingerprint')
    for rev,(kind,sec) in enumerate([('stock',STOCK),('etf',ETF)]):
        m.change(b,EARLY,'factor',kind,'shadow',START,rev,[sec])
    calls=[]
    def busy(*args):
        calls.append(args)
        raise LedgerError('source_busy','busy')
    monkeypatch.setattr(gateway,'rpc',busy)
    receipts=m.observe_factors(b,START,'unused')
    assert len(receipts)==2 and all(r['issues']=={'batch':'source_busy'} for r in receipts)
    assert len(calls)==1 and len(calls[0][-1]['codes'])==2
    assert m.observe_factors(b,START,'unused')==[] and not b.publications


def test_factor_projection_is_temporary(tmp_path, monkeypatch):
    import sys
    from types import SimpleNamespace
    from strathive.sources.galaxy_session import Session, galaxy as sdk
    monkeypatch.setattr(sys,'prefix',str(tmp_path))
    req=dict(op='factor_steps',codes=['000001.SZ'],session=START)
    class Table(dict):
        index=['2000-01-01',START]
    caches=[]
    def factors(codes, *, is_local,local_path):
        caches.append(Path(local_path))
        assert not is_local and caches[-1].is_dir()
        return Table({codes[0]:SimpleNamespace(iloc=[123,1.0])})
    child=Session(SimpleNamespace(BaseData=lambda:SimpleNamespace(get_adj_factor=factors)),None)
    with pytest.raises(sdk.SourceError) as exc:
        child.answer(req)
    assert exc.value.code=='factor_support_missing'
    modules=tmp_path/'strathive-factor-support-v1'
    modules.mkdir()
    assert child.answer(req)==[dict(code='000001.SZ',session=START,step=1.0)]
    assert not caches[0].exists() and str(modules) not in sys.path


def direct(b):
    b.gateway=('test','test')
    return m.change(b,EARLY,'all','all','galaxy',DATES[1],0,approved=True)


def test_direct_all_no_observation_or_price_gate(tmp_path,monkeypatch):
    b=Backend(tmp_path)
    result=direct(b)
    assert result['revision']==6 and len(result['routes'])==6
    assert m.sources(tmp_path,START)['daily_bars']=='baostock_daily'
    assert set(m.sources(tmp_path,DATES[1]).values())=={'galaxy'}
    assert m.applies(m.primary(tmp_path,'minute','etf',DATES[1]),ETF)
    assert m.status(tmp_path)['minimum_sessions']==0
    calls=[]
    def request(route,codes,start,end):
        calls.append('galaxy')
        return [dict(fixture_row(start,'stock'),code='000001.SZ',session=start,close='10.59')]
    monkeypatch.setattr(galaxy,'query',request)
    monkeypatch.setattr(daily,'baostock',lambda k,d:calls.append('bao') or [fixture_row(d,k,preclose='9.91')])
    d=DATES[1]
    job=daily.Daily(b,NOW)
    receipt=job.check((d,d,'stock'))
    assert receipt['state']=='complete' and receipt['migration']['published']==[STOCK]
    assert calls==['galaxy','bao'] and b.rows[STOCK,d]['close']=='10.59'
    assert b.rows[STOCK,d]['pre_close']=='9.91'
    assert job.check((DATES[2],d,'stock'))['state']=='complete'
    assert len(calls)==2
    m.change(b,EARLY,'all','all','legacy',DATES[2],6)
    assert not m.primary(tmp_path,'daily','stock',DATES[2])
    assert m.primary(tmp_path,'daily','stock',d)


@pytest.mark.parametrize('failed',['galaxy','bao','invalid'])
def test_direct_backup_is_optional_and_per_symbol(tmp_path,monkeypatch,failed):
    b=Backend(tmp_path)
    direct(b)
    def outage(*args):
        raise LedgerError('source_unavailable','test')
    d=DATES[1]
    monkeypatch.setattr(galaxy,'query',outage if failed=='galaxy' else lambda *args:[
        dict(fixture_row(d,'etf'),code='510300.SH',session=d,high='1' if failed=='invalid' else '11')])
    monkeypatch.setattr(daily,'baostock',outage if failed=='bao' else lambda *args:[fixture_row(d,'etf')])
    assert daily.Daily(b,NOW).check((d,d,'etf'))['state']=='complete'
    assert b.rows[ETF,d]['source']==('galaxy' if failed=='bao' else 'baostock_daily')


def test_factor_primary_anchor_and_fallback(tmp_path,monkeypatch):
    from strathive.sources import gateway
    b=Backend(tmp_path)
    direct(b)
    d=DATES[1]
    for sec in (STOCK,ETF):
        b.rows[sec,START]={'close':'12'}
        b.rows[sec,d]={'pre_close':'10'}
        b.factor_rows[sec,START]={'factor':'2','source':'sina'}
    calls=[]
    def response(*args):
        calls.append(args[2])
        return [dict(code='510300.SH',session=d,step='1.01')]
    monkeypatch.setattr(gateway,'rpc',response)
    monkeypatch.setattr(daily,'baostock',lambda *a:pytest.fail('legacy events requested'))
    job=daily.Daily(b,NOW)
    result,used=job.factor_day(d,0,{},float('inf'))
    assert result['complete'] and not used and calls==['factor_market']
    assert b.factor_rows[ETF,d]['factor']=='2.02' and b.factor_rows[ETF,d]['source']=='galaxy'
    assert b.factor_rows[STOCK,d]['factor']=='2.4' and b.factor_rows[STOCK,d]['source']=='reference_ratio'


def test_snapshot_primary_does_not_fetch_sina(tmp_path,monkeypatch):
    from strathive.data.service import Data
    b=Backend(tmp_path)
    direct(b)
    monkeypatch.setattr(galaxy,'query',lambda *args:[
        dict(fixture_row(DATES[-1],'stock'),code=code,session=DATES[-1]) for code in ['000001.SZ','510300.SH']])
    result=daily.Daily(b,NOW).snapshot()
    assert result['complete'] and result['source']=='galaxy'
    data=Data(config={'providers':{},'history':{'root':str(tmp_path)}},providers={},clock=lambda:NOW)
    assert data._close_snapshot({STOCK},NOW)[STOCK].provider=='galaxy'


def test_gap_fill_uses_galaxy_only_for_missing_rows(tmp_path,monkeypatch):
    b=Backend(tmp_path)
    direct(b)
    d=DATES[1]
    calls=[]
    def query(route,codes,start,end):
        calls.append(codes)
        return [dict(fixture_row(d,'stock'),code='000001.SZ',session=d)]
    monkeypatch.setattr(galaxy,'query',query)
    monkeypatch.setattr(b,'repair_daily',lambda names,date:calls.append(names) or {})
    bars=daily.Daily(b,NOW).repair_bars([STOCK,ETF],d,{ETF:{'source':'manual'}})
    assert calls==[[STOCK],[ETF]] and bars[STOCK]['source']=='galaxy'
