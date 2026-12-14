"""Cache-first intraday reads: route misses by capability, merge concurrent cold reads, fill only gaps."""
from collections import Counter
from datetime import datetime, timedelta
from decimal import Decimal
import logging
import secrets
import threading

from strathive.core.rules import SHANGHAI, LedgerError, require
from strathive.data.models import utcnow

from . import models, session as clock
from .cache import IntradayCache

log = logging.getLogger("strathive.intraday")
MAX_SYMBOLS = 100
MAX_BAR_SYMBOLS = 20


# A minute bar still missing this long after its end is treated as final; incremental reads move past it.
LATE_SECONDS = 120


class Flight:
    def __init__(self):
        self.event = threading.Event()
        self.errors = []


class Flights:
    """Concurrent identical cold reads share one upstream call; the callers that waited get its source errors."""
    def __init__(self):
        self.lock = threading.Lock()
        self.running = {}

    def claim(self, keys):
        with self.lock:
            mine = [k for k in keys if k not in self.running]
            theirs = [(k, self.running[k]) for k in keys if k in self.running]
            for key in mine:
                self.running[key] = Flight()
        return mine, theirs

    def release(self, keys, errors):
        with self.lock:
            for key in keys:
                flight = self.running.pop(key)
                flight.errors = list(errors.get(key[1], ()))
                flight.event.set()

    def wait(self, theirs, timeout, errors):
        """Wait for the calls this one joined, adding their failures, or a timeout, to errors."""
        for key, flight in theirs:
            if flight.event.wait(timeout):
                errors.setdefault(key[1], []).extend(flight.errors)
            else:
                errors.setdefault(key[1], []).append({"source": "shared_read", "code": "timeout"})


class Intraday:
    def __init__(self, adapters=(), *, cache=None, clock_source=utcnow, sessions=None, timeout=10):
        self.adapters = list(adapters)
        self.cache = cache or IntradayCache()
        # Identifies this cache's life: frame numbers restart with the service, so a reader resyncs on change.
        self.epoch = secrets.token_hex(8)
        self.clock = clock_source
        self._sessions = sessions
        self._calendar = (None, None)
        self.timeout = timeout
        self.flights = Flights()
        self.stats = Counter()
        self.health = {a.name: {"last_success": None, "last_error": None} for a in self.adapters}

    # -- calendar ---------------------------------------------------------
    def sessions(self, now):
        """Trading days, refreshed daily; weekdays only as a labelled fallback."""
        today = clock.local(now).date()
        cached_day, cached = self._calendar
        if cached_day == today:
            return cached
        try:
            days = sorted(self._sessions()) if self._sessions else None
            require(bool(days) and days[-1] >= today.isoformat(), "calendar does not cover today", "source_unavailable")
            result = (tuple(days), True)
        except (LedgerError, ValueError, TypeError, OSError):
            days = [(today + timedelta(days=n)).isoformat() for n in range(-14, 8)]
            result = (tuple(d for d in days if datetime.fromisoformat(d).weekday() < 5), False)
        self._calendar = (today, result)
        return result

    # -- source routing -----------------------------------------------------
    def _route(self, capability, symbols, depth=1):
        for adapter in self.adapters:
            caps = adapter.capabilities
            if not caps.get(capability) or caps.get("depth", 1) < depth:
                continue
            markets = set(caps.get("markets", ("SH", "SZ")))
            accepted = [s for s in symbols if s.split(".")[0] in markets]
            if accepted:
                yield adapter, accepted

    def _call(self, adapter, method, *args):
        self.stats[f"source_calls.{adapter.name}.{method}"] += 1
        started = utcnow()
        try:
            rows = getattr(adapter, method)(*args)
            if getattr(rows, 'errors', []):
                self.health[adapter.name]['last_error'] = {'at': utcnow().isoformat(),
                                                         'code': rows.errors[0]['code']}
            if rows or not getattr(rows, 'errors', []):
                self.health[adapter.name]["last_success"] = utcnow().isoformat()
            return rows
        except (LedgerError, OSError, ValueError, TypeError, KeyError) as exc:
            code = exc.code if isinstance(exc, LedgerError) else "source_failed"
            self.health[adapter.name]["last_error"] = {"at": utcnow().isoformat(), "code": code}
            log.warning("source=%s method=%s failed: %s", adapter.name, method, code)
            raise LedgerError(code, str(exc)) from exc
        finally:
            self.stats[f"source_seconds.{adapter.name}"] += (utcnow() - started).total_seconds()

    def errors_for(self, symbol, kind):
        return [error for adapter in self.adapters if hasattr(adapter, 'errors_for')
                for error in adapter.errors_for(symbol, kind)]

    def accept_frames(self, rows):
        stored = 0
        for raw in rows:
            try:
                stored += self.cache.put_frame(models.snapshot(raw))
            except (ValueError, TypeError, KeyError):
                self.stats["rejected_frames"] += 1
        return stored

    def accept_bars(self, rows):
        valid = []
        for raw in rows:
            try:
                valid.append(models.bar(raw))
            except (ValueError, TypeError, KeyError):
                self.stats["rejected_bars"] += 1
        return self.cache.put_bars(valid)

    # -- order book ---------------------------------------------------------
    def _judge(self, frames, depth, max_age, now, since):
        """Best usable frame: young enough, or taken after trading last moved."""
        best = None
        for frame in sorted(frames, key=lambda f: f["as_of"], reverse=True):
            if frame["depth"] < depth:
                continue
            observed = datetime.fromisoformat(frame["as_of"])
            if (now - observed).total_seconds() <= max_age:
                return frame, "current"
            if since is not None and since != now and observed >= since - timedelta(seconds=60):
                return frame, "market_paused"
            best = best or frame
        return best, "stale" if best else "unavailable"

    def snapshot(self, symbols, *, depth=1, max_age_seconds=10, changed_since=None, epoch=None):
        """Latest usable frame per symbol. With changed_since (and the epoch it came from), only symbols with a
        newer frame, or no usable one, are returned; the rest are listed as unchanged."""
        symbols = list(dict.fromkeys(symbols))
        require(0 < len(symbols) <= MAX_SYMBOLS, f"request 1-{MAX_SYMBOLS} symbols")
        require(1 <= depth <= 5 and 1 <= max_age_seconds <= 3600, "depth is 1-5 and max_age_seconds 1-3600")
        require(changed_since is None or (type(changed_since) is int and changed_since >= 0 and bool(epoch)),
                "changed_since is the seq of an earlier result and needs its epoch")
        # Read before any frame is judged: a frame stored meanwhile is sent now and may be sent once more.
        high_water = self.cache.seq
        now = self.clock()
        sessions, verified = self.sessions(now)
        since = clock.last_trading_moment(now, sessions)
        verdicts = {s: self._judge(self.cache.frames_for(s), depth, max_age_seconds, now, since) for s in symbols}
        misses = [s for s, (_, state) in verdicts.items() if state not in ("current", "market_paused")]
        errors, refreshed = {}, set()
        if misses:
            mine, theirs = self.flights.claim([("frame", s) for s in misses])
            try:
                pending = [key[1] for key in mine]
                for adapter, batch in self._route("snapshot_query", pending, depth):
                    limit = adapter.capabilities.get("batch", 50)
                    for start in range(0, len(batch), limit):
                        try:
                            rows = self._call(adapter, "query_snapshot", batch[start:start + limit])
                            self.accept_frames(rows)
                            for error in getattr(rows, 'errors', []):
                                errors.setdefault(error['symbol'], []).append(error)
                        except LedgerError as exc:
                            for s in batch[start:start + limit]:
                                errors.setdefault(s, []).append({"source": adapter.name, "code": exc.code})
                    pending = [s for s in pending
                               if self._judge(self.cache.frames_for(s), depth, max_age_seconds, now, since)[1]
                               not in ("current", "market_paused")]
                refreshed = {key[1] for key in mine}
            finally:
                self.flights.release(mine, errors)
            self.flights.wait(theirs, self.timeout, errors)
            self.stats["merged_cold_reads"] += len(theirs)
            # Fetching or waiting took time: judge every frame, age and served_at against the clock now.
            now = self.clock()
            since = clock.last_trading_moment(now, sessions)
            verdicts = {s: self._judge(self.cache.frames_for(s), depth, max_age_seconds, now, since) for s in symbols}
        results = []
        for s in symbols:
            frame, state = verdicts[s]
            self.stats["frame_hits" if s not in misses else "frame_misses"] += 1
            view = None if frame is None else {**frame, "bids": frame["bids"][:depth], "asks": frame["asks"][:depth],
                                               "age_seconds": round((now - datetime.fromisoformat(frame["as_of"])).total_seconds(), 3)}
            usable = state in ("current", "market_paused")
            reasons = ([] if usable else ["no_source_frame"] if frame is None else ["older_than_max_age"])
            if view is not None and usable and view.get("kind") != "index" and not view["bids"] and not view["asks"]:
                reasons.append("empty_book")
            results.append({"symbol": s, "availability": state, "snapshot": view if usable else None,
                            "last_observation": None if usable else view,
                            "cache": "hit" if s not in misses else "refreshed" if s in refreshed else "merged",
                            "reasons": reasons, "errors": errors.get(s, [])})
        resync = changed_since is not None and epoch != self.epoch
        unchanged = []
        if changed_since is not None and not resync:
            kept = []
            for row in results:
                frame = row["snapshot"]
                if frame is not None and frame["seq"] <= changed_since:
                    unchanged.append(row["symbol"])
                else:
                    kept.append(row)
            results = kept
        return {"served_at": now.isoformat(), "session_date": clock.local(now).date().isoformat(),
                "phase": clock.phase(now, clock.local(now).date().isoformat() in sessions),
                "calendar_verified": verified, "depth": depth, "max_age_seconds": max_age_seconds,
                "epoch": self.epoch, "seq": high_water, "resync": resync, "unchanged": unchanged,
                "results": results}

    # -- minute bars --------------------------------------------------------
    def _expected(self, session, now, period, last, start, end):
        closed = clock.closed_minutes(session, now)
        if period == "5m":
            periods = [e for e in clock.five_minute_ends(session) if datetime.fromisoformat(e) <= now]
        else:
            periods = closed
        def label(e):
            width = 5 if period == "5m" else 1
            return (datetime.fromisoformat(e) - timedelta(minutes=width)).strftime("%H:%M")
        if start or end:
            periods = [e for e in periods if (not start or label(e) >= start) and (not end or label(e) <= end)]
        elif last:
            periods = periods[-last:]
        if period == "5m":
            minutes = [m for e in periods for m in
                       ((datetime.fromisoformat(e) - timedelta(minutes=n)).isoformat() for n in range(4, -1, -1))]
        else:
            minutes = periods
        return periods, minutes

    def _fill(self, symbols, session, needed):
        """Ask sources only for the span of minutes still missing, symbol by symbol coalesced.

        Returns source errors per symbol and the symbols read by waiting on another caller's call, whose span
        may not have covered this caller's gaps: their gaps are not evidence of minutes that will never come."""
        errors = {}
        mine, theirs = self.flights.claim([("bars", s, session) for s in symbols])
        try:
            pending = {key[1]: [m for m in needed[key[1]] if m not in self.cache.closed_bars(key[1], session)]
                       for key in mine}
            for adapter, batch in self._route("bars_query", [s for s, gap in pending.items() if gap]):
                limit = adapter.capabilities.get("batch", 50)
                for first in range(0, len(batch), limit):
                    group = batch[first:first + limit]
                    span = sorted(m for s in group for m in pending[s])
                    begin = clock.minute_start(span[0])[11:16]
                    finish = clock.minute_start(span[-1])[11:16]
                    if finish == "14:59":
                        finish = "15:00"  # some ETFs print a 15:00 bar after the close; keep it, flagged
                    try:
                        rows = self._call(adapter, "query_bars", group, session, begin, finish)
                        self.accept_bars(rows)
                        for error in getattr(rows, 'errors', []):
                            errors.setdefault(error['symbol'], []).append(error)
                    except LedgerError as exc:
                        for s in group:
                            errors.setdefault(s, []).append({"source": adapter.name, "code": exc.code})
                pending = {s: [m for m in gap if m not in self.cache.closed_bars(s, session)] for s, gap in pending.items()}
        finally:
            self.flights.release(mine, errors)
        self.flights.wait(theirs, self.timeout, errors)
        self.stats["merged_cold_reads"] += len(theirs)
        return errors, {key[1] for key, _ in theirs}

    def bars(self, symbols, *, session_date=None, period="1m", last=None, start=None, end=None,
             include_forming=False, after=None):
        """Closed bars of one session. after (a bar's interval_end, as next_after returned) gives the bars closed
        since; an after from an earlier session gives the whole session."""
        symbols = list(dict.fromkeys(symbols))
        require(0 < len(symbols) <= MAX_BAR_SYMBOLS, f"request 1-{MAX_BAR_SYMBOLS} symbols")
        require(period in ("1m", "5m"), "intraday periods are 1m and 5m")
        require(last is None or 1 <= last <= 240, "last is 1-240")
        require(not (last and (start or end)), "use either last or start/end")
        require(after is None or not (last or start or end), "use after alone, without last or start/end")
        for value in (start, end):
            require(value is None or (len(value) == 5 and value[2] == ":"), "times are HH:MM")
        now = self.clock()
        today = clock.local(now).date().isoformat()
        session = session_date or today
        require(session <= today, "session_date cannot be in the future")
        if after is not None:
            try:
                mark = datetime.fromisoformat(after)
            except (TypeError, ValueError):
                raise LedgerError("invalid_input", "after is a bar's interval_end with timezone") from None
            require(mark.tzinfo is not None, "after is a bar's interval_end with timezone")
            marked = clock.local(mark)
            require(marked.date().isoformat() <= session, "after is later than the session")
            # The next bar starts where the given one ended.
            start = marked.strftime("%H:%M") if marked.date().isoformat() == session else "00:00"
        sessions, verified = self.sessions(now)
        require(session in sessions or not verified, f"{session} is not a trading day", "not_trading_day")
        periods, minutes = self._expected(session, now, period, last if last or start or end else 5, start, end)
        wanted = set(minutes)
        if include_forming and period == "5m":
            # The forming 5m bar is built from the bucket's closed minutes plus the minute still forming.
            bucket = next((e for e in clock.five_minute_ends(session) if datetime.fromisoformat(e) > now), None)
            if bucket is not None:
                opened = datetime.fromisoformat(bucket) - timedelta(minutes=5)
                wanted |= {m for m in clock.closed_minutes(session, now) if datetime.fromisoformat(m) > opened}
        before = {s: wanted - self.cache.closed_bars(s, session).keys() for s in symbols}
        errors, joined = self._fill([s for s, gap in before.items() if gap], session,
                                    {s: sorted(gap) for s, gap in before.items()}) \
            if any(before.values()) else ({}, set())
        results = []
        for s in symbols:
            everything = self.cache.bars_for(s, session)
            cached = self.cache.closed_bars(s, session)
            rows = [cached[m] for m in minutes if m in cached]
            missing = [clock.minute_start(m) for m in minutes if m not in cached]
            if period == "5m":
                output = self._five(rows, periods)
            else:
                output = [{**row, "is_closed": True} for row in rows]
            if include_forming:
                bar = self._forming(everything, cached, session, period, now, start, end)
                if bar is not None:
                    output.append(bar)
            extra = [b for e, b in sorted(cached.items()) if not b["in_session"] and datetime.fromisoformat(e) <= now]
            next_after = self._next_after(output, periods, now, after, settled=not errors.get(s) and s not in joined)
            self.stats["bar_hits" if not before[s] else "bar_partial" if len(before[s]) < len(wanted) else "bar_misses"] += 1
            results.append({"symbol": s, "bars": output, "outside_session_bars": extra,
                            "coverage": {"expected_minutes": len(minutes), "present_minutes": len(rows),
                                         "missing_starts": missing,
                                         "availability": "complete" if not missing else "partial" if rows else "unavailable"},
                            "sources": sorted({r["source"] for r in rows}),
                            "cache": "hit" if not before[s] else "filled",
                            "forming_unavailable": include_forming and not any(not b["is_closed"] for b in output),
                            "next_after": next_after,
                            "errors": errors.get(s, [])})
        return {"served_at": now.isoformat(), "session_date": session, "period": period,
                "calendar_verified": verified, "phase": clock.phase(now, today in sessions),
                "adjustment": "none", "results": results}

    @staticmethod
    def _next_after(output, periods, now, after, *, settled):
        """Where the next incremental read starts: past every bar received, and past gaps old enough to be final
        (reported once in coverage), but never past a recent gap a late source may still fill. A gap counts as
        final only when this call's source read succeeded: after a failure the cursor stops at the first gap."""
        present = {b["interval_end"] for b in output if b["is_closed"] and b.get("complete", True)}
        mark = after
        for end in periods:
            final = settled and (now - datetime.fromisoformat(end)).total_seconds() > LATE_SECONDS
            if end in present or final:
                mark = end
            else:
                break
        return mark

    def _forming(self, everything, cached, session, period, now, start, end):
        """The bar still forming at the requested period, only if it falls inside the requested window."""
        minute = next((b for e, b in sorted(everything.items()) if datetime.fromisoformat(e) > now), None)
        # An extra print outside the 240 regular minutes (e.g. an ETF's 11:30 label) forms no regular bar;
        # once closed it is listed in outside_session_bars.
        if minute is None or not minute.get("in_session", True):
            return None
        if period == "5m":
            closes = datetime.fromisoformat(minute["interval_end"])
            last = next((e for e in clock.five_minute_ends(session) if datetime.fromisoformat(e) >= closes), None)
            if last is None or not datetime.fromisoformat(last) - timedelta(minutes=5) < closes:
                return None
            members = [b for e, b in cached.items()
                       if datetime.fromisoformat(last) - timedelta(minutes=5) < datetime.fromisoformat(e) <= closes]
            built = self._five([*members, minute], [last])
            if not built:
                return None
            bar = {**built[0], "complete": False}
        else:
            bar = dict(minute)
        label = datetime.fromisoformat(bar["interval_start"]).astimezone(SHANGHAI).strftime("%H:%M")
        if (start and label < start) or (end and label > end):
            return None
        return {**bar, "is_closed": False}

    @staticmethod
    def _five(rows, periods):
        by_end = {r["interval_end"]: r for r in rows}
        output = []
        for end in periods:
            last = datetime.fromisoformat(end)
            members = [by_end.get((last - timedelta(minutes=n)).isoformat()) for n in range(4, -1, -1)]
            present = [m for m in members if m]
            if not present:
                continue
            output.append({"symbol": present[0]["symbol"], "session_date": present[0]["session_date"], "period": "5m",
                           "interval_start": (last - timedelta(minutes=5)).isoformat(), "interval_end": end,
                           "open": present[0]["open"], "close": present[-1]["close"],
                           "high": str(max(Decimal(m["high"]) for m in present)),
                           "low": str(min(Decimal(m["low"]) for m in present)),
                           "volume": sum(m["volume"] for m in present),
                           "amount": str(sum(Decimal(m["amount"]) for m in present)),
                           "volume_unit": present[0]["volume_unit"], "currency": "CNY", "adjustment": "none",
                           "source": sorted({m["source"] for m in present}), "base_count": len(present),
                           "complete": len(present) == 5, "is_closed": True})
        return output

    def next_close(self, now):
        """The close of the session in progress, or of the next trading day."""
        sessions, _ = self.sessions(now)
        return next((clock.at(s, 15, 0) for s in sessions if clock.at(s, 15, 0) > now), None)

    def capabilities(self):
        return [{"source": a.name, **a.capabilities, **self.health[a.name]} for a in self.adapters]
