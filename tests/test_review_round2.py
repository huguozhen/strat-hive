"""Regressions for the second PR #27 review (c774808..43c42ff), numbered as in the review."""
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest

from strathive.core.rules import SHANGHAI, LedgerError
from strathive.data.history import index_bars
from strathive.data.intraday.service import Intraday
from strathive.remote import access, runtime
from strathive.remote.business import Business
from test_intraday import ETF, SESSIONS, Clock, Source, minute
from test_ledger import ledger
from test_remote import KEY, agent, code, service
from test_strategy_management import setup_strategy


def test_1_changing_the_target_instruction_after_the_preview_requires_a_new_one(ledger):
    clock, account, strategy = setup_strategy(ledger)
    terms = {"valid_from": clock.at, "valid_until": "2026-11-02T15:00:00+08:00", "quantity_min": 1,
             "quantity_max": 100}
    ident = ledger.submit_instruction(strategy, "159915", "buy", terms)["id"]
    writer = Business(ledger, agent("strategy_decide", "instruction_record", "trade_change", strategies=[strategy]), KEY)
    trade = writer.call("trade_record", {"strategy_id": strategy, "security": "159915", "side": "buy", "quantity": 100,
                                         "price": "4", "effective_at": clock.advance(), "request_id": "buy-1", "reason": "测试"})
    request = {"trade_id": trade["id"], "changes": {"instruction_id": ident}, "reason": "关联指令"}
    preview = writer.call("trade_correct_preview", request)
    assert [i["id"] for i in preview["before"]["instructions"]] == [ident]  # the target is shown before applying
    ledger.change_instruction(ident, "note", reason="用户已挂单")
    apply = {**request, "preview_id": preview["preview_id"], "request_id": "link-1"}
    assert code(lambda: writer.call("trade_correct", apply)) == "revision_conflict"
    fresh = writer.call("trade_correct_preview", request)
    writer.call("trade_correct", {**apply, "preview_id": fresh["preview_id"]})


def test_2_a_failed_source_read_never_moves_the_cursor_past_a_gap():
    clock = Clock("10:00:30")
    source = Source(clock)
    intraday = Intraday([source], clock_source=clock, sessions=lambda: SESSIONS)
    mark = intraday.bars([ETF], last=1)["results"][0]["next_after"]
    assert mark.endswith("10:00:00+08:00")
    clock.set("10:10:30")
    source.fail = True
    failed = intraday.bars([ETF], after=mark)["results"][0]
    assert failed["bars"] == [] and failed["errors"] and failed["next_after"] == mark
    source.fail = False
    recovered = intraday.bars([ETF], after=failed["next_after"])["results"][0]
    assert [b["interval_start"][11:16] for b in recovered["bars"]] == [f"10:0{n}" for n in range(10)]


class Store:
    """In-memory history library for index sync."""
    def __init__(self, sessions):
        self.days, self.rows, self.saved = sessions, {}, {}

    def directory(self):
        return {"SZ.399986": {"name": "中证银行", "tracking_etfs": []}}, {}

    def spans(self):
        return {s: (min(d), max(d), "csindex") for s, d in self.rows.items() if d}

    def sessions(self, first, end):
        return [d for d in self.days if first <= d <= end]

    def dates(self, security, first, end):
        return {d for d in self.rows.get(security, ()) if first <= d <= end}

    def write(self, security, rows, message):
        self.rows.setdefault(security, set()).update(r["trade_date"].isoformat() for r in rows)

    def gaps(self):
        return {k: dict(v) for k, v in self.saved.items()}

    def save_gaps(self, gaps):
        self.saved = {k: dict(v) for k, v in gaps.items()}


def published(*days):
    rows = [{"trade_date": date.fromisoformat(d), "source": "csindex"} for d in days]
    return {"baostock_index": lambda *a: [], "galaxy": lambda *a: rows, "cnindex": lambda *a: []}


def test_3_a_middle_gap_is_fetched_again_until_it_arrives_or_turns_final():
    week = ["2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18"]
    store = Store(week)
    store.rows["SZ.399986"] = {"2026-12-14"}
    wednesday = datetime(2026, 12, 16, 9, 0, tzinfo=timezone.utc)  # 17:00 in Beijing
    first = index_bars.run(store, {}, wednesday, published("2026-12-14", "2026-12-16"))
    assert first["incomplete"] == {"SZ.399986": ["2026-12-15"]} and not first["complete"]
    assert store.saved == {"SZ.399986": {"2026-12-15": 1}}

    # Tuesday is published late: the next run starts from it, not after Wednesday, and fills it.
    second = index_bars.run(store, {}, wednesday, published("2026-12-15", "2026-12-16"))
    assert second["written"][0]["start"] == "2026-12-15" and second["written"][0]["filled_gaps"] == ["2026-12-15"]
    assert second["complete"] and store.saved == {} and "2026-12-15" in store.rows["SZ.399986"]

    # A session never published turns final after three misses, then stops blocking completion.
    store = Store(week)
    store.rows["SZ.399986"] = {"2026-12-14"}
    runs = [index_bars.run(store, {}, wednesday, published("2026-12-16"))]
    # Simulate an uncovered trailing date on each retry. Already stored days are never fetched again.
    for _ in range(2):
        store.rows["SZ.399986"].remove("2026-12-16")
        runs.append(index_bars.run(store, {}, wednesday, published("2026-12-16")))
    assert [r["complete"] for r in runs] == [False, False, True]
    assert runs[-1]["final_gaps"] == {"SZ.399986": ["2026-12-15"]} and store.saved["SZ.399986"]["2026-12-15"] == 3
    later = index_bars.run(store, {}, wednesday + timedelta(days=1), published("2026-12-17"))
    assert later["written"][0]["start"] == "2026-12-17" and later["complete"]

    # A failing source is not evidence: no attempt is counted.
    store = Store(week)
    store.rows["SZ.399986"] = {"2026-12-14"}
    store.saved = {"SZ.399986": {"2026-12-15": 1}}
    down = index_bars.run(store, {}, wednesday, published())
    assert down["failed"] and store.saved == {"SZ.399986": {"2026-12-15": 1}}


def test_4_an_extra_print_outside_the_regular_minutes_forms_no_bar():
    clock = Clock("11:30:30")
    intraday = Intraday([Source(clock)], clock_source=clock, sessions=lambda: SESSIONS)
    intraday.accept_bars([minute(ETF, "2026-12-11", "11:30", received=clock())])  # an ETF's extra 11:30 label
    for period in ("5m", "1m"):
        result = intraday.bars([ETF], period=period, include_forming=True)["results"][0]
        assert all(b["is_closed"] for b in result["bars"]) and result["forming_unavailable"]
    clock.set("11:31:05")
    intraday.accept_bars([minute(ETF, "2026-12-11", "11:30", received=clock())])
    closed = intraday.bars([ETF], period="5m", include_forming=True)["results"][0]
    assert [b["interval_start"][11:16] for b in closed["outside_session_bars"]] == ["11:30"]


def test_5_one_service_per_ledger_across_data_directories(ledger, tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "record_path", lambda: tmp_path / "a" / "service.json")
    with runtime.running(ledger.store, ["127.0.0.1:8765"]):
        monkeypatch.setattr(runtime, "record_path", lambda: tmp_path / "b" / "service.json")
        with pytest.raises(LedgerError) as refused:
            with runtime.running(ledger.store, ["127.0.0.2:8765"]):
                pass
        assert refused.value.code == "service_running" and "ledger" in str(refused.value)
        with runtime.running(None, ["127.0.0.3:8765"]):  # a market-only service in its own directory is fine
            pass


def test_6_oversized_bodies_are_refused_while_streaming(service):
    ledger, url = service
    base = url.removesuffix("/mcp")
    token = access.grant(access.load(), "big", ["market_read"])
    auth = {"Authorization": f"Bearer {token}"}
    target = f"{base}/api/v2/tools/data_capabilities"
    declared = httpx.post(target, headers={**auth, "Content-Type": "application/json"}, content=b"{" + b" " * (1 << 20) + b"}")
    assert declared.status_code == 413 and declared.json()["error"]["code"] == "request_too_large"

    def chunks():
        for _ in range(40):
            yield b" " * 65536
    chunked = httpx.post(target, headers=auth, content=chunks())
    assert chunked.status_code == 413
    assert httpx.post(target, headers=auth, json={}).status_code == 200
