"""TGW's observed empty-data response differs from its explicit permission code."""
from datetime import datetime
import io
import json
import sys
from types import SimpleNamespace as NS

from strathive.data.intraday.galaxy import GalaxyIntraday
from strathive.data.intraday.service import Intraday
from strathive.data.intraday.watch import readiness
from strathive.sources.galaxy_native import NativeStatus
from strathive.sources.galaxy_session import Session
from strathive.core.rules import LedgerError
from strathive.data.models import Price, SourceRows
from strathive.data.service import Data
from strathive.remote.market import Market, MarketTools
from strathive.data.intraday.watch import WatchRegistry
import pytest


DENIED = {'symbol': 'SZ.300750', 'kind': 'snapshot', 'source': 'galaxy',
          'code': 'market_permission_denied', 'vendor_code': -95, 'message': '银河账号无该证券的数据权限。'}


def native(error=-95):
    def query(request, query_spi=None):
        query_spi(None, error)
        return True, None
    return NS(ErrorCode=NS(kSuccess=0, kPermissionError=-95, kDataEmpty=-76, kDbAndCodeTableNoCode=-87),
              MarketType=NS(kSSE=101, kSZSE=102), SubscribeDataType=NS(k1MinKline=1),
              QuerySnapshot=query, QueryKline=query, Subscribe=lambda *a, **kw: error)


def test_child_preserves_per_security_native_permission_error():
    tgw = native()
    status = NativeStatus(tgw)
    class Market:
        def query_snapshot(self, codes, **kwargs):
            completed = []
            tgw.QuerySnapshot(NS(market_type=102, security_code='300750'),
                              lambda data, error: completed.append(error))
            assert completed == [-76]  # no pointless SDK retries / leaked SDK lock
            return {'300750.SZ': None}
    ad = NS(BaseData=lambda: NS(get_calendar=lambda: [20261214]), MarketData=lambda days: Market())
    out = io.StringIO()
    child = Session(ad, out)
    child.native = status
    child.serve([json.dumps(dict(id=1, op='query_snapshot', codes=['300750.SZ'], date=20261214,
                                begin_time=100000000, end_time=100100000))])
    reply = json.loads(out.getvalue())
    assert reply['data'] == []
    assert reply['errors'] == [DENIED]


def test_watch_status_shows_subscription_denial_instead_of_waiting_forever():
    now = datetime.fromisoformat('2026-12-14T10:00:05+08:00')
    adapter = GalaxyIntraday({})
    intraday = Intraday([adapter], clock_source=lambda: now)
    adapter.sink = intraday
    adapter._pushed('source_error', DENIED, now.isoformat())
    watch = dict(watch_id='test', revision=1, expires_at='2026-12-14T15:00:00+08:00', strategy_id=None,
                 updated_at='2026-12-14T10:00:00+08:00', items=[{'symbol': 'SZ.300750', 'kinds': ['snapshot']}])
    result = readiness(intraday, watch, now)['items'][0]['snapshot']
    assert result['state'] == 'permission_denied'
    assert result['errors'] == [DENIED]


def test_empty_data_is_not_permission_denial():
    tgw = native(-76)
    status = NativeStatus(tgw)
    completed = []
    tgw.QuerySnapshot(NS(market_type=102, security_code='999999'), lambda data, error: completed.append(error))
    assert completed == [-76]
    assert status.take() == []


def test_mixed_subscription_isolates_denied_security_and_keeps_allowed_one():
    tgw = native()
    seen = []
    def subscribe(item):
        seen.append(item)
        return -95 if isinstance(item, list) or item.security_code == '300750' else 0
    tgw.Subscribe = subscribe
    failures = []
    NativeStatus(tgw, on_subscription=lambda issue: failures.append(issue) if issue.get('code') else None)
    good = NS(market=101, security_code='600519', flag=0)
    denied = NS(market=102, security_code='300750', flag=0)
    tgw.Subscribe([good, denied])
    assert seen == [[good, denied], good, denied]
    assert failures == [DENIED]


def test_registration_rejects_known_native_denial_before_persisting(tmp_path):
    adapter = GalaxyIntraday({})
    intraday = Intraday([adapter])
    adapter._pushed('source_error', DENIED, '')
    market = Market(NS(), intraday, watches=WatchRegistry(tmp_path / 'watches.db'))
    market.lookup = lambda query: {'symbol': query}
    tools = MarketTools()
    tools.market = market
    tools.principal = NS(name='test')
    with pytest.raises(LedgerError) as caught:
        tools.market_watch_set('w', [{'security': 'SZ.300750', 'kinds': ['snapshot']}], 'request')
    assert caught.value.code == 'market_permission_denied'
    assert market.watches.watches('test', datetime.now().astimezone()) == []


def test_reference_quotes_attribute_denial_to_missing_item_only(tmp_path):
    now = datetime.fromisoformat('2026-12-14T10:00:05+08:00')
    good = Price('SH.600519', '10', 'last', 'galaxy', now.isoformat(), '2026-12-14', now.isoformat())
    provider = NS(quotes=lambda symbols: SourceRows([good.to_dict()], [DENIED]))
    data = Data(config={'providers': {}, 'selection': {'quote': ['galaxy']}},
                providers={'galaxy': provider}, clock=lambda: now)
    result = data.quotes(['SH.600519', 'SZ.300750'])
    assert result['prices']['SH.600519']['freshness'] == 'current'
    assert result['prices']['SH.600519']['errors'] == {}
    assert result['missing'] == ['SZ.300750']
    assert result['errors_by_symbol'] == {'SZ.300750': [DENIED]}


def test_permission_survives_child_protocol_and_mixed_snapshot_batch(tmp_path):
    from test_galaxy_intraday import SNAPSHOT
    script = tmp_path / 'child.py'
    script.write_text('DENIED = ' + repr(DENIED) + '\nSNAPSHOT = ' + repr(SNAPSHOT) + '\n' + '''
import json,sys
setup=json.loads(sys.stdin.readline())
print(json.dumps({'type':'ready'}),flush=True)
for line in sys.stdin:
    request=json.loads(line)
    denied='300750.SZ' in request['codes']
    rows=[{**SNAPSHOT,'code':c,'trade_time':'2026-12-14T10:00:02'}
          for c in request['codes'] if c != '300750.SZ']
    print(json.dumps({'type':'reply','id':request['id'],'data':rows,
                      'errors':[DENIED] if denied else []}),flush=True)
''')
    now = datetime.fromisoformat('2026-12-14T10:00:05+08:00')
    adapter = GalaxyIntraday({}, command=[sys.executable, str(script)], clock_source=lambda: now,
                             sessions=lambda: ['2026-12-14'])
    intraday = Intraday([adapter], clock_source=lambda: now, sessions=lambda: ['2026-12-14'])
    try:
        result = intraday.snapshot(['SH.600519', 'SZ.300750'])['results']
        assert result[0]['availability'] == 'current'
        assert result[0]['errors'] == []
        assert result[1]['errors'] == [DENIED]
    finally:
        adapter.close()


def test_subscribe_success_clears_previous_permission_failure():
    adapter = GalaxyIntraday({})
    adapter._pushed('source_error', DENIED, '')
    assert adapter.errors_for('SZ.300750', 'snapshot')
    adapter._pushed('source_error', {'symbol': 'SZ.300750', 'kind': 'snapshot', 'code': None}, '')
    assert adapter.errors_for('SZ.300750', 'snapshot') == []


def test_generic_failure_is_not_relabelled_as_permission():
    tgw = native(-100)  # observed from the unsupported L2 subscription
    failures = []
    NativeStatus(tgw, on_subscription=failures.append)
    tgw.Subscribe(NS(market=101, security_code='600519', flag=0))
    assert failures[0]['code'] == 'source_failed'
    assert failures[0]['vendor_code'] == -100


def test_immediate_native_failure_completes_facade_waiter_and_keeps_vendor_code():
    tgw = native()
    tgw.QuerySnapshot = lambda *a, **kw: (False, -100)
    status = NativeStatus(tgw)
    completed = []
    result = tgw.QuerySnapshot(NS(market_type=102, security_code='300750'),
                               lambda data, error: completed.append(error))
    assert result == (True, None) and completed == [-76]
    assert status.take()[0]['code'] == 'source_failed'
    assert status.take()[0]['vendor_code'] == -100


def test_watch_retry_returns_original_receipt_after_permission_changes(tmp_path):
    watches = WatchRegistry(tmp_path / 'watches.db')
    now = datetime.fromisoformat('2026-12-14T10:00:00+08:00')
    items = [{'symbol': 'SZ.300750', 'kinds': ['snapshot']}]
    first = watches.set('test', 'w', items, request_id='r', now=now)
    def denied(items):
        raise LedgerError('market_permission_denied', 'SDK -95')
    assert watches.set('test', 'w', items, request_id='r', now=now, validate=denied) == first
    with pytest.raises(LedgerError, match='SDK -95'):
        watches.set('test', 'w', items, request_id='new', now=now,
                    expected_revision=first['revision'], validate=denied)


def test_subscription_denial_does_not_decay_back_into_pending(monkeypatch):
    from strathive.data.intraday import galaxy
    monkeypatch.setattr(galaxy.time, 'monotonic', lambda: 0)
    adapter = GalaxyIntraday({})
    adapter._pushed('source_error', DENIED, '')
    monkeypatch.setattr(galaxy.time, 'monotonic', lambda: 10000)
    assert adapter.errors_for('SZ.300750', 'snapshot') == [DENIED]


def test_query_error_is_not_evidence_of_subscription_permission(tmp_path):
    now = datetime.fromisoformat('2026-12-14T10:00:00+08:00')
    adapter = GalaxyIntraday({}, clock_source=lambda: now, sessions=lambda: ['2026-12-14'])
    adapter.session = NS(request=lambda *a, **kw: SourceRows([], [DENIED]))
    assert adapter.query_snapshot(['SZ.300750']).errors == [DENIED]
    market = Market(NS(), Intraday([adapter], clock_source=lambda: now),
                    watches=WatchRegistry(tmp_path / 'watches.db'))
    market.lookup = lambda query: {'symbol': query}
    tools = MarketTools()
    tools.market, tools.principal = market, NS(name='test')
    result = tools.market_watch_set('w', [{'security': 'SZ.300750', 'kinds': ['snapshot']}], 'r',
                                    expires_at='2026-12-14T15:00:00+08:00')
    assert result['state'] == 'pending_first_frame'


@pytest.mark.parametrize('query_errors', [[], [DENIED]])
def test_query_result_never_clears_or_expires_subscription_denial(monkeypatch, query_errors):
    from test_galaxy_intraday import SNAPSHOT
    from strathive.data.intraday import galaxy
    monkeypatch.setattr(galaxy.time, 'monotonic', lambda: 0)
    now = datetime.fromisoformat('2026-12-14T10:00:05+08:00')
    adapter = GalaxyIntraday({}, clock_source=lambda: now, sessions=lambda: ['2026-12-14'])
    adapter._pushed('source_error', DENIED, '')
    rows = [{**SNAPSHOT, 'code': '300750.SZ', 'trade_time': '2026-12-14T10:00:02'}] if not query_errors else []
    adapter.session = NS(request=lambda *a, **kw: SourceRows(rows, query_errors))
    adapter.query_snapshot(['SZ.300750'])
    monkeypatch.setattr(galaxy.time, 'monotonic', lambda: 301)
    assert adapter.errors_for('SZ.300750', 'snapshot') == [DENIED]


def test_close_price_native_error_is_labelled_close_instead_of_minute():
    tgw = native()
    status = NativeStatus(tgw)
    class Market:
        def query_kline(self, codes, **kwargs):
            tgw.QueryKline(NS(market_type=102, security_code='300750'), lambda data, error: None)
            return {'300750.SZ': None}
    ad = NS(BaseData=lambda: NS(get_calendar=lambda: [20261214]), MarketData=lambda days: Market(),
            constant=NS(Period=NS(day=NS(value=10000))))
    out = io.StringIO()
    child = Session(ad, out)
    child.native = status
    child.serve([json.dumps(dict(id=1, op='close', symbols=['SZ.300750'], session_date='2026-12-11'))])
    reply = json.loads(out.getvalue())
    assert reply['errors'][0]['kind'] == 'close'
