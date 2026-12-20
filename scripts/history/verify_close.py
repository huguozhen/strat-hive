"""Replay the December 17 close using archived Galaxy 1m/1d queries and public probe fixtures."""
from datetime import datetime
from decimal import Decimal
from pathlib import Path
import sys
import csv
import json

from strathive.data.intraday.galaxy import bar, ours
from strathive.data.intraday.service import Intraday
from strathive.data.intraday.settlement import reconcile


def replay(bundle, fixture):
    date = '2026-12-17'
    events = {(r['code'],r['time']):r['received_at'] for r in csv.DictReader((fixture/'live_events.csv').open())}
    close = {r['code']: r for r in csv.DictReader((fixture/'live_close.csv').open())}
    times = list(csv.DictReader((fixture/'live_visibility.csv').open()))
    now = datetime.fromisoformat(date+'T15:10:00+08:00')
    reader = Intraday([], clock_source=lambda:now, sessions=lambda:[date])
    daily = {}
    for path in bundle.glob('round2-*.json'):
        raw = json.loads(path.read_bytes())
        daily.update({r['code']:r for r in raw['days']})
        for r in raw['rows']:
            t = events.get((r['code'],r['kline_time'][11:16]),'14:55:00')
            assert reader.accept_bars([bar(r, date+'T'+t+'+08:00')]), r
    assert len(close) == len(daily) == 20
    for code, c in close.items():
        s = ours(code)
        closed = reader.cache.closed_bars(s, date)
        assert len(closed) == int(c['query_rows']), (s,len(closed))
        # The original CSV stores snapshot-minus-minute differences, not the snapshot amount.
        total = sum(Decimal(r['amount']) for r in closed.values())
        book = dict(session_date=date, phase='closed', last=c['last'], volume=int(c['volume_snapshot']),
                    amount=str(total-Decimal(c['delta_amount'])), as_of=c['source_time'], source='galaxy')
        result = reconcile(s, date, book, daily[code], closed)
        if result['state'] != 'verified':
            print(s,result['issues'],result.get('amount_difference'))
        assert result['state'] == 'verified'
        for width in (1,5,15,30,60):
            view = reader.bars([s], period=f'{width}m', start='09:30')['results'][0]['bars']
            assert len(view) == 240//width and all(b['complete'] for b in view)
            assert sum(b['volume'] for b in view) == book['volume']
            assert sum(Decimal(b['amount']) for b in view) == total
            assert Decimal(view[-1]['close']) == Decimal(c['day_close'])
        if c['asset'] == 'ETF':
            earlier = {k:v for k,v in closed.items() if v['interval_start'][11:16] != '15:00'}
            assert reconcile(s, date, book, daily[code], earlier)['state'] == 'pending'
    assert sum(int(r['query_rows']) for r in close.values()) == 4812
    assert int(times[-1]['rows']) == 4812 and sum(t['rows']=='4806' for t in times) >= 2
    print('20 codes, 4812 raw, 4800 regular, 5 periods, 6 pending before closing print')


if __name__ == '__main__':
    replay(Path(sys.argv[1]),Path(sys.argv[2]))
