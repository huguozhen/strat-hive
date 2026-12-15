"""Regressions for the third PR #27 review (8d0ab2b), numbered as in the review."""
import threading
import time

from strathive.data.intraday.service import Intraday
from strathive.remote.business import Business
from test_intraday import ETF, SESSIONS, Clock, Source
from test_ledger import ledger  # noqa: F401
from test_remote import KEY, agent
from test_strategy_management import setup_strategy


class Gated(Source):
    """Bars calls block until opened; the first `failures` calls then fail."""
    def __init__(self, clock, failures=0):
        super().__init__(clock)
        self.gate, self.entered, self.failures = threading.Event(), threading.Event(), failures

    def query_bars(self, symbols, session, begin, end):
        self.entered.set()
        assert self.gate.wait(5)
        if self.failures:
            self.failures -= 1
            self.fail = True
        try:
            return super().query_bars(symbols, session, begin, end)
        finally:
            self.fail = False


def together(intraday, source, first, second):
    """Run two bars reads, the second joining the upstream call the first started."""
    results = {}
    leader = threading.Thread(target=lambda: results.update(first=intraday.bars([ETF], **first)["results"][0]))
    leader.start()
    assert source.entered.wait(5)
    waiter = threading.Thread(target=lambda: results.update(second=intraday.bars([ETF], **second)["results"][0]))
    waiter.start()
    time.sleep(0.2)  # the waiter has joined the shared call and is waiting on it
    source.gate.set()
    leader.join(5), waiter.join(5)
    return results["first"], results["second"]


MARK = "2026-12-11T10:00:00+08:00"


def test_1_a_caller_that_joined_a_failed_read_keeps_its_cursor():
    clock = Clock("10:08:30")
    source = Gated(clock, failures=1)
    intraday = Intraday([source], clock_source=clock, sessions=lambda: SESSIONS)
    first, second = together(intraday, source, {"after": MARK}, {"after": MARK})
    for result in (first, second):
        assert result["bars"] == [] and result["errors"] and result["next_after"] == MARK


def test_1_a_caller_that_joined_a_narrower_read_does_not_pass_its_gaps():
    clock = Clock("10:08:30")
    source = Gated(clock)
    intraday = Intraday([source], clock_source=clock, sessions=lambda: SESSIONS)
    _, second = together(intraday, source, {"start": "10:07", "end": "10:07"}, {"after": MARK})
    assert second["next_after"] == MARK  # its 10:00-10:06 were never asked for
    again = intraday.bars([ETF], after=second["next_after"])["results"][0]
    assert [b["interval_start"][11:16] for b in again["bars"]] == [f"10:0{n}" for n in range(8)]


def test_1_a_caller_whose_wait_times_out_reports_it():
    clock = Clock("10:08:30")
    source = Gated(clock)
    intraday = Intraday([source], clock_source=clock, sessions=lambda: SESSIONS)
    intraday.timeout = 0.2
    leader = threading.Thread(target=lambda: intraday.bars([ETF], after=MARK))
    leader.start()
    assert source.entered.wait(5)
    late = intraday.bars([ETF], after=MARK)["results"][0]
    source.gate.set()
    leader.join(5)
    assert {"source": "shared_read", "code": "timeout"} in late["errors"] and late["next_after"] == MARK


def test_4_a_relink_preview_shows_both_instructions_before_and_after(ledger):  # noqa: F811
    clock, account, strategy = setup_strategy(ledger)
    terms = {"valid_from": clock.at, "valid_until": "2026-11-02T15:00:00+08:00", "quantity_min": 1,
             "quantity_max": 100}
    a = ledger.submit_instruction(strategy, "159915", "buy", terms)["id"]
    b = ledger.submit_instruction(strategy, "159915", "buy", terms, request_id="b")["id"]
    writer = Business(ledger, agent("strategy_decide", "instruction_record", "trade_change", strategies=[strategy]), KEY)
    trade = writer.call("trade_record", {"strategy_id": strategy, "security": "159915", "side": "buy", "quantity": 100,
                                         "price": "4", "effective_at": clock.advance(), "request_id": "buy-1",
                                         "instruction_id": a})
    preview = writer.call("trade_correct_preview", {"trade_id": trade["id"], "changes": {"instruction_id": b},
                                                    "reason": "改挂"})
    for side in ("before", "after"):
        assert sorted(i["id"] for i in preview[side]["instructions"]) == sorted([a, b])


def test_5_per_security_cursors_from_the_open_keep_a_late_first_bar():
    clock = Clock("09:32:10")
    slow = Source(clock, skip=("09:30", "09:31"))
    intraday = Intraday([slow], clock_source=clock, sessions=lambda: SESSIONS)
    opening = "2026-12-11T09:00:00+08:00"
    first = intraday.bars([ETF], after=opening)["results"][0]
    assert first["bars"] == [] and first["next_after"] == opening  # nothing yet, position kept
    slow.skip.clear()
    clock.set("09:33:10")
    later = intraday.bars([ETF], after=first["next_after"])["results"][0]
    assert [b["interval_start"][11:16] for b in later["bars"]] == ["09:30", "09:31", "09:32"]
