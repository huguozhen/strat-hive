"""单会话补测。默认只核对 SDK 签名，不登录。见同目录 README。"""
import argparse
import csv
from datetime import date, timedelta
import inspect
import json
import os
from pathlib import Path
import sys
import tempfile
from time import perf_counter, sleep

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2] / "src"))
from strathive.sources import galaxy, gateway  # noqa: E402

STOCK = ["600519.SH", "000001.SZ", "600000.SH", "300750.SZ", "688111.SH", "002594.SZ"]
ETF = ["510300.SH", "159915.SZ", "510050.SH", "588000.SH", "159919.SZ", "513100.SH"]
INDEX = ["000300.SH", "000016.SH", "000905.SH", "000852.SH"]
SAMPLE = STOCK[:2] + ETF[:2]


def rows(x):
    if isinstance(x, dict):
        return sum(rows(v) for v in x.values())
    if isinstance(x, tuple):
        return sum(rows(v) for v in x)
    return len(x) if x is not None else 0


def run(ad, catalog, end, emit, cache):
    base, info = ad.BaseData(), ad.InfoData()
    online = dict(is_local=False, local_path=cache)
    dates = dict(begin_date=(end.year - 1) * 10000 + 101, end_date=int(end.strftime("%Y%m%d")))
    day = dates["end_date"]

    def call(name, fn, *args, **kw):
        emit(name, "started")
        start = perf_counter()
        try:
            value = fn(*args, **kw)
            ms = round((perf_counter() - start) * 1000, 2)
            n = rows(value)
            emit(name, "nonempty" if n else "empty", ms=ms, rows=n)
            return value
        except Exception as exc:
            emit(name, "error", error=type(exc).__name__, ms=round((perf_counter() - start) * 1000, 2))
        finally:
            sleep(0.3)

    calendar = call("get_calendar", base.get_calendar)
    if calendar is None or day not in {int(str(d).replace("-", "")[:8]) for d in calendar}:
        raise ValueError("session")
    for method in ("get_backward_factor", "get_adj_factor"):
        wide = call(method, getattr(base, method), STOCK + ETF, **online)
        if hasattr(wide, "columns"):
            # 只记覆盖和 510300 的事件倍率，不把全表、公告或账户信息写出。
            emit(method, "coverage", present=[c for c in STOCK + ETF if c in wide],
                 valid={c: int((wide[c] > 0).sum()) for c in STOCK + ETF if c in wide})
            if "510300.SH" in wide:
                series = {str(d).replace("-", "")[:8]: float(v) for d, v in wide["510300.SH"].items()}
                before, after = series.get("20260116"), series.get("20260119")
                if before and after and before > 0 and after > 0:
                    emit(method, "event", step=after / before if method == "get_backward_factor" else after)
    call("get_history_stock_status", info.get_history_stock_status, STOCK, **dates)
    market = ad.MarketData(calendar)
    for y in (2013, 2016, 2020, end.year):
        early = y * 10000 + 104
        for period in ("day", "min1"):
            call(f"{period}.{y}", market.query_kline, SAMPLE, begin_date=early, end_date=early + 10,
                 period=getattr(ad.constant.Period, period).value)
    call("snapshot", market.query_snapshot, SAMPLE, begin_date=day, end_date=day,
         begin_time=100000000, end_time=100100000)
    for period in ("min1", "min3", "min5", "min10", "min15", "min30", "min60", "min120",
                   "day", "week", "month", "season", "year"):
        first = day if period.startswith("min") else dates["begin_date"]
        call(period, market.query_kline, SAMPLE, begin_date=first, end_date=day,
             period=getattr(ad.constant.Period, period).value)
    call("get_hist_code_list", base.get_hist_code_list, start_date=day, end_date=day, local_path=cache)
    for kind in ("STOCK_A_SH_SZ", "ETF"):
        call("get_code_info." + kind, base.get_code_info, "EXTRA_" + kind)
    call("get_etf_pcf", base.get_etf_pcf, ETF[:2])
    call("get_future_code_info", base.get_future_code_info)
    call("get_future_code_list", base.get_future_code_list)
    options = call("get_option_code_list", base.get_option_code_list)
    bonds = call("get_code_list.KZZ", base.get_code_list, "EXTRA_KZZ")
    # 先读港股通，避免前一个目录的代码混入。
    for kind in ("HKT", "STOCK_A_SH_SZ", "ETF", "INDEX_A", "STOCK_A", "GLRA"):
        codes = call("get_code_list." + kind, base.get_code_list, "EXTRA_" + kind)
        if kind in ("STOCK_A_SH_SZ", "ETF") and codes:
            for n in (20, 100, 300):
                sample = sorted(codes)[::max(1, len(codes) // n)][:n]
                call(f"day.{kind}.{n}", market.query_kline, sample, begin_date=day,
                     end_date=day, period=ad.constant.Period.day.value)
    industries = call("get_industry_base_info", info.get_industry_base_info, **online)
    industry = list(industries["INDEX_CODE"].dropna().unique()[:2]) if hasattr(
        industries, "columns") and "INDEX_CODE" in industries else []
    for row in catalog:
        cls, name = row["接口"].split(".")
        if cls != "InfoData" or name in ("get_history_stock_status", "get_industry_base_info"):
            continue
        if name in ("get_announcement_stock", "get_announcement_fund", "get_announcement_bond",
                    "get_news_detail_html"):
            emit(name, "skip_document_download")
            continue
        fn = getattr(info, name)
        codes = STOCK[:2]
        if name.startswith("get_kzz_") or name == "get_announcement_bond_list":
            codes = list(bonds or [])[:3]
        elif name.startswith("get_fund_") or name in ("get_option_std_ctr_specs", "get_announcement_fund_list"):
            codes = ETF[:2]
        elif name.startswith("get_option_"):
            codes = list(options or [])[:3]
        elif name.startswith("get_index_"):
            codes = INDEX[:1]
        elif name.startswith("get_industry_"):
            codes = industry
        elif name == "get_treasury_yield":
            codes = ["m3", "y1", "y10", "y30"]
        params = inspect.signature(fn).parameters
        if "code_list" in params and not codes:
            emit(name, "missing_input")
            continue
        kwargs = dict(dates) if "kwargs" in params else online if "is_local" in params else {}
        if "kwargs" in params and name.startswith(("get_index_", "get_industry_", "get_news", "get_report")):
            kwargs["begin_date"] = int((end - timedelta(days=14)).strftime("%Y%m%d"))
        call(name, fn, *([codes] if "code_list" in params else []), **kwargs)
    emit("probe", "finished")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exclusive", type=date.fromisoformat, metavar="YYYY-MM-DD",
                        help="仅在账号独占窗口联网，指定已收盘交易日")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    with (HERE / "interfaces.csv").open(encoding="utf-8") as f:
        catalog = list(csv.DictReader(f))
    if not args.exclusive:
        ad = galaxy.sdk()
        observed = {f"{cls}.{name}" for cls in ("BaseData", "InfoData", "MarketData")
                    for name in dir(getattr(ad, cls)) if name.startswith(("get_", "query_"))}
        if observed != {row["接口"] for row in catalog}:
            raise SystemExit("本机 SDK 与接口清单不一致。")
        print(f"已核对 {len(observed)} 个方法名，未登录。")
        return
    if not args.output:
        parser.error("请指定新文件 --output")
    os.umask(0o077)
    config = json.loads((Path.home() / ".config/strathive/galaxy-probe.json").read_text())
    config.update(host="140.206.44.234", port=8600)
    with args.output.open("x", encoding="utf-8") as out, gateway.ownership(config) as acquired:
        if not acquired:
            raise SystemExit("本机已有会话。")

        def emit(name, status, **fields):
            print(json.dumps(dict(method=name, status=status, **fields), allow_nan=False), file=out, flush=True)

        emit("probe", "start", day=str(args.exclusive))
        # SDK 和原生库自己的控制台输出不进入结果文件。
        with open(os.devnull, "w") as sink, tempfile.TemporaryDirectory() as directory:
            os.dup2(sink.fileno(), 1)
            os.dup2(sink.fileno(), 2)
            try:
                ad = galaxy.connect(config)
                try:
                    run(ad, catalog, args.exclusive, emit, directory + os.sep)
                finally:
                    galaxy.disconnect(ad, config)
            except Exception as exc:
                emit("probe", "failed", error=type(exc).__name__)
                raise SystemExit(1) from None


if __name__ == "__main__":
    main()
