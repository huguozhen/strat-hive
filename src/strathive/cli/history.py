"""Historical commands work without initializing a ledger."""
from pathlib import Path
import typer

from strathive import settings
from strathive.core.rules import require
from strathive.data.history.bars import symbol, window
from strathive.data.history.provider import History, configuration
from strathive.data.models import utcnow
from strathive.data.service import configuration as data_configuration


def install(data, output):
    history = typer.Typer(help='可选历史组件的安装、卸载、配置和诊断。', no_args_is_help=True)
    data.add_typer(history, name='history')

    @history.command('install')
    def install_component(bundle: Path | None = None, manifest: Path | None = None, repair: bool = False):
        from strathive.data.history.component import install
        output(install(bundle=bundle, manifest_file=manifest, repair=repair,
                       progress=lambda message: typer.echo(message, err=True)))

    @history.command('uninstall')
    def uninstall_component():
        from strathive.data.history.component import uninstall
        output(uninstall())

    @history.command('configure')
    def configure(python: Path | None = None, root: Path | None = None,
                  minute_security: list[str] = typer.Option(None), minute_days: int | None = typer.Option(None, min=1),
                  timeout_hours: int | None = typer.Option(None, min=1),
                  gap_retry_limit: int | None = typer.Option(None, min=1),
                  evidence: bool | None = typer.Option(None, '--evidence/--no-evidence', help='自动为缺口补查停牌／无成交证据。'),
                  evidence_requests: int | None = typer.Option(None, min=1, help='每次历史进程新增证据请求组数上限，默认 100。')):
        values = data_configuration(settings.settings())
        config = configuration(values)
        if python is not None:
            config['python'] = str(python.expanduser().absolute())
        if root is not None:
            config['root'] = str(root.expanduser().resolve())
        if minute_security is not None:
            config['minute_symbols'] = [symbol(s) for s in minute_security]
        if minute_days is not None:
            config['minute_days'] = minute_days
        if timeout_hours is not None:
            config['timeout_seconds'] = timeout_hours * 3600
        if gap_retry_limit is not None:
            config['gap_retry_limit'] = gap_retry_limit
        if evidence is not None:
            config['evidence_enabled'] = evidence
        if evidence_requests is not None:
            config['evidence_requests'] = evidence_requests
        config = configuration({'history': config})
        config['enabled'] = True
        values['history'] = config
        selection = values.setdefault('selection', {})
        for capability in ('close', 'calendar'):
            selection[capability] = list(dict.fromkeys([*selection.get(capability, []), 'cnequity']))
        settings.save(values)
        output({'configured': config, 'online_verified': False})

    @history.command('status')
    def status():
        output(History().status())

    @history.command('doctor')
    def doctor():
        output(History().call('doctor'))

    @history.command('init')
    def initialize():
        output(History().call('init'))

    @history.command('inspect')
    def inspect():
        output(History().call('inspect'))

    @history.command('classify-gaps')
    def classify_gaps(security: list[str] = typer.Option(None), start: str | None = None, end: str | None = None,
                      max_batches: int = typer.Option(100, min=1), refresh: bool = False):
        if start or end:
            window(start or end, end or utcnow().date().isoformat(), utcnow())
        result = History().call('classify', request={'symbols': [symbol(s) for s in security] if security else None,
            'start': start, 'end': end, 'max_batches': max_batches, 'refresh': refresh})
        output(result)
        if result['failed_batches'] or any(f['code'] == 'evidence_source_failed' for f in result.get('evidence_failures', [])):
            raise typer.Exit(1)

    @history.command('maintain')
    def maintain(retain_days: int | None = typer.Option(None, min=1, help='回收早于此天数的旧快照，保留最新完整历史。'),
                 cleanup_grace_hours: int = typer.Option(24, min=24, help='过期文件删除等待期，至少 24 小时。'),
                 compact: bool = typer.Option(False, help='显式合并小文件；会暂时增加磁盘占用。'),
                 scheduled: bool = False):
        output(History().call('maintain', retain_days=retain_days, cleanup_grace_hours=cleanup_grace_hours,
                              compact=compact, scheduled=scheduled))

    @history.command('clean-staging')
    def clean_staging(grace_hours: int = typer.Option(24, min=24)):
        from strathive.data.history.maintenance import clean_staging
        from strathive.data.history.sync import writer
        root = configuration()['root']
        with writer(root):
            output({**clean_staging(root, grace_hours), 'history_deleted': False})

    @history.command('schedule')
    def schedule(daily_at: str | None = typer.Option(None, help='日线北京时间 HH:MM，首次默认 18:00。'),
                 minute_at: str | None = typer.Option(None, help='分钟北京时间 HH:MM，首次默认 18:15。'),
                 factors_at: str | None = typer.Option(None, help='因子北京时间 HH:MM，首次默认 18:30。'),
                 retry_at: str | None = typer.Option(None, help='补跑北京时间 HH:MM，首次默认 20:00。'),
                 maintain_at: str | None = typer.Option(None, help='维护北京时间 HH:MM，首次默认 04:00。'),
                 timeout_hours: int | None = typer.Option(None, min=1, help='任务超时，含等锁；首次默认 24 小时。'),
                 max_batches: int | None = typer.Option(None, min=1, help='每次同步最多处理的证券／数据集任务数，默认 500，剩余范围下次续跑。'),
                 retain_days: int | None = typer.Option(None, min=1, help='维护任务保留最近 N 天旧快照，默认 7 天；最新历史数据始终保留。')):
        from strathive.schedule import enable, history_options
        options = history_options(daily_at=daily_at, minute_at=minute_at, factors_at=factors_at,
                                  retry_at=retry_at, maintain_at=maintain_at, timeout_hours=timeout_hours,
                                  max_batches=max_batches, retain_days=retain_days)
        service = History()
        require(service.status()['initialized'], '请先初始化并完成样本验证。', 'history_not_initialized')
        service.call('doctor')
        values = settings.settings()
        values['history'] = {**service.config, 'timeout_seconds': options['timeout_hours'] * 3600, 'schedule': options}
        settings.save(values)
        tasks = {name: enable(f'strathive-history-{name}', options=options) for name in ('daily', 'minute', 'factors', 'retry', 'maintain')}
        output({'timers': tasks, 'timezone': 'Asia/Shanghai', 'schedule': options, 'overlap': 'wait_for_writer'})
        if not all(tasks.values()):
            raise typer.Exit(1)

    @history.command('clear-minute-list')
    def clear_minute_list():
        values = settings.settings()
        config = configuration(values)
        config['minute_symbols'] = []
        values['history'] = config
        settings.save(values)
        output({'minute_symbols': [], 'local_history_retained': True})

    @data.command('bars')
    def bars(security: list[str] = typer.Option(...), start: str = typer.Option(...), end: str = typer.Option(...),
             period: str = '1d', adjustment: str = 'none', output_file: Path | None = typer.Option(None, '--output')):
        output(History().bars(security, start, end, period, adjustment, output_file))

    @data.command('sync')
    def synchronize(security: list[str] = typer.Option(None),
                    period: str = typer.Option('all', help='all|1d|1m|factors；1d 和 1m 默认同时采复权因子，可用 --without-factors 拆分。'),
                    start: str | None = None, end: str | None = None, retry_only: bool = False, scheduled: bool = False,
                    with_factors: bool = typer.Option(True, '--with-factors/--without-factors'),
                    completed_only: bool = typer.Option(False, help='日期上限自动取已完成交易日。'),
                    max_batches: int | None = typer.Option(None, min=1),
                    retry_status: str = typer.Option('unfinished', help='--retry-only 的范围：unfinished|failed|deferred。')):
        require(period in ('all', '1d', '1m', 'factors'), '同步周期为 all、1d、1m 或 factors；其他周期由查询聚合。')
        require(not retry_only or (not security and not start and not end and period == 'all'),
                '--retry-only 仅重试已记录未完成范围，不接受新范围。')
        require(retry_status in ('unfinished', 'failed', 'deferred'), 'retry-status 为 unfinished、failed 或 deferred。')
        require(retry_only or retry_status == 'unfinished', '--retry-status 须配合 --retry-only。')
        if start or end:
            window(start or end, end or utcnow().date().isoformat(), utcnow())
        datasets = {'all': ['daily_bars', 'minute_bars', 'adj_factors'], '1d': ['daily_bars', 'adj_factors'],
                    '1m': ['minute_bars', 'adj_factors'], 'factors': ['adj_factors']}[period]
        if not with_factors:
            require(period != 'factors', 'factors 不能配合 --without-factors。')
            datasets = [d for d in datasets if d != 'adj_factors']
        result = History().call('sync', request={'symbols': [symbol(s) for s in security] if security else None,
                                               'datasets': datasets, 'start': start, 'end': end, 'retry_only': retry_only,
                                               'scheduled': scheduled, 'completed_only': completed_only,
                                               'max_batches': max_batches, 'retry_status': retry_status})
        output(result)
        bounded = max_batches is not None and result.get('continuation_needed')
        if result.get('failed_batches') or result.get('planning_failures') or (not result['complete'] and not scheduled and not bounded):
            raise typer.Exit(1)
