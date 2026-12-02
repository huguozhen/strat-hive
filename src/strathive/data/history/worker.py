"""Runs only in the isolated, pinned CNEquity environment."""
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
import csv
import json
import os
import ssl
from pathlib import Path
import sys
import tempfile

from strathive.core.rules import LedgerError, SHANGHAI, require
from .bars import (NUMBERS, adjusted, aggregate, coverage, day, normalize, number,
                   period_bounds, symbol, vendor_symbol, window)
from . import COMMIT
from .bundle import RECEIPT
from .sync import classify_gaps, space, sync, writable, writer


def verify_version():
    from importlib.metadata import distribution
    package = distribution('cnequity')
    require(package.version == '0.25.0', '历史后端须为 CNEquity 0.25.0。', 'history_version_mismatch')
    direct = json.loads(package.read_text('direct_url.json') or '{}')
    actual = direct.get('vcs_info', {}).get('commit_id')
    if actual != COMMIT and direct.get('url', '').startswith('file://'):
        # Development sample installs can use a verified checkout of the same commit.
        import subprocess
        checkout = Path(direct['url'].removeprefix('file://'))
        result = subprocess.run(['git', '-C', str(checkout), 'rev-parse', 'HEAD'], capture_output=True, text=True)
        dirty = subprocess.run(['git', '-C', str(checkout), 'status', '--porcelain'], capture_output=True, text=True)
        actual = result.stdout.strip() if dirty.returncode == 0 and not dirty.stdout.strip() else None
    if actual != COMMIT:
        try:
            receipt = json.loads((Path(sys.prefix) / RECEIPT).read_text())
        except (OSError, ValueError):
            receipt = {}
        if (receipt.get('managed_by') == 'strathive' and receipt.get('component') == 'history'
                and receipt.get('cnequity_version') == '0.25.0' and receipt.get('commit') == COMMIT
                and len(receipt.get('artifact_sha256', '')) == 64):
            actual = COMMIT
    require(actual == COMMIT, '历史后端源码提交与锁定版本不符，请重新安装。', 'history_version_mismatch')
    return {'version': package.version, 'commit': actual}


class Backend:
    def __init__(self, config, create=False):
        import polars as pl
        from cnequity.config import Config
        from cnequity.domain.core_registry import core_spec
        from equitylake_core.catalog import Catalog
        from equitylake_core.lake import Lake
        from equitylake_core.spec import DatasetSpec, Registry
        self.pl, self.config = pl, config
        self.root = Path(config['root'])
        self.native = Config(data_root=self.root, workers=config['fetch_workers'],
                             duckdb_memory_limit=config['memory_limit'], duckdb_threads=config['threads'],
                             daily_waves=[], schedule_groups={}, events_groups={}, init_phases=[],
                             minute_bars_enabled=False, tdx_allow_mock=False,
                             sources={'sina': True, 'exchange': True, 'baostock': True})
        self.marker = self.root / 'strathive-history.json'
        if create:
            writable(self.root, config)
            require(not self.marker.exists() and not (self.root / 'lake').exists(),
                    '初始化要求新历史库，不迁移或覆盖已有历史库。')
        else:
            require(self.marker.is_file(), '请先运行 data history init 创建新历史库。', 'history_not_initialized')
            require(json.loads(self.marker.read_text()) == {'format': 1, 'commit': COMMIT},
                    '历史库格式或版本不匹配。', 'history_version_mismatch')
        specs = []
        for name in ('daily_bars', 'minute_bars', 'adj_factors', 'instruments', 'trading_calendar', 'etf_profiles'):
            columns = dict(core_spec(name).columns)
            # Decimal strings retain the provider's usable decimal representation without
            # imposing a fixed DECIMAL scale or another float roundtrip in our storage.
            for column in (*NUMBERS, 'pre_close', 'factor'):
                if column in columns:
                    columns[column] = 'VARCHAR'
            if name in ('daily_bars', 'minute_bars'):
                columns['volume_unit'] = 'VARCHAR'
            specs.append(core_spec(name, columns=columns))
        specs.append(DatasetSpec('session_evidence', columns={
            'symbol': 'VARCHAR', 'trade_date': 'DATE', 'state': 'VARCHAR', 'source': 'VARCHAR',
            'evidence_ref': 'VARCHAR', 'detail': 'VARCHAR', 'fetched_at': 'TIMESTAMPTZ', 'data_version': 'VARCHAR'},
            key=('symbol', 'trade_date', 'source'), time='trade_date', partition='year'))
        registry = Registry(specs)
        budgets = {'memory_limit': config['memory_limit'], 'threads': config['threads']}
        class LocalLake(Lake):
            def catalog(this, *, read_only=True):
                return Catalog(this.root, read_only=read_only, **budgets)
        home = self.root / 'lake'
        if create:
            # Initialize with the same resource budget as later reads and writes.
            from equitylake_core.lake import _prepare_records
            with Catalog(home, create=True, **budgets) as catalog:
                _prepare_records(catalog)
            self.marker.write_text(json.dumps({'format': 1, 'commit': COMMIT}))
        self.lake = LocalLake(home, registry)

    def sessions(self, start, end):
        from cnequity.query.calendar import list_trading_dates
        return [d.isoformat() for d in list_trading_dates(self.native, day(start), day(end))]

    def reference(self, explicit=None):
        from cnequity.adapters.tdx_protocol.client import fetch_instruments, fetch_trading_calendar, normalize_with_source
        from cnequity.adapters.exchange.etf_profiles import fetch_exchange_etf_profiles
        now = datetime.now(SHANGHAI)
        calendar = fetch_trading_calendar(date(2016, 1, 1), date(now.year, 12, 31))
        self.put('trading_calendar', normalize_with_source(calendar, 'exchange_calendar', dataset='trading_calendar'))
        if explicit:
            # Explicit scope can be sampled without downloading the entire current directory.
            from cnequity.domain.symbols import is_etf_symbol
            existing = set(self.lake.load('instruments')['symbol'].to_list())
            rows = [{'symbol': vendor_symbol(s), 'name': '', 'exchange': symbol(s).split('.')[0],
                     'asset_type': 'etf' if is_etf_symbol(*vendor_symbol(s).split('.')) else 'stock'} for s in explicit if vendor_symbol(s) not in existing]
            if rows:
                frame = self.pl.DataFrame(rows)
                self.put('instruments', normalize_with_source(frame, 'explicit_scope', dataset='instruments'))
            return
        instruments = normalize_with_source(fetch_instruments(config=self.native), 'tdx_protocol', dataset='instruments')
        import httpx
        with httpx.Client(verify=ssl.create_default_context(), timeout=30, headers={'User-Agent': 'Mozilla/5.0'}) as client:
            profiles, _ = fetch_exchange_etf_profiles(self.native, now.date(), client=client)
        profiles = normalize_with_source(profiles, 'exchange', dataset='etf_profiles')
        require(profiles.height > 0, '交易所 ETF 目录为空。', 'history_reference_failed')
        self.put('etf_profiles', profiles)
        # Only positively identified exchange ETFs join stocks. LOF classification is not inferred.
        funds = profiles.select('symbol', 'name', 'exchange', 'list_date', 'source', 'data_version', 'fetched_at').with_columns(self.pl.lit('etf').alias('asset_type'))
        instruments = self.pl.concat([instruments.filter(self.pl.col('asset_type') == 'stock'), funds], how='diagonal_relaxed')
        self.put('instruments', instruments)
        scope = self.root / 'current-symbols.json'
        temporary = scope.with_suffix('.tmp')
        temporary.write_text(json.dumps([symbol(s) for s in instruments['symbol'].to_list()]))
        os.replace(temporary, scope)

    def universe(self):
        scope = self.root / 'current-symbols.json'
        require(scope.is_file(), '当前证券清单尚未初始化。', 'history_reference_failed')
        return json.loads(scope.read_text())

    def listing(self, security, snapshot=None):
        rows = self.load('instruments', security, snapshot=snapshot).to_dicts()
        return str(rows[0]['list_date']) if rows and rows[0].get('list_date') else None

    def expected_sessions(self, security, start, end, snapshot=None):
        listed = self.listing(security, snapshot)
        return [d for d in self.sessions(start, end) if listed is None or d >= listed]

    def is_fund(self, security):
        from cnequity.domain.symbols import is_etf_symbol
        return is_etf_symbol(*vendor_symbol(security).split('.'))

    def session_info(self, security, start, end, snapshot=None, *, traded=(), checked_datasets=()):
        from .evidence import classify, valid_reference
        sessions = self.expected_sessions(security, start, end, snapshot)
        observations = self.load('session_evidence', security, start, end, snapshot).to_dicts()
        for row in observations:
            if row['state'] != 'unknown' and not valid_reference(self.root, row):
                row.update(state='unknown', detail='evidence_missing_or_invalid')
        traded = set(traded)
        # A partial minute series or a daily close proves a trade even when
        # the independent status source is unavailable. It also vetoes halts.
        for dataset in ('daily_bars', 'minute_bars'):
            unresolved = set(sessions) - traded
            if dataset in checked_datasets or not unresolved:
                continue
            for row in self.load(dataset, security, min(unresolved), max(unresolved), snapshot).to_dicts():
                if number(row['volume']) > 0 or number(row['amount']) > 0:
                    traded.add(str(row['trade_date']))
        return classify(sessions, observations, traded=traded, is_fund=self.is_fund(security))

    def collect_evidence(self, security, sessions, *, refresh=False):
        from .evidence import Collector
        if not sessions:
            return []
        if not hasattr(self, '_evidence_collector'):
            self._evidence_collector = Collector(self)
        previous = self.load('session_evidence', security, min(sessions), max(sessions)).to_dicts()
        rows, failures = self._evidence_collector.collect(security, sessions, is_fund=self.is_fund(security),
                                                         previous=previous, refresh=refresh)
        if rows:
            self.put('session_evidence', self.pl.DataFrame(rows))
        return failures

    def load(self, dataset, security, start=None, end=None, snapshot=None):
        import duckdb
        try:
            return self.lake.load(dataset, start=start, end=end, snapshot=snapshot,
                                  where=self.pl.col('symbol') == vendor_symbol(security))
        except duckdb.CatalogException as exc:
            # The pinned vendor checks table existence at the head, then lists
            # files at the requested version. A table born later is empty there.
            if snapshot is None or f'Table with name {dataset} does not exist at version' not in str(exc):
                raise
            from equitylake_core.read import empty
            with self.lake.catalog() as catalog, catalog.pin_snapshot(snapshot):
                return empty(catalog, self.lake.registry[dataset])

    def put(self, dataset, frame):
        if frame.is_empty():
            return self.lake.snapshot()
        for name in (*NUMBERS, 'pre_close', 'factor'):
            if name in frame.columns:
                frame = frame.with_columns(self.pl.Series(name, [None if v is None else str(number(v)) for v in frame[name]], dtype=self.pl.String))
        # Provenance timestamps change on every fetch. Keep the last observation
        # that changed data; the sync journal records subsequent successful checks.
        spec = self.lake.registry[dataset]
        bounds = ({'start': frame[spec.time].min(), 'end': frame[spec.time].max()} if spec.time else {})
        where = self.pl.col('symbol').is_in(frame['symbol'].unique().to_list()) if 'symbol' in frame.columns else None
        existing = self.lake.load(dataset, where=where, **bounds)
        # A provider's entirely empty nullable column is inferred as Null, but
        # lake reads use the declared type (e.g. Date). Align only empty columns
        # before comparison; populated values retain their original precision.
        frame = frame.with_columns([self.pl.col(name).cast(existing.schema[name])
            for name, dtype in frame.schema.items() if dtype == self.pl.Null and name in existing.schema])
        if not existing.is_empty():
            comparable = [name for name in frame.columns if name != 'fetched_at' or dataset == 'session_evidence']
            frame = frame.join(existing.select(comparable), on=comparable, how='anti', nulls_equal=True)
            if frame.is_empty():
                return self.lake.snapshot()
        writable(self.root, self.config)
        with self.lake.write() as write:
            count = write.put(dataset, frame)
            require(count == frame.height, '历史批次含重复键或无效字段，拒绝发布。', 'invalid_history_data')
            commit = write.commit()
        return commit.snapshot if commit else self.lake.snapshot()

    def fetch(self, task):
        from cnequity.adapters.tdx_protocol.client import fetch_daily_bars, fetch_minute_bars, normalize_with_source
        security, start, end = vendor_symbol(task['symbol']), day(task['start']), day(task['end'])
        dataset = task['dataset']
        if dataset == 'daily_bars':
            frame = fetch_daily_bars([security], start, end, backfill=True, config=self.native)
        elif dataset == 'minute_bars':
            # Do not clamp an older request and then claim the requested window is covered.
            frame, failed = fetch_minute_bars([security], start, end, frequency='1m', backfill=True,
                                            config=self.native, require_complete=False, workers=1)
            require(not failed or frame.height > 0, '分钟源返回失败。', 'history_source_failed')
        else:
            from cnequity.adapters.sina.adj_factors import fetch_adj_factor_series
            import httpx
            all_dates = self.load('daily_bars', task['symbol'], task['start'], task['end'])['trade_date'].to_list()
            all_dates += self.load('minute_bars', task['symbol'], task['start'], task['end'])['trade_date'].to_list()
            if not all_dates:
                if all(r['not_expected'] for r in self.session_info(task['symbol'], task['start'], task['end'],
                       checked_datasets=('daily_bars', 'minute_bars')).values()):
                    return self.pl.DataFrame()
                import sqlite3
                path = self.root / 'strathive-sync.sqlite3'
                examined = False
                if path.is_file():
                    with sqlite3.connect(f'{path.as_uri()}?mode=ro', uri=True) as db:
                        examined = db.execute("SELECT 1 FROM coverage WHERE dataset IN ('daily_bars','minute_bars') AND symbol=? AND session_date BETWEEN ? AND ? LIMIT 1",
                                              (task['symbol'], task['start'], task['end'])).fetchone() is not None
                require(examined, '此范围基础 K 线尚未回填；因子任务保留待续跑，不计入源端缺口次数。', 'history_base_pending')
            with httpx.Client(verify=ssl.create_default_context(), timeout=20) as client:
                series = fetch_adj_factor_series(security, 'hfq', config=self.native, client=client)
            # Align a cumulative vendor series only after its first observation. Missing
            # leading factors stay missing; no unit-factor fallback is permitted.
            values = sorted(series.iter_rows())
            rows, index, current = [], 0, None
            for session in sorted(set(all_dates)):
                while index < len(values) and values[index][0] <= session:
                    current = values[index][1]
                    index += 1
                if current is not None:
                    rows.append({'symbol': security, 'trade_date': session, 'adjust_type': 'hfq', 'factor': str(number(current))})
            if not rows:
                return self.pl.DataFrame()
            return normalize_with_source(self.pl.DataFrame(rows), 'sina', dataset=dataset)
        frame = normalize_with_source(frame, 'tdx_protocol', dataset=dataset)
        from cnequity.domain.symbols import is_etf_symbol
        return frame.with_columns(self.pl.lit('units' if is_etf_symbol(*security.split('.')) else 'shares').alias('volume_unit'))

    def validate(self, task, frame):
        dataset, security = task['dataset'], task['symbol']
        sessions = self.expected_sessions(security, task['start'], task['end'])
        rows = frame.to_dicts()
        require(all(symbol(r['symbol']) == security for r in rows), '源返回了请求外证券。', 'invalid_history_data')
        if dataset == 'adj_factors':
            require(all(number(r['factor']) > 0 for r in rows), '复权因子无效。', 'invalid_history_data')
        else:
            for row in rows:
                require(task['start'] <= str(row['trade_date']) <= task['end'] and str(row['trade_date']) in sessions,
                        '源返回了请求外日期。', 'invalid_history_data')
                normalize(row, '1m' if dataset == 'minute_bars' else '1d', None)

    def publish(self, task, frame, revision=None):
        self.validate(task, frame)
        if revision is None:
            self.put(task['dataset'], frame)
        return {'rows_received': frame.height, **self.review(task)}

    def review(self, task, *, refresh=False):
        """Read stored bars, gather only missing-session evidence, then assess coverage."""
        dataset, security = task['dataset'], task['symbol']
        sessions = self.expected_sessions(security, task['start'], task['end'])
        local = self.load(dataset, security, task['start'], task['end']).to_dicts()
        period = '1m' if dataset == 'minute_bars' else '1d'
        present = {str(r['trade_date']) for r in local}
        candidate = ([{'session_date': d} for d in sessions if d not in present] if dataset == 'adj_factors' else
                     coverage([normalize(r, period, None) for r in local], sessions, period))
        failures = self.collect_evidence(security, [g['session_date'] for g in candidate], refresh=refresh)
        revision = self.lake.snapshot()
        traded = {str(r['trade_date']) for r in local if dataset != 'adj_factors' and (number(r['volume']) > 0 or number(r['amount']) > 0)}
        info = self.session_info(security, task['start'], task['end'], revision, traded=traded,
                                 checked_datasets=(dataset,) if dataset != 'adj_factors' else ())
        expected = [d for d in sessions if not info[d]['not_expected']]
        gaps = ([{'session_date': d, 'missing_count': 1, 'expected_count': 1} for d in expected if d not in present]
                if dataset == 'adj_factors' else coverage([normalize(r, period, revision) for r in local], expected, period))
        for gap in gaps:
            state = info[gap['session_date']]['state']
            gap['reason'] = {'traded': 'missing_bar', 'conflict': 'conflicting_evidence'}.get(state, 'source_absence_unconfirmed')
            gap['evidence'] = info[gap['session_date']]['evidence']
        return {'revision': revision, 'gaps': gaps, 'not_expected': [r for r in info.values() if r['not_expected']],
                'evidence_failures': failures, 'source_window_trading_days': 95 if dataset == 'minute_bars' else None}

    def publish_many(self, pairs):
        """One snapshot per dataset/batch, with failed symbols tracked independently."""
        results, valid = {}, []
        for task, frame in pairs:
            try:
                self.validate(task, frame)
                valid.append((task, frame))
            except Exception as exc:
                results[task['id']] = exc
        if not valid:
            return results
        try:
            frames = [frame for _, frame in valid if not frame.is_empty()]
            revision = self.put(valid[0][0]['dataset'], self.pl.concat(frames, how='diagonal_relaxed')) if frames else self.lake.snapshot()
            for task, frame in valid:
                try:
                    results[task['id']] = self.publish(task, frame, revision)
                except Exception as exc:
                    results[task['id']] = exc
        except Exception as exc:
            for task, _ in valid:
                results[task['id']] = exc
        return results

    def query(self, request):
        # Keep the same snapshot alive across all symbols, factors and export.
        # Snapshot expiry respects this lease, including between load calls.
        with self.lake.catalog() as catalog, catalog.pin_snapshot() as snapshot:
            return self._query(request, snapshot)

    def _query(self, request, snapshot):
        start, end = request['start'], request['end']
        window(start, end, datetime.now(timezone.utc))
        period, adjustment = request.get('period', '1d'), request.get('adjustment', 'none')
        from .bars import PERIODS
        require(period in PERIODS and adjustment in ('none', 'hfq', 'qfq'), '周期或复权参数无效。')
        require(bool(request.get('symbols')), '历史查询须指定证券。')
        base = '1m' if period.endswith('m') else '1d'
        dataset = 'minute_bars' if base == '1m' else 'daily_bars'
        sessions = self.sessions(start, end)
        bounds = (period_bounds(start, period)[0].isoformat(), period_bounds(end, period)[1].isoformat()) if period in ('1w', '1mo', '1q') else (start, end)
        aggregate_sessions = self.sessions(*bounds)
        summaries, all_rows, count = {}, [], 0
        target = request.get('output')
        with export(target) as emit:
            for security in request['symbols']:
                rows = [normalize(r, base, snapshot) for r in self.load(dataset, security, start, end, snapshot).to_dicts()]
                traded = {r['session_date'] for r in rows if number(r['volume']) > 0 or number(r['amount']) > 0}
                info = self.session_info(security, *bounds, snapshot, traded=traded,
                                         checked_datasets=(dataset,) if bounds == (start, end) else ())
                excused = {d for d, r in info.items() if r['not_expected']}
                expected_sessions = [d for d in self.expected_sessions(security, start, end, snapshot) if d not in excused]
                gaps = coverage(rows, expected_sessions, base)
                for gap in gaps:
                    state = info[gap['session_date']]['state']
                    gap['reason'] = {'traded': 'missing_bar', 'conflict': 'conflicting_evidence'}.get(state, 'source_absence_unconfirmed')
                    gap['evidence'] = info[gap['session_date']]['evidence']
                factor_missing, factor_metadata = [], None
                if adjustment != 'none':
                    factors = self.load('adj_factors', security, snapshot=snapshot).sort('trade_date').to_dicts()
                    anchor = factors[-1]['factor'] if factors else None
                    factor_metadata = {'snapshot': snapshot, 'anchor_date': str(factors[-1]['trade_date']) if factors else None,
                                       'anchor': anchor if adjustment == 'qfq' else None,
                                       'sources': sorted({r['source'] for r in factors})}
                    rows, factor_missing = adjusted(rows, {str(r['trade_date']): r['factor'] for r in factors}, adjustment, anchor)
                listed = self.listing(security, snapshot)
                applicable = [d for d in aggregate_sessions if (listed is None or d >= listed) and d not in excused]
                bars = aggregate(rows, period, applicable, optional_sessions=excused)
                period_covered = (period not in ('1w', '1mo', '1q') or set(applicable) <= {r['session_date'] for r in rows})
                summaries[security] = {'gaps': gaps, 'missing_factors': factor_missing,
                                       'factors': factor_metadata, 'listed_on': listed,
                                       'not_expected_sessions': len(sessions) - len(expected_sessions),
                                       'not_expected': [r for d, r in info.items() if start <= d <= end and r['not_expected']],
                                       'complete': not gaps and not factor_missing and period_covered and all(r['complete'] for r in bars)}
                # Exhausting retries is operational metadata, never proof of a suspension.
                summaries[security]['gap_retry_state'] = self.gap_retry_state(dataset, security, start, end)
                for row in bars:
                    count += 1
                    if emit:
                        emit(row)
                    else:
                        require(count <= 10000, '结果超过 10000 根，请指定 --output 导出完整文件。', 'history_export_required')
                        all_rows.append(row)
            result = {'rows': all_rows if not target else None, 'row_count': count, 'snapshot': snapshot,
                      'adjustment': adjustment, 'period': period, 'start': start, 'end': end,
                      'coverage': summaries, 'complete': all(v['complete'] for v in summaries.values())}
            if target:
                result['output'] = target
                result['manifest'] = target + '.manifest.json'
                emit.manifest = result
        return result

    def gap_retry_state(self, dataset, security, start, end):
        import sqlite3
        journal = self.root / 'strathive-sync.sqlite3'
        if not journal.is_file():
            return []
        with sqlite3.connect(f'{journal.as_uri()}?mode=ro', uri=True) as db:
            columns = {r[1] for r in db.execute('PRAGMA table_info(coverage)')}
            if 'gap_attempts' not in columns:
                return []
            reason_column = 'reason' if 'reason' in columns else "''"
            return [{'session_date': d, 'attempts': attempts, 'reason': reason or 'source_absence_unconfirmed',
                     'automatic_retry': reason in ('missing_bar', 'conflicting_evidence') or attempts < self.config.get('gap_retry_limit', 3)}
                    for d, attempts, reason in db.execute(f'''SELECT session_date,gap_attempts,{reason_column} FROM coverage
                        WHERE dataset=? AND symbol=? AND session_date BETWEEN ? AND ? AND complete=0 ORDER BY session_date''',
                        (dataset, security, start, end))]

    def maintain(self, *, retain_days=None, cleanup_grace_hours=24, compact=False, scheduled=False):
        from .maintenance import clean_staging
        from equitylake_core.lock import lake_files
        require(retain_days is None or type(retain_days) is int and retain_days > 0, '保留天数须为正整数。')
        require(type(cleanup_grace_hours) is int and cleanup_grace_hours >= 24, '清理等待期至少为 24 小时。')
        expired, locked, deleted = 0, False, 0
        with writer(self.root, wait=scheduled):
            # Expiration and cleanup must work below the write pause threshold.
            if compact:
                writable(self.root, self.config)
            with self.lake.catalog(read_only=False) as catalog:
                if compact:
                    catalog.merge_small_files()
                if retain_days is not None:
                    cutoff = datetime.now(timezone.utc) - timedelta(days=retain_days)
                    versions = [r[0] for r in catalog.execute('''SELECT snapshot_id FROM ducklake_snapshots('lake')
                        WHERE snapshot_time < ? AND snapshot_id < (SELECT max(snapshot_id) FROM ducklake_snapshots('lake'))''', [cutoff]).fetchall()]
                    # Exclude actual file scans during removal; pinned whole-query
                    # snapshots are independently protected from expiration.
                    with lake_files(self.lake.root, shared=False):
                        expired, locked = catalog.expire_snapshots(versions)
                        deleted = catalog.cleanup_old_files(grace_hours=cleanup_grace_hours)
            staging = clean_staging(self.root, cleanup_grace_hours)
        return {'compacted': compact, 'retain_days': retain_days, 'cleanup_grace_hours': cleanup_grace_hours,
                'expired_snapshots': expired, 'pinned_snapshots_skipped': locked,
                'old_files_removed': deleted, 'old_revisions_expired': bool(expired),
                'history_deleted': False, **staging, **space(self.root, self.config)}


@contextmanager
def export(target):
    """Stream complete results to a new file. Failure never leaves a partial export."""
    if not target:
        yield None
        return
    path = Path(target)
    require(path.suffix in ('.jsonl', '.csv'), '导出文件扩展名须为 .jsonl 或 .csv。')
    manifest = Path(str(path) + '.manifest.json')
    require(not path.exists() and not manifest.exists(), '导出路径已存在，请使用新文件名。')
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix='.history-export-')
    metadata_temp = None
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='') as stream:
            csv_writer = None
            def emit(row):
                nonlocal csv_writer
                if path.suffix == '.jsonl':
                    stream.write(json.dumps(row, ensure_ascii=False) + '\n')
                else:
                    if csv_writer is None:
                        csv_writer = csv.DictWriter(stream, fieldnames=list(row))
                        csv_writer.writeheader()
                    csv_writer.writerow({k: json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v for k, v in row.items()})
            yield emit
            stream.flush()
            os.fsync(stream.fileno())
        meta_fd, metadata_temp = tempfile.mkstemp(dir=path.parent, prefix='.history-manifest-')
        with os.fdopen(meta_fd, 'w', encoding='utf-8') as stream:
            json.dump(emit.manifest, stream, ensure_ascii=False)
        os.link(metadata_temp, manifest)
        try:
            os.link(temporary, path)
        except BaseException:
            manifest.unlink()
            raise
    finally:
        Path(temporary).unlink(missing_ok=True)
        if metadata_temp:
            Path(metadata_temp).unlink(missing_ok=True)


def selftest(config):
    """An installation check in a disposable lake; no live collection or user data."""
    import polars as pl
    with tempfile.TemporaryDirectory(prefix='strathive-history-check-') as temporary:
        backend = Backend({**config, 'root': temporary, 'pause_gb': 0, 'warn_gb': 0}, create=True)
        row = {'symbol': '510300.SH', 'trade_date': date(2026, 11, 23), 'open': '3.123456789123',
               'high': '3.2', 'low': '3.1', 'close': '3.15', 'volume': 100, 'amount': '313.125',
               'volume_unit': 'units', 'source': 'offline_fixture', 'data_version': 'v2',
               'fetched_at': datetime.now(timezone.utc)}
        backend.put('daily_bars', pl.DataFrame([row]))
        query = {'symbols': ['SH.510300'], 'start': '2026-11-23', 'end': '2026-11-23'}
        result = backend.query(query)
        require(result['row_count'] == 1 and result['rows'][0]['open'] == row['open'],
                '历史组件存储样本校验失败。', 'history_selftest_failed')
        missing = backend.query({**query, 'adjustment': 'hfq'})
        require(not missing['complete'] and not missing['rows'], '复权缺口校验失败。', 'history_selftest_failed')
    return {'passed': True, 'live_collection': False, 'checks': ['storage', 'decimal', 'strict_adjustment']}


def execute(request):
    version = verify_version()
    action, config = request['action'], request['config']
    if action == 'doctor':
        import duckdb
        from equitylake_core.extensions import ensure_extensions
        with duckdb.connect() as connection:
            extensions = ensure_extensions(connection)
        from importlib.metadata import version as package_version
        dependencies = {name: package_version(name) for name in ('duckdb', 'polars', 'pyarrow', 'pandas', 'numpy', 'click', 'rich')}
        return {**version, 'extensions': extensions, 'dependencies': dependencies, 'python': sys.version, **space(config['root'], config)}
    if action == 'selftest':
        return selftest(config)
    if action == 'init':
        with writer(config['root']):
            backend = Backend(config, create=True)
        return {**version, 'root': config['root'], 'snapshot': backend.lake.snapshot()}
    backend = Backend(config)
    if action == 'validate':
        return {'initialized': True, 'snapshot': backend.lake.snapshot()}
    if action == 'sync':
        return sync(backend, config, request['request'], datetime.now(timezone.utc))
    if action == 'classify':
        return classify_gaps(backend, config, request['request'], datetime.now(timezone.utc))
    if action == 'bars':
        return backend.query(request)
    if action == 'calendar':
        return backend.sessions('2016-01-01', f'{datetime.now(SHANGHAI).year}-12-31')
    if action == 'inspect':
        from dataclasses import asdict
        return {'datasets': [asdict(s) for s in backend.lake.summary()], 'revisions': backend.lake.revisions(), **space(config['root'], config)}
    if action == 'maintain':
        return backend.maintain(**{k: request[k] for k in ('retain_days', 'cleanup_grace_hours', 'compact', 'scheduled') if k in request})
    raise LedgerError('invalid_input', '未知历史操作。')


def main():
    request, response = map(Path, sys.argv[1:])
    try:
        result = {'ok': True, 'data': execute(json.loads(request.read_text(encoding='utf-8')))}
    except Exception as exc:
        result = {'ok': False, 'error': exc.code if isinstance(exc, LedgerError) else 'history_backend_failed', 'message': str(exc)}
    response.write_text(json.dumps(result, default=lambda value: value.isoformat() if hasattr(value, 'isoformat') else str(value), ensure_ascii=False), encoding='utf-8')


if __name__ == '__main__':
    main()
