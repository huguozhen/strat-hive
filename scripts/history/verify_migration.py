"""Small, offline, pinned DuckLake check of overlapping extension and the cutover seam."""
from datetime import datetime, timezone, timedelta, date
from tempfile import TemporaryDirectory
from unittest.mock import patch

from strathive.data.history import galaxy, repair, extension, migration
from strathive.data.history.worker import Backend
from strathive.data.history.bars import minute_ends
from strathive.core.rules import LedgerError

DAYS = ['2026-11-23','2026-11-24','2026-11-25']
SEC = 'SH.600519'
NOW = datetime(2026,11,26,tzinfo=timezone.utc)


class Fixture(Backend):
    def sessions(self,start,end):
        return [d for d in DAYS if start<=d<=end]


def main():
    with TemporaryDirectory() as root:
        b = Fixture(dict(root=root,threads=2,memory_limit='1GB',fetch_workers=1,
                         warn_gb=0,pause_gb=0,minute_symbols=[]),create=True)
        b.gateway = ('fixture','key')
        b.put('instruments',b.pl.DataFrame([dict(symbol='600519.SH',asset_type='stock',exchange='SH',
              list_date=date(2001,8,27),name='sample',source='fixture',data_version='v1',fetched_at=NOW)]))
        calls = []
        def query(route,codes,start,end,period='1d'):
            assert codes==[SEC] and start==end
            calls.append((start,period))
            row=dict(code='600519.SH',session=start,open=2,high=2,low=2,close=2,volume=240,amount=480)
            if period=='1d':
                return [dict(row,kline_time=start+'T00:00:00')]
            n=int(period[:-1])
            return [dict(row,kline_time=(datetime.fromisoformat(e)-timedelta(minutes=n)).isoformat(),
                         volume=n,amount=2*n) for e in list(minute_ends(start))[n-1::n]]
        old=galaxy.daily(query(b.gateway,[SEC],DAYS[2],DAYS[2])[0],'stock',NOW)
        b.put('daily_bars',b.pl.DataFrame([dict(old,source='manual:test',pre_close='2')]))
        calls.clear()
        with patch.object(galaxy,'query',query):
            def plan(period):
                return extension.preview(b,NOW,[SEC],period,DAYS[0],DAYS[2])
            preview=plan('1d')
            assert not calls and preview['targets']==2 and preview['retained']['stored']==1
            first=repair.apply(b,b.gateway,preview['plan'],maximum=1,expected_processed=0)
            assert first['remaining']==1 and first['written']==1
            try:
                repair.apply(b,b.gateway,preview['plan'],maximum=1,expected_processed=0)
            except LedgerError as exc:
                assert exc.code=='revision_conflict'
            else:
                raise AssertionError('stale cursor')
            assert repair.apply(b,b.gateway,preview['plan'],expected_processed=1)['remaining']==0
            assert plan('1d')['targets']==0 and calls==[(d,'1d') for d in DAYS[:2]]
            result=b.query(dict(symbols=[SEC],start=DAYS[0],end=DAYS[2]))
            assert result['complete'] and [r['source'] for r in result['rows']]==['galaxy','galaxy','manual:test']
            assert len(result['coverage'][SEC]['source_segments'])==2
            preview=plan('1m')
            item=repair.apply(b,b.gateway,preview['plan'],maximum=1,expected_processed=0)
            assert item['written']==240 and not b.config['minute_symbols'] and plan('1m')['targets']==2
            from strathive.data.history.minutes import supplement
            b.config['minute_symbols']=[SEC]
            b.daily_universe=lambda session:{SEC:'stock'}
            before=NOW-timedelta(days=6)
            migration.change(b,before,'minute','stock','shadow',DAYS[1],0,[SEC])
            task=dict(symbol=SEC,start=DAYS[1],end=DAYS[1])
            assert supplement(b,task,b.pl.DataFrame()).height==240  # previous gap-only path
            assert migration.status(b.root)['routes'][0]['observations'][0]['state']=='matched'
            migration.change(b,before,'all','all','galaxy',DAYS[2],1,approved=True)
            backup=[]
            frame=supplement(b,dict(task,start=DAYS[2],end=DAYS[2]),b.pl.DataFrame(),
                             load_tdx=lambda:backup.append(True))
            assert frame.height==240 and not backup and set(frame['source'])=={'galaxy'}
            with patch.object(galaxy,'query',return_value=[]):
                other=supplement(b,dict(task,start=DAYS[2],end=DAYS[2]),b.pl.DataFrame(),
                                 load_tdx=lambda:frame.with_columns(b.pl.lit('tdx_protocol').alias('source')))
                assert other.height==240 and set(other['source'])=={'tdx_protocol'}
            print('Overlap, idempotency, pause/resume, manual protection, minute trial and whole-day selection passed.')


if __name__=='__main__':
    main()
