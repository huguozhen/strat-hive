"""Galaxy intraday adapter: one supervised SDK session for queries and realtime callbacks."""
from datetime import datetime, timedelta, timezone
import itertools
import json
import logging
from pathlib import Path
import subprocess
import sys
import threading
import time

from strathive.core.rules import SHANGHAI, LedgerError
from strathive.data.indices import is_index
from strathive.data.models import SourceRows, utcnow

from . import session as clock

log = logging.getLogger("strathive.intraday")
CHILD = Path(__file__).resolve().parents[2] / "sources" / "galaxy_session.py"
SH_PHASES = {"S": "pre_open", "C": "opening_auction", "T": "continuous", "E": "closed", "P": "suspended"}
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
    # Shanghai keeps 'T' across the lunch break and has no closing-auction letter.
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
            **({"kind": "index", "volume_unit": "source_native"} if is_index(symbol) else {"volume_unit": "shares"})}


def bar(record, received_at, source="galaxy"):
    """Galaxy labels a minute by its start: 09:30 covers 09:30:00-09:30:59."""
    start = shanghai(record.get("kline_time") or record.get("index_time"))
    return {"symbol": ours(record["code"]), "session_date": start.date().isoformat(),
            "interval_start": start.isoformat(), "interval_end": (start + timedelta(minutes=1)).isoformat(),
            "open": record["open"], "high": record["high"], "low": record["low"], "close": record["close"],
            "volume": record["volume"], "amount": record["amount"], "source": source, "received_at": received_at,
            "volume_unit": "source_native" if is_index(ours(record["code"])) else "shares"}


class Session:
    """Supervises the SDK child; restarts it with back-off and on subscription changes."""
    def __init__(self, connection, *, command=None, ready_timeout=30, on_push=None):
        self.connection = connection
        self.command = command
        self.ready_timeout = ready_timeout
        self.on_push = on_push or (lambda kind, record, received: None)
        self.lock = threading.RLock()
        self.operations = threading.RLock()
        self.process = None
        self.subscription = {"snapshot": [], "min1": []}
        self.replies = {}
        self.ids = itertools.count(1)
        self.retry_at = 0.0
        self.backoff = 5.0
        self.restarts = 0
        self.switches = []
        self.closed = False

    def _spawn(self, subscription, timeout=None):
        if self.command is None:
            from strathive.sources.sdk import sdk_python
            command = [str(sdk_python()), "-E", "-s", str(CHILD)]
        else:
            command = self.command
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, text=True, bufsize=1, cwd=str(CHILD.parent))
        process.stdin.write(json.dumps({"connection": self.connection, "subscribe": subscription}) + "\n")
        process.stdin.flush()
        ready = threading.Event()
        state = {}
        threading.Thread(target=self._read, args=(process, ready, state), daemon=True,
                         name="galaxy-session-reader").start()
        if not ready.wait(self.ready_timeout if timeout is None else min(timeout, self.ready_timeout)) or "fatal" in state:
            process.kill()
            process.wait()
            raise LedgerError(state.get("fatal", "source_timeout"), "银河会话未能就绪。")
        return process

    def _read(self, process, ready, state):
        for line in process.stdout:
            try:
                message = json.loads(line)
            except ValueError:
                continue
            kind = message.get("type")
            if kind == "ready":
                ready.set()
            elif kind == "fatal":
                state["fatal"] = message.get("code", "source_failed")
                ready.set()
            elif kind == "reply":
                waiter = self.replies.get(message.get("id"))
                if waiter and waiter[2] is process:
                    waiter[1].append(message)
                    waiter[0].set()
            elif kind in ("snapshot", "kline", "source_error"):
                self.on_push(kind, message.get("data") or {}, datetime.now(timezone.utc).isoformat())
        # The child is gone: fail everyone still waiting on it.
        state.setdefault("fatal", "source_failed")
        ready.set()
        for event, slot, owner in list(self.replies.values()):
            if owner is process and not slot:
                slot.append({"code": "source_failed", "error": "银河会话已退出。"})
                event.set()

    def _running(self):
        return self.process is not None and self.process.poll() is None

    def ensure(self, subscription=None, timeout=None):
        with self.operations, self.lock:
            if self.closed:
                raise LedgerError('source_unavailable', '银河会话已关闭。')
            wanted = subscription if subscription is not None else self.subscription
            if self._running() and wanted == self.subscription:
                return
            if time.monotonic() < self.retry_at:
                raise LedgerError("source_unavailable", "银河会话正在退避重连。")
            if self._running():
                started = utcnow()
                self.stop()
                self.switches.append({"at": started.isoformat(), "snapshot": len(wanted["snapshot"]),
                                      "min1": len(wanted["min1"])})
            try:
                self.process = self._spawn(wanted, timeout)
                self.subscription = wanted
                self.backoff = 5.0
                self.restarts += 1
            except LedgerError:
                self.retry_at = time.monotonic() + self.backoff
                self.backoff = min(self.backoff * 2, 60.0)
                raise

    def request(self, op, timeout=10, **arguments):
        deadline = time.monotonic() + timeout
        if not self.operations.acquire(timeout=timeout):
            raise LedgerError('source_timeout', '银河会话正忙，等待查询超时。')
        try:
            return self._request(op, deadline, **arguments)
        finally:
            self.operations.release()

    def _request(self, op, deadline, **arguments):
        self.ensure(timeout=max(0, deadline - time.monotonic()))
        ident = next(self.ids)
        event, slot = threading.Event(), []
        self.replies[ident] = (event, slot, self.process)
        try:
            with self.lock:
                self.process.stdin.write(json.dumps({"id": ident, "op": op, **arguments}) + "\n")
                self.process.stdin.flush()
            if not event.wait(max(0, deadline - time.monotonic())):
                # A stuck vendor query would block every subsequent operation on
                # this shared session. Kill it and reconnect on the next request.
                self.stop(graceful=False)
                raise LedgerError("source_timeout", "银河查询超时。")
        except (BrokenPipeError, OSError) as exc:
            raise LedgerError("source_failed", "银河会话不可用。") from exc
        finally:
            self.replies.pop(ident, None)
        reply = slot[0]
        if "code" in reply:
            raise LedgerError(reply["code"], reply.get("error", "银河查询失败。"))
        return SourceRows(reply['data'], reply['errors']) if reply.get('errors') else reply['data']

    def stop(self, *, graceful=True):
        with self.operations, self.lock:
            if self.process is not None:
                try:
                    if not graceful:
                        self.process.kill()
                    else:
                        self.process.stdin.close()
                    self.process.wait(5)
                except (OSError, subprocess.TimeoutExpired):
                    self.process.kill()
                    self.process.wait()
                self.process = None

    def close(self):
        """Permanently close an owner; queued work must not start a new login."""
        with self.operations:
            self.closed = True
            self.stop()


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
        received = utcnow().isoformat()
        since = (clock.last_trading_moment(now, list(self.sessions())) or now).astimezone(SHANGHAI)
        now = now.astimezone(SHANGHAI)
        end = now if since == now else since + timedelta(minutes=2)
        begin = max(since - timedelta(minutes=2), since.replace(hour=9, minute=15, second=0, microsecond=0))
        local_begin, local_end = begin.astimezone(SHANGHAI), end.astimezone(SHANGHAI)
        rows = self.session.request("query_snapshot", timeout=self.timeout, codes=[vendor(s) for s in symbols],
                                    date=int(local_begin.strftime("%Y%m%d")),
                                    begin_time=int(local_begin.strftime("%H%M%S")) * 1000,
                                    end_time=int(local_end.strftime("%H%M%S")) * 1000)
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
        received = utcnow().isoformat()
        rows = self.session.request("query_kline", timeout=self.timeout, codes=[vendor(s) for s in symbols],
                                    date=int(session.replace("-", "")), begin_time=int(begin.replace(":", "")),
                                    end_time=int(end.replace(":", "")))
        result = []
        for record in rows:
            try:
                result.append(bar(record, received))
            except (KeyError, ValueError, TypeError):
                continue
        return SourceRows(result, getattr(rows, 'errors', []))

    def watch(self, demand, sink):
        self.sink = sink
        wanted = {"snapshot": [vendor(s) for s in demand.get("snapshot", [])],
                  "min1": [vendor(s) for s in demand.get("1m", [])]}
        if wanted != self.session.subscription or not self.session._running():
            if wanted["snapshot"] or wanted["min1"] or self.session._running():
                self.session.ensure(wanted)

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
        return {"running": self.session._running(), "restarts": self.session.restarts,
                "subscription": {k: len(v) for k, v in self.session.subscription.items()},
                "switches": self.session.switches[-10:]}
