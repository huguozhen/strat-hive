"""Keeps the union of live watches warm: push where a source can, bounded polling otherwise."""
from datetime import timedelta
import logging
import threading

from strathive.core.rules import LedgerError

from . import session as clock

log = logging.getLogger("strathive.intraday")


class Collector:
    def __init__(self, intraday, registry, *, poll_seconds=3, minute_lag_seconds=3):
        self.intraday = intraday
        self.registry = registry
        self.poll_seconds = poll_seconds
        self.minute_lag = timedelta(seconds=minute_lag_seconds)
        self.demand = {"snapshot": [], "1m": []}
        self.upstream = {}
        self._last_poll = None
        self._last_minute = None
        self._stop = threading.Event()
        self._thread = None

    def _assign(self, kind, symbols):
        """Each symbol goes to the first push source able to carry it; the rest are polled."""
        capability = "snapshot_push" if kind == "snapshot" else "bars_push"
        assigned, left = {}, list(symbols)
        for adapter in self.intraday.adapters:
            if adapter.capabilities.get(capability):
                markets = set(adapter.capabilities.get("markets", ("SH", "SZ")))
                taken = [s for s in left if s.split(".")[0] in markets]
                assigned[adapter.name] = taken
                left = [s for s in left if s not in taken]
        return assigned, left

    def tick(self):
        if self._stop.is_set():
            return
        now = self.intraday.clock()
        self.demand = self.registry.demand(now)
        book = self.intraday.close_book
        if book:
            try:
                self.demand = book.custody(self.intraday, self.demand, self.registry.capacity, now)
            except Exception:
                log.exception("custody unavailable, following user leases only")
        self.intraday.cache.pin(set(self.demand["snapshot"]) | set(self.demand["1m"]))
        pushed = {}
        polled = {}
        for kind in ("snapshot", "1m"):
            assigned, polled[kind] = self._assign(kind, self.demand[kind])
            for name, symbols in assigned.items():
                pushed.setdefault(name, {})[kind] = symbols
        for adapter in self.intraday.adapters:
            if self._stop.is_set():
                return
            if adapter.name in pushed:
                try:
                    adapter.watch(pushed[adapter.name], self.intraday)
                except LedgerError as exc:
                    log.warning("source=%s watch failed: %s", adapter.name, exc.code)
        self.upstream = {"push": pushed, "poll": polled}
        if book and not self._stop.is_set():
            try:
                book.tick(self.intraday, now)
            except Exception:
                log.exception("close review failed, continuing with live reads")
        if self._stop.is_set() or not any(self.demand.values()):
            return
        sessions, _ = self.intraday.sessions(now)
        trading = clock.phase(now, clock.local(now).date().isoformat() in sessions)
        if trading not in clock.TRADING and trading != "lunch_break":
            return
        if polled["snapshot"] and trading in clock.TRADING and (
                self._last_poll is None or now - self._last_poll >= timedelta(seconds=self.poll_seconds)):
            self._last_poll = now
            for start in range(0, len(polled["snapshot"]), 100):
                if self._stop.is_set():
                    return
                self._quiet(self.intraday.snapshot, polled["snapshot"][start:start + 100],
                            max_age_seconds=self.poll_seconds)
        boundary = now.replace(second=0, microsecond=0)
        if now - boundary >= self.minute_lag and boundary != self._last_minute:
            self._last_minute = boundary
            # Pushed minutes may still have holes after a restart or reconnect; read those back.
            for start in range(0, len(self.demand["1m"]), 20):
                if self._stop.is_set():
                    return
                self._quiet(self.intraday.bars, self.demand["1m"][start:start + 20], start="09:30")

    @staticmethod
    def _quiet(call, *args, **kwargs):
        try:
            call(*args, **kwargs)
        except LedgerError as exc:
            log.warning("collector read failed: %s", exc.code)

    def status(self):
        return {"demand": {k: len(v) for k, v in self.demand.items()}, "upstream": self.upstream,
                "cache": self.intraday.cache.size()}

    def start(self, interval=1.0):
        def loop():
            while not self._stop.wait(interval):
                try:
                    self.tick()
                except Exception:  # keep warming other symbols; the failure is logged
                    log.exception("collector tick failed")
        self._thread = threading.Thread(target=loop, name="strathive-collector", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        for adapter in self.intraday.adapters:
            if hasattr(adapter, 'begin_close'):
                adapter.begin_close()
        # A tick may still be doing bounded source reads. Finish it before
        # releasing account ownership so it cannot create a new login afterward.
        if self._thread:
            self._thread.join()
        for adapter in self.intraday.adapters:
            if hasattr(adapter, "close"):
                adapter.close()
        try:
            self.intraday.cache.flush()
        except Exception:
            log.exception("minute replay flush failed at shutdown")
