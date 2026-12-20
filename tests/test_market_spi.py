import json
from datetime import timedelta

import httpx
import pytest

from strathive.core.instructions import decision_evidence
from strathive.core.rules import LedgerError
from strathive.market_spi import Loopback
from strathive.remote.access import Principal
from strathive.remote.business import Business
from strathive.remote.data_proxy import Proxy, resign
from test_market import NOW, Provider, service, make_ledger


def client(send):
    spi = Loopback(18766, 'test', transport=httpx.MockTransport(send))
    spi.clock = lambda: NOW
    return spi


def test_loopback_matches_offline_provider(tmp_path):
    source = Provider()
    local = service(tmp_path, {'fake':source})
    calls = []
    def send(request):
        assert request.headers['authorization'] == 'Bearer test'
        name = request.url.path.split('/')[-1]
        calls.append(name)
        result = getattr(local, name)(**json.loads(request.content))
        return httpx.Response(200, json={'version':1,'result':result})
    spi = client(send)
    assert spi.capabilities() == local.capabilities()
    assert spi.boundary_date('2026-11-19T08:00:00+08:00') == '2026-11-03'
    with pytest.raises(LedgerError):
        spi.boundary_date(NOW.isoformat())
    symbols = ['SH.600519','SZ.159915']
    assert not spi.quotes(symbols)['missing'] and calls.count('quotes') == 1
    assert spi.quotes(symbols, offline=True) == local.quotes(symbols, offline=True)
    assert source.calls == 1
    for age in [-1,0,300,301]:
        at = (NOW+timedelta(seconds=age)).isoformat()
        assert len(spi.recent_prices(symbols, at)['prices']) == (2 if 0 <= age <= 300 else 0)
    assert spi.close_prices(symbols,'2026-11-03') == local.close_prices(symbols,'2026-11-03')


@pytest.mark.parametrize('mutation', [dict(price='0'),dict(adjustment='post'),dict(currency='USD'),
                                      dict(session_date='2026-11-18'),dict(symbol='SH.600519'),dict(kind='last')])
def test_bad_close_is_partial(mutation):
    prices = {row['symbol']: row for row in Provider().close_prices(['SZ.159915','SH.600519'],'2026-11-19')}
    prices['SZ.159915'].update(mutation)
    spi = client(lambda _: httpx.Response(200,json={'version':1,'result':{'prices':prices}}))
    result = spi.close_prices(prices, '2026-11-19')
    assert result['missing'] == ['SZ.159915'] and list(result['prices']) == ['SH.600519']


def test_outage_and_cursor(tmp_path):
    def fail(request):
        raise httpx.ConnectError('no data')
    spi = client(fail)
    assert spi.quotes(['SH.600519'])['missing'] == ['SH.600519']
    assert not spi.references()
    app, _ = make_ledger(tmp_path)
    app.data = spi
    assert app.accounts() is not None
    assert app.boundary_quote(NOW.isoformat(), ['SZ.159915'])['prices'] == {}
    actor = Principal('a',frozenset({'market_read'}))
    api = Business(app,actor,b'key',Proxy(spi))
    cursor = api._seal_cursor({'snapshot':2})
    assert resign(resign(cursor,b'key',b'private'),b'private',b'key') == cursor
    with pytest.raises(LedgerError):
        api.call('market_watch_set',{})
    with pytest.raises(LedgerError):
        api.call('account_query',{})


def test_evidence_timestamp_and_digest():
    row = dict(source='galaxy',key='cash',version='1',value='10',available_at=NOW.isoformat())
    original = {'data_v1':[row]}
    assert len(decision_evidence(original,NOW.isoformat())['data_v1_sha256']) == 64
    with pytest.raises(LedgerError):
        decision_evidence(original,(NOW-timedelta(seconds=1)).isoformat())


def test_instruction_inputs_survive_loss_of_data(tmp_path):
    from test_instruction_events import TERMS
    from test_strategy_management import setup_strategy
    app, _ = make_ledger(tmp_path)
    clock, _, strategy = setup_strategy(app)
    row = dict(source='galaxy', key='research:1', version='sample', value='8', available_at=clock.at)
    submitted = app.submit_instruction(strategy, '159915', 'buy', {**TERMS, 'valid_from': clock.at},
                                       evidence={'data_v1': [row]})
    app.data = client(lambda request: pytest.fail('durable evidence must not require Data'))
    revision = app.instructions(submitted['id'])['revision_record']
    assert revision['evidence']['data_v1'] == [row]
    assert len(revision['evidence']['data_v1_sha256']) == 64
    assert revision['decision_version_id'] is not None
