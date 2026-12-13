"""Long-lived Galaxy SDK session: bounded queries plus realtime callbacks, as JSON lines.

Runs inside the isolated SDK interpreter. The parent sends the connection and the subscription on the
first stdin line, then one request per line; replies and pushed records go to stdout. Records are passed
through with plain values; the parent normalizes and validates them.
"""
import json
import math
import os
import sys
import threading

SNAPSHOT_FIELDS = ("code", "trade_time", "pre_close", "last", "open", "high", "low", "close", "volume", "amount",
                   "num_trades", "high_limited", "low_limited", "trading_phase_code",
                   *(f"{side}_{kind}{n}" for side in ("bid", "ask") for kind in ("price", "volume") for n in range(1, 6)))
KLINE_FIELDS = ("code", "kline_time", "open", "high", "low", "close", "volume", "amount")


def plain(value):
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if hasattr(value, "item"):  # numpy scalars
        value = value.item()
    if isinstance(value, float) and math.isnan(value):
        return None
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def records(result, code=None):
    """Flatten {code: frame} or {day: {code: frame}} into row dicts carrying their code."""
    if result is None:
        return []
    if isinstance(result, dict):
        rows = []
        for key, value in result.items():
            rows.extend(records(value, key if isinstance(key, str) else code))
        return rows
    rows = []
    for index, row in result.iterrows():
        record = {str(k): plain(v) for k, v in row.items()}
        record.setdefault("code", code)
        record.setdefault("index_time", plain(index))
        rows.append(record)
    return rows


def pushed(data, fields):
    return {field: plain(getattr(data, field, None)) for field in fields}


class Session:
    def __init__(self, ad, out):
        self.ad = ad
        self.out = out
        self.lock = threading.Lock()
        self.market = None

    def emit(self, message):
        line = json.dumps(message, ensure_ascii=False)
        with self.lock:
            self.out.write(line + "\n")
            self.out.flush()

    def subscribe(self, subscription):
        snapshot, minutes = subscription.get("snapshot", []), subscription.get("min1", [])
        if not snapshot and not minutes:
            return None
        feed = self.ad.SubscribeData()
        if snapshot:
            @feed.register(code_list=snapshot, period=self.ad.constant.Period.snapshot.value)
            def on_snapshot(data, period):
                self.emit({"type": "snapshot", "data": pushed(data, SNAPSHOT_FIELDS)})
        if minutes:
            @feed.register(code_list=minutes, period=self.ad.constant.Period.min1.value)
            def on_kline(data, period):
                self.emit({"type": "kline", "data": pushed(data, KLINE_FIELDS)})

        def run():
            try:
                feed.run()
            except Exception:
                self.emit({"type": "fatal", "code": "subscription_failed"})
                os._exit(3)
        thread = threading.Thread(target=run, name="galaxy-feed", daemon=True)
        thread.start()
        return thread

    def answer(self, request):
        if self.market is None:
            self.market = self.ad.MarketData(self.ad.BaseData().get_calendar())
        day = int(request["date"])
        if request["op"] == "query_snapshot":
            result = self.market.query_snapshot(request["codes"], begin_date=day, end_date=day,
                                                begin_time=int(request["begin_time"]), end_time=int(request["end_time"]))
        elif request["op"] == "query_kline":
            result = self.market.query_kline(request["codes"], begin_date=day, end_date=day,
                                             period=self.ad.constant.Period.min1.value,
                                             begin_time=int(request["begin_time"]), end_time=int(request["end_time"]))
        else:
            raise ValueError("unknown operation")
        return records(result)

    def serve(self, lines):
        for line in lines:
            request = json.loads(line)
            try:
                self.emit({"type": "reply", "id": request["id"], "data": self.answer(request)})
            except Exception:
                # Vendor exception text may include connection details.
                self.emit({"type": "reply", "id": request["id"], "code": "source_failed",
                           "error": "银河查询失败，请检查数据权限与网络。"})


def main():
    try:
        from . import galaxy
    except ImportError:
        import galaxy
    stdin = sys.stdin
    setup = json.loads(stdin.readline())
    session = Session(None, sys.stdout)
    try:
        session.ad = galaxy.connect(setup["connection"])
    except galaxy.SourceError as exc:
        session.emit({"type": "fatal", "code": exc.code})
        return
    try:
        session.subscribe(setup.get("subscribe", {}))
        session.emit({"type": "ready", "pid": os.getpid()})
        session.serve(stdin)
    finally:
        try:
            session.ad.logout(setup["connection"]["username"])
        finally:
            os._exit(0)  # vendor threads would otherwise keep the process alive


if __name__ == "__main__":
    main()
