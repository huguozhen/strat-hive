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
from datetime import datetime, timedelta, timezone

try:
    from . import galaxy
    from .galaxy_native import native_status
except ImportError:
    import galaxy
    from galaxy_native import native_status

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
        self.native = None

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
        if self.native is not None:
            # SubscribeData.run() only prints a rejected subscription, then
            # sleeps forever. Observe the native acknowledgement before ready.
            self.native.subscribed.wait(3)
        return thread

    def answer(self, request):
        op = request["op"]
        if self.native is not None:
            self.native.begin('close' if op == 'close' else None)
        if op == "calendar":
            days = self.ad.BaseData().get_calendar(market=request["symbols"][0])
            return [datetime.strptime(''.join(c for c in str(day) if c.isdigit())[:8], "%Y%m%d")
                    .date().isoformat() for day in days]
        if op in ("fetch", "check"):
            return galaxy.catalog(self.ad, check_only=op == "check",
                                  previous_stocks=request.get("previous_stocks", []))
        if op == 'factor_steps':
            # Project the vendor's wide table in the SDK child. No account
            # credentials, cache path or multi-year response leave this process.
            import tempfile
            support = os.path.join(sys.prefix, 'strathive-factor-support-v1')
            if not os.path.isdir(support):
                raise galaxy.SourceError('factor_support_missing', '银河因子依赖未安装。')
            sys.path.append(support)
            try:
                with tempfile.TemporaryDirectory(prefix='strathive-events-') as cache:
                    table = self.ad.BaseData().get_adj_factor(request['codes'], is_local=False,
                                                              local_path=cache + os.sep)
                    for i, key in enumerate(table.index):
                        if str(key).replace('-', '')[:8] == request['session'].replace('-', ''):
                            return [dict(code=code, session=request['session'], step=plain(table[code].iloc[i]))
                                    for code in request['codes'] if code in table]
                    return []
            except ImportError as exc:
                raise galaxy.SourceError('factor_support_missing', '银河因子依赖不可用。') from exc
            finally:
                sys.path.remove(support)
        if self.market is None:
            self.market = self.ad.MarketData(self.ad.BaseData().get_calendar())
        if op in ("quotes", "close"):
            return self.prices(request)
        if op == 'history_kline':
            period = getattr(self.ad.constant.Period, {'1d':'day','1m':'min1','5m':'min5'}[request['period']])
            return records(self.market.query_kline(request['codes'], begin_date=request['start_date'],
                                                    end_date=request['end_date'], period=period.value))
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

    def prices(self, request):
        """Bounded reads share the subscription's login; no temporary subscription."""
        now = datetime.now(timezone(timedelta(hours=8)))
        symbols = request["symbols"]
        codes = [f"{s.split('.')[1]}.{s.split('.')[0]}" for s in symbols]
        if request["op"] == "close":
            day = request["session_date"]
            result = self.market.query_kline(codes, begin_date=int(day.replace('-', '')),
                                            end_date=int(day.replace('-', '')),
                                            period=self.ad.constant.Period.day.value)
        else:
            day = now.date().isoformat()
            if now.hour * 60 + now.minute < 9 * 60 + 15:
                return []
            # Keep reads narrow: a whole-day snapshot query can return thousands
            # of records per symbol and block the shared session for minutes.
            end = min(now, now.replace(hour=15, minute=1, second=0, microsecond=0))
            if (11, 30) < (end.hour, end.minute) < (13, 0):
                end = end.replace(hour=11, minute=31, second=0, microsecond=0)
            begin = max(end - timedelta(minutes=2), now.replace(hour=9, minute=15, second=0, microsecond=0))
            result = self.market.query_snapshot(codes, begin_date=int(now.strftime('%Y%m%d')),
                                                end_date=int(now.strftime('%Y%m%d')),
                                                begin_time=int(begin.strftime('%H%M%S')) * 1000,
                                                end_time=int(end.strftime('%H%M%S')) * 1000)
        found = {}
        for row in records(result):
            code = row.get('code')
            if code not in codes:
                continue
            at = row.get('trade_time') or row.get('index_time')
            if request['op'] == 'quotes':
                try:
                    at = datetime.fromisoformat(at)
                except (TypeError, ValueError):
                    continue
                if at.tzinfo is None:
                    at = at.replace(tzinfo=timezone(timedelta(hours=8)))
                at = at.astimezone(timezone(timedelta(hours=8))).isoformat()
                if code in found and found[code]['as_of'] >= at:
                    continue
            else:
                at = None
            found[code] = dict(symbol=symbols[codes.index(code)], price=str(row.get('last') if at else row.get('close')),
                               kind='last' if at else 'close', provider='galaxy', as_of=at,
                               session_date=day, retrieved_at=datetime.now(timezone.utc).isoformat())
        return list(found.values())

    def serve(self, lines):
        for line in lines:
            request = json.loads(line)
            try:
                data = self.answer(request)
                reply = {"type": "reply", "id": request["id"], "data": data}
                if self.native is not None:
                    reply['errors'] = self.native.take()
                self.emit(reply)
            except galaxy.SourceError as exc:
                self.emit({"type": "reply", "id": request["id"], "code": exc.code, "error": str(exc)})
            except Exception:
                # AmazingData's failure path can leave this object's query lock
                # acquired. Recreate it before another request, without relogin.
                self.market = None
                # Vendor exception text may include connection details.
                self.emit({"type": "reply", "id": request["id"], "code": "source_failed",
                           "error": "银河查询失败，请检查数据权限与网络。"})


def main():
    stdin = sys.stdin
    setup = json.loads(stdin.readline())
    session = Session(None, sys.stdout)
    try:
        session.ad = galaxy.connect(setup["connection"])
    except galaxy.SourceError as exc:
        session.emit({"type": "fatal", "code": exc.code})
        return
    session.native = native_status(lambda error: session.emit({'type': 'source_error', 'data': error}))
    try:
        session.subscribe(setup.get("subscribe", {}))
        session.emit({"type": "ready", "pid": os.getpid()})
        session.serve(stdin)
    finally:
        try:
            ok = galaxy.disconnect(session.ad, setup["connection"])
            session.emit({"type": "logout", "ok": ok})
        finally:
            os._exit(0)  # vendor threads would otherwise keep the process alive


if __name__ == "__main__":
    main()
