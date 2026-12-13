"""Incremental reads for polling scripts: frame numbers for books, next_after for minute bars."""
from datetime import timedelta

import pytest

from strathive.core.rules import LedgerError
from strathive.data.intraday.service import Intraday
from test_intraday import ETF, SESSIONS, Clock, Source


def service(clock, **kwargs):
    return Intraday([Source(clock, **kwargs)], clock_source=clock, sessions=lambda: SESSIONS)


def test_books_return_only_what_changed_since_the_last_poll():
    clock = Clock("10:00:00")
    intraday = service(clock)
    first = intraday.snapshot([ETF, "SZ.159915"], max_age_seconds=10)
    assert first["resync"] is False and first["unchanged"] == []
    seqs = {r["symbol"]: r["snapshot"]["seq"] for r in first["results"]}
    assert sorted(seqs.values()) == [1, 2] and first["seq"] == 0  # high-water read before the cold fetch

    poll = dict(changed_since=max(seqs.values()), epoch=first["epoch"])
    clock.time += timedelta(seconds=3)
    quiet = intraday.snapshot([ETF, "SZ.159915"], max_age_seconds=10, **poll)
    assert quiet["results"] == [] and sorted(quiet["unchanged"]) == sorted(seqs)

    clock.time += timedelta(seconds=10)  # past max_age: refetched, a new observation
    moved = intraday.snapshot([ETF, "SZ.159915"], max_age_seconds=10, **poll)
    assert {r["symbol"] for r in moved["results"]} == set(seqs)
    assert all(r["snapshot"]["seq"] > poll["changed_since"] for r in moved["results"])

    # A re-read of an identical observation is not a change.
    assert intraday.accept_frames([{**moved["results"][0]["snapshot"], "received_at": clock().isoformat()}]) == 0

    restarted = intraday.snapshot([ETF], max_age_seconds=10, changed_since=99, epoch="old")
    assert restarted["resync"] is True and len(restarted["results"]) == 1
    with pytest.raises(LedgerError):
        intraday.snapshot([ETF], changed_since=1)  # a seq without its epoch means nothing


def test_unusable_books_are_never_hidden_as_unchanged():
    clock = Clock("10:00:00")
    intraday = service(clock)
    first = intraday.snapshot([ETF], max_age_seconds=10)
    clock.time += timedelta(seconds=30)
    intraday.adapters[0].fail = True
    stale = intraday.snapshot([ETF], max_age_seconds=10, changed_since=first["results"][0]["snapshot"]["seq"],
                              epoch=first["epoch"])
    assert stale["results"][0]["availability"] == "stale" and stale["unchanged"] == []


def starts(result):
    return [b["interval_start"][11:16] for b in result["results"][0]["bars"]]


def test_minutes_resume_after_the_last_bar_and_wait_for_late_ones():
    clock = Clock("10:05:30")
    intraday = service(clock, skip=("10:08",))
    first = intraday.bars([ETF], last=3)
    assert starts(first) == ["10:02", "10:03", "10:04"]
    mark = first["results"][0]["next_after"]
    assert mark.endswith("10:05:00+08:00")

    clock.set("10:08:10")
    more = intraday.bars([ETF], after=mark)
    assert starts(more) == ["10:05", "10:06", "10:07"]
    mark = more["results"][0]["next_after"]

    clock.set("10:09:30")  # 10:08 is missing and only 30 seconds late: wait for it
    late = intraday.bars([ETF], after=mark)
    assert starts(late) == [] and late["results"][0]["next_after"] == mark

    clock.set("10:12:00")  # now three minutes late: reported once, then passed
    passed = intraday.bars([ETF], after=mark)
    assert starts(passed) == ["10:09", "10:10", "10:11"]
    assert passed["results"][0]["coverage"]["missing_starts"][0].endswith("10:08:00+08:00")
    assert passed["results"][0]["next_after"].endswith("10:12:00+08:00")


def test_after_from_an_earlier_session_starts_today_at_the_open():
    clock = Clock("09:33:10")
    intraday = service(clock)
    opening = intraday.bars([ETF], after="2026-12-10T15:00:00+08:00")
    assert starts(opening) == ["09:30", "09:31", "09:32"]
    five = intraday.bars([ETF], period="5m", after="2026-12-10T15:00:00+08:00")
    assert five["results"][0]["next_after"] == "2026-12-10T15:00:00+08:00"  # no 5m bar has closed yet
    for bad in ({"after": "10:00"}, {"after": "2026-12-11T10:00:00"}, {"after": "2026-12-11T10:00:00+08:00", "last": 2},
                {"after": "2026-12-12T10:00:00+08:00"}):
        with pytest.raises(LedgerError):
            intraday.bars([ETF], **bad)
