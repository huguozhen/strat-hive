"""Regressions for Galaxy session ownership and partially available market data."""
from contextlib import nullcontext
from datetime import datetime, timedelta
from types import SimpleNamespace
import json
import subprocess
import sys
import textwrap
import time

import pytest

from strathive.core.rules import LedgerError
from strathive.data.cache import PriceCache
from strathive.data.models import Price
from strathive.data.service import Data
from strathive.remote.market import Market, MarketTools
from strathive.sources import galaxy


def test_false_login_probes_usable_session_and_cleans_up_failed_probe(monkeypatch):
    logged_out = []
    ad = SimpleNamespace(login=lambda **kw: False, logout=logged_out.append,
                         BaseData=lambda: SimpleNamespace(get_calendar=lambda **kw: [20261214]))
    monkeypatch.setattr(galaxy, 'sdk', lambda: ad)
    monkeypatch.setattr(galaxy.socket, 'create_connection', lambda *a, **kw: nullcontext())
    connection = {'host': 'fake', 'port': 1, 'username': 'fake'}
    assert galaxy.connect(connection) is ad
    assert logged_out == []
    ad.BaseData = lambda: SimpleNamespace(get_calendar=lambda **kw: [])
    with pytest.raises(galaxy.SourceError) as error:
        galaxy.connect(connection)
    assert error.value.code == 'login_failed'
    assert logged_out == ['fake']


def test_vendor_returned_chinext_and_star_survive_catalog_mapping():
    rows = {
        '600519.SH': dict(LISTPLATE_NAME='主板', SECURITY_NAME='贵州茅台', COMP_NAME='茅台', IS_LISTED=1),
        '300750.SZ': dict(LISTPLATE_NAME='创业板', SECURITY_NAME='宁德时代', COMP_NAME='宁德', IS_LISTED=1),
        '688111.SH': dict(LISTPLATE_NAME='科创板', SECURITY_NAME='金山办公', COMP_NAME='金山', IS_LISTED=1),
    }
    class Index(list):
        is_unique = True
    class Frame:
        index = Index(rows)
        @property
        def loc(self): return self
        def __getitem__(self, codes): return self
        def set_index(self, key): return self
        def fillna(self, value): return self
        def iterrows(self): return iter(rows.items())
    info = SimpleNamespace(get_stock_basic=lambda codes: Frame())
    assert {r['symbol'] for r in galaxy.stock_rows(info, Frame())} == {'SH.600519', 'SZ.300750', 'SH.688111'}


@pytest.mark.parametrize('tool', ['market_snapshot', 'reference_quote'])
def test_unknown_security_does_not_discard_valid_batch_results(tool, monkeypatch):
    seen = []
    def read(symbols, **kw):
        seen.extend(symbols)
        return {'results': [{'symbol': s} for s in symbols]}
    market = Market(SimpleNamespace(quotes=read), SimpleNamespace(snapshot=read))
    def lookup(query):
        if query == 'SZ.300750':
            raise LedgerError('not_found', 'unknown security: SZ.300750')
        return {'symbol': query}
    monkeypatch.setattr(market, 'lookup', lookup)
    tools = MarketTools()
    tools.market = market
    result = getattr(tools, tool)(['SH.600519', 'SZ.300750'])
    assert seen == ['SH.600519']
    assert result['unsupported'][0]['security'] == 'SZ.300750'
    assert result['unsupported'][0]['code'] == 'not_found'


def test_stale_price_has_explicit_age_and_session_distance(tmp_path):
    now = datetime.fromisoformat('2026-12-14T10:00:00+08:00')
    cache = PriceCache(tmp_path / 'prices.db')
    cache.put(Price('SH.600519', '1516.3', 'last', 'galaxy',
                    '2026-12-09T10:00:00+08:00', '2026-12-09', now.isoformat()))
    data = Data(config={'providers': {}}, providers={}, cache=cache, clock=lambda: now)
    quote = data.quotes(['SH.600519'], offline=True)['prices']['SH.600519']
    assert quote['freshness'] == 'stale'
    assert quote['age_seconds'] == 5 * 86400
    assert quote['stale_days'] == 5


def test_snapshot_received_during_query_is_judged_at_response_time(tmp_path):
    now = datetime.fromisoformat('2026-12-14T10:00:00+08:00')
    def fetch(symbols):
        nonlocal now
        now += timedelta(seconds=2)
        return [Price(symbols[0], '10', 'last', 'fake', now.isoformat(), '2026-12-14', now.isoformat()).to_dict()]
    data = Data(config={'providers': {}, 'selection': {'quote': ['fake']}},
                providers={'fake': SimpleNamespace(quotes=fetch)},
                cache=PriceCache(tmp_path / 'price.db'), clock=lambda: now)
    result = data.quotes(['SH.600519'])['prices']['SH.600519']
    assert result['freshness'] == 'current' and result['age_seconds'] == 0


def test_catalog_reports_observed_boards_and_sync_failure_without_inventing_permissions(tmp_path):
    from strathive.adapters.catalog import Catalog
    catalog = Catalog(tmp_path / 'catalog.db')
    main = dict(symbol='SH.600519', market='SH', code='600519', kind='stock', name='贵州茅台', full_name='茅台')
    catalog.prepare([main])
    catalog.failure('galaxy', '2026-12-14T01:15:00+00:00', '银河读取失败')
    data = Data(config={'providers': {}, 'selection': {'reference': ['galaxy']}}, providers={}, catalog=catalog)
    coverage = data.status()['catalog']
    assert coverage['boards']['main']['count'] == 1
    assert coverage['boards']['chinext'] == {'count': 0, 'covered': False}
    assert coverage['sync'][0]['status'] == 'failed'
    assert coverage['sync'][0]['error'] == '银河读取失败'
    catalog.update([{**main, 'symbol': 'SZ.300750', 'market': 'SZ', 'code': '300750', 'name': '宁德时代'}])
    assert data.catalog_coverage()['boards']['chinext']['count'] == 1


@pytest.fixture
def sdk_child(tmp_path):
    """Run the real child protocol against a tiny, single-account SDK substitute."""
    log = tmp_path / 'sessions.log'
    script = tmp_path / 'sdk.py'
    script.write_text('LOG = ' + repr(str(log)) + '\n' + textwrap.dedent('''
        from contextlib import nullcontext
        from datetime import datetime, timedelta, timezone
        from types import SimpleNamespace as NS
        import threading
        import time
        from strathive.sources import galaxy, galaxy_session

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                at = datetime.fromisoformat('2026-12-14T02:00:05+00:00')
                return at.astimezone(tz) if tz else at.replace(tzinfo=None)
        galaxy_session.datetime = Clock

        def note(event):
            with open(LOG, 'a') as stream: stream.write(event + '\\n')
        class Index(list):
            is_unique = True
        class Series(dict):
            def fillna(self, value): return self
        class Frame:
            def __init__(self, rows): self.rows = rows; self.index = Index(rows)
            @property
            def empty(self): return not self.rows
            @property
            def loc(self): return self
            def __getitem__(self, key):
                if isinstance(key, list): return Frame({k: self.rows[k] for k in key})
                return Series({k: r[key] for k, r in self.rows.items()})
            def set_index(self, key): return self
            def fillna(self, value): return self
            def iterrows(self): return iter(self.rows.items())
        stocks = {'600519.SH': dict(MARKET_CODE='600519.SH', LISTPLATE_NAME='主板',
                  SECURITY_NAME='贵州茅台', COMP_NAME='茅台', IS_LISTED=1),
                  '300750.SZ': dict(MARKET_CODE='300750.SZ', LISTPLATE_NAME='创业板',
                  SECURITY_NAME='宁德时代', COMP_NAME='宁德', IS_LISTED=1)}
        class Base:
            def get_calendar(self, **kw): return [20261211, 20261214, 20261215]
            def get_code_info(self, security_type):
                return Frame(stocks if security_type == 'EXTRA_STOCK_A_SH_SZ' else
                             {'510300.SH': {'symbol': '沪深300ETF'}})
        def snapshot(code):
            return dict(code=code, trade_time='2026-12-14T10:00:02+08:00', last=4.1, pre_close=4.0,
                        trading_phase_code='T111', bid_price1=4.09, bid_volume1=100,
                        ask_price1=4.1, ask_volume1=100)
        class Market:
            def __init__(self, days): pass
            def query_snapshot(self, codes, **kw):
                if codes == ['HANG.SH']: time.sleep(10)
                return {code: Frame({0: snapshot(code)}) for code in codes}
            def query_kline(self, codes, **kw):
                return {code: Frame({0: dict(code=code, kline_time='2026-12-14T10:04:00',
                         open=4.0, high=4.1, low=4.0, close=4.1, volume=100, amount=410)}) for code in codes}
        class Subscription:
            def __init__(self): self.handlers = []
            def register(self, code_list, period):
                def bind(callback): self.handlers.append((code_list, callback)); return callback
                return bind
            def run(self):
                note('subscription')
                for codes, callback in self.handlers:
                    for code in codes: callback(NS(**snapshot(code)), 0)
                threading.Event().wait()
        def login(**kw): note('login'); return False
        ad = NS(login=login, logout=lambda user: note('logout'), BaseData=Base,
                InfoData=lambda: NS(get_stock_basic=lambda codes: Frame({c: stocks[c] for c in codes})),
                MarketData=Market, SubscribeData=Subscription,
                constant=NS(Period=NS(snapshot=NS(value=0), min1=NS(value=1), day=NS(value=2))))
        galaxy.sdk = lambda: ad
        galaxy.socket.create_connection = lambda *a, **kw: nullcontext()
        galaxy_session.main()
    '''))
    return [sys.executable, str(script)], log


def test_service_and_cli_share_login_for_quotes_calendar_catalog_and_subscription(tmp_path, monkeypatch, sdk_child):
    from strathive.data.intraday import galaxy as intraday_galaxy
    from strathive.remote.server import market_service
    from strathive.sources import gateway

    command, log = sdk_child
    original = intraday_galaxy.Session
    monkeypatch.setattr(intraday_galaxy, 'Session', lambda connection, **kw: original(connection, **{**kw, 'command': command}))
    connection = {'host': 'fake', 'port': 1, 'username': str(tmp_path)}
    data = Data(config={'providers': {'galaxy': {'connection': connection}},
                       'selection': {'quote': ['galaxy'], 'calendar': ['galaxy'], 'close': ['galaxy']}},
                clock=lambda: datetime.fromisoformat('2026-12-14T10:00:05+08:00'))
    market = market_service(data)
    adapter = market.intraday.adapters[0]
    try:
        adapter.watch({'snapshot': ['SH.510300'], '1m': []}, market.intraday)
        pid = adapter.session.process.pid
        quote = data.quotes(['SH.510300'], refresh=True)['prices']['SH.510300']
        assert quote['provider'] == 'galaxy' and quote['freshness'] == 'current'
        assert data.calendar('SH') == ['2026-12-11', '2026-12-14', '2026-12-15']
        assert data.close_prices(['SH.510300'], '2026-12-11')['prices']['SH.510300']['price'] == '4.1'
        # A separate interpreter follows the exact sync.request entry used by
        # security sync / setup / CLI diagnostics. No SDK worker may be spawned.
        code = textwrap.dedent('''
            import json, sys
            from strathive.sources.sync import request
            connection = json.loads(sys.stdin.read())
            results = {}
            for action, kw in [('quotes', {'symbols': ['SH.510300']}),
                               ('calendar', {'symbols': ['SH']}),
                               ('close', {'symbols': ['SH.510300'], 'session_date': '2026-12-11'}),
                               ('fetch', {}), ('check', {})]:
                results[action] = request('galaxy', action, connection, python='/must-not-launch', timeout=5, **kw)
            print(json.dumps(results))
        ''')
        child = subprocess.run([sys.executable, '-c', code], input=json.dumps(connection), text=True,
                               capture_output=True, timeout=15)
        assert child.returncode == 0, child.stderr
        result = json.loads(child.stdout)
        assert result['check'] is True
        assert {r['symbol'] for r in result['fetch']} >= {'SH.600519', 'SZ.300750'}
        assert result['quotes'][0]['symbol'] == 'SH.510300'
        assert adapter.session.process.pid == pid
        assert adapter.session.subscription['snapshot'] == ['510300.SH']
        assert log.read_text().splitlines() == ['login', 'subscription']
        assert market.intraday.cache.frames_for('SH.510300')
        # Changed credentials cannot open a parallel login to the same account.
        with pytest.raises(LedgerError) as caught:
            gateway.forward({**connection, 'password': 'changed'}, 'check', timeout=1)
        assert caught.value.code == 'source_configuration_changed'
    finally:
        market.collector.stop()
    assert log.read_text().splitlines()[-1] == 'logout'
    assert data.providers['galaxy'].session is None
    with pytest.raises(LedgerError) as caught:
        adapter.session.request('calendar', symbols=['SH'])
    assert caught.value.code == 'source_unavailable'
    with gateway.ownership(connection) as owned:
        assert owned
        with gateway.ownership({**connection, 'host': 'other-broker-endpoint'}) as parallel:
            assert not parallel


def test_busy_account_without_gateway_never_opens_another_login(tmp_path, monkeypatch):
    from strathive.sources import gateway, sync
    connection = {'host': 'fake', 'port': 1, 'username': str(tmp_path)}
    def competing_login(*a, **kw):
        pytest.fail('must not launch a second login')
    monkeypatch.setattr(sync, '_request', competing_login)
    with gateway.ownership(connection) as owned:
        assert owned
        with pytest.raises(LedgerError) as caught:
            sync.request('galaxy', 'quotes', connection, symbols=['SH.510300'], timeout=1)
        assert caught.value.code == 'source_busy'


def test_hung_shared_query_is_bounded_and_reconnects(sdk_child):
    from strathive.data.intraday.galaxy import Session
    command, log = sdk_child
    session = Session({'host': 'fake', 'port': 1, 'username': 'fake'}, command=command)
    try:
        session.request('calendar', symbols=['SH'])
        old = session.process
        started = time.monotonic()
        with pytest.raises(LedgerError) as caught:
            session.request('query_snapshot', codes=['HANG.SH'], date=20261214,
                            begin_time=95800000, end_time=100000000, timeout=0.1)
        assert caught.value.code == 'source_timeout'
        assert time.monotonic() - started < 2
        assert old.poll() is not None
        assert session.request('calendar', symbols=['SH'])[-1] == '2026-12-15'
        assert session.process.pid != old.pid
    finally:
        session.close()
    assert log.read_text().splitlines() == ['login', 'login', 'logout']


def test_market_startup_failure_releases_account_ownership(tmp_path, monkeypatch):
    from strathive.remote import server
    from strathive.sources import gateway
    connection = {'host': 'fake', 'port': 1, 'username': str(tmp_path)}
    data = Data(config={'providers': {'galaxy': {'connection': connection}}})
    def failed_registry(*a, **kw):
        raise OSError('failed to prepare watch registry')
    monkeypatch.setattr('strathive.data.intraday.watch.WatchRegistry', failed_registry)
    with pytest.raises(OSError, match='watch registry'):
        server.market_service(data)
    assert data.providers['galaxy'].session is None
    with gateway.ownership(connection) as owned:
        assert owned


def test_gateway_quiesces_before_releasing_session_or_account(tmp_path):
    from strathive.sources import gateway
    connection = {'username': str(tmp_path)}
    closed = []
    session = SimpleNamespace(request=lambda *a, **kw: True, close=lambda: closed.append(True))
    owner = gateway.Gateway(connection, session)
    owner.start()
    try:
        assert gateway.forward(connection, 'check', timeout=1)
        owner.quiesce()
        assert not closed
        with gateway.ownership(connection) as owned:
            assert not owned
        with pytest.raises(LedgerError) as caught:
            gateway.forward(connection, 'check', timeout=1)
        assert caught.value.code == 'source_busy'
    finally:
        owner.close()
    assert closed == [True]
    with gateway.ownership(connection) as owned:
        assert owned
