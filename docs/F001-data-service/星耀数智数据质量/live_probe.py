"""复测一档盘中订阅。无 --exclusive 时只核对样本，输出只含统计。"""
import argparse
from collections import Counter
import csv
from datetime import datetime, date, timedelta
import json
import math
import os
from pathlib import Path
import sys
import tempfile
from time import monotonic, sleep

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2] / 'src'))
from strathive.core.rules import SHANGHAI  # noqa: E402
from strathive.data.intraday.galaxy import CHILD, Session  # noqa: E402
from strathive.sources.gateway import ownership  # noqa: E402


def quantiles(values):
    ordered = sorted(values)
    if not ordered:
        return {}
    return {f'p{p}': round(ordered[math.ceil(len(ordered) * p / 100) - 1], 3)
            for p in (50, 95, 99, 100)}


def summary(events):
    result = {}
    for kind, field, offset in [('snapshot', 'trade_time', 0), ('kline', 'kline_time', 60)]:
        delays, seen, symbols = [], set(), set()
        for event, row, received in events:
            if event != kind:
                continue
            observed = datetime.fromisoformat(row[field])
            if observed.tzinfo is None:
                observed = observed.replace(tzinfo=SHANGHAI)
            delays.append((datetime.fromisoformat(received) - observed).total_seconds() - offset)
            seen.add((row['code'], observed))
            symbols.add(row['code'])
        result[kind] = dict(frames=len(delays), distinct=len(seen), symbols=len(symbols),
                            delay_seconds=quantiles(delays))
    result['subscription'] = dict(Counter(
        f"{r['kind']}.{r.get('code') or 'ok'}" for e, r, _ in events if e == 'source_error'))
    return result


def collect(session, codes, seconds):
    started = monotonic()
    session.ensure({'snapshot': codes, 'min1': codes})
    ready = monotonic()
    queries = []
    for after, op in [(30, 'query_snapshot'), (90, 'query_kline')]:
        while monotonic() < ready + after:
            if not session._running():
                raise RuntimeError('SDK process stopped')
            sleep(0.2)
        now = datetime.now(SHANGHAI)
        fmt = '%H%M%S' if op == 'query_snapshot' else '%H%M'
        scale = 1000 if op == 'query_snapshot' else 1
        begin = now - timedelta(minutes=2 if scale == 1000 else 5)
        t = monotonic()
        rows = session.request(op, timeout=20, codes=codes[:20], date=int(now.strftime('%Y%m%d')),
                               begin_time=int(begin.strftime(fmt)) * scale,
                               end_time=int(now.strftime(fmt)) * scale)
        queries.append(dict(method=op, seconds=round(monotonic() - t, 3), rows=len(rows),
                            codes=len({r['code'] for r in rows}), errors=len(getattr(rows, 'errors', []))))
    while monotonic() < ready + seconds:
        if not session._running():
            raise RuntimeError('SDK process stopped')
        sleep(0.2)
    return dict(ready_seconds=round(ready - started, 3), queries=queries, starts=session.restarts)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--exclusive', type=date.fromisoformat, help='独占账号，指定上海当天 YYYY-MM-DD')
    parser.add_argument('--sdk-python', type=Path)
    parser.add_argument('--size', type=int, choices=[20, 100, 500], default=20)
    parser.add_argument('--seconds', type=int, default=180)
    args = parser.parse_args()
    with (HERE / 'live_streams.csv').open(encoding='utf-8') as f:
        codes = [r['code'] for r in csv.DictReader(f) if r['stage'] == 'D' and r['stream'] == 'snapshot'][:args.size]
    if len(set(codes)) != args.size or not 120 <= args.seconds <= 300:
        parser.error('请检查样本和时长（120–300 秒）。')
    if not args.exclusive:
        print(f'已读取 {len(codes)} 只样本，未登录。')
        return
    if args.exclusive != datetime.now(SHANGHAI).date() or not args.sdk_python or not args.sdk_python.is_file():
        parser.error('请传入上海当天日期和独立 SDK Python 的路径。')
    os.umask(0o077)
    config = json.loads((Path.home() / '.config/strathive/galaxy-probe.json').read_text())
    config.update(host='140.206.44.234', port=8600)
    events = []
    with ownership(config) as acquired, tempfile.TemporaryDirectory() as tmp:
        if not acquired:
            raise SystemExit('本机账号已占用。')
        command = [str(args.sdk_python.absolute()), '-E', '-s', '-c',
                   'import os, runpy, sys; os.chdir(sys.argv[1]); sys.path.insert(0,sys.argv[2]); '
                   'runpy.run_path(sys.argv[3], run_name="__main__")', tmp, str(CHILD.parent), str(CHILD)]
        session = Session(config, command=command, on_push=lambda *event: events.append(event))
        started = datetime.now(SHANGHAI).isoformat()
        try:
            result = collect(session, codes, args.seconds)
        finally:
            session.close()
    print(json.dumps(dict(started=started, size=len(codes), **result, **summary(events)), indent=2))


if __name__ == '__main__':
    main()
