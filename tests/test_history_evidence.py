"""No network, vendor packages or market-sized fixtures."""
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from strathive.data.history.evidence import Collector, archive, classify, valid_reference
from strathive.data.history.sync import Journal, sync


SESSION = '2026-11-23'


def observation(state='suspended', source='baostock_status'):
    return {'symbol': '000001.SZ', 'trade_date': SESSION, 'state': state, 'source': source}


def test_only_independent_full_session_evidence_excuses_missing_bars():
    assert classify([SESSION], [observation()])[SESSION]['not_expected']
    for source in ('derived_bar_gap', 'eastmoney_cached', 'tdx_protocol', 'unknown'):
        assert not classify([SESSION], [observation(source=source)])[SESSION]['not_expected']
    assert not classify([SESSION], [observation('partial_halt')])[SESSION]['not_expected']
    assert not classify([SESSION], [observation()], is_fund=True)[SESSION]['not_expected']
    assert classify([SESSION], [observation('no_print', 'szse_fund_report')], is_fund=True)[SESSION]['state'] == 'no_print'


def test_trading_evidence_and_any_positive_bar_veto_whole_session_excuse():
    for rows, traded in [([observation(), observation('traded')], []), ([observation()], [SESSION])]:
        answer = classify([SESSION], rows, traded=traded)[SESSION]
        assert answer['state'] == 'conflict' and not answer['not_expected']
    assert classify([SESSION], [])[SESSION]['state'] == 'unknown'


def test_archive_identity_hash_and_observed_state_are_bound(tmp_path):
    request = {'symbol': 'SZ.000001', 'start': SESSION, 'end': SESSION,
               'observations': [['000001.SZ', SESSION, 'suspended']]}
    reference = archive(tmp_path, 'baostock_status', request, b'normalized source observation')
    row = {**observation(), 'evidence_ref': reference}
    assert valid_reference(tmp_path, row)
    for change in ({'state': 'traded'}, {'symbol': '600000.SH'}, {'trade_date': '2026-11-24'}, {'source': 'derived_bar_gap'}):
        assert not valid_reference(tmp_path, {**row, **change})
    (tmp_path / 'evidence' / (reference + '.json')).write_bytes(b'corrupt')
    assert not valid_reference(tmp_path, row)


def test_collector_caches_unknowns_and_reports_budget_without_excusing(tmp_path):
    backend = SimpleNamespace(root=tmp_path, config={'evidence_requests': 1})
    collector = Collector(backend)
    calls = []
    def fetch(*args):
        calls.append(args)
        return b'empty source response', {}
    collector.fetch = fetch
    rows, failures = collector.collect('SZ.000001', [SESSION], is_fund=False)
    assert not failures and rows[0]['state'] == 'unknown'
    again, _ = collector.collect('SZ.000001', [SESSION], is_fund=False, previous=rows)
    assert not again and len(calls) == 1
    _, failures = collector.collect('SZ.000002', [SESSION], is_fund=False)
    assert failures[0]['code'] == 'evidence_budget_exhausted'


def test_collector_reuses_szse_report_and_keeps_failures_unknown(tmp_path):
    collector = Collector(SimpleNamespace(root=tmp_path, config={'evidence_requests': 1}))
    collector.fetch = lambda *a: (b'official report', {('159915.SZ', SESSION): 'no_print'})
    first, _ = collector.collect('SZ.159915', [SESSION], is_fund=True)
    second, _ = collector.collect('SZ.159919', [SESSION], is_fund=True)
    assert first[0]['state'] == 'no_print' and valid_reference(tmp_path, first[0])
    assert second[0]['state'] == 'unknown' and collector.remaining == 0
    collector = Collector(SimpleNamespace(root=tmp_path, config={}))
    def failed(*args):
        raise TimeoutError('fixture timeout')
    collector.fetch = failed
    rows, failures = collector.collect('SZ.000001', [SESSION], is_fund=False)
    assert failures and rows[0]['state'] == 'unknown' and not rows[0]['evidence_ref']


def test_known_nontrading_receipt_stops_refresh_without_inventing_bars(tmp_path):
    from test_history import Backend, NOW, config
    backend, cfg = Backend(), config(tmp_path)
    not_expected = {SESSION: {'session_date': SESSION, 'state': 'suspended', 'not_expected': True, 'evidence': []}}
    backend.publish = lambda *a: {'gaps': [], 'not_expected': list(not_expected.values())}
    request = {'symbols': ['SH.510300'], 'datasets': ['daily_bars'], 'start': SESSION, 'end': SESSION}
    assert sync(backend, cfg, request, NOW)['complete']
    count = len(backend.calls)
    assert sync(backend, cfg, request, NOW)['complete'] and len(backend.calls) == count
    journal = Journal(cfg['root'])
    try:
        assert journal.excused_dates('daily_bars', 'SH.510300') == {SESSION}
        assert journal.db.execute('SELECT reason FROM coverage').fetchone()[0] == 'suspended'
        # A subsequent trade revokes the shared full-day exemption in all datasets.
        minute = journal.add('minute_bars', 'SH.510300', SESSION, SESSION, NOW.isoformat())
        journal.record(minute, [SESSION], {SESSION})
        assert SESSION not in journal.covered('daily_bars', 'SH.510300')
        assert journal.db.execute("SELECT status FROM batch WHERE dataset='daily_bars'").fetchone()[0] == 'partial'
    finally:
        journal.close()


def test_confirmed_missing_bars_and_conflicts_are_not_retired_by_unknown_gap_limit(tmp_path):
    from test_history import Backend, NOW, config
    backend, cfg = Backend(), config(tmp_path)
    for reason, security in [('missing_bar', 'SH.510300'), ('conflicting_evidence', 'SZ.159915')]:
        backend.publish = lambda *a: {'gaps': [{'session_date': SESSION, 'reason': reason}]}
        request = {'symbols': [security], 'datasets': ['daily_bars'], 'start': SESSION, 'end': SESSION}
        for _ in range(4):
            result = sync(backend, cfg, request, NOW)
            assert result['batches'][0]['status'] == 'partial'
        assert result['deferred_batches'] == 0
        from strathive.data.history.worker import Backend as HistoricalBackend
        reader = object.__new__(HistoricalBackend)
        reader.root, reader.config = Path(cfg['root']), cfg
        assert reader.gap_retry_state('daily_bars', security, SESSION, SESSION)[0]['automatic_retry']


def test_evidence_configuration_preserves_minute_window_and_cli_scope(monkeypatch):
    from typer.testing import CliRunner
    from strathive import settings
    from strathive.cli import app
    from strathive.data.history.provider import History
    settings.save({'history': {'minute_days': 90}})
    runner = CliRunner()
    configured = runner.invoke(app, ['data', 'history', 'configure', '--no-evidence', '--evidence-requests', '5'])
    assert configured.exit_code == 0
    assert settings.settings()['history']['minute_days'] == 90
    assert not settings.settings()['history']['evidence_enabled']
    result = runner.invoke(app, ['data', 'history', 'classify-gaps', '--max-batches', '3'])
    assert result.exit_code != 0 and 'No such command' in result.output


def test_confirmed_missing_data_does_not_starve_unstarted_backfill(tmp_path):
    from test_history import Backend, NOW, config
    from datetime import timedelta
    backend, cfg = Backend(), config(tmp_path)
    backend.universe = lambda: ['SH.510300', 'SZ.159915']
    backend.publish = lambda task, data: {'gaps': [{'session_date': SESSION, 'reason': 'missing_bar'}]}
    request = {'datasets': ['daily_bars'], 'start': SESSION, 'end': SESSION, 'max_batches': 1}
    for offset in range(2):
        sync(backend, cfg, request, NOW + timedelta(hours=offset))
    assert {r['symbol'] for r in backend.calls} == {'SH.510300', 'SZ.159915'}


def test_fund_cross_check_never_excuses_stocks_or_positive_trades():
    for state in ('no_print', 'suspended'):
        rows = [observation(state, 'baostock_eastmoney_fund')]
        assert classify([SESSION], rows, is_fund=True)[SESSION]['state'] == state
        assert classify([SESSION], rows)[SESSION]['state'] == 'unknown'
        assert classify([SESSION], rows, is_fund=True, traded=[SESSION])[SESSION]['state'] == 'conflict'


def test_removal_day_and_placeholder_scope():
    from strathive.data.history.worker import last_session_bound, placeholder
    row = dict(source='baostock', asset_type='stock', delist_date=date(2025, 7, 25))
    assert last_session_bound(row) == date(2025, 7, 24)
    assert last_session_bound(dict(row, source='tdx_protocol')) == row['delist_date']
    assert last_session_bound(dict(row, asset_type='etf')) == row['delist_date']
    bar = dict(source='tdx_protocol', open='1.0', high='1', low='1', close='1', volume=0, amount='0.0')
    assert placeholder(bar)
    for changes in (dict(source='manual:review'), dict(volume=1), dict(amount='1'), dict(high='2')):
        assert not placeholder(dict(bar, **changes))
