"""Intraday cache and routing against counting fake sources."""

from datetime import datetime, timedelta
import threading
import time

import pytest

from strathive.core.rules import SHANGHAI, LedgerError
from strathive.data.intraday.service import Intraday

FRIDAY = "2026-12-11"
SESSIONS = ["2026-12-09", "2026-12-10", FRIDAY]


class Clock:
    def __init__(self, at):
        self.time = datetime.fromisoformat(f"{FRIDAY}T{at}+08:00")

    def __call__(self):
        return self.time

    def set(self, at):
        self.time = datetime.fromisoformat(f"{FRIDAY}T{at}+08:00")


def frame(symbol, at, source="fake", last="4.038", bids=(("4.037", 82500),), asks=(("4.038", 645200),)):
    return {"symbol": symbol, "session_date": at.astimezone(SHANGHAI).date().isoformat(), "phase": "continuous",
            "as_of": at.isoformat(), "received_at": at.isoformat(), "source": source, "last": last,
            "pre_close": "4.0", "open": "4.01", "high": "4.05", "low": "4.0", "volume": 1000, "amount": "4038",
            "bids": [{"price": p, "volume": v} for p, v in bids], "asks": [{"price": p, "volume": v} for p, v in asks],
            "depth": 5}


def minute(symbol, session, start, source="fake", price="4.03", received=None):
    begin = datetime.fromisoformat(f"{session}T{start}:00+08:00")
    return {"symbol": symbol, "session_date": session, "interval_start": begin.isoformat(),
            "interval_end": (begin + timedelta(minutes=1)).isoformat(), "open": price, "high": price, "low": price,
            "close": price, "volume": 100, "amount": "403", "source": source,
            "received_at": (received or begin + timedelta(minutes=1)).isoformat()}


class Source:
    def __init__(self, clock, name="fake", delay=0, fail=False, skip=(), **capabilities):
        self.name, self.clock, self.delay, self.fail, self.skip = name, clock, delay, fail, set(skip)
        self.capabilities = {"snapshot_query": True, "bars_query": True, "depth": 5, "batch": 50, **capabilities}
        self.calls = []

    def query_snapshot(self, symbols):
        self.calls.append(("snapshot", tuple(symbols)))
        time.sleep(self.delay)
        if self.fail:
            raise LedgerError("source_timeout", "timeout")
        return [frame(s, self.clock(), self.name) for s in symbols]

    def query_bars(self, symbols, session, begin, end):
        self.calls.append(("bars", tuple(symbols), begin, end))
        if self.fail:
            raise LedgerError("source_failed", "down")
        rows = []
        for s in symbols:
            at = datetime.fromisoformat(f"{session}T{begin}:00+08:00")
            while at.strftime("%H:%M") <= end and at + timedelta(minutes=1) <= self.clock():
                if at.strftime("%H:%M") not in self.skip and not ("11:30" <= at.strftime("%H:%M") < "13:00"):
                    rows.append(minute(s, session, at.strftime("%H:%M"), self.name))
                at += timedelta(minutes=1)
        return rows


def service(clock, *sources):
    return Intraday(sources, clock_source=clock, sessions=lambda: SESSIONS)


def test_cold_read_then_hot_read_without_source_call():
    clock = Clock("10:00:02")
    source = Source(clock)
    intraday = service(clock, source)
    cold = intraday.snapshot(["SH.510300"], depth=1, max_age_seconds=10)["results"][0]
    assert cold["availability"] == "current" and cold["cache"] == "refreshed"
    assert cold["snapshot"]["bids"] == [{"price": "4.037", "volume": 82500}] and cold["snapshot"]["last"] == "4.038"
    clock.time += timedelta(seconds=5)
    hot = intraday.snapshot(["SH.510300"], max_age_seconds=10)["results"][0]
    assert hot["cache"] == "hit" and len(source.calls) == 1
    clock.time += timedelta(seconds=30)
    assert intraday.snapshot(["SH.510300"], max_age_seconds=10)["results"][0]["cache"] == "refreshed"
    assert len(source.calls) == 2


def test_older_cold_frame_never_replaces_newer_push():
    clock = Clock("10:00:10")
    intraday = service(clock, Source(clock))
    intraday.accept_frames([frame("SH.510300", clock(), last="4.10")])
    intraday.accept_frames([frame("SH.510300", clock() - timedelta(seconds=8), last="4.00")])
    assert intraday.snapshot(["SH.510300"])["results"][0]["snapshot"]["last"] == "4.1"


def test_concurrent_cold_reads_share_one_upstream_call():
    clock = Clock("10:00:00")
    source = Source(clock, delay=0.3)
    intraday = service(clock, source)
    results = []
    threads = [threading.Thread(target=lambda: results.append(intraday.snapshot(["SZ.159915"])))
               for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(source.calls) == 1
    assert all(r["results"][0]["availability"] == "current" for r in results)


def test_lunch_break_keeps_last_frame_usable_and_flags_old_ones():
    clock = Clock("11:30:01")
    source = Source(clock)
    intraday = service(clock, source)
    intraday.snapshot(["SH.600000"])
    clock.set("12:10:00")
    paused = intraday.snapshot(["SH.600000"], max_age_seconds=10)
    assert paused["phase"] == "lunch_break" and paused["results"][0]["availability"] == "market_paused"
    assert len(source.calls) == 1
    old = Intraday([], clock_source=clock, sessions=lambda: SESSIONS)
    old.accept_frames([frame("SH.600000", datetime.fromisoformat(f"{FRIDAY}T10:00:00+08:00"))])
    stale = old.snapshot(["SH.600000"])["results"][0]
    assert stale["availability"] == "stale" and stale["snapshot"] is None
    assert stale["last_observation"]["as_of"].endswith("10:00:00+08:00")


def test_falls_back_to_next_source_and_reports_failures():
    clock = Clock("10:00:00")
    broken, backup = Source(clock, name="broken", fail=True), Source(clock, name="backup")
    result = service(clock, broken, backup).snapshot(["SH.510300"])["results"][0]
    assert result["snapshot"]["source"] == "backup"
    assert result["errors"] == [{"source": "broken", "code": "source_timeout"}]
    shallow = Source(clock, name="l1", depth=1)
    deep = service(clock, shallow, Source(clock, name="l2")).snapshot(["SH.510300"], depth=5)
    assert deep["results"][0]["snapshot"]["source"] == "l2" and shallow.calls == []


def test_partial_minutes_fetch_only_the_gap_then_hit():
    clock = Clock("10:05:03")
    source = Source(clock)
    intraday = service(clock, source)
    intraday.accept_bars([minute("SH.510300", FRIDAY, t) for t in ("10:00", "10:01", "10:02")])
    result = intraday.bars(["SH.510300"], last=5)["results"][0]
    assert [b["interval_start"][11:16] for b in result["bars"]] == ["10:00", "10:01", "10:02", "10:03", "10:04"]
    assert source.calls == [("bars", ("SH.510300",), "10:03", "10:04")]
    assert result["coverage"]["availability"] == "complete" and result["cache"] == "filled"
    again = intraday.bars(["SH.510300"], last=5)["results"][0]
    assert again["cache"] == "hit" and len(source.calls) == 1


def test_five_minute_bars_mark_gaps_without_filling():
    clock = Clock("10:10:30")
    source = Source(clock, skip={"10:07"})
    result = service(clock, source).bars(["SZ.159915"], period="5m", last=2)["results"][0]
    first, second = result["bars"]
    assert first["interval_start"].endswith("10:00:00+08:00") and first["complete"] and first["volume"] == 500
    assert not second["complete"] and second["base_count"] == 4
    assert result["coverage"]["missing_starts"] == [f"{FRIDAY}T10:07:00+08:00"]
    assert result["coverage"]["availability"] == "partial"


def test_outside_session_print_is_kept_but_flagged():
    clock = Clock("13:05:00")
    intraday = service(clock, Source(clock))
    intraday.accept_bars([minute("SH.510300", FRIDAY, "11:30")])
    result = intraday.bars(["SH.510300"], start="11:28", end="11:29")["results"][0]
    assert len(result["bars"]) == 2
    assert [b["interval_start"][11:16] for b in result["outside_session_bars"]] == ["11:30"]


def test_non_trading_day_and_bad_windows_are_rejected():
    clock = Clock("10:00:00")
    intraday = service(clock, Source(clock))
    with pytest.raises(LedgerError) as caught:
        intraday.bars(["SH.510300"], session_date="2026-12-06")
    assert caught.value.code == "not_trading_day"
    with pytest.raises(LedgerError):
        intraday.bars(["SH.510300"], last=3, start="10:00")
    with pytest.raises(LedgerError):
        intraday.snapshot(["SH.510300"], depth=9)


# -- watches and collection ---------------------------------------------------
from strathive.data.intraday.collector import Collector
from strathive.data.intraday.watch import WatchRegistry, readiness

ETF = "SH.510300"


def registry(tmp_path, **kwargs):
    return WatchRegistry(tmp_path / "watch.sqlite3", **kwargs)


class Pusher(Source):
    def __init__(self, clock, **kwargs):
        super().__init__(clock, name="push", snapshot_push=True, bars_push=True, **kwargs)
        self.subscribed = []

    def watch(self, demand, sink):
        if not self.subscribed or self.subscribed[-1] != demand:
            self.subscribed.append(demand)


def test_shared_upstream_follows_the_union_of_live_watches(tmp_path):
    clock = Clock("10:00:00")
    watches = registry(tmp_path)
    push = Pusher(clock)
    collector = Collector(service(clock, push), watches)
    a = watches.set("A", "intraday", [{"symbol": ETF, "kinds": ["snapshot", "1m"]}], request_id="a1", now=clock())
    watches.set("B", "intraday", [{"symbol": ETF, "kinds": ["1m"]}], request_id="b1", now=clock())
    collector.tick()
    assert push.subscribed[-1] == {"snapshot": [ETF], "1m": [ETF]}
    watches.set("A", "intraday", [], request_id="a2", now=clock(), expected_revision=a["revision"])
    collector.tick()
    assert push.subscribed[-1] == {"snapshot": [], "1m": [ETF]}
    clock.set("15:00:01")  # B expires at the close
    collector.tick()
    assert push.subscribed[-1] == {"snapshot": [], "1m": []}


def test_collector_stops_before_starting_another_minute_batch(tmp_path, monkeypatch):
    clock = Clock('10:00:05')
    watches = registry(tmp_path, per_agent=100)
    items = [{'symbol': f'SZ.{i:06d}', 'kinds': ['1m']} for i in range(40)]
    watches.set('A', 'w', items, request_id='r', now=clock())
    collector = Collector(service(clock, Pusher(clock)), watches)
    batches = []
    def stopping_read(call, symbols, **kwargs):
        batches.append(symbols)
        collector._stop.set()
    monkeypatch.setattr(collector, '_quiet', stopping_read)
    collector.tick()
    assert len(batches) == 1


def test_watch_replay_conflict_revision_and_quota(tmp_path):
    clock = Clock("10:00:00")
    watches = registry(tmp_path, per_agent=2, capacity={"snapshot": 2})
    items = [{"symbol": ETF, "kinds": ["snapshot"]}]
    first = watches.set("A", "w", items, request_id="r1", now=clock())
    assert first["state"] == "pending_first_frame" and first["expires_at"].endswith("15:00:00+08:00")
    assert watches.set("A", "w", items, request_id="r1", now=clock()) == first
    with pytest.raises(LedgerError) as caught:
        watches.set("A", "w", [], request_id="r1", now=clock())
    assert caught.value.code == "request_conflict"
    with pytest.raises(LedgerError) as caught:
        watches.set("A", "w", [], request_id="r2", now=clock())
    assert caught.value.code == "revision_conflict"

    watches.set("B", "w", [{"symbol": "SZ.159915", "kinds": ["snapshot"]}], request_id="b", now=clock())
    with pytest.raises(LedgerError) as caught:
        watches.set("C", "w", [{"symbol": "SH.600000", "kinds": ["snapshot"]}], request_id="c", now=clock())
    assert caught.value.code == "quota_exceeded" and '"available": 0' in str(caught.value)
    # 1m capacity is separate, and the refused list left everyone else intact.
    watches.set("C", "w", [{"symbol": "SH.600000", "kinds": ["1m"]}], request_id="c2", now=clock())
    assert watches.demand(clock()) == {"snapshot": [ETF, "SZ.159915"], "1m": ["SH.600000"]}
    with pytest.raises(LedgerError):
        watches.set("A", "x", [{"symbol": f"SZ.00000{n}", "kinds": ["1m"]} for n in range(1, 3)],
                    request_id="r3", now=clock())


def test_polling_warms_unpushable_watches_and_reports_readiness(tmp_path):
    clock = Clock("10:03:05")
    watches = registry(tmp_path)
    source = Source(clock)
    intraday = service(clock, source)
    collector = Collector(intraday, watches, poll_seconds=3)
    watch = watches.set("A", "w", [{"symbol": ETF, "kinds": ["snapshot", "1m"]}], request_id="r", now=clock())
    before = readiness(intraday, watches.watches("A", clock())[0], clock())
    assert before["items"][0]["snapshot"]["state"] == "pending_first_frame"
    collector.tick()
    assert collector.upstream["poll"] == {"snapshot": [ETF], "1m": [ETF]}
    after = readiness(intraday, watches.watches("A", clock())[0], clock())["items"][0]
    assert after["snapshot"]["state"] == "ready"
    assert after["1m"] == {"state": "ready", "expected_minutes": 33, "present_minutes": 33, "first_missing_start": None}
    calls = len(source.calls)
    collector.tick()  # same second: no new poll, no new minute
    assert len(source.calls) == calls
    clock.set("12:00:00")
    collector.tick()  # lunch: no polling of a paused book
    assert len(source.calls) == calls
    assert watch["watch_id"] == "w"


def test_mid_minute_push_is_provisional_until_read_back():
    clock = Clock("10:01:10")
    source = Source(clock)
    intraday = service(clock, source)
    early = datetime.fromisoformat(f"{FRIDAY}T10:00:40+08:00")
    intraday.accept_bars([minute("SH.510300", FRIDAY, "10:00", price="4.10", received=early)])
    result = intraday.bars(["SH.510300"], last=1)["results"][0]
    assert source.calls == [("bars", ("SH.510300",), "10:00", "10:00")]
    assert result["bars"][0]["close"] == "4.03" and result["coverage"]["availability"] == "complete"
    clock.set("10:01:30")
    intraday.accept_bars([minute("SH.510300", FRIDAY, "10:01", price="4.20", received=clock())])
    forming = intraday.bars(["SH.510300"], last=1, include_forming=True)["results"][0]
    assert [b["is_closed"] for b in forming["bars"]] == [True, False] and forming["bars"][1]["close"] == "4.2"


def test_next_close_skips_the_weekend_even_without_a_calendar():
    saturday = datetime.fromisoformat("2026-12-12T10:00:00+08:00")
    calendarless = Intraday([], clock_source=lambda: saturday, sessions=None)
    assert calendarless.next_close(saturday).isoformat() == "2026-12-14T15:00:00+08:00"
    assert calendarless.sessions(saturday)[1] is False
