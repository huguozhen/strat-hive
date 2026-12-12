"""Galaxy intraday adapter without the vendor SDK: normalization, child protocol and supervision."""

import io
import json
import sys
import textwrap
import time
from datetime import datetime

import pytest

from strathive.core.rules import LedgerError
from strathive.data.intraday import galaxy, models
from strathive.data.intraday.service import Intraday
from strathive.sources import galaxy_session

RECEIVED = "2026-12-11T02:00:03+00:00"
# Values observed for 510300.SH on 2026-12-11 in the weekend account test.
SNAPSHOT = {"code": "510300.SH", "trade_time": "2026-12-11T10:00:02", "last": 4.038, "pre_close": 4.02,
            "open": 4.03, "high": 4.05, "low": 4.01, "close": 0.0, "volume": 123456700.0, "amount": 498765432.1,
            "high_limited": 4.422, "low_limited": 3.618, "trading_phase_code": "T111    ",
            "bid_price1": 4.037, "bid_volume1": 82500, "ask_price1": 4.038, "ask_volume1": 645200,
            "bid_price2": 4.036, "bid_volume2": 1000, "ask_price2": 0.0, "ask_volume2": 0}
KLINE = {"code": "510300.SH", "kline_time": "2026-12-11T10:04:00", "open": 4.034, "high": 4.034, "low": 4.031,
         "close": 4.032, "volume": 2303800, "amount": 9289509.5}


def test_vendor_records_normalize_to_the_contract():
    frame = models.snapshot(galaxy.frame(SNAPSHOT, RECEIVED))
    assert frame["symbol"] == "SH.510300" and frame["as_of"] == "2026-12-11T10:00:02+08:00"
    assert frame["phase"] == "continuous" and frame["source_phase"] == "T111    "
    assert frame["last"] == "4.038" and frame["high_limit"] == "4.422"
    assert frame["bids"] == [{"price": "4.037", "volume": 82500}, {"price": "4.036", "volume": 1000}]
    assert frame["asks"] == [{"price": "4.038", "volume": 645200}]  # an empty level is not a price
    minute = models.bar(galaxy.bar(KLINE, RECEIVED))
    assert minute["interval_start"] == "2026-12-11T10:04:00+08:00"
    assert minute["interval_end"] == "2026-12-11T10:05:00+08:00" and minute["in_session"]
    assert (minute["open"], minute["low"], minute["volume"], minute["amount"]) == ("4.034", "4.031", 2303800, "9289509.5")
    # ETFs also print 11:30 and 15:00 labels; they are kept and flagged, not counted as session minutes.
    late = models.bar(galaxy.bar({**KLINE, "kline_time": "2026-12-11T15:00:00"}, RECEIVED))
    assert not late["in_session"]


def test_phase_codes_follow_each_exchange():
    lunch = galaxy.frame({**SNAPSHOT, "trade_time": "2026-12-11T11:45:00"}, RECEIVED)
    assert lunch["phase"] == "lunch_break"
    halted = galaxy.frame({**SNAPSHOT, "code": "159915.SZ", "trading_phase_code": "H0"}, RECEIVED)
    assert halted["phase"] == "suspended"
    all_day = galaxy.frame({**SNAPSHOT, "code": "159915.SZ", "trading_phase_code": "T1"}, RECEIVED)
    assert all_day["phase"] == "suspended"
    closing = galaxy.frame({**SNAPSHOT, "code": "159915.SZ", "trading_phase_code": "C0",
                            "trade_time": "2026-12-11T14:58:00"}, RECEIVED)
    assert closing["phase"] == "closing_auction"


class Frame:
    def __init__(self, rows):
        self.rows = rows

    def iterrows(self):
        for index, row in self.rows:
            yield index, row


class FakeAd:
    class constant:
        class Period:
            class snapshot:
                value = 0

            class min1:
                value = 1

    def __init__(self, fail=False):
        self.fail = fail
        self.calls = []

    def BaseData(self):
        return type("Base", (), {"get_calendar": lambda self: [20261211]})()

    def MarketData(self, calendar):
        ad = self

        class Market:
            def query_snapshot(self, codes, **kwargs):
                ad.calls.append(("snapshot", codes, kwargs))
                if ad.fail:
                    raise RuntimeError("login secret@host:8600 refused")
                return {20261211: {"510300.SH": Frame([(datetime(2026, 12, 11, 10, 0, 2),
                                                         {k: v for k, v in SNAPSHOT.items() if k != "code"})])}}

            def query_kline(self, codes, **kwargs):
                ad.calls.append(("kline", codes, kwargs))
                return {"510300.SH": Frame([(0, KLINE)])}
        return Market()


def test_child_flattens_vendor_shapes_and_hides_vendor_errors():
    out = io.StringIO()
    child = galaxy_session.Session(FakeAd(), out)
    requests = [{"id": 1, "op": "query_snapshot", "codes": ["510300.SH"], "date": 20261211,
                 "begin_time": 95800000, "end_time": 100100000},
                {"id": 2, "op": "query_kline", "codes": ["510300.SH"], "date": 20261211, "begin_time": 1004,
                 "end_time": 1004}]
    child.serve(json.dumps(r) for r in requests)
    first, second = (json.loads(line) for line in out.getvalue().splitlines())
    assert first["data"][0]["code"] == "510300.SH" and first["data"][0]["index_time"] == "2026-12-11T10:00:02"
    assert second["data"][0]["kline_time"] == "2026-12-11T10:04:00"
    assert child.ad.calls[1][2]["begin_time"] == 1004

    out = io.StringIO()
    galaxy_session.Session(FakeAd(fail=True), out).serve([json.dumps(requests[0])])
    reply = json.loads(out.getvalue())
    assert reply["code"] == "source_failed" and "secret" not in reply["error"]


FAKE_CHILD = textwrap.dedent("""
    import json, os, sys
    setup = json.loads(sys.stdin.readline())
    if setup["connection"].get("fail"):
        print(json.dumps({"type": "fatal", "code": "login_failed"}), flush=True); sys.exit(0)
    print(json.dumps({"type": "ready", "pid": os.getpid()}), flush=True)
    for code in setup["subscribe"].get("snapshot", []):
        print(json.dumps({"type": "snapshot", "data": {**SNAPSHOT, "code": code}}), flush=True)
    for line in sys.stdin:
        request = json.loads(line)
        if request["op"] == "die":
            os._exit(1)
        if request["op"] == "pid":
            data = os.getpid()
        elif request["op"] == "query_snapshot":
            data = [{**SNAPSHOT, "code": code} for code in request["codes"]]
        else:
            data = [{**KLINE, "code": code} for code in request["codes"]]
        print(json.dumps({"type": "reply", "id": request["id"], "data": data}), flush=True)
""")


@pytest.fixture
def child(tmp_path):
    script = tmp_path / "child.py"
    script.write_text(f"SNAPSHOT = {SNAPSHOT!r}\nKLINE = {KLINE!r}\n" + FAKE_CHILD)
    return [sys.executable, str(script)]


def test_supervised_session_queries_pushes_and_rebuilds(child):
    clock = lambda: datetime.fromisoformat("2026-12-11T10:00:05+08:00")
    adapter = galaxy.GalaxyIntraday({"username": "u"}, command=child, clock_source=clock,
                                    sessions=lambda: ["2026-12-11"])
    intraday = Intraday([adapter], clock_source=clock, sessions=lambda: ["2026-12-11"])
    try:
        result = intraday.snapshot(["SH.510300"], max_age_seconds=10)["results"][0]
        assert result["availability"] == "current" and result["snapshot"]["source"] == "galaxy"
        first = adapter.session.request("pid")
        adapter.watch({"snapshot": ["SZ.159915"], "1m": []}, intraday)
        assert adapter.session.request("pid") != first and len(adapter.session.switches) == 1
        deadline = time.monotonic() + 5
        while not intraday.cache.frames_for("SZ.159915") and time.monotonic() < deadline:
            time.sleep(0.02)
        assert intraday.cache.frames_for("SZ.159915")[0]["source_phase"] == "T111    "
        adapter.watch({"snapshot": ["SZ.159915"], "1m": []}, intraday)  # unchanged: no rebuild
        assert len(adapter.session.switches) == 1

        with pytest.raises(LedgerError) as caught:
            adapter.session.request("die", timeout=5)
        assert caught.value.code == "source_failed"
        assert adapter.query_bars(["SH.510300"], "2026-12-11", "10:04", "10:04")[0]["interval_start"].endswith("10:04:00+08:00")
    finally:
        adapter.close()


def test_failed_login_backs_off(child):
    adapter = galaxy.GalaxyIntraday({"fail": True}, command=child)
    with pytest.raises(LedgerError) as caught:
        adapter.session.request("pid")
    assert caught.value.code == "login_failed"
    with pytest.raises(LedgerError) as caught:
        adapter.session.request("pid")
    assert caught.value.code == "source_unavailable"
