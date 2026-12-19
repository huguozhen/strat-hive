"""Historical commands work without initializing a ledger."""
from pathlib import Path
import typer

from strathive import settings
from strathive.core.rules import require
from strathive.data.history.bars import symbol, window
from strathive.data.history.daily import MANUAL_RETRY_MAX_MINUTES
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
                  fetch_workers: int | None = typer.Option(None, min=1, max=2),
                  threads: int | None = typer.Option(None, min=1),
                  write_batch_size: int | None = typer.Option(None, min=1, max=100),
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
        for key, value in (('fetch_workers', fetch_workers), ('threads', threads), ('write_batch_size', write_batch_size)):
            if value is not None:
                config[key] = value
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

    @history.command('routes')
    def routes(revision: int | None = None):
        """查看增量路由、比对结果和当前版本。"""
        output(History().call('migration_status', request=dict(revision=revision)))

    @history.command('route')
    def route(dataset: str, kind: str, mode: str, start: str, expected_revision: int,
              security: list[str] = typer.Option(None), approved: bool = typer.Option(False, '--approved')):
        """按交易日调整路由。all all galaxy 配合 --approved 一次切换股票、ETF，legacy 恢复。"""
        output(History().call('migration_change', request=dict(dataset=dataset, kind=kind, mode=mode,
               start=start, expected_revision=expected_revision, securities=security, approved=approved)))

    @history.command('doctor')
    def doctor(probe: bool = typer.Option(False, help='使用当前组件配置探测历史数据源。')):
        service = History()
        result = service.call('doctor')
        if probe:
            result['probe'] = service.call('run_daily', request={'job': 'diagnose'})
        output(result)
        if probe and not result['probe']['complete']:
            raise typer.Exit(1)

    @history.command('init')
    def initialize():
        output(History().call('init'))

    @history.command('inspect')
    def inspect():
        output(History().call('inspect'))

    @history.command('report')
    def report(start: str | None = None, end: str | None = None):
        """日线历史完整度：应有格数、缺口分布和未核对区间，默认近三年。"""
        if start and end:
            window(start, end, utcnow())
        output(History().call('report', request={'start': start, 'end': end}))

    @history.command('gaps')
    def gaps(reason: str | None = typer.Option(None, help='source_absence_unconfirmed|source_conflict|conflicting_evidence|missing_bar|pending_revision'),
             kind: str | None = typer.Option(None, help='stock|etf'),
             state: str | None = typer.Option(None, help='retrying（仍在重试）|final（重试用尽，保留最终原因）'),
             security: str | None = None, start: str | None = None, end: str | None = None,
             summary: bool = typer.Option(False, help='只输出每类缺口的数量。'),
             limit: int = typer.Option(50, min=1, max=500), cursor: str | None = typer.Option(None, help='上一页返回的 next_cursor。')):
        """按类别统计缺口，或分页列出具体的证券日期格子。"""
        if start and end:
            window(start, end, utcnow())
        output(History().call('gaps', request={'reason': reason, 'kind': kind, 'state': state,
                                                'security': symbol(security) if security else None,
                                                'start': start, 'end': end, 'limit': limit, 'cursor': cursor,
                                                'summary': summary}))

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
    def schedule(snapshot_at: str | None = typer.Option(None, help='收盘快照北京时间 HH:MM，首次默认 15:35。'),
                 daily_at: str | None = typer.Option(None, help='日线北京时间 HH:MM，首次默认 17:40。'),
                 review_at: str | None = typer.Option(None, help='五日对账北京时间 HH:MM，首次默认 17:50。'),
                 minute_at: str | None = typer.Option(None, help='分钟北京时间 HH:MM，首次默认 18:15。'),
                 factors_at: str | None = typer.Option(None, help='因子北京时间 HH:MM，首次默认 18:10。'),
                 indices_at: str | None = typer.Option(None, help='指数日线北京时间 HH:MM，首次默认 18:40。'),
                 retry_at: str | None = typer.Option(None, help='补跑北京时间 HH:MM，首次默认 20:00。'),
                 preopen_at: str | None = typer.Option(None, help='开盘前核验北京时间 HH:MM，首次默认 08:45。'),
                 maintain_at: str | None = typer.Option(None, help='维护北京时间 HH:MM，首次默认 04:00。'),
                 timeout_hours: int | None = typer.Option(None, min=1, help='任务超时，含等锁；首次默认 24 小时。'),
                 max_batches: int | None = typer.Option(None, min=1, help='每次同步最多处理的任务数，默认 500。日期截面、取证及补偿另有任务预算。'),
                 retain_days: int | None = typer.Option(None, min=1, help='维护任务保留最近 N 天旧快照，默认 7 天；最新历史数据始终保留。')):
        from strathive.schedule import HISTORY_TASKS, enable, history_options
        options = history_options(snapshot_at=snapshot_at, daily_at=daily_at, review_at=review_at,
                                  minute_at=minute_at, factors_at=factors_at, indices_at=indices_at, retry_at=retry_at,
                                  preopen_at=preopen_at, maintain_at=maintain_at, timeout_hours=timeout_hours,
                                  max_batches=max_batches, retain_days=retain_days)
        service = History()
        require(service.status()['initialized'], '请先初始化并完成样本验证。', 'history_not_initialized')
        service.call('doctor')
        values = settings.settings()
        values['history'] = {**service.config, 'timeout_seconds': options['timeout_hours'] * 3600, 'schedule': options}
        settings.save(values)
        tasks = {name: enable(f'strathive-history-{name}', options=options) for name in HISTORY_TASKS}
        output({'timers': tasks, 'timezone': 'Asia/Shanghai', 'schedule': options, 'overlap': 'wait_for_writer'})
        if not all(tasks.values()):
            raise typer.Exit(1)

    @history.command('run')
    def run_task(job: str = typer.Argument(help='snapshot|daily|review|minute|factors|indices|retry|preopen|maintain'),
                 session: str | None = typer.Option(None, help='交易日 YYYY-MM-DD，默认由交易日历确定。'),
                 max_batches: int | None = typer.Option(None, min=1, help='最多处理的批次。手动 retry 默认 12，可提高至 100。'),
                 time_budget_minutes: int | None = typer.Option(None, min=1, max=MANUAL_RETRY_MAX_MINUTES,
                     help='手动 retry 的日线耗时预算（默认 8 分钟）。到期后停止发起新批次。'),
                 include_deferred: bool = typer.Option(False, help='手动复核已暂缓的日线缺口。'),
                 scheduled: bool = False):
        from strathive.schedule import HISTORY_TASKS
        require(job in HISTORY_TASKS, '未知历史任务。')
        require(not session or job != 'maintain', '维护任务无需指定交易日。')
        require(not include_deferred or job == 'retry' and not scheduled, '仅手动 retry 支持 --include-deferred。')
        require(time_budget_minutes is None or job == 'retry' and not scheduled, '仅手动 retry 支持 --time-budget-minutes。')
        if session:
            window(session, session, utcnow())
        if job == 'indices':
            # Index levels: ETF-tracked exchange indices plus the realtime majors, appended to the last session.
            require(not session and max_batches is None, '指数任务不接受 --session 或 --max-batches。')
            result = History().index_sync(scheduled=scheduled)
            output(result)
            # A fetch failure fails the timer too; sessions a publisher has not printed yet fail manual runs only.
            # Indices deferred by a publisher's per-run cap are planned and fail neither.
            if result.get('failed') or not result['complete'] and not scheduled and not result.get('deferred'):
                raise typer.Exit(1)
            return
        result = History().call('run_daily', request={'job': job, 'session': session,
                                'maximum': max_batches, 'scheduled': scheduled, 'deferred': include_deferred,
                                'time_budget_minutes': time_budget_minutes})
        output(result)
        if result.get('failed_batches') or (job in ('preopen', 'review') and not result.get('complete')) \
                or (not scheduled and job != 'snapshot' and result.get('complete') is False and not result.get('continuation_needed')):
            raise typer.Exit(1)

    @history.command('extend-preview')
    def extend_preview(period: str, start: str, end: str, security: list[str] = typer.Option(...)):
        """预览指定标的原价日线或整日分钟补差，不改变分钟登记。用 repair-apply 续做。"""
        output(History().call('extend_preview', request=dict(period=period,start=start,end=end,securities=security)))

    @history.command('repair-preview')
    def repair_preview(scope: str = 'all', start: str | None = None, end: str | None = None,
                       security: list[str] = typer.Option(None)):
        """仅用本地数据冻结缺口计划，不联网、不修改行情或原回执。"""
        output(History().call('repair_preview', request=dict(scope=scope, start=start, end=end, securities=security or None)))

    @history.command('repair-apply')
    def repair_apply(plan: str, maximum: int = typer.Option(5, min=1, max=50),
                     action: list[str] = typer.Option(None)):
        """按计划分批补差。可选 index、compare、missing、local_match、exempt、extend。"""
        output(History().call('repair_apply', request=dict(plan=plan, maximum=maximum, actions=action or None)))

    @history.command('index-sample')
    def index_sample(security: list[str] = typer.Option(None)):
        """通过服务网关抽样核对近端、第 30 和第 60 个交易日的指数分钟，不入库。"""
        output(History().call('index_sample', request=dict(securities=security)))

    @history.command('backfill')
    def backfill(start: str | None = None, end: str | None = None,
                 plan: str | None = typer.Option(None, help='续跑输出中的固定计划 ID。'),
                 apply: bool = typer.Option(False, help='执行回刷。默认先预览。'),
                 full_review: bool = typer.Option(False, help='对三年存量逐日期重新对照。'),
                 max_batches: int = typer.Option(20, min=2, help='每次最多处理的日期品种批次或因子证券数。')):
        if start and end:
            window(start, end, utcnow())
        result = History().call('backfill', request={'plan': plan, 'start': start, 'end': end,
                                'apply': apply, 'full_review': full_review, 'maximum': max_batches})
        output(result)
        if result.get('failed_batches'):
            raise typer.Exit(1)

    @history.command('retry-cell')
    def retry_cell(security: str = typer.Option(...), session: str = typer.Option(...)):
        """仅重试指定证券和交易日的日线，可手动复核 final 缺口。"""
        result = History().call('retry_cell', request={'security': symbol(security), 'session': session})
        output(result)
        if not result['complete']:
            raise typer.Exit(1)

    @history.command('fill-cell')
    def fill_cell(security: str = typer.Option(...), session: str = typer.Option(...),
                  open_price: str = typer.Option(..., '--open'), high: str = typer.Option(...),
                  low: str = typer.Option(...), close: str = typer.Option(...),
                  volume: str = typer.Option(..., help='股或基金份额，整数。'),
                  amount: str = typer.Option(..., help='成交额，人民币元。'),
                  source: str = typer.Option(..., help='数据来源，例如已核对的交易所文件。'),
                  replace: bool = typer.Option(False, '--replace', help='确认用输入行情更正已有值。')):
        """录入一根已确认的未复权日线。"""
        values = {'open': open_price, 'high': high, 'low': low, 'close': close, 'volume': volume, 'amount': amount}
        result = History().call('fill_cell', request={'security': symbol(security), 'session': session,
                                                    'values': values, 'source': source, 'replace': replace})
        output(result)
        if not result['complete']:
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
                    period: str = typer.Option('all', help='all|1d|1m|factors；1d 默认同时采复权因子，可用 --without-factors 拆分；1m 只采分钟线。'),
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
        scoped = bool(security or start or end)
        require(not scoped or period == '1m',
                '逐证券的日线和因子同步已退役：日线按交易日采集，请用 strathive data history run daily，'
                '或 strathive data history backfill --start --end 回刷；--security/--start/--end 仅用于 --period 1m。')
        if not scoped:
            job = ('retry' if retry_only and retry_status == 'unfinished' else
                   {'1d': 'daily-all' if with_factors else 'daily-review', 'all': 'all' if with_factors else 'all-raw',
                    'factors': 'factors', '1m': 'minute'}.get(period)
                   if not retry_only else None)
            if job:
                result = History().call('run_daily', request={'job': job, 'maximum': max_batches,
                                        'scheduled': scheduled})
                output(result)
                if result.get('failed_batches'):
                    raise typer.Exit(1)
                return
        # Only the minute queue is per-security now.
        result = History().call('sync', request={'symbols': [symbol(s) for s in security] if security else None,
                                               'datasets': ['minute_bars'], '_datasets': ['minute_bars'],
                                               'start': start, 'end': end, 'retry_only': retry_only,
                                               'scheduled': scheduled, 'completed_only': completed_only,
                                               'max_batches': max_batches, 'retry_status': retry_status})
        output(result)
        bounded = max_batches is not None and result.get('continuation_needed')
        if result.get('failed_batches') or result.get('planning_failures') or (not result['complete'] and not scheduled and not bounded):
            raise typer.Exit(1)
