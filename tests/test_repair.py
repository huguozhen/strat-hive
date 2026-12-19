"""Issue-targeted history repairs. No live vendors or ledger."""
import json

import pytest

from strathive.core.rules import LedgerError
from strathive.data.history import galaxy, repair
from strathive.data.history.daily import Daily, fingerprint
from strathive.data.history.index_bars import missing_ranges
from strathive.sources import gateway
from test_history_daily import Backend, DATES, ETF, NOW, STOCK, fixture_row

DATE = DATES[-1]


class Library(Backend):
    def repair_eligible(self, item):
        return self.daily_universe(item['start']).get(item['symbol']) == item['kind']

    def repair_cells(self, rows):
        for gap in rows:
            key = gap['symbol'], gap['session_date']
            yield gap, self.rows.get(key), self.halts.get(key)


def add_gap(backend, name, reason, candidate=None, detail=None):
    with Daily(backend, NOW).journal() as db:
        db.execute("""INSERT INTO daily_gap(session_date,kind,symbol,reason,candidate,detail)
            VALUES (?,?,?,?,?,?)""", (DATE, 'stock' if name == STOCK else 'etf', name, reason,
                                       candidate or '', json.dumps(detail or {})))


def bar(kind='stock'):
    return dict(fixture_row(DATE, kind), session=DATE, code='000001.SZ' if kind == 'stock' else '510300.SH')


def test_existing_only_no_source_no_overwrite_or_fake_backfill(tmp_path, monkeypatch):
    backend = Library(tmp_path)
    monkeypatch.setattr(galaxy, 'query', lambda *a: pytest.fail('unplanned upstream'))
    with Daily(backend, NOW).journal():
        pass
    empty = repair.preview(backend, NOW, 'daily')
    assert empty['max_queries'] == 0 and not repair.apply(backend, None, empty['plan'])['batch']
    backend.rows[STOCK, DATE] = {**galaxy.daily(bar(), 'stock', NOW), 'source': 'manual:checked'}
    backend.halts[ETF, DATE] = 'no_print'
    add_gap(backend, STOCK, 'missing_bar')
    add_gap(backend, ETF, 'source_absence_unconfirmed')
    preview = repair.preview(backend, NOW, 'daily')
    assert preview['actions'] == {'protected': 1, 'exempt': 1}
    plan = preview['plan']
    assert repair.apply(backend, None, plan)['states'] == {'exempt': 1}
    assert repair.quality(tmp_path, plan=plan)['states'] == {'held': 1, 'exempt': 1}
    assert repair.quality(tmp_path)['daily_gaps'] == {'missing_bar': 1}
    assert not backend.publications


def test_missing_and_legacy_conflict_idempotent(tmp_path, monkeypatch):
    backend = Library(tmp_path)
    old = {**galaxy.daily(bar(), 'stock', NOW), 'source': 'baostock_daily'}
    backend.rows[STOCK, DATE] = old
    add_gap(backend, STOCK, 'missing_bar')
    add_gap(backend, ETF, 'source_absence_unconfirmed')
    calls = []
    def answer(route, codes, start, end):
        calls.append((codes, start, end))
        return [bar('stock' if codes == [STOCK] else 'etf')]
    monkeypatch.setattr(galaxy, 'query', answer)
    plan = repair.preview(backend, NOW, 'daily')['plan']
    assert not calls
    assert repair.apply(backend, None, plan, maximum=1, expected_processed=0)['remaining'] == 1
    with pytest.raises(LedgerError, match='进度已变化'):
        repair.apply(backend, None, plan, expected_processed=0)
    result = repair.apply(backend, None, plan)
    assert result['states'] == {'confirmed': 1, 'filled': 1} and result['written'] == 1
    assert backend.rows[STOCK, DATE] == old and backend.rows[ETF, DATE]['source'] == 'galaxy'
    assert repair.quality(tmp_path)['total'] == 0
    assert not repair.apply(backend, None, plan)['batch'] and len(calls) == 2
    assert all(start == end == DATE for _, start, end in calls)


def test_disputed_candidate_or_concurrent_change_never_overwrites(tmp_path, monkeypatch):
    backend = Library(tmp_path)
    old = {**galaxy.daily(bar(), 'stock', NOW), 'source': 'tdx_protocol'}
    backend.rows[STOCK, DATE] = old
    other = {**old, 'close': '10.22', 'source': 'baostock_daily'}
    add_gap(backend, STOCK, 'source_conflict', fingerprint(other),
            {'old': json.loads(json.dumps(old, default=str)), 'new': json.loads(json.dumps(other, default=str))})
    add_gap(backend, ETF, 'source_absence_unconfirmed')
    def answer(route, codes, start, end):
        backend.rows[ETF, DATE] = {**galaxy.daily(bar('etf'), 'etf', NOW), 'source': 'manual:checked'}
        return [bar('etf'), {**bar(), 'close': '10.22'}]
    monkeypatch.setattr(galaxy, 'query', answer)
    preview = repair.preview(backend, NOW, 'daily')
    assert preview['actions'] == {'compare': 1, 'missing': 1}
    result = repair.apply(backend, None, preview['plan'])
    assert result['states'] == {'disputed': 1, 'changed': 1}
    assert repair.quality(tmp_path)['total'] == 2 and not backend.publications
    assert backend.rows[STOCK, DATE] == old
    assert backend.rows[ETF, DATE]['source'] == 'manual:checked'
    with pytest.raises(LedgerError):
        repair.quality(tmp_path, plan='../ledger')


def test_exchange_code_and_time_bounds(monkeypatch):
    assert list(missing_ranges(DATES, set(DATES[2:5]))) == [list(DATES[:2]), list(DATES[5:])]
    for codes, period in [(['930101.CSI'], '1d'), (['510300.SH']*51, '1d'), (['510300.SH'], '1m')]:
        with pytest.raises(LedgerError):
            gateway.history_request(dict(codes=codes, start=DATES[0], end=DATE, period=period))
    monkeypatch.setattr(galaxy, 'rpc', lambda *a: [dict(code='000001.SH', kline_time=DATE)])
    with pytest.raises(LedgerError, match='超出'):
        galaxy.query(('route', 'key'), ['SZ.000001'], DATE, DATE)
    with pytest.raises(LedgerError, match='交易所代码'):
        galaxy.levels(None, 'CSI.930101', DATE, DATE, NOW)


def test_batch_evidence_is_scoped_and_minute_prints_veto_exemptions(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from strathive.data.history import evidence
    from strathive.data.history.worker import Backend as Worker

    calls = []
    backend = Worker.__new__(Worker)
    backend.root = tmp_path
    backend.is_fund = lambda security: False
    monkeypatch.setattr(evidence, 'valid_reference', lambda root, r: r['trade_date'] != DATES[3])

    def read(dataset, names, first, last, columns=None):
        calls.append((dataset, first, last))
        rows = []
        if dataset == 'session_evidence':
            rows = [dict(symbol='000001.SZ', trade_date=d, source='baostock_status', state='suspended')
                    for d in DATES[:5]]
            rows.append({**rows[0], 'state': 'traded'})
        elif dataset == 'minute_bars' and first == DATES[1]:
            rows = [('000001.SZ', 1, 10)]
        return SimpleNamespace(iter_rows=lambda **kwargs: iter(rows))

    backend.reader = lambda: nullcontext(SimpleNamespace(read=read))
    gaps = [dict(symbol='SZ.000001', session_date=d) for d in DATES[:4]]
    assert [r for _, _, r in backend.repair_cells(gaps)] == [None, None, 'suspended', None]
    assert [d for table, d, _ in calls if table == 'session_evidence'] == [DATES[0]]
    assert sorted(d for table, d, _ in calls if table == 'minute_bars') == sorted(DATES[1:3])
