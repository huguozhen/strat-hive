"""No network, vendor packages or market-sized fixtures."""
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from strathive.data.history.evidence import Collector, archive, classify, valid_reference
from strathive.data.history.sync import Journal, classify_gaps, sync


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


def test_classification_does_not_charge_bar_retries_or_complete_unreviewed_dates(tmp_path):
    from test_history import Backend, NOW, config
    backend, cfg = Backend(), config(tmp_path)
    Path(cfg['root']).mkdir()
    journal = Journal(cfg['root'])
    task = journal.add('daily_bars', 'SH.510300', SESSION, '2026-11-24', NOW.isoformat())
    journal.status(task, 'failed', {}, NOW.isoformat())
    journal.close()
    backend.review = lambda task, **kw: {'gaps': [], 'not_expected': []}
    result = classify_gaps(backend, cfg, {'start': '2026-11-24', 'max_batches': 1}, NOW)
    assert not result['complete']
    journal = Journal(cfg['root'])
    try:
        assert journal.db.execute('SELECT status,attempts FROM batch').fetchone() == ('failed', 0)
    finally:
        journal.close()


def test_bounded_classification_moves_past_unresolved_early_batches(tmp_path):
    from test_history import Backend, NOW, config
    from datetime import timedelta
    backend, cfg = Backend(), config(tmp_path)
    Path(cfg['root']).mkdir()
    journal = Journal(cfg['root'])
    for security in ('SH.510300', 'SZ.159915'):
        task = journal.add('daily_bars', security, SESSION, SESSION, NOW.isoformat())
        journal.record(task, [SESSION], {SESSION})
        journal.status(task, 'partial', {}, NOW.isoformat())
    journal.close()
    seen = []
    def review(task, **kwargs):
        seen.append(task['symbol'])
        return {'gaps': [{'session_date': SESSION}], 'not_expected': []}
    backend.review = review
    for offset in (1, 2):
        result = classify_gaps(backend, cfg, {'max_batches': 1}, NOW + timedelta(hours=offset))
        assert not result['complete'] and result['remaining_batches'] == 1
    assert len(set(seen)) == 2
    journal = Journal(cfg['root'])
    try:
        assert {r[0] for r in journal.db.execute('SELECT gap_attempts FROM coverage')} == {1}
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
    calls = []
    def call(self, action, **kwargs):
        calls.append((action, kwargs['request']))
        return {'failed_batches': 0}
    monkeypatch.setattr(History, 'call', call)
    result = runner.invoke(app, ['data', 'history', 'classify-gaps', '--security', '511650.SH',
        '--start', SESSION, '--end', SESSION, '--max-batches', '3', '--refresh'])
    assert result.exit_code == 0
    assert calls == [('classify', {'symbols': ['SH.511650'], 'start': SESSION, 'end': SESSION,
                                   'max_batches': 3, 'refresh': True})]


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
