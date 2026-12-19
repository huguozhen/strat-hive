"""Round two. Offline clock, replay and cross-source regressions."""
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from strathive.core.rules import LedgerError
from strathive.data.history.bars import minute_ends
from strathive.data.history.minutes import normalized
from strathive.data.intraday.collector import Collector
from strathive.data.intraday.galaxy import phase_of
from strathive.data.intraday.service import Intraday
from strathive.data.intraday.settlement import CloseBook, reconcile
from strathive.data.intraday.watch import WatchRegistry
from strathive.data.minutes import regular
from test_intraday import Clock, FRIDAY, ETF, Pusher, minute, frame


def live(clock, path=None, sources=()):
    service = Intraday(sources, clock_source=clock, sessions=lambda: [FRIDAY, '2026-12-14'])
    if path:
        service.close_book = service.cache.tape = CloseBook(path / 'settlement.db')
    return service


def test_phase_map_and_close_reference():
    t = Clock('14:59')()
    assert phase_of('SH.600000', 'U111', t) == 'closing_auction'
    assert phase_of('SZ.000001', 'C0', t) == 'closing_auction'
    assert phase_of('SH.600000', 'P010', t) == 'suspended'


def day_rows(extended=True):
    labels = [(datetime.fromisoformat(e)-timedelta(minutes=1)).strftime('%H:%M') for e in minute_ends(FRIDAY)]
    rows = [minute(ETF, FRIDAY, t, source='galaxy') for t in labels]
    if extended:
        rows.append(minute(ETF, FRIDAY, '11:30', source='galaxy'))
        rows.append(dict(minute(ETF, FRIDAY, '15:00', source='galaxy', price='4.04', received=Clock('15:06:15')()),
                         volume=0, amount='0'))
    return rows


@pytest.mark.parametrize('width', [1, 5, 15, 30, 60])
def test_combined_grid_no_double_counting_or_future_values(width):
    clock = Clock('15:10')
    svc = live(clock)
    rows = day_rows()
    assert svc.accept_bars(rows[::-1]) == len(rows)
    assert svc.accept_bars(rows) == 0
    args = dict(start='09:30', period=f'{width}m')
    result = svc.bars([ETF], **args)['results'][0]
    bars = result['bars']
    assert len(bars) == 240 // width
    assert sum(r['volume'] for r in bars) == 24100
    assert sum(Decimal(r['amount']) for r in bars) == 241 * 403
    assert bars[-1]['close'] == '4.04' and bars[-1]['received_at'][11:19] == '15:06:15'
    assert bars[120//width-1]['interval_end'][11:16] == '11:30'
    assert bars[120//width]['interval_start'][11:16] == '13:00'
    prior = svc.bars([ETF], known_at=Clock('15:03')().isoformat(), **args)['results'][0]
    assert prior['bars'][-1]['close'] == '4.03'
    raw = svc.bars([ETF], raw=True, start='09:30')['results'][0]
    assert raw['bars'][-1]['close'] == '4.03' and len(raw['outside_session_bars']) == 2


def test_incremental_cursor_preserves_old_gap_and_replays_correction(tmp_path):
    clock = Clock('15:03')
    svc = live(clock, tmp_path)
    rows = day_rows(False)
    svc.accept_bars(rows[:-1])
    first = svc.bars([ETF], start='14:58')
    item = first['results'][0]
    assert item['next_after'][11:16] == '15:00' and item['overlap_from'][11:16] == '14:59'
    clock.set('15:03:01.516')
    svc.accept_bars([dict(rows[-1], received_at=clock().isoformat())])
    args = dict(after=item['next_after'], revision=first['revision'], epoch=first['epoch'])
    filled = svc.bars([ETF], **args)
    assert len(filled['results'][0]['revisions']) == 1 and not filled['results'][0]['pending_starts']
    clock.set('15:06:15')
    svc.accept_bars(day_rows()[-1:])
    updated = svc.bars([ETF], **dict(args, revision=filled['revision']))
    assert updated['results'][0]['revisions'][0]['close'] == '4.04'
    svc.cache.flush()
    restarted = live(clock, tmp_path)
    assert restarted.bars([ETF], **args)['resync']
    replay = restarted.bars([ETF], known_at=Clock('15:03:00')().isoformat(), last=1)
    assert not replay['results'][0]['bars']
    replay = restarted.bars([ETF], known_at=Clock('15:04')().isoformat(), last=1)
    assert replay['results'][0]['bars'][0]['close'] == '4.03'


def test_close_review_needs_phase_both_boundaries_volume_amount_and_price():
    t = Clock('15:10')
    svc = live(t)
    book = dict(frame(ETF,t()), phase='closed', last='4.04', volume=24100, amount='97123')
    day = dict(session=FRIDAY, close='4.04', volume=24100, amount='97123')
    svc.accept_bars(day_rows()[:-1])
    assert 'fund_boundaries' in reconcile(ETF,FRIDAY,book,day,svc.cache.closed_bars(ETF,FRIDAY))['issues']
    svc.accept_bars(day_rows()[-1:])
    closed = svc.cache.closed_bars(ETF, FRIDAY)
    assert reconcile(ETF,FRIDAY,book,day,closed)['state'] == 'verified'
    for changes in [dict(volume=24000),dict(amount='97124'),dict(phase='continuous'),dict(last='0')]:
        assert reconcile(ETF,FRIDAY,dict(book, **changes),day,closed)['state'] == 'pending'
    assert reconcile(ETF,FRIDAY,book,dict(day, close=0),closed)['state'] == 'pending'


def test_watch_expiry_custody_restart_and_release(tmp_path):
    now = Clock('14:59:58')
    watches = WatchRegistry(tmp_path/'watch.db')
    watches.set('a','research',[dict(symbol=ETF,kinds=['1m'])],request_id='one',now=now())
    push = Pusher(now)
    svc = live(now,tmp_path,[push])
    collector = Collector(svc,watches)
    collector.tick()
    now.set('15:00:01')
    collector.tick()
    assert watches.watches('a',now()) == [] and collector.demand['1m'] == [ETF]
    now.set('15:08')
    collector.tick()
    assert not collector.demand['1m']
    now.set('15:10')
    fresh = live(now,tmp_path,[push])
    push.closing_batch = lambda d,s,m: ({ETF: dict(frame(ETF,now()), phase='closed', last='4.04',
        volume=24100,amount='97123')}, {ETF: dict(session=FRIDAY,close='4.04',volume=24100,amount='97123')},
        {ETF:day_rows()})
    Collector(fresh,watches).tick()
    status = fresh.close_book.status(ETF,FRIDAY)
    assert status['state'] == 'verified' and status['next_review'].startswith('2026-12-14T08:45')
    assert fresh.bars([ETF], last=1)['results'][0]['bars'][0]['status'] == 'verified'


def test_history_uses_the_same_start_labels_and_rejects_foreign_duplicates():
    row = dict(code='000300.SH', kline_time=FRIDAY+'T09:30:00', open=1, high=1, low=1, close=1, volume=1, amount=1)
    stamp = Clock('15:10')()
    bars = normalized([row], 'SH.000300', FRIDAY, stamp)
    assert list(bars)[0][11:16] == '09:31'
    for rows in [[row,row],[dict(row,code='000905.SH')],[dict(row,kline_time=FRIDAY+'T11:30:00')]]:
        with pytest.raises(LedgerError):
            normalized(rows,'SH.000300',FRIDAY,stamp)


def test_galaxy_history_retries_fund_boundary_until_extra_arrives():
    row = dict(code='159915.SZ', kline_time=FRIDAY+'T14:59:00', open=1, high=1, low=1, close=1, volume=1, amount=1)
    stamp = Clock('15:10')()
    assert not normalized([row], 'SZ.159915', FRIDAY, stamp)
    bars = normalized([row,dict(row,kline_time=FRIDAY+'T15:00:00')], 'SZ.159915', FRIDAY, stamp)
    assert list(bars.values())[0]['volume'] == 2


def test_cold_replay_does_not_query_calendar_or_source():
    clock = Clock('15:10')
    service = Intraday(clock_source=clock, sessions=lambda: pytest.fail('calendar request during replay'))
    result = service.bars([ETF], known_at=clock().isoformat(), last=1)
    assert not result['calendar_verified'] and not result['results'][0]['bars']


def test_post_close_audit_survives_restart_and_does_not_renew_user_watch(tmp_path):
    now = Clock('14:59')
    svc = live(now, tmp_path)
    book = svc.close_book
    book.freeze(FRIDAY, {'snapshot':[ETF], '1m':[]})
    now.set('15:10')
    book.tick(svc, now())
    item = book.report(FRIDAY, [ETF])['items'][0]
    assert item['latest']['state'] == 'pending' and item['next_review'][11:16] == '15:15'
    now.set('15:15')
    push = Pusher(now)
    push.closing_batch = lambda d,s,m: ({ETF: dict(frame(ETF,now()), phase='closed', last='4.04',
        volume=24100,amount='97123')}, {ETF: dict(session=FRIDAY,close='4.04',volume=24100,amount='97123')}, {})
    fresh = live(now,tmp_path,[push])
    fresh.close_book.tick(fresh, now())
    items = fresh.close_book.report(FRIDAY, [ETF, 'SH.600519'])['items']
    assert [r['state'] for r in items[0]['decisions']] == ['pending','verified']
    assert items[1]['latest'] is None and items[1]['decisions'] == []
