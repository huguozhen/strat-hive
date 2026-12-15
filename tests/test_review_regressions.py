"""Regressions for the PR #27 review: each test reproduces one reported failure path."""
from datetime import date, datetime, timedelta, timezone
import json
import time

import pytest

from strathive.core.rules import SHANGHAI, LedgerError
from strathive.data.history import index_bars
from strathive.data.intraday.service import Intraday
from strathive.data.intraday.watch import WatchRegistry
from strathive.remote import merged, runtime
from strathive.remote.business import Business
from strathive.remote.exports import Exports
from test_indices import Live, build
from test_intraday import ETF, SESSIONS, Clock, Source, frame, minute
from test_ledger import ledger
from test_remote import KEY, agent, code
from test_strategy_management import setup_strategy


def test_1_yesterdays_book_never_becomes_todays_bar():
    class Monday(Live):
        def snapshot(self, symbols, depth, max_age_seconds):
            friday = {"session_date": "2026-12-11", "as_of": "2026-12-11T15:00:00+08:00", "phase": "closed",
                      "open": "4", "high": "4", "low": "4", "last": "4", "volume": 1, "amount": "4",
                      "pre_close": "4", "source": "galaxy"}
            return {"results": [{"symbol": s, "availability": "stale", "snapshot": None, "last_observation": friday}
                                for s in symbols]}
    market = build()
    market.intraday = Monday()
    series = merged.safe(market, ["SZ.159915"], "1d", "2026-12-10", "qfq")["securities"][0]
    assert [r["session_date"] for r in series["rows"]] == ["2026-12-10", "2026-12-11"]
    assert series["today"]["usable"] is False and series["today"]["reason"] == "no_current_book"
    assert series["today"]["last_observation_at"] == "2026-12-11T15:00:00+08:00"


def test_2_a_strategy_withdraws_but_only_the_steward_records_the_persons_reply(ledger):
    clock, account, strategy = setup_strategy(ledger)
    terms = {"valid_from": clock.at, "valid_until": "2026-11-02T15:00:00+08:00", "quantity_min": 1, "quantity_max": 10}
    author = Business(ledger, agent("strategy_decide", strategies=[strategy]), KEY)
    steward = Business(ledger, agent("instruction_record", strategies=[strategy]), KEY)
    first = author.call("instruction_submit", {"strategy_id": strategy, "security": "159915", "side": "buy", "terms": terms,
                                                 "request_id": "s-1"})
    reject = {"instruction_id": first["id"], "action": "reject", "expected_revision": first["revision"],
              "request_id": "r-1", "reason": "用户：今天不追高"}
    assert code(lambda: author.call("instruction_transition", reject)) == "forbidden"
    assert code(lambda: steward.call("instruction_submit", {"strategy_id": strategy, "security": "159915", "side": "buy",
                                                            "terms": terms, "request_id": "s-2"})) == "forbidden"
    assert code(lambda: author.call("trade_record", {"strategy_id": strategy, "security": "159915", "side": "buy",
                                                       "quantity": 1, "price": "4", "effective_at": clock.at,
                                                       "request_id": "t-1", "instruction_id": first["id"]})) \
        == "forbidden"
    assert steward.call("instruction_transition", reject)["status"] == "rejected"
    second = author.call("instruction_submit", {"strategy_id": strategy, "security": "159915", "side": "buy", "terms": terms,
                                                  "request_id": "s-3"})
    withdrawn = author.call("instruction_transition", {"instruction_id": second["id"], "action": "cancel",
                                                         "expected_revision": second["revision"], "request_id": "c-1",
                                                         "reason": "信号消失"})
    assert withdrawn["status"] == "cancelled"
    assert [e["source"] for e in ledger.events(after=0)["events"]] == ["agent", "agent", "agent", "agent"]


def test_3_claiming_a_fill_after_the_preview_requires_a_new_preview(ledger):
    clock, account, strategy = setup_strategy(ledger)
    writer = Business(ledger, agent("strategy_decide", "instruction_record", "trade_change", strategies=[strategy]), KEY)
    at = clock.advance()
    trade = writer.call("trade_record", {"strategy_id": strategy, "security": "159915", "side": "buy", "quantity": 100,
                                         "price": "4", "effective_at": at, "request_id": "buy-1", "reason": "测试"})
    request = {"trade_id": trade["id"], "reason": "券商撤单"}
    preview = writer.call("trade_void_preview", request)
    revision = ledger.accounts(account)["ledger_revision"]
    fact = ledger.receive_trade_fact(account, {"security": "159915", "side": "buy", "count": 100, "price": "4",
                                               "effective_at": at}, source="broker", reason="回单", external_trade_id="b-1")
    ledger.resolve_trade_fact(fact["id"], strategy, trade_id=trade["id"])
    assert ledger.accounts(account)["ledger_revision"] == revision  # the claim alone leaves the revision as is
    apply = {**request, "preview_id": preview["preview_id"], "request_id": "void-1"}
    assert code(lambda: writer.call("trade_void", apply)) == "revision_conflict"
    fresh = writer.call("trade_void_preview", request)
    assert fresh["before"]["fact_ids"] == [fact["id"]]
    writer.call("trade_void", {**apply, "preview_id": fresh["preview_id"]})


def test_4_a_slow_read_is_judged_against_the_clock_at_return():
    clock = Clock("10:00:00")

    class Slow(Source):
        def query_snapshot(self, symbols):
            rows = super().query_snapshot(symbols)
            clock.time += timedelta(seconds=3)  # the source answered with a frame, three seconds later
            return rows
    intraday = Intraday([Slow(clock)], clock_source=clock, sessions=lambda: SESSIONS)
    result = intraday.snapshot([ETF], depth=1, max_age_seconds=1)
    row = result["results"][0]
    assert row["availability"] == "stale" and row["snapshot"] is None
    assert row["last_observation"]["age_seconds"] == 3
    assert result["served_at"] == clock().isoformat()


def test_5_exports_keep_working_after_one_wrote_a_manifest(tmp_path):
    now = [datetime(2026, 12, 12, tzinfo=timezone.utc)]
    exports = Exports(tmp_path / "exports", clock=lambda: now[0])

    def produce(path):
        path.write_text('{"a": 1}\n')
        manifest = path.with_name(path.name + ".manifest.json")
        manifest.write_text(json.dumps({"row_count": 1, "snapshot": 7, "output": str(path)}))
        return {"row_count": 1, "snapshot": 7, "complete": True, "coverage": {}}

    def finish(started):
        for _ in range(200):
            meta = exports.find("A", started["export_id"])
            if meta["state"] != "running":
                return meta
            time.sleep(0.01)
        raise AssertionError("export did not finish")

    first = finish(exports.start("A", {"format": "jsonl"}, produce))
    second = finish(exports.start("A", {"format": "jsonl"}, produce))
    assert first["state"] == second["state"] == "done"
    assert code(lambda: exports.find("A", first["export_id"] + ".jsonl.manifest")) == "not_found"
    now[0] += timedelta(days=2)
    finish(exports.start("A", {"format": "jsonl"}, produce))
    assert not list((tmp_path / "exports").glob(first["export_id"] + ".*"))


def level(day_, source="baostock_index"):
    return {"trade_date": date.fromisoformat(day_), "source": source}


def test_6_incremental_index_sync_falls_back_and_reports_gaps():
    # SZ.399986 came from CSI before: CSI goes first again rather than an empty BaoStock answer.
    assert index_bars.source_order("SZ.399986", "csindex") == ["csindex", "baostock_index", "cnindex"]
    assert index_bars.source_order("CSI.931151", None) == ["csindex"]
    expected = ["2026-12-14", "2026-12-15"]
    fetchers = {"baostock_index": lambda *a: [],
                "csindex": lambda *a: [level("2026-12-14", "csindex")],
                "cnindex": lambda *a: pytest.fail("not reached")}
    rows, errors = index_bars.fetch_levels("SZ.399986", "2026-12-14", "2026-12-15", expected,
                                           ["baostock_index", "csindex", "cnindex"], fetchers, None)
    assert [r["source"] for r in rows] == ["csindex"]
    assert [(e["source"], e["code"]) for e in errors] == [("baostock_index", "history_source_empty")]
    empty = {"baostock_index": lambda *a: [], "csindex": lambda *a: [], "cnindex": lambda *a: []}
    rows, errors = index_bars.fetch_levels("SZ.399986", "2026-12-14", "2026-12-15", expected,
                                           ["baostock_index", "csindex", "cnindex"], empty, None)
    assert rows == [] and {e["code"] for e in errors} == {"history_source_empty"} and len(errors) == 3


def test_7_forming_bar_matches_the_period_and_window():
    clock = Clock("10:07:30")
    intraday = Intraday([Source(clock)], clock_source=clock, sessions=lambda: SESSIONS)
    intraday.accept_bars([minute(ETF, "2026-12-11", "10:07", received=clock())])  # still forming
    five = intraday.bars([ETF], period="5m", start="10:00", end="10:05", include_forming=True)["results"][0]
    forming = [b for b in five["bars"] if not b["is_closed"]]
    assert forming and forming[0]["period"] == "5m" and forming[0]["interval_start"].endswith("10:05:00+08:00")
    assert forming[0]["base_count"] == 3 and forming[0]["complete"] is False
    earlier = intraday.bars([ETF], period="1m", start="09:40", end="09:45", include_forming=True)["results"][0]
    assert all(b["is_closed"] for b in earlier["bars"]) and earlier["forming_unavailable"]


def test_8_watch_retry_after_the_close_returns_the_receipt(tmp_path):
    watches = WatchRegistry(tmp_path / "watch.sqlite3")
    before = datetime(2026, 12, 11, 14, 59, tzinfo=SHANGHAI)
    items = [{"symbol": ETF, "kinds": ["snapshot"]}]
    first = watches.set("A", "w", items, request_id="r1", now=before,
                        default_expires_at="2026-12-11T15:00:00+08:00")
    after = datetime(2026, 12, 11, 15, 1, tzinfo=SHANGHAI)
    again = watches.set("A", "w", items, request_id="r1", now=after,
                        default_expires_at="2026-12-14T15:00:00+08:00")
    assert again == first


def test_9_only_one_service_per_installation():
    with runtime.running(None, ["127.0.0.1:8765"]):
        with pytest.raises(LedgerError) as refused:
            with runtime.running(None, ["127.0.0.2:8765"]):
                pass
        assert refused.value.code == "service_running"
    with runtime.running(None, ["127.0.0.2:8765"]):  # released when the first one stops
        pass
