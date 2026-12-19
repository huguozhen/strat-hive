"""Runs only in the isolated, pinned CNEquity environment."""
from collections import defaultdict
from contextlib import ExitStack, contextmanager, nullcontext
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
from .sync import space, sync, writable, writer
from .directory import last_session_bound
from strathive.data.indices import is_index


def placeholder(row):
    return (row.get('source') == 'tdx_protocol'
            and number(row['volume']) == number(row['amount']) == 0
            and len({number(row[k]) for k in ('open', 'high', 'low', 'close')}) == 1)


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


class HistoryReader:
    """Read through one connection and snapshot, on the calling thread."""

    def __init__(self, backend, catalog, snapshot):
        self.backend, self.catalog, self.snapshot = backend, catalog, snapshot

    def read(self, dataset, securities, start=None, end=None, columns=None):
        from duckdb import CatalogException
        from equitylake_core.read import empty, load

        spec = self.backend.lake.registry[dataset]
        names = [vendor_symbol(security) for security in securities]
        key = self.backend.pl.col('symbol')
        where = key == names[0] if len(names) == 1 else key.is_in(names)
        try:
            return load(self.catalog, spec, start=start, end=end, columns=columns,
                        snapshot=self.snapshot, where=where)
        except CatalogException as exc:
            # A table can exist at the head without existing at this snapshot.
            if f'Table with name {dataset} does not exist at version' not in str(exc):
                raise
            frame = empty(self.catalog, spec)
            return frame if columns is None else frame.select(columns)

    def one(self, dataset, security, start=None, end=None):
        return self.read(dataset, [security], start, end)

    def task_frames(self, dataset, tasks, columns=None):
        """Coalesce equal windows without expanding individual task ranges."""
        windows = defaultdict(list)
        for task in tasks:
            windows[task['start'], task['end']].append(task)
        for (start, end), group in windows.items():
            frame = self.read(dataset, [task['symbol'] for task in group], start, end, columns)
            by_symbol = frame.partition_by('symbol', as_dict=True)
            empty = frame.clear()
            for task in group:
                yield task['id'], by_symbol.get((vendor_symbol(task['symbol']),), empty)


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
        for name in ('daily_bars', 'minute_bars', 'adj_factors', 'instruments', 'trading_calendar', 'etf_profiles',
                     'index_bars'):
            columns = dict(core_spec(name).columns)
            # Decimal strings retain the provider's usable decimal representation without
            # imposing a fixed DECIMAL scale or another float roundtrip in our storage.
            for column in (*NUMBERS, 'pre_close', 'factor'):
                if column in columns:
                    columns[column] = 'VARCHAR'
            if name in ('daily_bars', 'minute_bars', 'index_bars'):
                columns['volume_unit'] = 'VARCHAR'
            specs.append(core_spec(name, columns=columns))
        specs.append(DatasetSpec('session_evidence', columns={
            'symbol': 'VARCHAR', 'trade_date': 'DATE', 'state': 'VARCHAR', 'source': 'VARCHAR',
            'evidence_ref': 'VARCHAR', 'detail': 'VARCHAR', 'fetched_at': 'TIMESTAMPTZ', 'data_version': 'VARCHAR'},
            key=('symbol', 'trade_date', 'source'), time='trade_date', partition='year'))
        specs.append(DatasetSpec('instrument_versions', columns={
            'symbol': 'VARCHAR', 'observed_on': 'DATE', 'name': 'VARCHAR', 'prev_symbol': 'VARCHAR',
            'source': 'VARCHAR', 'data_version': 'VARCHAR', 'fetched_at': 'TIMESTAMPTZ'},
            key=('symbol', 'observed_on'), time='observed_on', partition='year'))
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

    def reference(self, explicit=None, *, lock=False):
        from cnequity.adapters.tdx_protocol.client import fetch_instruments, fetch_trading_calendar, normalize_with_source
        from cnequity.adapters.exchange.etf_profiles import fetch_exchange_etf_profiles
        now = datetime.now(SHANGHAI)
        calendar = fetch_trading_calendar(date(2016, 1, 1), date(now.year, 12, 31))
        with writer(self.root, wait=True) if lock else nullcontext():
            self.put('trading_calendar', normalize_with_source(calendar, 'exchange_calendar', dataset='trading_calendar'))
        if explicit:
            from strathive.data.indices import is_index
            explicit = [s for s in explicit if not is_index(symbol(s))]
            if not explicit:
                return
            # Explicit scope can be sampled without downloading the entire current directory.
            from cnequity.domain.symbols import is_etf_symbol
            existing = set(self.lake.load('instruments')['symbol'].to_list())
            rows = [{'symbol': vendor_symbol(s), 'name': '', 'exchange': symbol(s).split('.')[0],
                     'asset_type': 'etf' if is_etf_symbol(*vendor_symbol(s).split('.')) else 'stock'} for s in explicit if vendor_symbol(s) not in existing]
            if rows:
                frame = self.pl.DataFrame(rows)
                self.put('instruments', normalize_with_source(frame, 'explicit_scope', dataset='instruments'))
            return
        if lock:
            instruments = self.bulk_instruments(now.date())
        else:
            instruments = normalize_with_source(fetch_instruments(config=self.native), 'tdx_protocol', dataset='instruments')
        import httpx
        with httpx.Client(verify=ssl.create_default_context(), timeout=30, headers={'User-Agent': 'Mozilla/5.0'}) as client:
            profiles, _ = fetch_exchange_etf_profiles(self.native, now.date(), client=client)
        profiles = normalize_with_source(profiles, 'exchange', dataset='etf_profiles')
        require(profiles.height > 0, '交易所 ETF 目录为空。', 'history_reference_failed')
        if lock:
            require(set(profiles['exchange']) == {'SH', 'SZ'},
                    '交易所 ETF 目录仅部分返回。', 'history_reference_failed')
        # Only positively identified exchange ETFs join stocks. LOF classification is not inferred.
        funds = profiles.select('symbol', 'name', 'exchange', 'list_date', 'source', 'data_version', 'fetched_at').with_columns(self.pl.lit('etf').alias('asset_type'))
        instruments = self.pl.concat([instruments.filter(self.pl.col('asset_type') == 'stock'), funds], how='diagonal_relaxed')
        scope = self.root / 'current-symbols.json'
        active = instruments
        if lock:
            active = instruments.filter(
                self.pl.col('delist_date').is_null() | (self.pl.col('delist_date') > now.date())
                | ((self.pl.col('delist_date') == now.date()) & (self.pl.col('source') != 'baostock')))
        with writer(self.root, wait=True) if lock else nullcontext():
            from .directory import observations
            previous = self.lake.load('instruments')
            # A live feed must not erase previously verified removals or reactivate them.
            retired = {r['symbol'] for r in previous.iter_rows(named=True)
                       if r['delist_date'] and r['source'] in ('exchange_notice', 'baostock')
                       and r['delist_date'] <= now.date()}
            if retired:
                instruments = instruments.filter(~self.pl.col('symbol').is_in(sorted(retired)))
                active = active.filter(~self.pl.col('symbol').is_in(sorted(retired)))
            observations(self, previous)
            observations(self, instruments)
            self.put('etf_profiles', profiles)
            self.put('instruments', instruments)
            temporary = scope.with_suffix('.tmp')
            temporary.write_text(json.dumps([symbol(s) for s in active['symbol'].to_list()]))
            os.replace(temporary, scope)

    def bulk_instruments(self, as_of):
        from cnequity.adapters.tdx_protocol.client import normalize_with_source
        from cnequity.domain.symbols import is_all_a_symbol
        from .daily_sources import baostock

        instruments = []
        for row in baostock('instruments', str(as_of)):
            market, _, code = row['code'].upper().partition('.')
            if market not in ('SH', 'SZ') or row['type'] != '1' or not is_all_a_symbol(code, market):
                continue
            instruments.append({'symbol': f'{code}.{market}', 'name': row['code_name'], 'exchange': market,
                                'asset_type': 'stock', 'list_date': day(row['ipoDate']) if row.get('ipoDate') else None,
                                'delist_date': day(row['outDate']) if row.get('outDate') else None})
        require({r['exchange'] for r in instruments} == {'SH','SZ'},
                'BaoStock 沪深股票目录仅部分返回。', 'history_reference_failed')
        return normalize_with_source(self.pl.DataFrame(instruments), 'baostock', dataset='instruments')

    def universe(self):
        scope = self.root / 'current-symbols.json'
        require(scope.is_file(), '当前证券清单尚未初始化。', 'history_reference_failed')
        return json.loads(scope.read_text())

    def daily_spans(self):
        active = set(self.universe())
        columns = ('symbol', 'asset_type', 'list_date', 'delist_date', 'source')
        for row in self.lake.load('instruments', columns=columns).iter_rows(named=True):
            if row['asset_type'] not in ('stock', 'etf') or not row['symbol'].endswith(('.SH', '.SZ')):
                continue
            security = symbol(row['symbol'])
            first, last = row['list_date'], last_session_bound(row)
            if security in active or first and last:
                yield security, row['asset_type'], first, last

    def daily_universe(self, session):
        date = day(session)
        return {s: kind for s, kind, first, last in self.daily_spans()
                if (not first or first <= date) and (not last or date <= last)}

    def repair_eligible(self, item):
        if not hasattr(self, '_repair_spans'):
            self._repair_spans = {s: (kind, a, b) for s, kind, a, b in self.daily_spans()}
        kind, first, last = self._repair_spans.get(item['symbol'], (None, None, None))
        date = day(item['start'])
        return kind == item['kind'] and (not first or first <= date) and (not last or date <= last)

    def repair_cells(self, gaps):
        """Read only the requested keys from a single snapshot. Keep existing exemption rules."""
        if not gaps:
            return
        dates = [g['session_date'] for g in gaps]
        codes = sorted({g['symbol'] for g in gaps})
        with self.reader() as reader:
            rows = reader.read('daily_bars', codes, min(dates), max(dates))
            keys = {(g['symbol'], g['session_date']) for g in gaps}
            existing = {}
            for row in rows.iter_rows(named=True):
                key = symbol(row['symbol']), str(row['trade_date'])
                if key in keys:
                    existing[key] = row
            excuses = self._exemptions(reader, {k for k in keys if k not in existing or placeholder(existing[k])})
        for gap in gaps:
            key = gap['symbol'], gap['session_date']
            yield gap, existing.get(key), excuses.get(key)

    def daily_coverage(self, securities, session):
        if not securities:
            return {}, {}
        with self.reader() as reader:
            bars = {symbol(row['symbol']): row for row in
                    reader.read('daily_bars', sorted(securities), session, session).iter_rows(named=True)}
            targets = {(s, session) for s in securities if s not in bars or placeholder(bars[s])}
            return bars, {s: reason for (s, _), reason in self._exemptions(reader, targets).items()}

    def _exemptions(self, reader, targets):
        """Read evidence once per window. Minute trades can veto an exemption, never establish one."""
        from .evidence import EXCUSED, classify, valid_reference

        if not targets:
            return {}
        securities = sorted({s for s, _ in targets})
        dates = [d for _, d in targets]
        observations = defaultdict(list)
        frame = reader.read('session_evidence', securities, min(dates), max(dates))
        for row in frame.iter_rows(named=True):
            key = symbol(row['symbol']), str(row['trade_date'])
            if key in targets and row['state'] in (EXCUSED | {'traded'}) and valid_reference(self.root, row):
                observations[key].append(row)
        candidates = defaultdict(dict)
        for (security, session), evidence in observations.items():
            verdict = classify([session], evidence, is_fund=self.is_fund(security))[session]
            if verdict['not_expected']:
                candidates[session][security] = verdict['state']
        excused = {}
        for session, codes in candidates.items():
            minute = reader.read('minute_bars', sorted(codes), session, session, ('symbol', 'volume', 'amount'))
            traded = {symbol(s) for s, v, a in minute.iter_rows() if number(v) > 0 or number(a) > 0}
            for security in codes.keys() - traded:
                excused[security, session] = codes[security]
        return excused

    def record_bulk_halts(self, securities, session, raw, now):
        from .evidence import archive

        names = {vendor_symbol(s) for s in securities}
        # Positive daily and minute transactions always veto an exemption.
        payload = [r for r in raw if symbol(r['code']) in securities]
        request = {'symbol': None, 'start': session, 'end': session,
                   'observations': [[name, session, 'suspended'] for name in sorted(names)]}
        reference = archive(self.root, 'baostock_status', request, json.dumps(payload, sort_keys=True).encode())
        self.put('session_evidence', self.pl.DataFrame([
            {'symbol': name, 'trade_date': day(session), 'state': 'suspended', 'source': 'baostock_status',
             'evidence_ref': reference, 'detail': 'daily_cross_section', 'fetched_at': now, 'data_version': 'v1'}
            for name in sorted(names)]))

    def prefetch_daily_evidence(self, security, session):
        # Let the existing source rules and request budget govern the isolated fallback.
        self.collect_evidence(security, [session], lock=True)

    def repair_daily(self, securities, session):
        from cnequity.adapters.tdx_protocol.client import fetch_daily_bars, normalize_with_source

        session_day = day(session)
        frame = fetch_daily_bars([vendor_symbol(s) for s in securities],
                                session_day, session_day, config=self.native, backfill=True)
        frame = normalize_with_source(frame, 'tdx_protocol', dataset='daily_bars')
        bars = {}
        for row in frame.iter_rows(named=True):
            security = symbol(row['symbol'])
            require(security in securities and row['trade_date'] == session_day, 'TDX 返回范围外行情。', 'invalid_history_data')
            row['volume_unit'] = 'units' if self.is_fund(security) else 'shares'
            if normalize(row, '1d', None)['volume']:
                bars[security] = row
        return bars

    def factor_inputs(self, session, prior):
        names = sorted(self.daily_universe(session))
        if not names:
            return set(), {}
        with self.reader() as reader:
            bars = {symbol(row[0]) for row in reader.read('daily_bars', names, session, session, ('symbol',)).iter_rows()}
            minutes = sorted(s for s in set(self.config.get('minute_symbols', [])) if not is_index(s))
            if minutes:
                bars.update(symbol(row[0]) for row in reader.read('minute_bars', minutes, session, session, ('symbol',)).iter_rows())
            factors = {(symbol(row['symbol']), str(row['trade_date'])): row for row in reader.read(
                       'adj_factors', names, prior, session, ('symbol','trade_date','factor','source')).iter_rows(named=True)}
        return bars, factors

    def factor_series(self, security):
        from cnequity.adapters.sina.adj_factors import fetch_adj_factor_series
        import httpx

        with httpx.Client(verify=ssl.create_default_context(), timeout=8) as client:
            frame = fetch_adj_factor_series(vendor_symbol(security), 'hfq', config=self.native, client=client)
        rows = sorted((str(date), value) for date, value in frame.iter_rows())
        require(rows, '新浪没有有效因子锚点。', 'history_source_not_ready')
        return tuple(zip(*rows, strict=True))

    def backfill_symbols(self, start, end):
        return {symbol(s) for s in self.lake.load('daily_bars', start=start, end=end,
                                                columns=('symbol',))['symbol'].unique()}

    def missing_factor_dates(self, securities, start, end):
        keys = ('symbol', 'trade_date')
        with self.reader() as reader:
            bars = reader.read('daily_bars', securities, start, end, keys)
            minutes = sorted(set(securities) & set(self.config.get('minute_symbols', ())))
            if minutes:
                bars = self.pl.concat([bars, reader.read('minute_bars', minutes, start, end, keys)]).unique()
            factors = reader.read('adj_factors', securities, start, end, keys)
        missing = {security: [] for security in securities}
        for name, session in bars.join(factors, on=list(keys), how='anti').sort('trade_date').iter_rows():
            missing[symbol(name)].append(str(session))
        return missing

    def backfill_inventory(self, start, end):
        rows = {}
        for dataset in ('daily_bars', 'adj_factors'):
            summary = next((s for s in self.lake.summary() if s.dataset == dataset), None)
            rows[dataset] = self.lake.load(dataset, start=start, end=end, columns=('symbol',)).height if summary else 0
        return {**rows, 'current_symbols': len(self.universe()), **space(self.root, self.config)}

    def listing(self, security, snapshot=None):
        rows = self.load('instruments', security, snapshot=snapshot).to_dicts()
        return str(rows[0]['list_date']) if rows and rows[0].get('list_date') else None

    def expected_sessions(self, security, start, end, snapshot=None):
        with self.reader(snapshot) as reader:
            first, last = self.lifetime_on(reader, [security]).get(symbol(security), ('', '9999'))
            return [d for d in self.sessions(start, end) if first <= d <= last]

    def is_fund(self, security):
        from cnequity.domain.symbols import is_etf_symbol
        return is_etf_symbol(*vendor_symbol(security).split('.'))

    def session_info(self, security, start, end, snapshot=None, *, traded=(), checked_datasets=()):
        with self.reader(snapshot) as reader:
            first, last = self.lifetime_on(reader, [security]).get(symbol(security), ('', '9999'))
            sessions = [d for d in self.sessions(start, end) if first <= d <= last]
            return self._session_info(reader, security, start, end, sessions, traded, checked_datasets)

    def _session_info(self, reader, security, start, end, sessions, traded, checked_datasets):
        from .evidence import classify, valid_reference
        observations = reader.one('session_evidence', security, start, end).to_dicts()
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
            columns = ('trade_date', 'volume', 'amount')
            for row in reader.read(dataset, [security], min(unresolved), max(unresolved), columns).to_dicts():
                if number(row['volume']) > 0 or number(row['amount']) > 0:
                    traded.add(str(row['trade_date']))
        return classify(sessions, observations, traded=traded, is_fund=self.is_fund(security))

    def collect_evidence(self, security, sessions, *, refresh=False, lock=False):
        from .evidence import Collector
        if is_index(security) or not sessions or not self.config.get('evidence_enabled', True):
            return []
        if not hasattr(self, '_evidence_collector'):
            self._evidence_collector = Collector(self)
        previous = self.load('session_evidence', security, min(sessions), max(sessions)).to_dicts()
        rows, failures = self._evidence_collector.collect(security, sessions, is_fund=self.is_fund(security),
                                                         previous=previous, refresh=refresh)
        if rows:
            with writer(self.root, wait=True) if lock else nullcontext():
                self.put('session_evidence', self.pl.DataFrame(rows))
        return failures

    @contextmanager
    def reader(self, snapshot=None):
        from equitylake_core.lock import lake_operation
        with lake_operation(self.lake.root), self.lake.catalog() as catalog, catalog.pin_snapshot(snapshot) as version:
            yield HistoryReader(self, catalog, version)

    def load(self, dataset, security, start=None, end=None, snapshot=None):
        with self.reader(snapshot) as reader:
            return reader.one(dataset, security, start, end)

    def listed_on(self, reader, securities):
        return {security: span[0] for security, span in self.lifetime_on(reader, securities).items()}

    def lifetime_on(self, reader, securities):
        spans = {}
        columns = ('symbol', 'list_date', 'delist_date', 'source', 'asset_type')
        for row in reader.read('instruments', securities, columns=columns).iter_rows(named=True):
            last = last_session_bound(row)
            spans.setdefault(symbol(row['symbol']), (str(row['list_date']) if row['list_date'] else '',
                                                     str(last) if last else '9999'))
        return spans

    def put(self, dataset, frame, *, message=None):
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
            commit = write.commit(message=message)
        return commit.snapshot if commit else self.lake.snapshot()

    def fetch_batch(self, tasks, pool):
        dates = {}
        if tasks[0]['dataset'] == 'adj_factors':
            try:
                with self.reader() as reader:
                    columns = ('symbol', 'trade_date')
                    for key, frame in reader.task_frames('daily_bars', tasks, columns):
                        dates[key] = set(frame['trade_date'])
                    if reader.catalog.has_table('minute_bars'):
                        # Minute history is much denser than daily bars.
                        for offset in range(0, len(tasks), 8):
                            for key, frame in reader.task_frames('minute_bars', tasks[offset:offset + 8], columns):
                                dates[key].update(frame['trade_date'])
            except Exception:
                # A combined read can fail before identifying an affected symbol.
                # Fall back to individual reads so healthy symbols still progress.
                dates.clear()

        def fetch(task):
            try:
                if task['id'] in dates:
                    return self.fetch(task, base_dates=dates[task['id']]), None
                return self.fetch(task), None
            except Exception as exc:
                return None, exc

        return list(pool.map(fetch, tasks))

    def fetch(self, task, *, base_dates=None):
        from cnequity.adapters.tdx_protocol.client import fetch_daily_bars, fetch_minute_bars, normalize_with_source
        security, start, end = vendor_symbol(task['symbol']), day(task['start']), day(task['end'])
        dataset = task['dataset']
        if dataset == 'minute_bars' and is_index(task['symbol']):
            from .minutes import supplement
            return supplement(self, task, self.pl.DataFrame())
        if dataset == 'daily_bars':
            frame = fetch_daily_bars([security], start, end, backfill=True, config=self.native)
        elif dataset == 'minute_bars':
            # Do not clamp an older request and then claim the requested window is covered.
            fallback = getattr(self, 'gateway', None) and task['symbol'] in self.config.get('minute_symbols', [])
            def load_tdx():
                frame, failed = fetch_minute_bars([security], start, end, frequency='1m', backfill=True,
                                                config=self.native, require_complete=False, workers=1)
                require(not failed or frame.height > 0, '分钟源返回失败。', 'history_source_failed')
                if not frame.height:
                    return frame
                from strathive.data.minutes import unit
                return normalize_with_source(frame, 'tdx_protocol', dataset=dataset).with_columns(
                    self.pl.lit(unit(task['symbol'])).alias('volume_unit'))
            if fallback:
                from .minutes import supplement
                return supplement(self, task, self.pl.DataFrame(), load_tdx=load_tdx)
            return load_tdx()
        else:
            from cnequity.adapters.sina.adj_factors import fetch_adj_factor_series
            import httpx
            all_dates = base_dates
            if all_dates is None:
                with self.reader() as reader:
                    all_dates = set()
                    for bars in ('daily_bars', 'minute_bars'):
                        dates = reader.read(bars, [task['symbol']], start, end, ('trade_date',))
                        all_dates.update(dates['trade_date'])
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
            for session in sorted(all_dates):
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

    def validate(self, task, frame, *, sessions=None):
        dataset, security = task['dataset'], task['symbol']
        rows = frame.to_dicts()
        require(all(symbol(r['symbol']) == security for r in rows), '源返回了请求外证券。', 'invalid_history_data')
        if dataset == 'adj_factors':
            require(all(number(r['factor']) > 0 for r in rows), '复权因子无效。', 'invalid_history_data')
        else:
            if sessions is None:
                sessions = self.expected_sessions(security, task['start'], task['end'])
            sessions = set(sessions)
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
        start, end = task['start'], task['end']
        with self.reader() as reader:
            first, last = self.lifetime_on(reader, [security]).get(symbol(security), ('', '9999'))
            sessions = [d for d in self.sessions(start, end) if first <= d <= last]
            local = reader.one(dataset, security, start, end)
            candidate, traded = self._review_inputs(dataset, local, sessions)
            if not candidate or not self.config.get('evidence_enabled', True):
                return self._receipt(reader, task, sessions, candidate, traded, [])
        failures = self.collect_evidence(security, [g['session_date'] for g in candidate], refresh=refresh)
        with self.reader() as reader:
            return self._receipt(reader, task, sessions, candidate, traded, failures)

    @staticmethod
    def _review_inputs(dataset, local, sessions):
        rows = local.to_dicts()
        if dataset == 'adj_factors':
            present = {str(row['trade_date']) for row in rows}
            return [{'session_date': d, 'missing_count': 1, 'expected_count': 1}
                    for d in sessions if d not in present], set()
        period = '1m' if dataset == 'minute_bars' else '1d'
        bars = [normalize(row, period, None) for row in rows]
        traded = {bar['session_date'] for bar in bars if bar['volume'] > 0 or number(bar['amount']) > 0}
        return coverage(bars, sessions, period), traded

    def _receipt(self, reader, task, sessions, candidate, traded, failures):
        dataset = task['dataset']
        info = self._session_info(reader, task['symbol'], task['start'], task['end'], sessions, traded,
                                  (dataset,) if dataset != 'adj_factors' else ())
        gaps = [gap for gap in candidate if not info[gap['session_date']]['not_expected']]
        for gap in gaps:
            state = info[gap['session_date']]['state']
            gap['reason'] = {'traded': 'missing_bar', 'conflict': 'conflicting_evidence'}.get(state, 'source_absence_unconfirmed')
            gap['evidence'] = info[gap['session_date']]['evidence']
        return {'revision': reader.snapshot, 'gaps': gaps, 'not_expected': [r for r in info.values() if r['not_expected']],
                'evidence_failures': failures, 'source_error': task.get('source_error'),
                'source_window_trading_days': 95 if dataset == 'minute_bars' and not is_index(task['symbol']) else None}

    def publish_many(self, pairs):
        """One snapshot per dataset/batch, with failed symbols tracked independently."""
        if not pairs:
            return {}
        results, valid, calendars = {}, [], {}
        try:
            with self.reader() as reader:
                listed = self.lifetime_on(reader, [task['symbol'] for task, _ in pairs])
        except Exception as exc:
            return {task['id']: exc for task, _ in pairs}
        for task, frame in pairs:
            try:
                bounds = task['start'], task['end']
                if bounds not in calendars:
                    calendars[bounds] = self.sessions(*bounds)
                first, last = listed.get(symbol(task['symbol']), ('', '9999'))
                sessions = [d for d in calendars[bounds] if first <= d <= last]
                self.validate(task, frame, sessions=sessions)
                valid.append((task, frame, sessions))
            except Exception as exc:
                results[task['id']] = exc
        if not valid:
            return results
        try:
            dataset = valid[0][0]['dataset']
            frames = [frame for _, frame, _ in valid if not frame.is_empty()]
            revision = self.put(dataset, self.pl.concat(frames, how='diagonal_relaxed')) if frames else self.lake.snapshot()
            self._review_batch(dataset, valid, revision, results)
        except Exception as exc:
            for task, _, _ in valid:
                results.setdefault(task['id'], exc)
        return results

    def _review_batch(self, dataset, valid, revision, results):
        with ExitStack() as scope:
            reader = scope.enter_context(self.reader(revision))
            local = {}
            if dataset != 'minute_bars':
                try:
                    local = dict(reader.task_frames(dataset, [task for task, _, _ in valid]))
                except Exception:
                    # An unreadable window must not fail unrelated receipts.
                    pass
            for task, frame, sessions in valid:
                key, security = task['id'], task['symbol']
                try:
                    if reader is None:
                        reader = scope.enter_context(self.reader())
                    stored = local.pop(key, None)
                    if stored is None:
                        stored = reader.one(dataset, security, task['start'], task['end'])
                    candidate, traded = self._review_inputs(dataset, stored, sessions)
                    failures = []
                    if candidate and self.config.get('evidence_enabled', True):
                        # A newly published observation can change this receipt
                        # and subsequent receipts in the same batch.
                        scope.close()
                        reader = None
                        failures = self.collect_evidence(security, [g['session_date'] for g in candidate])
                        reader = scope.enter_context(self.reader())
                    receipt = self._receipt(reader, task, sessions, candidate, traded, failures)
                    results[key] = {'rows_received': frame.height, **receipt}
                except Exception as exc:
                    results[key] = exc

    def query(self, request):
        # Keep the same snapshot alive across all symbols, factors and export.
        # Snapshot expiry respects this lease, including between load calls.
        snapshot, lease = request.get('snapshot'), request.get('lease_seconds')
        with ExitStack() as stack:
            try:
                reader = stack.enter_context(self.reader(snapshot))
            except Exception as exc:
                if snapshot is not None and 'expired or does not exist' in str(exc):
                    raise LedgerError('snapshot_expired', f'历史快照 {snapshot} 已过期，请重新查询。') from exc
                raise
            if lease:
                # Paged readers come back between calls; maintenance skips a leased snapshot until it lapses.
                self.lease(reader.snapshot, lease)
            return self._query(request, reader)

    def leases(self, now=None):
        now = now or datetime.now(timezone.utc)
        try:
            held = json.loads((self.root / 'snapshot-leases.json').read_text(encoding='utf-8'))
        except (FileNotFoundError, ValueError):
            return {}
        return {int(k): v for k, v in held.items() if datetime.fromisoformat(v) > now}

    def lease(self, snapshot, seconds):
        require(type(seconds) is int and 0 < seconds <= 86400, '快照租约为 1-86400 秒。')
        now = datetime.now(timezone.utc)
        held = self.leases(now)
        until = (now + timedelta(seconds=seconds)).isoformat()
        held[int(snapshot)] = max(held.get(int(snapshot), until), until)
        path = self.root / 'snapshot-leases.json'
        temporary = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
        temporary.write_text(json.dumps({str(k): v for k, v in held.items()}), encoding='utf-8')
        os.replace(temporary, path)

    def _query(self, request, reader):
        snapshot = reader.snapshot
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
        aggregate_sessions = sessions if bounds == (start, end) else self.sessions(*bounds)
        summaries, all_rows, count = {}, [], 0
        target = request.get('output')
        lifetimes = self.lifetime_on(reader, request['symbols'])
        from strathive.data.indices import is_index
        from . import index_bars
        indices = [s for s in request['symbols'] if is_index(symbol(s))]
        if base == '1m':
            indices = []  # exchange index minutes share the regular grid
        index_first = {}
        if indices:
            for row in reader.read(index_bars.DATASET, indices, columns=('symbol', 'trade_date')).group_by('symbol').agg(
                    first=self.pl.col('trade_date').min()).iter_rows(named=True):
                index_first[symbol(row['symbol'])] = str(row['first'])
        with export(target) as emit:
            for security in request['symbols']:
                if security in indices:
                    # Index levels are points, not per-share prices: no factors, no listing or halt evidence.
                    rows = index_bars.query(reader, security, start, end)
                    first = index_first.get(symbol(security))
                    applicable = [d for d in aggregate_sessions if first and first <= d]
                    expected_sessions = [d for d in sessions if first and first <= d]
                    gaps = coverage(rows, expected_sessions, base)
                    for gap in gaps:
                        gap['reason'] = 'missing_bar'
                    bars = index_bars.aggregate(rows, period, applicable)
                    covered = period not in ('1w', '1mo', '1q') or set(applicable) <= {r['session_date'] for r in rows}
                    summaries[security] = {'kind': 'index', 'gaps': gaps, 'missing_factors': [], 'factors': None,
                                           'listed_on': None, 'index_first_stored': first,
                                           'adjustment_note': None if adjustment == 'none' else 'index_levels_not_adjusted',
                                           'not_expected_sessions': len(sessions) - len(expected_sessions), 'not_expected': [],
                                           'complete': bool(first) and not gaps and covered and all(r['complete'] for r in bars),
                                           'gap_retry_state': None}
                    for row in bars:
                        count += 1
                        if emit:
                            emit(row)
                        else:
                            require(count <= 10000, '结果超过 10000 根，请指定 --output 导出完整文件。', 'history_export_required')
                            all_rows.append(row)
                    continue
                first, last = lifetimes.get(symbol(security), ('', '9999'))
                # Keep legacy out-of-lifetime observations in storage for audit only.
                rows = [normalize(r, base, snapshot) for r in reader.one(dataset, security, start, end).to_dicts()
                        if first <= str(r['trade_date']) <= last]
                traded = {r['session_date'] for r in rows if number(r['volume']) > 0 or number(r['amount']) > 0}
                applicable = [d for d in aggregate_sessions if first <= d <= last]
                info = self._session_info(reader, security, *bounds, applicable, traded,
                                          (dataset,) if bounds == (start, end) else ())
                excused = {d for d, r in info.items() if r['not_expected']}
                if base == '1d':
                    # Unconfirmed placeholders remain gaps. Only evidence can excuse the date.
                    rows = [r for r in rows if not placeholder(r)]
                expected_sessions = [d for d in sessions if first <= d <= last and d not in excused]
                gaps = coverage(rows, expected_sessions, base)
                for gap in gaps:
                    state = info[gap['session_date']]['state']
                    gap['reason'] = {'traded': 'missing_bar', 'conflict': 'conflicting_evidence'}.get(state, 'source_absence_unconfirmed')
                    gap['evidence'] = info[gap['session_date']]['evidence']
                factor_missing, factor_metadata = [], None
                if adjustment != 'none' and not is_index(security):
                    factors = reader.one('adj_factors', security).sort('trade_date').to_dicts()
                    anchor = factors[-1]['factor'] if factors else None
                    factor_metadata = {'snapshot': snapshot, 'anchor_date': str(factors[-1]['trade_date']) if factors else None,
                                       'anchor': anchor if adjustment == 'qfq' else None,
                                       'sources': sorted({r['source'] for r in factors})}
                    rows, factor_missing = adjusted(rows, {str(r['trade_date']): r['factor'] for r in factors}, adjustment, anchor)
                applicable = [d for d in applicable if d not in excused]
                bars = aggregate(rows, period, applicable, optional_sessions=excused)
                period_covered = (period not in ('1w', '1mo', '1q') or set(applicable) <= {r['session_date'] for r in rows})
                segments = []
                for row in rows:
                    identity = (row['source'],row.get('volume_unit'))
                    if not segments or (segments[-1]['source'],segments[-1]['volume_unit']) != identity:
                        segments.append(dict(source=identity[0],volume_unit=identity[1],start=row['interval_start']))
                    segments[-1]['end'] = row['interval_end']
                summaries[security] = {'source_segments': segments, 'gaps': gaps, 'missing_factors': factor_missing,
                                       'factors': factor_metadata, 'listed_on': first or None,
                                       'listing_end_inclusive': last if last != '9999' else None,
                                       'outside_listing': [d for d in sessions if not first <= d <= last],
                                       'not_expected_sessions': len(sessions) - len(expected_sessions),
                                       'not_expected': [r for d, r in info.items() if start <= d <= end and r['not_expected']],
                                       'complete': not gaps and not factor_missing and period_covered and all(r['complete'] for r in bars)}
                if is_index(security):
                    summaries[security].update(kind='index', adjustment_note='index_levels_not_adjusted'
                                               if adjustment != 'none' else None)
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
            rows = {d: {'session_date': d, 'attempts': attempts, 'reason': reason or 'source_absence_unconfirmed',
                     'automatic_retry': reason in ('missing_bar', 'conflicting_evidence') or attempts < self.config.get('gap_retry_limit', 3)}
                    for d, attempts, reason in db.execute(f'''SELECT session_date,gap_attempts,{reason_column} FROM coverage
                        WHERE dataset=? AND symbol=? AND session_date BETWEEN ? AND ? AND complete=0 ORDER BY session_date''',
                        (dataset, security, start, end))}
            if dataset == 'daily_bars' and db.execute("SELECT 1 FROM sqlite_master WHERE name='daily_gap'").fetchone():
                for d, attempts, reason, due in db.execute('''
                    SELECT session_date,attempts,reason,due_at FROM daily_gap
                    WHERE symbol=? AND session_date BETWEEN ? AND ?''', (security,start,end)):
                    rows[d] = {'session_date': d, 'attempts': attempts, 'reason': reason,
                               'automatic_retry': bool(due), 'retry_at': due or None}
            return [rows[d] for d in sorted(rows)]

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
                        leased = self.leases()
                        versions = [v for v in versions if v not in leased]
                        expired, locked = catalog.expire_snapshots(versions)
                        deleted = catalog.cleanup_old_files(grace_hours=cleanup_grace_hours)
            staging = clean_staging(self.root, cleanup_grace_hours)
        return {'compacted': compact, 'retain_days': retain_days, 'cleanup_grace_hours': cleanup_grace_hours,
                'expired_snapshots': expired, 'pinned_snapshots_skipped': locked,
                'leased_snapshots_kept': sorted(self.leases()) if retain_days is not None else [],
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
    backend.gateway = request.get('gateway')
    if action == 'extend_preview':
        from .extension import preview
        return preview(backend,datetime.now(timezone.utc),**request['request'])
    if action in ('migration_status', 'migration_change'):
        from . import migration
        if action == 'migration_status':
            return migration.status(backend.root, **request['request'])
        return migration.change(backend, datetime.now(timezone.utc), **request['request'])
    if action == 'minute_report':
        from .minutes import report
        return report(backend, **request['request'])
    if action in ('repair_preview', 'repair_apply', 'index_sample'):
        from . import repair, galaxy
        now = datetime.now(timezone.utc)
        args = request['request']
        if action == 'repair_preview':
            return repair.preview(backend, now, **args)
        if action == 'repair_apply':
            return repair.apply(backend, request.get('gateway'), **args)
        from .daily import Daily
        end = Daily(backend, now).last_session()
        sessions = backend.sessions(str(day(end) - timedelta(days=120)), end)
        require(len(sessions) >= 60, '本地日历不足 60 个交易日。', 'history_calendar_gap')
        return galaxy.sample(request.get('gateway'), args.get('securities'), sessions)
    if action == 'validate':
        return {'initialized': True, 'snapshot': backend.lake.snapshot()}
    if action in ('report', 'gaps', 'retry_cell', 'fill_cell'):
        from .daily import Daily
        daily = Daily(backend, datetime.now(timezone.utc))
        result = {'report': daily.report, 'gaps': daily.gaps, 'retry_cell': daily.retry_cell,
                  'fill_cell': daily.fill_cell}[action](**request['request'])
        if action == 'report':
            from . import index_bars
            result['indices'] = index_bars.report(backend, result['window']['end'])
        return result
    if action in ('run_daily', 'backfill'):
        from .daily import Daily, run
        now = datetime.now(timezone.utc)
        if action == 'backfill':
            return Daily(backend, now).backfill(**request['request'])
        return run(backend, now, **request['request'])
    if action == 'sync':
        return sync(backend, config, request['request'], datetime.now(timezone.utc))
    if action == 'bars':
        return backend.query(request)
    if action == 'index_sync':
        from .index_bars import sync as index_sync
        return index_sync(backend, {**request.get('request', {}), 'gateway': request.get('gateway')},
                          datetime.now(timezone.utc))
    if action == 'directory':
        from .directory import asof
        return asof(backend, **request['request'])
    if action == 'known_instruments':
        with backend.reader() as reader:
            rows = reader.read('instruments', request['symbols'], columns=('symbol', 'asset_type'))
            return sorted({symbol(s) for s, kind in rows.iter_rows() if kind in ('stock', 'etf')})
    if action == 'index_list':
        from .index_bars import listing
        return listing(backend)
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
