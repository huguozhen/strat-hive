"""Security attributes, index identities and sources, and the history+today merged K-line view."""
from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest

from strathive.core.rules import SHANGHAI, LedgerError
from strathive.data import indices
from strathive.data.history import index_bars
from strathive.data.intraday.service import Intraday
from strathive.data.service import Data
from strathive.remote import merged
from strathive.remote.business import Business
from strathive.remote.market import Market
from test_ledger import ledger
from test_remote import KEY, agent, code
from test_review_round2 import Store


def has(row, **expected):
    return all(row.get(k) == v for k, v in expected.items())


class Catalog:
    ROWS = [{"symbol": "SZ.000001", "market": "SZ", "code": "000001", "kind": "stock", "name": "平安银行",
             "full_name": "平安银行"},
            {"symbol": "SZ.159915", "market": "SZ", "code": "159915", "kind": "etf", "name": "创业板ETF易方达",
             "full_name": "创业板ETF易方达"}]

    def find(self, **query):
        return [r for r in self.ROWS if all(r.get(k) == v for k, v in query.items())]


def test_board_risk_warning_and_limit_ratio():
    describe = lambda symbol, kind, name: indices.describe({"symbol": symbol, "kind": kind, "name": name})
    assert has(describe("SH.600000", "stock", "浦发银行"), **{"board": "main", "risk_warning": None, "limit_ratio": "0.10"})
    assert describe("SH.600053", "stock", "*ST九鼎")["risk_warning"] == "*ST"
    assert describe("SH.600079", "stock", "ST人福")["limit_ratio"] == "0.05"
    assert describe("SZ.300750", "stock", "宁德时代")["board"] == "chinext"
    assert describe("SZ.301001", "stock", "ST某某")["limit_ratio"] == "0.20"  # ChiNext keeps 20% under ST
    assert describe("SH.688981", "stock", "中芯国际")["board"] == "star"
    assert has(describe("SH.510300", "etf", "沪深300ETF"), **{"board": None, "risk_warning": None, "limit_ratio": "0.10"})


def test_index_identities_never_collide_with_tradable_codes():
    assert [indices.index_symbol(c) for c in ("000300", "399006.SZ", "931151", "H30533", "980017",
                                              "000903/399903", "931024（港元）/931028（人民币）", "HSI", "DJIA")] == \
        ["SH.000300", "SZ.399006", "CSI.931151", "CSI.H30533", "CNI.980017", "SH.000903", "CSI.931024", None, None]
    assert indices.is_index("SH.000001") and indices.is_index("CSI.H30533")
    assert not indices.is_index("SZ.000001") and not indices.is_index("SH.600000")


class IndexHistory:
    def __init__(self):
        self.calls = []

    def status(self):
        return {"enabled": True}

    def index_list(self):
        return {"indices": [{"symbol": "CSI.931151", "name": "中证光伏产业指数", "tracking_etfs": ["SH.515790"],
                             "first_date": "2016-01-04", "last_date": "2026-12-11"},
                            {"symbol": "SH.000300", "name": "沪深300指数", "tracking_etfs": ["SH.510300"],
                             "first_date": "2016-01-04", "last_date": "2026-12-11"}], "uncovered": []}


def test_lookup_prefers_securities_and_keeps_indices_out_of_trading(ledger):
    data = Data(config={"providers": {}}, providers={}, catalog=Catalog())
    market = Market(data, Intraday([]), history=IndexHistory())
    reader = Business(ledger, agent("market_read", name="A"), KEY, market)
    stock = reader.call("security_lookup", {"query": "000001"})
    assert stock["symbol"] == "SZ.000001" and stock["board"] == "main" and stock["kind"] == "stock"
    composite = reader.call("security_lookup", {"query": "SH.000001"})
    assert has(composite, **{"symbol": "SH.000001", "kind": "index", "name": "上证指数", "realtime": True})
    assert reader.call("security_lookup", {"query": "上证指数"})["symbol"] == "SH.000001"
    solar = reader.call("security_lookup", {"query": "931151"})
    assert has(solar, **{"symbol": "CSI.931151", "realtime": False, "history": True, "tracking_etfs": ["SH.515790"]})
    # The CSI 300 keeps its realtime flag and gains the history range from the history component.
    assert has(reader.call("security_lookup", {"query": "SH.000300"}), **{"realtime": True, "history": True})
    assert code(lambda: reader.call("reference_quote", {"securities": ["SH.000300"]})) == "invalid_input"
    assert code(lambda: reader.call("market_snapshot", {"securities": ["931151"]})) == "invalid_input"
    # The ledger resolves against the security catalog only: no index can be traded or held.
    from strathive.core.ledger import resolve
    with pytest.raises(LedgerError):
        resolve(ledger.store.catalog.find, "SH.000300")


def test_index_rows_are_bars_or_close_only_never_padded():
    now = datetime(2026, 12, 12, tzinfo=timezone.utc)
    full = index_bars.record("CSI.931151", "2026-12-11", {"open": 1885.73, "high": 1897.35, "low": 1867.81,
                             "close": 1894.22}, 2270116241.0, Decimal("237.98") * 100_000_000, "shares", "csindex", now)
    assert full["symbol"] == "931151.CSI" and full["volume"] == 2270116241 and full["amount"] == "23798000000.00"
    close_only = index_bars.record("CSI.H30533", "2026-12-10", {"open": None, "high": 5620, "low": None,
                                   "close": 5610.15}, None, None, "shares", "csindex", now)
    assert (close_only["open"], close_only["high"], close_only["low"]) == (None, None, None)
    with pytest.raises(LedgerError):
        index_bars.record("CSI.931151", "2026-12-11", {"open": 1, "high": 2, "low": 3, "close": 2}, 0, 0,
                          "shares", "csindex", now)
    rows = [index_bars.view({**r, "trade_date": r["trade_date"]}, 3) for r in (
        {**full, "trade_date": date(2026, 12, 8)}, {**close_only, "symbol": "931151.CSI", "trade_date": date(2026, 12, 9)})]
    week, = index_bars.aggregate(rows, "1w", ["2026-12-07", "2026-12-08", "2026-12-09"])
    assert week["close_only"] and week["open"] is None and week["close"] == close_only["close"]
    assert week["volume"] is None and not week["complete"]


class Client:
    def __init__(self, payload):
        self.payload, self.seen = payload, []

    def get(self, url, params):
        self.seen.append((url, params))
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: self.payload)


def test_publisher_sources_parse_units_and_reject_other_codes():
    now = datetime(2026, 12, 12, tzinfo=timezone.utc)
    cni = Client({"code": 200, "data": {"indexCode": "980017", "item": ["timestamp", "current", "high", "open", "low",
                  "close", "amount", "volume"], "data": [["2026-12-11", 12899.7452, 13036.5102, 12987.3366, 12707.315,
                                                           12899.7452, 1158.11, 953.43]]}})
    row, = index_bars.from_cnindex(cni, "CNI.980017", "2026-12-01", "2026-12-11", now)
    assert row["close"] == "12899.7452" and row["volume"] is None and row["volume_unit"] == "unavailable"
    with pytest.raises(LedgerError):
        index_bars.from_cnindex(cni, "CNI.980018", "2026-12-01", "2026-12-11", now)


class Flaky:
    """Answers each window from a script: an exception to raise or a payload to return."""
    def __init__(self, *script):
        self.script, self.seen = list(script), []

    def get(self, url, params):
        self.seen.append(params)
        step = self.script.pop(0)
        if isinstance(step, Exception):
            raise step
        if isinstance(step, int):
            request = httpx.Request("GET", url)
            return httpx.Response(step, request=request)
        return httpx.Response(200, json=step, request=httpx.Request("GET", url))


def cni_window(client, now, pauses):
    return index_bars.fetch_windows(client, index_bars.CNI_URL, 'CNI.980017', '2016-01-01', '2026-12-11',
        lambda a, b: {'startDate': a, 'endDate': b}, lambda rows: [{'trade_date': date.fromisoformat(d)}
        for d in rows], sleep=pauses.append)


def test_publisher_history_is_fetched_in_windows_and_retried_after_a_timeout():
    """#29: a full history in one request sat at the 30 s timeout; windows are short and a timeout is retried."""
    assert index_bars.windows("2016-01-01", "2026-12-11") == [("2016-01-01", "2021-12-31"), ("2022-01-01", "2026-12-11")]
    assert index_bars.windows("2026-12-01", "2026-12-11") == [("2026-12-01", "2026-12-11")]
    now, pauses = datetime(2026, 12, 12, tzinfo=timezone.utc), []
    client = Flaky(["2016-01-04"], httpx.ReadTimeout("slow"), 503, ["2022-01-04", "2026-12-11"])
    rows = cni_window(client, now, pauses)
    assert [r["trade_date"].isoformat() for r in rows] == ["2016-01-04", "2022-01-04", "2026-12-11"]
    assert pauses == list(index_bars.PAUSES) and [p["startDate"] for p in client.seen] == [
        "2016-01-01", "2022-01-01", "2022-01-01", "2022-01-01"]
    with pytest.raises(httpx.HTTPStatusError):
        cni_window(Flaky(404), now, pauses)
    assert len(pauses) == 2
    with pytest.raises(httpx.ReadTimeout):
        cni_window(Flaky(*[httpx.ReadTimeout("slow")] * 3), now, pauses)


def test_each_source_failure_is_kept_and_the_last_run_is_summarised():
    def timeout(*a):
        raise httpx.ReadTimeout("slow")

    def broken(*a):
        raise KeyError("tradeDate")

    def limited(*a):
        raise LedgerError("history_source_limited", "限流")

    store = Store(["2026-12-10", "2026-12-11"])
    store.directory = lambda: ({"SH.000688": {"name": "科创50", "tracking_etfs": []},
                                "CSI.930955": {"name": "红利低波", "tracking_etfs": []}}, {"704843.MI": {}})
    now = datetime(2026, 12, 11, 9, 0, tzinfo=timezone.utc)
    result = index_bars.run(store, {}, now, {"baostock_index": lambda *a: [], "galaxy": timeout, "cnindex": broken})
    assert result["failed"] == {"CSI.930955": "index_mapping_required", "SH.000688": "invalid_history_data"}
    assert [(e["source"], e["code"]) for e in result["failure_details"]["SH.000688"]] == [
        ("baostock_index", "history_source_empty"), ("galaxy", "history_source_timeout"),
        ("cnindex", "invalid_history_data")]
    summary = index_bars.summary(result, now)
    assert summary["failed"] == 2 and summary["failed_by_code"] == {"index_mapping_required": 1,
                                                                     "invalid_history_data": 1}
    assert summary["failed_symbols"] == ["CSI.930955", "SH.000688"] and not summary["complete"]
    # One bad published row (low above open) leaves that session as a gap; the rest of the index is stored.
    cni = Client({"code": 200, "data": {"indexCode": "980018", "item": ["timestamp", "current", "high", "open", "low"
                  , "amount"], "data": [["2026-12-10", 3965.9, 3966.4, 3910.28, 3910.73, 1.0],
                                         ["2026-12-11", 3970.0, 3980.0, 3960.0, 3950.0, 1.0]]}})
    store = Store(["2026-12-10", "2026-12-11"])
    store.directory = lambda: ({"CNI.980018": {"name": "国证", "tracking_etfs": []}}, {})
    kept = index_bars.run(store, {}, now, {"cnindex": lambda *a: index_bars.from_cnindex(cni, *a)})
    assert kept["invalid_rows"] == {"CNI.980018": {"2026-12-10": "指数 OHLC 区间无效。"}}
    assert not kept["failed"] and store.rows["CNI.980018"] == {"2026-12-11"}
    store = Store(["2026-12-10", "2026-12-11"])
    store.directory = lambda: ({"SH.000688": {"name": "科创50", "tracking_etfs": []}}, {})
    stopped = index_bars.run(store, {}, now, {"baostock_index": limited, "galaxy": timeout, "cnindex": broken})
    # A limited source stops the fallback for that index (and the run).
    assert [e["source"] for e in stopped["failure_details"]["SH.000688"]] == ["baostock_index"]
    assert stopped["failed"]["SH.000688"] == "history_source_limited"


def test_a_publisher_that_blocks_the_address_is_not_asked_again_this_run():
    """#29 follow-up: csindex answered 403 with an HTML page after ~1000 fast requests; every later index was
    still tried. Now the block stops that source for the run, and requests are paced and capped."""
    now = datetime(2026, 12, 11, 9, 0, tzinfo=timezone.utc)
    page = httpx.Response(403, text="<html>405</html>", headers={"content-type": "text/html"},
                          request=httpx.Request("GET", index_bars.CNI_URL))
    for answer in (page, httpx.Response(200, text="<html></html>", headers={"content-type": "text/html"},
                                        request=httpx.Request("GET", index_bars.CNI_URL))):
        with pytest.raises(LedgerError) as refused:
            index_bars.get(SimpleNamespace(get=lambda url, params: answer), index_bars.CNI_URL, {}, sleep=pytest.fail)
        assert refused.value.code == "history_source_blocked"

    asked = []

    def csindex(security, *a):
        asked.append(security)
        raise LedgerError("history_source_blocked", "拒绝")

    store = Store(["2026-12-10", "2026-12-11"])
    store.directory = lambda: ({s: {"name": s, "tracking_etfs": []}
                                for s in ("CSI.930955", "CSI.932000", "SH.000852")}, {})
    rows = [{"trade_date": date(2026, 12, 11), "source": "cnindex"}]
    result = index_bars.run(store, {}, now, {"baostock_index": lambda *a: [], "csindex": csindex,
                                             "cnindex": lambda *a: rows})
    assert not asked and not result["stopped_sources"]
    assert set(result["failed"]) == {"CSI.930955", "CSI.932000"}
    assert set(result["failed"].values()) == {"index_mapping_required"}
    assert [w["symbol"] for w in result["written"]] == ["SH.000852"]  # another source still serves it


def test_publishers_are_paced_capped_and_the_most_used_indices_go_first():
    clock, pauses = [0.0], []

    def sleep(seconds):
        pauses.append(round(seconds, 2))
        clock[0] += seconds

    client = SimpleNamespace(get=lambda url, params: clock.__setitem__(0, clock[0] + 0.5))
    paced = index_bars.Paced(client, "国证", 3.0, 2, sleep=sleep, clock=lambda: clock[0])
    paced.get("u", {}), paced.get("u", {})
    assert pauses == [3.0]
    with pytest.raises(LedgerError) as spent:
        paced.get("u", {})
    assert spent.value.code == "history_source_deferred"

    asked = []

    def cnindex(security, *a):
        asked.append(security)
        if len(asked) > 2:
            raise LedgerError("history_source_deferred", "上限")
        return [{"trade_date": date(2026, 12, 11), "source": "cnindex"}]

    store = Store(["2026-12-10", "2026-12-11"])
    store.rows["CNI.980002"] = {"2026-12-10"}
    store.directory = lambda: ({"CNI.980001": {"name": "冷门", "tracking_etfs": []},
                                "CNI.980002": {"name": "已有", "tracking_etfs": []},
                                "CNI.980003": {"name": "热门", "tracking_etfs": ["SH.510001", "SH.510002"]},
                                "CNI.980004": {"name": "一只", "tracking_etfs": ["SH.510003"]}}, {})
    now = datetime(2026, 12, 11, 9, 0, tzinfo=timezone.utc)
    result = index_bars.run(store, {}, now, {"cnindex": cnindex})
    assert asked == ["CNI.980002", "CNI.980003", "CNI.980004"]
    assert result["deferred"] == ["CNI.980004", "CNI.980001"] and not result["failed"] and not result["complete"]
    assert index_bars.summary(result, now)["deferred"] == 2


SESSIONS = ["2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11", "2026-12-14"]


def bar(symbol, session, close, **extra):
    return {"symbol": symbol, "session_date": session, "period": "1d", "interval_start": session,
            "interval_end": session, "open": close, "high": close, "low": close, "close": close, "volume": 100,
            "amount": "1000", "volume_unit": "shares", "complete": True, **extra}


class MergeHistory:
    """Raw closes of 10.00 through Friday; hfq factor 2 on Friday."""
    def __init__(self):
        self.calls = []

    def bars(self, symbols, start, end, period, adjustment):
        self.calls.append((tuple(symbols), start, end, period, adjustment))
        days = [d for d in SESSIONS if start <= d <= end]
        multiple = {"none": 1, "hfq": 2, "qfq": 1}[adjustment]
        rows = []
        for s in symbols:
            if indices.is_index(s):
                rows += [bar(s, d, "4000") for d in days]
                continue
            extra = {} if adjustment == "none" else {"factor": "2", "adjustment": adjustment}
            rows += [bar(s, d, str(10 * multiple), **extra) for d in days]
        if period == "1w":
            rows = [{**rows[0], "period": "1w", "interval_start": "2026-12-07", "interval_end": "2026-12-13",
                     "close": rows[-1]["close"], "base_count": len(rows)}] if rows else []
        return {"rows": rows, "coverage": {s: {"complete": True} for s in symbols}, "snapshot": 9, "complete": True}


class Live:
    """Monday 2026-12-14 10:00: a 2-for-1 ex-rights day (pre_close 5.00) trading at 5.10."""
    def __init__(self, pre_close="5.00"):
        self.pre_close = pre_close

    def clock(self):
        return datetime(2026, 12, 14, 10, 0, tzinfo=SHANGHAI)

    def sessions(self, now):
        return SESSIONS, True

    def snapshot(self, symbols, depth, max_age_seconds):
        book = lambda s: {"symbol": s, "open": "5.00", "high": "5.20", "low": "4.90", "last": "5.10", "volume": 300,
                          "amount": "1530", "pre_close": None if indices.is_index(s) else self.pre_close,
                          "source": "galaxy", "as_of": "2026-12-14T10:00:00+08:00", "phase": "continuous"}
        return {"results": [{"symbol": s, "availability": "current", "snapshot": {**book(s), "session_date": "2026-12-14"},
                             "last_observation": None} for s in symbols]}

    def bars(self, symbols, *, session_date, period, start, end, include_forming):
        rows = [{"symbol": s, "session_date": session_date, "interval_start": "2026-12-14T09:30:00+08:00",
                 "interval_end": "2026-12-14T09:31:00+08:00", "open": "5.00", "high": "5.05", "low": "4.95",
                 "close": "5.02", "volume": 10, "amount": "50.2", "is_closed": True} for s in symbols]
        return {"results": [{"symbol": s, "bars": [r for r in rows if r["symbol"] == s],
                             "coverage": {"availability": "complete"}} for s in symbols]}


def build(pre_close="5.00"):
    return SimpleNamespace(history=MergeHistory(), intraday=Live(pre_close))


def test_merged_daily_joins_today_with_ex_rights_on_every_basis():
    raw = merged.safe(build(), ["SZ.159915"], "1d", "2026-12-10", "none")
    series = raw["securities"][0]
    assert [r["close"] for r in series["rows"]] == ["10", "10", "5.10"]
    assert has(series["rows"][-1], **{"layer": "intraday", "forming": True, "session_date": "2026-12-14"})
    assert has(series["today"], **{"ex_rights": True, "ratio": "2", "usable": True})

    qfq = merged.safe(build(), ["SZ.159915"], "1d", "2026-12-10", "qfq")["securities"][0]["rows"]
    assert [r["close"] for r in qfq] == ["5", "5", "5.10"] and qfq[0]["factor_anchor"] == "today"

    hfq = merged.safe(build(), ["SZ.159915"], "1d", "2026-12-10", "hfq")["securities"][0]
    assert [r["close"] for r in hfq["rows"]] == ["20", "20", "20.4"] and hfq["today"]["multiple"] == "4"

    ordinary = merged.safe(build("10.00"), ["SZ.159915"], "1d", "2026-12-10", "qfq")["securities"][0]
    assert [r["close"] for r in ordinary["rows"]] == ["10", "10", "5.10"] and not ordinary["today"]["ex_rights"]


def test_merged_refuses_to_guess_an_adjusted_today():
    unknown = merged.safe(build(None), ["SZ.159915"], "1d", "2026-12-10", "qfq")["securities"][0]
    assert len(unknown["rows"]) == 2 and has(unknown["today"], **{"usable": False, "reason": "pre_close_unavailable"})
    unchecked = merged.safe(build(None), ["SZ.159915"], "1d", "2026-12-10", "none")["securities"][0]
    assert len(unchecked["rows"]) == 3 and unchecked["today"]["reason"] == "ex_rights_unchecked"


def test_merged_folds_today_into_the_current_week_and_appends_minutes():
    week = merged.safe(build(), ["SZ.159915"], "1w", "2026-12-07", "none")["securities"][0]["rows"]
    assert [(r["interval_start"], r["close"], r["layer"]) for r in week] == \
        [("2026-12-07", "10", "history"), ("2026-12-14", "5.10", "intraday")]
    market = build()
    market.intraday.clock = lambda: datetime(2026, 12, 10, 10, 0, tzinfo=SHANGHAI)  # Thursday: the week is open
    snapshot = market.intraday.snapshot
    market.intraday.snapshot = lambda *a, **k: {"results": [{**r, "snapshot": {**r["snapshot"], "session_date": "2026-12-10"}}
                                                            for r in snapshot(*a, **k)["results"]]}
    folded = merged.merged(market, ["SZ.159915"], "1w", "2026-12-07", "none")["securities"][0]["rows"]
    assert len(folded) == 1 and has(folded[0], **{"layer": "history+intraday", "close": "5.10", "volume": 400,
                                                  "high": "10", "low": "4.90", "interval_start": "2026-12-07"})

    minutes = merged.safe(build(), ["SZ.159915"], "1m", "2026-12-11", "qfq")["securities"][0]["rows"]
    assert has(minutes[-1], **{"layer": "intraday", "close": "5.02", "adjustment": "qfq"})
    assert minutes[0]["close"] == "5"


def test_merged_indices_are_points_and_follow_realtime_coverage():
    result = merged.safe(build(), ["SH.000300", "CSI.931151"], "1d", "2026-12-11", "qfq")["securities"]
    major, sector = result
    assert has(major["rows"][-1], **{"layer": "intraday", "close": "5.10", "volume": None})
    assert major["today"]["ratio"] == "1"
    assert len(sector["rows"]) == 1 and has(sector["today"], **{"usable": False,
                                                                  "reason": "index_not_in_realtime_coverage"})


def test_market_bars_tool_is_granted_with_market_read(ledger):
    data = Data(config={"providers": {}}, providers={}, catalog=ledger.store.catalog)
    market = Market(data, Intraday([]), history=IndexHistory())
    reader = Business(ledger, agent("market_read", name="A"), KEY, market)
    market.intraday = build().intraday
    market.history = build().history
    result = reader.call("market_bars", {"securities": ["SH.000300"], "start": "2026-12-11", "period": "1m"})
    assert result["securities"][0]["kind"] == "index" and result["period"] == "1m"
    assert code(lambda: reader.call("market_bars", {"securities": ["159915"], "start": "12/01"})) == "invalid_input"


def test_only_history_reads_allow_known_archived_instruments():
    history = IndexHistory()
    def known(symbols):
        history.calls.append(symbols)
        return [s for s in symbols if s in ('SH.581000', 'SH.600647')]
    history.known_instruments = known
    market = Market(Data(config={'providers': {}}, providers={}, catalog=Catalog()), Intraday([]), history=history)
    assert market.history_symbols(['000001', 'SH.581000', 'sh.600647', 'SH.000001']) == [
        'SZ.000001', 'SH.581000', 'SH.600647', 'SH.000001']
    assert history.calls == [['SH.581000', 'SH.600647']]
    for query in ('SH.599999', '581000', 'BJ.920001'):
        with pytest.raises(LedgerError) as exc:
            market.history_symbols([query])
        assert exc.value.code == 'not_found'
    with pytest.raises(LedgerError):
        market.tradable(['SH.581000'])
    with pytest.raises(LedgerError):
        market.realtime(['SH.600647'])
