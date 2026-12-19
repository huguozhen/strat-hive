"""Galaxy intraday adapter: one supervised SDK session for queries and realtime callbacks."""
from datetime import datetime, timedelta, timezone
import itertools
import json
import logging
import os
from pathlib import Path
import subprocess
import threading
import time

from strathive.core.rules import SHANGHAI, LedgerError
from strathive.data.indices import is_index
from strathive.data.minutes import unit
from strathive.data.models import SourceRows, utcnow

from . import session as clock

log = logging.getLogger("strathive.intraday")
CHILD = Path(__file__).resolve().parents[2] / "sources" / "galaxy_session.py"
SH_PHASES = {"S": "pre_open", "C": "opening_auction", "T": "continuous", "E": "closed", "U": "closing_auction", "P": "suspended"}
SZ_PHASES = {"S": "pre_open", "O": "opening_auction", "T": "continuous", "B": "lunch_break", "C": "closing_auction",
             "E": "closed", "H": "suspended", "A": "closed", "V": "unknown"}


def vendor(symbol):
    market, code = symbol.split(".")
    return f"{code}.{market}"


def ours(code):
    number, market = str(code).split(".")
    return f"{market}.{number}"


def shanghai(value):
    at = datetime.fromisoformat(value)
    return at.replace(tzinfo=SHANGHAI) if at.tzinfo is None else at.astimezone(SHANGHAI)


def phase_of(symbol, code, observed, trading_day=True):
    by_clock = clock.phase(observed, trading_day)
    table = SH_PHASES if symbol.startswith("SH.") else SZ_PHASES
    named = table.get((code or " ")[0], "unknown") if code and code.strip() else by_clock
    if symbol.startswith("SZ.") and len(code or "") > 1 and code[1] == "1":
        return "suspended"
    # Shanghai may keep 'T' across lunch or into the closing auction.
    if named == "continuous" and by_clock in ("lunch_break", "closing_auction"):
        return by_clock
    return named


def frame(record, received_at, source="galaxy"):
    symbol = ours(record["code"])
    observed = shanghai(record.get("trade_time") or record.get("index_time"))
    levels = {side: [{"price": record.get(f"{side[:3]}_price{n}"), "volume": record.get(f"{side[:3]}_volume{n}") or 0}
                     for n in range(1, 6)] for side in ("bids", "asks")}
    return {"symbol": symbol, "session_date": observed.date().isoformat(), "as_of": observed.isoformat(),
            "received_at": received_at, "source": source,
            "phase": phase_of(symbol, record.get("trading_phase_code"), observed),
            "source_phase": record.get("trading_phase_code"),
            "last": record.get("last"), "pre_close": record.get("pre_close"), "open": record.get("open"),
            "high": record.get("high"), "low": record.get("low"), "high_limit": record.get("high_limited"),
            "low_limit": record.get("low_limited"), "volume": record.get("volume") or 0,
            "amount": record.get("amount") or 0, **levels, "depth": 5,
            # Index snapshots carry no book and their volume is in each exchange's own unit.
            **({"kind": "index", "volume_unit": "source_native"} if is_index(symbol) else {"volume_unit": unit(symbol)})}


def bar(record, received_at, source="galaxy"):
    """Galaxy labels a minute by its start: 09:30 covers 09:30:00-09:30:59."""
    start = shanghai(record.get("kline_time") or record.get("index_time"))
    return {"symbol": ours(record["code"]), "session_date": start.date().isoformat(),
            "interval_start": start.isoformat(), "interval_end": (start + timedelta(minutes=1)).isoformat(),
            "open": record["open"], "high": record["high"], "low": record["low"], "close": record["close"],
            "volume": record["volume"], "amount": record["amount"], "source": source, "received_at": received_at,
            "volume_unit": unit(ours(record["code"]))}


class Session:
    """One serialized SDK owner. Holding the gateway lock does not require a live login."""
    def __init__(self, connection, *, command=None, ready_timeout=30, on_push=None, idle_seconds=30, close_timeout=5):
        self.connection = connection
        self.command = command
        self.ready_timeout = ready_timeout
        self.idle_seconds = idle_seconds
        self.close_timeout = close_timeout
        self.on_push = on_push or (lambda kind, record, received: None)
        self.operations = threading.RLock()
        self.process = self.reader = self.timer = self.idle_at = None
        self.owner_fd = None
        self.subscription = {"snapshot": [], "min1": []}
        self.wanted = self.subscription
        self.replies = {}
        self.ids = itertools.count(1)
        self.retry_at = 0.0
        self.backoff = 5.0
        self.restarts = self.forced = self.unexpected = 0
        self.switches = []
        self.closed = self.blocked = False
        self.inflight = self.last_exit = self.started_at = None
        self.state = {}

    def _spawn(self, subscription, timeout):
        if self.command is None:
            from strathive.sources.sdk import sdk_python
            command = [str(sdk_python()), "-E", "-s", str(CHILD)]
        else:
            command = self.command
        ready = threading.Event()
        self.state = {}
        self.started_at = utcnow().isoformat()
        # On sudden parent death the child keeps the flock until its stdin EOF cleanup finishes.
        process = self.process = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, bufsize=1, cwd=str(CHILD.parent), pass_fds=() if self.owner_fd is None else (self.owner_fd,))
        self.reader = threading.Thread(target=self._read, args=(process, ready, self.state), daemon=True,
                                       name="galaxy-session-reader")
        self.reader.start()
        process.stdin.write(json.dumps({"connection": self.connection, "subscribe": subscription}) + "\n")
        process.stdin.flush()
        if not ready.wait(timeout) or "fatal" in self.state or not self._running():
            raise LedgerError(self.state.get("fatal", "source_timeout"), "银河会话未能就绪。")

    def _read(self, process, ready, state):
        try:
            for line in process.stdout:
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(message, dict):
                    continue
                kind = message.get("type")
                if kind == "ready":
                    ready.set()
                elif kind == "fatal":
                    state["fatal"] = message.get("code", "source_failed")
                    ready.set()
                elif kind == "logout":
                    state["logout"] = message.get("ok") is True
                elif kind == "reply":
                    waiter = self.replies.get(message.get("id"))
                    if waiter and waiter[2] is process:
                        waiter[1].append(message)
                        waiter[0].set()
                elif kind in ("snapshot", "kline", "source_error") and not state.get('closing'):
                    self.on_push(kind, message.get("data") or {}, utcnow().isoformat())
        finally:
            state.setdefault("fatal", "source_failed")
            ready.set()
            for event, slot, owner in list(self.replies.values()):
                if owner is process and not slot:
                    slot.append({"code": "source_failed", "error": "银河会话已退出。"})
                    event.set()
            # Never wait for the operation lock in a reader being joined by stop().
            if not state.get("closing"):
                threading.Thread(target=self._lost, args=(process,), daemon=True).start()

    def _lost(self, process):
        with self.operations:
            if self.process is process:
                self.stop(reason='unexpected_exit')

    def _running(self):
        process = self.process
        return process is not None and process.poll() is None

    def _cancel_idle(self):
        if self.timer is not None:
            self.timer.cancel()
        self.timer = self.idle_at = None

    def _idle(self):
        if self.process is None or any(self.wanted.values()) or self.timer is not None:
            return
        self.idle_at = utcnow() + timedelta(seconds=self.idle_seconds)
        self.timer = threading.Timer(self.idle_seconds, self._expire)
        self.timer.daemon = True
        self.timer.start()

    def _expire(self):
        with self.operations:
            if self.timer is threading.current_thread() and not any(self.wanted.values()):
                self.stop(reason='idle')

    def watch(self, wanted):
        with self.operations:
            self.wanted = wanted
            if any(wanted.values()):
                self._cancel_idle()
                self.ensure(wanted)
            else:
                # Repeated empty ticks neither login nor postpone the last release.
                self._idle()

    def ensure(self, subscription=None, timeout=None):
        with self.operations:
            if self.closed:
                raise LedgerError('source_unavailable', '银河会话已关闭。')
            if subscription is not None:
                self.wanted = subscription
            if self.process and (not self._running() or self.state.get('fatal')):
                self.stop(reason='unexpected_exit')
            if self.blocked or time.monotonic() < self.retry_at:
                raise LedgerError("source_unavailable", "银河会话已隔离或正在退避，请检查账号占用。")
            # Short queries may reuse a draining subscription without rebuilding an empty feed.
            if self._running() and (self.wanted == self.subscription or not any(self.wanted.values())):
                return
            started = time.monotonic()
            if self.process:
                self.stop(reason='switch')
                if self.blocked:
                    raise LedgerError('source_unavailable', '银河注销未确认，暂停重建。')
                self.switches = [*self.switches[-9:], {"at": utcnow().isoformat(),
                                  **{k: len(v) for k, v in self.wanted.items()}}]
            budget = self.ready_timeout if timeout is None else min(self.ready_timeout, timeout - (time.monotonic() - started))
            if budget <= 0:
                raise LedgerError('source_timeout', '银河请求截止时间已过。')
            try:
                self._spawn(self.wanted, budget)
                self.subscription = self.wanted
                self.backoff = 5.0
                self.restarts += 1
            except BaseException as exc:
                self.stop(reason='startup_failed', graceful=False)
                self.retry_at = time.monotonic() + self.backoff
                self.backoff = min(self.backoff * 2, 60.0)
                if isinstance(exc, OSError):
                    raise LedgerError("source_failed", "银河进程启动失败。") from exc
                raise

    def request(self, op, timeout=10, **arguments):
        deadline = time.monotonic() + timeout
        if not self.operations.acquire(timeout=timeout):
            raise LedgerError('source_timeout', '银河会话正忙，等待查询超时。')
        try:
            self._cancel_idle()
            self.inflight = {'operation': op, 'deadline': (utcnow() + timedelta(
                seconds=deadline - time.monotonic())).isoformat()}
            return self._request(op, deadline, **arguments)
        finally:
            self.inflight = None
            self._idle()
            self.operations.release()

    def _request(self, op, deadline, **arguments):
        self.ensure(timeout=deadline - time.monotonic())
        ident = next(self.ids)
        event, slot = threading.Event(), []
        self.replies[ident] = (event, slot, self.process)
        try:
            self.process.stdin.write(json.dumps({"id": ident, "op": op, **arguments}) + "\n")
            self.process.stdin.flush()
            if not event.wait(max(0, deadline - time.monotonic())):
                self.stop(graceful=False, reason='timeout')
                raise LedgerError("source_timeout", "银河查询超时。")
        except OSError as exc:
            self.stop(reason='unexpected_exit')
            raise LedgerError("source_failed", "银河会话不可用。") from exc
        finally:
            self.replies.pop(ident, None)
        reply = slot[0]
        if "code" in reply:
            raise LedgerError(reply["code"], reply.get("error", "银河查询失败。"))
        return SourceRows(reply['data'], reply['errors']) if reply.get('errors') else reply['data']

    def stop(self, *, graceful=True, reason='shutdown'):
        with self.operations:
            self._cancel_idle()
            process = self.process
            if process is None:
                return
            started = time.monotonic()
            if (process.poll() is not None or self.state.get('fatal')) and reason != 'startup_failed':
                reason = 'unexpected_exit'
            self.state['closing'] = True
            forced = False
            try:
                if not graceful and process.poll() is None:
                    forced = True
                    process.kill()
                process.stdin.close()
                process.wait(self.close_timeout)
            except (OSError, subprocess.TimeoutExpired):
                forced = True
                process.kill()
                try:
                    process.wait(self.close_timeout)
                except subprocess.TimeoutExpired as exc:
                    self.blocked = True
                    log.error("Galaxy child %d not reaped, account quarantined", process.pid)
                    raise LedgerError('source_busy', '银河子进程退出未确认。') from exc
            if self.reader and self.reader.ident is not None:
                self.reader.join(timeout=1)
                if self.reader.is_alive():
                    self.blocked = True
            process.stdout.close()
            self.forced += int(forced)
            if reason == 'unexpected_exit':
                self.unexpected += 1
                # Native forced logout can exit with status zero, without a logout reply.
                if process.returncode == 0 or self.unexpected >= 3:
                    self.blocked = True
                elif self.command is None:
                    self.retry_at = time.monotonic() + 5
            if self.state.get('logout') is False or (forced and graceful):
                self.blocked = True
            self.last_exit = dict(reason=reason, pid=process.pid, at=utcnow().isoformat(),
                                  seconds=round(time.monotonic() - started, 3), returncode=process.returncode,
                                  forced=forced, sdk_logout=self.state.get('logout'))
            if self.blocked or forced or reason == 'unexpected_exit':
                log.warning("Galaxy exit %s blocked=%s", self.last_exit, self.blocked)
            self.process = self.reader = None
            self.subscription = {"snapshot": [], "min1": []}

    def close(self):
        with self.operations:
            self.closed = True
            self.stop()

    def status(self):
        process, idle = self.process, self.idle_at
        return dict(running=self._running(), restarts=self.restarts, switches=self.switches,
                    pid=process.pid if process else None, owner_pid=os.getpid(), blocked=self.blocked,
                    started_at=self.started_at, idle_deadline=idle.isoformat() if idle else None,
                    inflight=self.inflight, last_exit=self.last_exit, forced=self.forced, unexpected=self.unexpected,
                    subscription={k: len(v) for k, v in self.subscription.items()},
                    demand={k: len(v) for k, v in self.wanted.items()})


class GalaxyIntraday:
    name = "galaxy"
    capabilities = {"snapshot_query": True, "bars_query": True, "snapshot_push": True, "bars_push": True,
                    "depth": 5, "markets": ["SH", "SZ"], "batch": 50, "periods": ["1m"],
                    # Weekend queries returned real frames and minutes; live pushes are not yet measured.
                    # Off-hours account test on 2026-12-12: queries return real frames and minutes; subscriptions
                    # start but no push arrives outside trading, so push timing is still unmeasured.
                    "evidence": {"snapshot_query": "account_tested_offhours", "bars_query": "account_tested_offhours",
                                 "snapshot_push": "subscribed_offhours_no_data", "bars_push": "subscribed_offhours_no_data"}}

    def __init__(self, connection, *, sessions=None, clock_source=utcnow, command=None, timeout=10):
        self.sessions = sessions or (lambda: [])
        self.clock = clock_source
        self.timeout = timeout
        self.sink = None
        self.subscription_errors = {}
        self.session = Session(connection, command=command, on_push=self._pushed)

    def _pushed(self, kind, record, received):
        if kind == 'source_error':
            self._subscription_status(record)
            if record.get('code') and self.sink is not None:
                self.sink.health[self.name]['last_error'] = {'at': received, 'code': record['code']}
            return
        if self.sink is None:
            return
        try:
            if kind == "snapshot":
                row = frame(record, received)
                self.sink.accept_frames([row])
                self.subscription_errors.pop((row['symbol'], 'snapshot'), None)
            else:
                row = bar(record, received)
                self.sink.accept_bars([row])
                self.subscription_errors.pop((row['symbol'], '1m'), None)
        except (KeyError, ValueError, TypeError):
            self.sink.stats["rejected_pushes"] += 1

    def _subscription_status(self, status):
        if status.get('symbol') and status.get('kind') in ('snapshot', '1m'):
            key = (status['symbol'], status['kind'])
            if status.get('code') is None:
                self.subscription_errors.pop(key, None)
            else:
                self.subscription_errors[key] = status

    def errors_for(self, symbol, kind):
        """Only explicit subscription outcomes can determine watch admission/readiness."""
        issue = self.subscription_errors.get((symbol, kind))
        return [issue] if issue is not None else []

    def query_snapshot(self, symbols):
        """Latest frame per symbol, read from a narrow window ending now or at the last trade."""
        now = self.clock()
        since = (clock.last_trading_moment(now, list(self.sessions())) or now).astimezone(SHANGHAI)
        now = now.astimezone(SHANGHAI)
        end = now if since == now else since + timedelta(minutes=2)
        if since.hour == 15 and now >= since + timedelta(minutes=3):
            # Some closing corrections only arrive after 15:06.
            end = min(now, since + timedelta(minutes=10))
        begin = max(since - timedelta(minutes=2), since.replace(hour=9, minute=15, second=0, microsecond=0))
        local_begin, local_end = begin.astimezone(SHANGHAI), end.astimezone(SHANGHAI)
        rows = self.session.request("query_snapshot", timeout=self.timeout, codes=[vendor(s) for s in symbols],
                                    date=int(local_begin.strftime("%Y%m%d")),
                                    begin_time=int(local_begin.strftime("%H%M%S")) * 1000,
                                    end_time=int(local_end.strftime("%H%M%S")) * 1000)
        received = utcnow().isoformat()
        latest = {}
        for record in rows:
            try:
                candidate = frame(record, received)
            except (KeyError, ValueError, TypeError):
                continue
            if candidate["symbol"] not in latest or candidate["as_of"] > latest[candidate["symbol"]]["as_of"]:
                latest[candidate["symbol"]] = candidate
        # Query access cannot grant, deny or clear a subscription outcome.
        return SourceRows(list(latest.values()), getattr(rows, 'errors', []))

    def query_bars(self, symbols, session, begin, end):
        rows = self.session.request("query_kline", timeout=self.timeout, codes=[vendor(s) for s in symbols],
                                    date=int(session.replace("-", "")), begin_time=int(begin.replace(":", "")),
                                    end_time=int(end.replace(":", "")))
        received = utcnow().isoformat()
        result = []
        for record in rows:
            try:
                result.append(bar(record, received))
            except (KeyError, ValueError, TypeError):
                continue
        return SourceRows(result, getattr(rows, 'errors', []))

    def closing_batch(self, date, symbols, minutes):
        """A small owner-local reconciliation. No account handoff and no subscription changes."""
        from . import models
        if not 1 <= len(symbols) <= 5 or not set(minutes) <= set(symbols):
            raise LedgerError('invalid_input', 'invalid close batch')
        codes = [vendor(s) for s in symbols]
        stamp = int(date.replace('-', ''))
        result = self.session.request('query_snapshot', timeout=self.timeout, codes=codes, date=stamp,
                                      begin_time=145950000, end_time=151000000)
        if getattr(result, 'errors', None):
            raise LedgerError('source_failed', 'close snapshot failed')
        frames, days, groups = {}, {}, {}
        received = utcnow().isoformat()
        for record in result:
            candidate = models.snapshot(frame(record, received))
            s = candidate['symbol']
            if s in symbols and (s not in frames or frames[s]['as_of'] < candidate['as_of']):
                frames[s] = candidate
        result = self.session.request('history_kline', timeout=self.timeout, codes=codes,
                                      period='1d', start_date=stamp, end_date=stamp)
        if getattr(result, 'errors', None):
            raise LedgerError('source_failed', 'close day failed')
        for record in result:
            s = ours(record['code'])
            if s not in symbols or s in days:
                raise LedgerError('invalid_history_data', 'unexpected close identity')
            days[s] = dict(record, session=str(shanghai(record['kline_time']).date()))
        if minutes:
            result = self.query_bars(minutes, date, '09:30', '15:00')
            if getattr(result, 'errors', None):
                raise LedgerError('source_failed', 'close minutes failed')
            for row in result:
                if row['symbol'] in minutes and row['session_date'] == date:
                    groups.setdefault(row['symbol'], []).append(models.bar(row))
        return frames, days, groups

    def watch(self, demand, sink):
        self.sink = sink
        wanted = {"snapshot": [vendor(s) for s in demand.get("snapshot", [])],
                  "min1": [vendor(s) for s in demand.get("1m", [])]}
        self.session.watch(wanted)

    def begin_close(self):
        if hasattr(self, 'gateway'):
            self.gateway.quiesce()

    def close(self):
        if hasattr(self, 'reference_provider'):
            self.reference_provider.session = None
        if hasattr(self, 'gateway'):
            self.gateway.close()
        else:
            self.session.close()

    def status(self):
        return self.session.status()
