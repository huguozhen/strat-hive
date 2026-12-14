"""Ledger/data orchestration; all network I/O happens outside ledger transactions."""
from decimal import Decimal
from hashlib import sha256
import json

from strathive.core.ledger import Ledger, resolve
from strathive.core.replay import rebuild
from strathive.core.rules import LedgerError, require, timestamp, money_text
from strathive.core.requests import recoverable_write
from strathive.data.service import Data

from .reports import ReportUseCases
from .valuation import market_values


class Application(ReportUseCases, Ledger):
    def __init__(self, store, data=None):
        super().__init__(store)
        self.data = data or Data(catalog=store.catalog)

    def instrument(self, security):
        return self.data.instruments(security)

    def prepare_references(self):
        self.references = self.data.catalog.find()

    def _recover(self, operation, inputs, request_id):
        if request_id is None:
            return None
        fingerprint = sha256(json.dumps([operation, inputs], sort_keys=True, default=str).encode()).hexdigest()
        with self.store.transaction() as tx:
            previous = tx.find("write_request", id=request_id)
            if previous:
                require(previous[0]['fingerprint'] == fingerprint, 'request ID was already used for different input', 'request_conflict')
                return previous[0]['result']

    def boundary_quote(self, at, symbols):
        if not symbols:
            return {'prices': {}}
        day = None
        try:
            day = self.data.boundary_date(timestamp(at))
            return {'session_date': day, **self.data.close_prices(symbols, day)}
        except LedgerError as exc:
            if exc.code == 'invalid_input':
                raise
            return {'prices': {}, 'session_date': day, 'reason': exc.code}

    @staticmethod
    def _with_valuation_warning(result, quote, missing):
        if not missing:
            return result
        warning = {
            'message': '记账成功，持仓缺少收盘价，相关收益暂不可用。服务将自动重试，请勿重复记账。',
            'session_date': quote['session_date'],
            'missing': sorted(missing),
            'reason': quote.get('reason', 'missing_close'),
            'errors': quote.get('errors', {}),
            'errors_by_symbol': {s: errors for s, errors in quote.get('errors_by_symbol', {}).items()
                                 if s in missing},
        }
        return {**result, 'valuation_warning': warning}

    def open_account(self, title, cash, rate=None, as_of=None, positions=(), allocations=(), *,
                     stock_rate=None, etf_rate=None, opening_cash=None, request_id=None):
        inputs = dict(title=title, cash=cash, rate=rate, as_of=as_of, positions=positions, allocations=allocations)
        if stock_rate is not None:
            inputs['stock_rate'] = stock_rate
        if etf_rate is not None:
            inputs['etf_rate'] = etf_rate
        if opening_cash is not None:
            inputs['opening_cash'] = opening_cash
        previous = self._recover('account.open', inputs, request_id)
        if previous is not None:
            return previous
        require(not allocations, "opening holdings belong to the account's carryover run; omit allocations")
        quote = self.opening_quote(as_of, positions)
        return recoverable_write(self.store, 'account.open', self._open_account_presented, request_id,
                                 context={'quote': quote}, **inputs)

    def opening_quote(self, as_of, positions):
        """Fetch boundary prices before the ledger write transaction opens."""
        self.prepare_references()
        symbols = [resolve(lambda **f: [r for r in self.references if all(r.get(k) == v for k,v in f.items())], p['security'])['symbol'] for p in positions]
        return self.boundary_quote(as_of, symbols)

    def handoff_context(self, run_id, effective_at, successor_run_id):
        """Price a handoff outside the write transaction and pin the ledger revision it saw."""
        self.prepare_references()
        with self.store.transaction() as tx:
            run = tx.get('run', run_id)
            account = tx.get('account', run['account_id'])
            holdings = account['current']['runs'][str(run_id)]['positions']
        quote = self.boundary_quote(effective_at, [p['symbol'] for p in holdings] if successor_run_id else [])
        return {'quote': quote, 'account_revision': account['ledger_revision']}

    def _close_run_presented(self, tx, quote, **inputs):
        result = self._close_run(tx, market_prices=quote['prices'], **inputs)
        # Explicit handoff marks can cover symbols missing from the provider.
        return self._with_valuation_warning(result, quote, result['current']['closing']['unpriced'])

    def _open_account_presented(self, tx, quote, **inputs):
        result = self._open_account(tx, market_prices=quote['prices'], **inputs)
        rows = tx.find('opening_position', run_id=[r['id'] for r in tx.find('run', account_id=result['id'])])
        if not rows:
            return result
        result = {**result, 'carryover_run_id': rows[0]['run_id'], 'opening_valuations': [
            {'run_id': row['run_id'], 'symbol': row['symbol'], 'quantity': row['quantity'],
             'unit_cost': row['unit_cost'], 'price': row['valuation_price'], 'source': row['valuation_meta']}
            for row in rows]}
        missing = [row['symbol'] for row in rows if row['valuation_price'] is None]
        return self._with_valuation_warning(result, quote, missing)

    def close_run(self, run_id, effective_at, successor_run_id=None, successor_cash='0', valuations=(), *,
                  request_id=None, cancel_open_instructions=False, expected_revision=None):
        inputs = dict(run_id=run_id, effective_at=effective_at, successor_run_id=successor_run_id,
                      successor_cash=successor_cash, valuations=valuations,
                      **self._close_options(cancel_open_instructions, expected_revision))
        previous = self._recover('run.close', inputs, request_id)
        if previous is not None:
            return previous
        return recoverable_write(self.store, 'run.close', self._close_run_presented, request_id,
                                 context=self.handoff_context(run_id, effective_at, successor_run_id), **inputs)

    def record_trade(self, *args, **kwargs):
        self.prepare_references()
        return super().record_trade(*args, **kwargs)

    def edit_trade(self, *args, **kwargs):
        self.prepare_references()
        return super().edit_trade(*args, **kwargs)

    def submit_instruction(self, *args, **kwargs):
        self.prepare_references()
        return super().submit_instruction(*args, **kwargs)

    def resolve_trade_fact(self, *args, **kwargs):
        self.prepare_references()
        return super().resolve_trade_fact(*args, **kwargs)

    def record_reconciliation(self, *args, **kwargs):
        self.prepare_references()
        return super().record_reconciliation(*args, **kwargs)

    def reconcile(self, *args, **kwargs):
        self.prepare_references()
        return super().reconcile(*args, **kwargs)

    def _snapshot(self, account_id):
        with self.store.transaction() as tx:
            account = tx.get('account', account_id)
            times = [account['opened_at']] + [e['effective_at'] for e in tx.find('ledger_event', account_id=account_id)]
            require(max(times) <= timestamp(self.data.clock().isoformat()),
                    '账本包含未来生效事实，不能作为当前估值。', 'state_not_current')
            return account

    def valuation(self, account_id=None, run_id=None, refresh=False, offline=False):
        if run_id is not None:
            with self.store.transaction() as tx:
                account_id = tx.get('run', run_id)['account_id']
        for attempt in range(2):
            account = self._snapshot(account_id)
            current = account['current']
            quoted = self.data.quotes([p['symbol'] for p in current['positions']], refresh, offline)
            if self._snapshot(account_id) == account:
                break
        else:
            raise LedgerError('busy', '估值期间账本持续变化，请重试。')
        prices = quoted['prices']
        missing = quoted['missing']
        market, run_values = market_values(current, prices)
        runs = {}
        for key, run in current['runs'].items():
            unpriced = [p['symbol'] for p in run['positions'] if p['symbol'] not in prices]
            runs[key] = {**run, 'priced_market_value': money_text(int(run_values[key])),
                         'total_assets': None if unpriced else format(Decimal(run['cash']) + Decimal(run_values[key])/100, '.2f'),
                         'unpriced_positions': unpriced}
        result = {'account_id': account_id, 'cash': current['cash'], 'unallocated_cash': current['unallocated_cash'],
                  'priced_market_value': money_text(market), 'total_assets': None if missing else format(Decimal(current['cash']) + Decimal(market)/100, '.2f'),
                  'availability': 'partial' if missing and prices else 'unavailable' if missing else 'complete',
                  'freshness': 'unknown' if missing or any(p['freshness']=='unknown' for p in prices.values()) else 'stale' if any(p['freshness']=='stale' for p in prices.values()) else 'current',
                  'prices': prices, 'unpriced_positions': missing, 'runs': runs}
        return {**result, 'run_id': run_id, 'current': runs[str(run_id)]} if run_id is not None else result

    def runs(self, run_id=None):
        result = super().runs(run_id)
        if run_id is None:
            return result
        with self.store.transaction() as tx:
            opening = tx.find('opening_position', run_id=run_id)
            incoming = [e for e in tx.find('ledger_event', account_id=result['account_id'])
                        if e['kind'] == 'close' and e['details'].get('successor_run_id') == run_id]
        return {**result, 'opening_valuations': [
            {'symbol': p['symbol'], 'price': p['valuation_price'], 'source': p['valuation_meta']} for p in opening],
            'incoming_valuations': [e['details']['valuations'] for e in incoming]}

    def complete_valuation(self, run_id):
        plan = self.boundary_plan(run_id)
        with self.store.transaction(write=True) as tx:
            self._complete_boundaries(tx, plan)
        return self.runs(run_id)

    def pending_valuations(self):
        # A handoff appears on both sides. Its successor owns the retry, even after closing.
        return [int(key) for account in self.accounts()
                for key, run in account['current']['runs'].items() if run['opening_unpriced']]

    def boundary_plan(self, run_id, *, incoming_only=False):
        """Read missing boundary marks and price them before any write transaction."""
        with self.store.transaction() as tx:
            run = tx.get('run', run_id)
            account = tx.get('account', run['account_id'])
            opening = tx.find('opening_position', run_id=run_id)
            boundaries = [e for e in tx.find('ledger_event', account_id=account['id']) if e['kind'] == 'close' and
                          (e['details'].get('successor_run_id') == run_id or (not incoming_only and e['run_id'] == run_id))]
        requests = [(run['started_at'], [p['symbol'] for p in opening if p['valuation_price'] is None])]
        for event in boundaries:
            positions = account['current']['runs'][str(event['run_id'])]['closing']['positions']
            event['missing_symbols'] = {p['symbol'] for p in positions if p['valuation'] is None}
            requests.append((event['effective_at'], event['missing_symbols']))
        grouped = {}
        for at, symbols in requests:
            if at and symbols:
                grouped.setdefault(at, set()).update(symbols)
        prices = {at: self.boundary_quote(at, symbols)['prices'] for at, symbols in grouped.items()}
        return dict(run=run, account=account, opening=opening, boundaries=boundaries, prices=prices)

    def _complete_boundaries(self, tx, plan):
        run, account, opening, boundaries, prices = (plan[k] for k in ('run', 'account', 'opening', 'boundaries', 'prices'))
        require(tx.get('account', account['id'])['ledger_revision'] == account['ledger_revision'],
                'ledger changed during boundary pricing; retry', 'busy')
        changed = False
        for row in opening:
            price = prices.get(run['started_at'], {}).get(row['symbol'])
            if row['valuation_price'] is None and price:
                tx.update('opening_position', row['id'], valuation_price=price['price'], valuation_meta=price)
                changed = True
        for event in boundaries:
            details = event['details']
            marks = dict(details['valuations'])
            for symbol, price in prices.get(event['effective_at'], {}).items():
                if symbol in event['missing_symbols']:
                    marks.setdefault(symbol, {**price, 'source': price['provider']})
            if marks != details['valuations']:
                tx.update('ledger_event', event['id'], details={**details, 'valuations': marks})
                changed = True
        if changed:
            self._touch_account(tx, account['id'])
            rebuild(tx, account['id'])
