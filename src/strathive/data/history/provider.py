"""File-based subprocess protocol keeps CNEquity dependencies outside Core."""
import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import threading

from strathive import settings
from strathive.core.rules import LedgerError, require
from .bars import PERIODS, symbol, window
from .sync import space
from strathive.data.models import utcnow

from . import COMMIT


def run_isolated(command, *, env, timeout):
    """Run the worker in its own process group and take the whole group down with us.

    A parent killed by `timeout(1)`, a service stop or Ctrl-C must not leave a
    busy worker holding the history lock. Worker progress goes to our stderr.
    """
    process = subprocess.Popen(command, env=env, stdout=subprocess.DEVNULL, start_new_session=True)

    def stop():
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        process.wait()

    def terminate(number, frame):
        stop()
        signal.signal(number, signal.SIG_DFL)
        os.kill(os.getpid(), number)

    previous = {}
    if threading.current_thread() is threading.main_thread():
        for number in (signal.SIGTERM, signal.SIGHUP):
            previous[number] = signal.signal(number, terminate)
    try:
        process.wait(timeout=timeout)
    except BaseException:
        stop()
        raise
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)
    # Reap stragglers the worker may have left in the group.
    stop()
    return process


def defaults():
    return {'python': str(settings.data_dir() / 'history-env' / 'bin' / 'python'),
            'root': str(settings.data_dir() / 'history'), 'enabled': True, 'minute_symbols': [], 'minute_days': 60,
            'memory_limit': '2GB', 'threads': 2, 'fetch_workers': 2, 'write_batch_size': 100, 'warn_gb': 20, 'pause_gb': 10,
            'timeout_seconds': 86400, 'gap_retry_limit': 3, 'evidence_enabled': True, 'evidence_requests': 100}


def configuration(values=None):
    values = settings.settings() if values is None else values
    result = {**defaults(), **values.get('history', {})}
    require(isinstance(result['minute_symbols'], list), '分钟清单须为数组。')
    result['root'] = str(Path(result['root']).expanduser().resolve())
    result['python'] = str(Path(result['python']).expanduser().absolute())
    result['minute_symbols'] = sorted({symbol(s) for s in result['minute_symbols']})
    require(type(result['evidence_enabled']) is bool, 'evidence_enabled 须为布尔值。')
    for key in ('minute_days', 'threads', 'fetch_workers', 'write_batch_size', 'timeout_seconds', 'gap_retry_limit', 'evidence_requests'):
        require(type(result[key]) is int and result[key] > 0, f'{key} 须为正整数。')
    require(result['write_batch_size'] <= 100, '历史写入批次上限为 100 个证券。')
    require(result['fetch_workers'] <= 2, '首版历史抓取并发上限为 2。')
    require(0 <= result['pause_gb'] <= result['warn_gb'], '空间阈值无效。')
    return result


class History:
    name = 'cnequity'

    def __init__(self, config=None):
        self.config = configuration() if config is None else configuration({'history': config})

    def status(self):
        root = Path(self.config['root'])
        from .component import receipt
        from .bundle import MANIFEST
        try:
            release = json.loads(MANIFEST.read_text())
        except (OSError, ValueError):
            release = {}
        result = {'enabled': self.config.get('enabled', True),
                  'managed': (receipt(self.config['python']) or {}).get('managed_by') == 'strathive',
                  'download_available': bool(release.get('artifact')), 'configured': 'history' in settings.settings(), 'installed': self.config.get('enabled', True) and Path(self.config['python']).is_file(),
                  'initialized': (root / 'lake' / 'catalog.sqlite').is_file(), 'config': self.config,
                  'version': '0.25.0', 'commit': COMMIT,
                  'collection_sources': {'daily_bars': 'baostock_daily', 'daily_gap_fill': 'tdx_protocol',
                                         'snapshots': 'sina_snapshot', 'adj_factors': 'sina',
                                         'minute_bars': 'tdx_protocol', 'registered_minute_gap_fill': 'galaxy',
                                         'registered_index_minutes': 'galaxy'}, **space(root, self.config)}
        from .migration import sources
        from strathive.core.rules import SHANGHAI
        selected = sources(root,utcnow().astimezone(SHANGHAI).date().isoformat())
        result['collection_sources'].update(selected)
        if selected['daily_bars']=='galaxy':
            result['collection_sources'].update(daily_gap_fill='galaxy',daily_pre_close='baostock_daily',
                                               daily_fallback='baostock_daily',daily_gap_fallback='tdx_protocol')
        if selected['minute_bars']=='galaxy':
            result['collection_sources']['registered_minute_gap_fill']='tdx_protocol'
        try:  # written by the worker after each full index run
            result['index_sync'] = json.loads((root / 'index-sync.json').read_text(encoding='utf-8'))
        except (OSError, ValueError):
            result['index_sync'] = None
        # Status stays available with a missing interpreter or a damaged lake.
        path = root / 'strathive-sync.sqlite3'
        if path.is_file():
            import sqlite3
            try:
                with sqlite3.connect(f'{path.as_uri()}?mode=ro', uri=True) as db:
                    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                    result['pending_plans'] = db.execute('SELECT count(*) FROM planning').fetchone()[0] if 'planning' in tables else 0
                    result['batches'] = dict(db.execute('SELECT status,count(*) FROM batch GROUP BY status'))
                    columns = {r[1] for r in db.execute('PRAGMA table_info(batch)')}
                    attempts = 'attempts' if 'attempts' in columns else '0'
                    result['pending'] = [dict(zip(('dataset', 'symbol', 'start', 'end', 'status', 'detail', 'attempts'), r))
                                         for r in db.execute(f"SELECT dataset,symbol,start,end,status,detail,{attempts} FROM batch WHERE status NOT IN ('complete','replanned')")]
                    if 'daily_check' in tables:
                        from .daily import capacity_state
                        result['daily_sync'] = capacity_state(db)
                        result['daily_sync']['collector'] = selected['daily_bars']
                    if 'coverage' in tables and 'reason' in {r[1] for r in db.execute('PRAGMA table_info(coverage)')}:
                        # One scan: reasons on any receipt, plus open receipts that never got a reason.
                        reasons = {}
                        for reason, complete, count in db.execute(
                                "SELECT reason,complete,count(*) FROM coverage WHERE complete=0 OR reason!='' GROUP BY reason,complete"):
                            if reason:
                                reasons[reason] = reasons.get(reason, 0) + count
                            else:
                                result['unclassified_gaps'] = count
                        result['coverage_reasons'] = reasons
            except sqlite3.Error:
                result['journal_error'] = 'history_journal_unavailable'
        return result

    def call(self, action, *, _locked=False, **arguments):
        require(self.config.get('enabled', True), '历史组件已卸载，请运行 strathive data history install。', 'history_backend_unavailable')
        if not _locked:
            from .component import access
            with access():
                return self.call(action, _locked=True, **arguments)
        python = Path(self.config['python'])
        require(python.is_file(), '历史组件未安装；请运行 strathive data history install。', 'history_backend_unavailable')
        with tempfile.TemporaryDirectory(prefix='strathive-history-') as temporary:
            request, response = Path(temporary) / 'request.json', Path(temporary) / 'response.json'
            if action in ('index_sync', 'repair_apply', 'index_sample', 'run_daily', 'sync', 'migration_change'):
                from strathive.sources.gateway import paths, fingerprint
                from strathive.data.service import configuration as data_configuration
                connection = data_configuration(settings.settings())['providers'].get('galaxy', {}).get('connection')
                if connection:
                    arguments['gateway'] = [str(paths(connection)[1]), fingerprint(connection)]
            request.write_text(json.dumps({'action': action, 'config': self.config, **arguments}), encoding='utf-8')
            env = {**os.environ,
                   'POLARS_MAX_THREADS': str(self.config['threads']), 'OMP_NUM_THREADS': str(self.config['threads'])}
            try:
                process = run_isolated([str(python), '-I', str(Path(__file__).with_name('entry.py')), str(request), str(response)],
                                       env=env, timeout=self.config['timeout_seconds'])
            except subprocess.TimeoutExpired as exc:
                raise LedgerError('history_timeout', '历史任务超时；已提交批次保留。可用 data history configure --timeout-hours 增加上限，或 data sync --max-batches 分批续跑。') from exc
            except OSError as exc:
                raise LedgerError('history_backend_unavailable', '历史进程无法启动；运行 strathive data history doctor 检查环境。') from exc
            require(response.is_file(), '历史进程退出，未返回结果；运行 data history doctor 检查环境。', 'history_backend_failed')
            result = json.loads(response.read_text(encoding='utf-8'))
            if not result['ok']:
                raise LedgerError(result['error'], result['message'])
            require(process.returncode == 0, '历史进程异常退出。', 'history_backend_failed')
            return result['data']

    def bars(self, symbols, start, end, period='1d', adjustment='none', output=None, *, snapshot=None,
             lease_seconds=None):
        window(start, end, utcnow())
        require(period in PERIODS, '不支持的 K 线周期。')
        require(adjustment in ('none', 'qfq', 'hfq'), '复权参数为 none、qfq 或 hfq。')
        require(bool(symbols), '历史查询须指定证券。')
        return self.call('bars', symbols=sorted({symbol(s) for s in symbols}), start=start, end=end,
                         period=period, adjustment=adjustment, output=str(Path(output).resolve()) if output else None,
                         snapshot=snapshot, lease_seconds=lease_seconds)

    def known_instruments(self, symbols):
        return self.call('known_instruments', symbols=symbols)

    def index_list(self):
        """Indices the history library covers (with tracking ETFs and stored range) and the uncovered ones."""
        return self.call('index_list')

    def index_sync(self, *, symbols=None, start=None, scheduled=False):
        return self.call('index_sync', request={'symbols': sorted({symbol(s) for s in symbols or ()}) or None,
                                                'start': start, 'scheduled': scheduled})

    def calendar(self, market):
        require(market in ('SH', 'SZ'), '历史日历仅支持沪深。')
        return self.call('calendar')

    def close_prices(self, symbols, session_date):
        result = self.bars(list(symbols), session_date, session_date)
        return [{'symbol': row['symbol'], 'price': row['close'], 'kind': 'close', 'provider': self.name,
                 'as_of': None, 'session_date': session_date, 'retrieved_at': row['retrieved_at']}
                for row in result['rows']]
