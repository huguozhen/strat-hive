"""Preserve TGW return codes discarded by AmazingData 1.1.18's query/subscription facade.

The native API reports -95 for permission denial. -76 means empty data and is
explicitly not a permission signal. No broker log text or credentials cross here.
"""
import threading


def native_status(on_subscription=None):
    try:
        import tgw
    except ImportError:
        return None  # offline SDK substitutes do not need native interception
    return NativeStatus(tgw, on_subscription=on_subscription)


class NativeStatus:
    def __init__(self, tgw, on_subscription=None):
        self.tgw = tgw
        self.on_subscription = on_subscription or (lambda error: None)
        self.lock = threading.Lock()
        self.errors = {}
        self.query_kind = None
        self.subscribed = threading.Event()
        for name in ('QuerySnapshot', 'QueryKline'):
            original = getattr(tgw, name)
            def query(*args, _name=name, _original=original, **kwargs):
                return self.query(_name, _original, args, kwargs)
            setattr(tgw, name, query)
        original = tgw.Subscribe
        tgw.Subscribe = lambda *args, **kwargs: self.subscribe(original, args, kwargs)

    def begin(self, kind=None):
        with self.lock:
            self.errors.clear()
            self.query_kind = kind

    def take(self):
        with self.lock:
            return list(self.errors.values())

    def identity(self, request, kind):
        market = getattr(request, 'market_type', None) or getattr(request, 'market', None)
        market = {self.tgw.MarketType.kSSE: 'SH', self.tgw.MarketType.kSZSE: 'SZ'}.get(market)
        if market is None:
            return None
        code = str(request.security_code)
        if not code.isdigit() or len(code) != 6:
            return None
        return {'symbol': f'{market}.{code}', 'kind': kind, 'source': 'galaxy'}

    def issue(self, request, error, kind):
        identity = self.identity(request, kind)
        if identity is None or error in (None, self.tgw.ErrorCode.kSuccess, self.tgw.ErrorCode.kDataEmpty):
            return None
        denied = error == self.tgw.ErrorCode.kPermissionError
        missing = error == self.tgw.ErrorCode.kDbAndCodeTableNoCode
        return {**identity,
                'code': 'market_permission_denied' if denied else 'not_found' if missing else 'source_failed',
                'vendor_code': int(error) if isinstance(error, int) else None,
                'message': '银河账号无该证券的数据权限。' if denied else
                           '银河数据源没有该证券代码。' if missing else '银河数据请求失败。'}

    def remember(self, request, error, kind):
        issue = self.issue(request, error, kind)
        if issue is not None:
            with self.lock:
                self.errors[(issue['symbol'], kind)] = issue
        return issue

    def query(self, name, original, args, kwargs):
        args, kwargs = list(args), dict(kwargs)
        callback = args[1] if len(args) > 1 else kwargs.get('query_spi')
        request = args[0]
        kind = 'snapshot' if name == 'QuerySnapshot' else self.query_kind or '1m'

        def captured(data, error):
            issue = self.remember(request, error, kind)
            # Preserve the actual failure, then complete the facade's waiter.
            # Its hidden retries can otherwise leak the internal query lock.
            return callback(data, self.tgw.ErrorCode.kDataEmpty if issue is not None else error)

        if callback is not None:
            if len(args) > 1:
                args[1] = captured
            else:
                kwargs['query_spi'] = captured
        data, error = original(*args, **kwargs)
        if error not in (None, self.tgw.ErrorCode.kSuccess):
            issue = self.remember(request, error, kind)
            if callback is not None and issue is not None:
                captured(None, error)
                return True, None
        return data, error

    def subscribe(self, original, args, kwargs):
        items = args[0] if isinstance(args[0], list) else [args[0]]
        result = original(*args, **kwargs)
        if result == self.tgw.ErrorCode.kPermissionError and len(items) > 1:
            # A rejected batch does not identify its offending item. Submit
            # each item independently so allowed subscriptions remain useful.
            outcomes = [(item, original(item, *args[1:], **kwargs)) for item in items]
        else:
            outcomes = [(item, result) for item in items]
        for item, error in outcomes:
            kind = '1m' if item.flag == self.tgw.SubscribeDataType.k1MinKline else 'snapshot'
            issue = self.issue(item, error, kind)
            if issue is not None:
                self.on_subscription(issue)
            elif error == self.tgw.ErrorCode.kSuccess:
                identity = self.identity(item, kind)
                if identity is not None:
                    self.on_subscription({**identity, 'code': None})
        self.subscribed.set()
        return result
