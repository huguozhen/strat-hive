"""Ledger/data orchestration; all network I/O happens outside ledger transactions."""
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
import json

from strathive.core.liquidation import exit_mark, save_exit
from strathive.core.ledger import Ledger, resolve
from strathive.core.replay import rebuild
from strathive.core.rules import LedgerError, require, timestamp, money_text, SHANGHAI
from strathive.core.requests import recoverable_write
from strathive.market_spi import configured, MarketData

from .assessment import PerformanceStage
from .reports import ReportUseCases
from .valuation import market_values


class Application(ReportUseCases, Ledger):
    performance_stage = PerformanceStage.ARCHIVE

    def __init__(self, store, data=None):
        super().__init__(store)
        self.data: MarketData = data or configured(catalog=store.catalog)

    def instrument(self, security):
        return self.data.instruments(security)

    def prepare_references(self):
        if not getattr(self, 'references_prepared', False):
            self.references = self.data.references()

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
            result = self.data.close_prices(symbols, day)
            prices = {k: {**v, 'valuation_rule': 'boundary_close_v1'} for k, v in result['prices'].items()}
            return {'session_date': day, **result, 'prices': prices}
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
        invalidated = ((result.get("current") or {}).get("closing") or {}).get("invalidated_prices")
        if invalidated:
            warning.update(reason="invalidated_carried_close", invalidated_prices=invalidated,
                           message="记账成功。上次收盘后持仓有变化，交接估值待核，相关收益暂不可用。请核对凭据，勿重复记账。")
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
        require(not allocations, "opening holdings belong to the account's carryover strategy; omit allocations")
        quote = self.opening_quote(as_of, positions)
        return recoverable_write(self.store, 'account.open', self._open_account_presented, request_id,
                                 context={'quote': quote}, **inputs)

    def opening_quote(self, as_of, positions):
        """Fetch boundary prices before the ledger write transaction opens."""
        self.prepare_references()
        symbols = [resolve(lambda **f: [r for r in self.references if all(r.get(k) == v for k,v in f.items())], p['security'])['symbol'] for p in positions]
        return self.boundary_quote(as_of, symbols)

    def handoff_context(self, strategy_id, effective_at, successor_strategy_id):
        """Price a handoff outside the write transaction and pin the ledger revision it saw."""
        self.prepare_references()
        with self.store.transaction() as tx:
            strategy = tx.get('strategy', strategy_id)
            require(strategy["account_id"] is not None, "strategy not started", "ledger_conflict")
            account = tx.get('account', strategy['account_id'])
            holdings = account['current']['strategies'][str(strategy_id)]['positions']
        quote = self.boundary_quote(effective_at, [p['symbol'] for p in holdings] if successor_strategy_id else [])
        return {'quote': quote, 'account_revision': account['ledger_revision']}

    def _close_strategy_presented(self, tx, quote, **inputs):
        result = self._close_strategy(tx, market_prices=quote['prices'], **inputs)
        # Explicit handoff marks can cover symbols missing from the provider.
        return self._with_valuation_warning(result, quote, result['current']['closing']['unpriced'])

    def _open_account_presented(self, tx, quote, **inputs):
        result = self._open_account(tx, market_prices=quote['prices'], **inputs)
        rows = tx.find('opening_position', strategy_id=[r['id'] for r in tx.find('strategy', account_id=result['id'])])
        if not rows:
            return result
        result = {**result, 'carryover_strategy_id': rows[0]['strategy_id'], 'opening_valuations': [
            {'strategy_id': row['strategy_id'], 'symbol': row['symbol'], 'quantity': row['quantity'],
             'unit_cost': row['unit_cost'], 'price': row['valuation_price'], 'source': row['valuation_meta']}
            for row in rows]}
        missing = [row['symbol'] for row in rows if row['valuation_price'] is None]
        return self._with_valuation_warning(result, quote, missing)

    def close_strategy(self, strategy_id, effective_at, successor_strategy_id=None, successor_cash='0', valuations=(), *,
                  request_id=None, cancel_open_instructions=False, expected_revision=None):
        inputs = dict(strategy_id=strategy_id, effective_at=effective_at, successor_strategy_id=successor_strategy_id,
                      successor_cash=successor_cash, valuations=valuations,
                      **self._close_options(cancel_open_instructions, expected_revision))
        previous = self._recover('strategy.close', inputs, request_id)
        if previous is not None:
            return previous
        return recoverable_write(self.store, 'strategy.close', self._close_strategy_presented, request_id,
                                 context=self.handoff_context(strategy_id, effective_at, successor_strategy_id), **inputs)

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

    def valuation(self, account_id=None, strategy_id=None, refresh=False, offline=False):
        if strategy_id is not None:
            with self.store.transaction() as tx:
                account_id = tx.get('strategy', strategy_id)['account_id']
                require(account_id is not None, 'strategy not started', 'ledger_conflict')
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
        market, strategy_values = market_values(current, prices)
        strategies = {}
        for key, strategy in current['strategies'].items():
            unpriced = [p['symbol'] for p in strategy['positions'] if p['symbol'] not in prices]
            strategies[key] = {**strategy, 'priced_market_value': money_text(int(strategy_values[key])),
                         'total_assets': None if unpriced else format(Decimal(strategy['cash']) + Decimal(strategy_values[key])/100, '.2f'),
                         'unpriced_positions': unpriced}
        result = {'account_id': account_id, 'cash': current['cash'], 'unallocated_cash': current['unallocated_cash'],
                  'priced_market_value': money_text(market), 'total_assets': None if missing else format(Decimal(current['cash']) + Decimal(market)/100, '.2f'),
                  'availability': 'partial' if missing and prices else 'unavailable' if missing else 'complete',
                  'freshness': 'unknown' if missing or any(p['freshness']=='unknown' for p in prices.values()) else 'stale' if any(p['freshness']=='stale' for p in prices.values()) else 'current',
                  'prices': prices, 'unpriced_positions': missing, 'strategies': strategies}
        return {**result, 'strategy_id': strategy_id, 'current': strategies[str(strategy_id)]} if strategy_id is not None else result

    def strategies(self, strategy_id=None):
        result = super().strategies(strategy_id)
        if strategy_id is None:
            return result
        with self.store.transaction() as tx:
            opening = tx.find('opening_position', strategy_id=strategy_id)
            incoming = [e for e in tx.find('ledger_event', account_id=result['account_id'])
                        if e['kind'] == 'close' and e['successor_strategy_id'] == strategy_id]
        invalidated = (result["current"] or {}).get("opening_invalidated", [])
        return {**result, 'opening_valuations': [
            {'symbol': p['symbol'], 'price': p['valuation_price'], 'source': p['valuation_meta']} for p in opening],
            'incoming_valuations': [{s: v for s, v in e["details"]["valuations"].items() if s not in invalidated}
                                    for e in incoming]}

    def liquidation_plan(self, strategy_id):
        return self.capital_plan(strategy_id, funding=False)

    def _flow_prices(self, symbols, at, ticks):
        """Outside the session use only a calendar-confirmed completed close. Never project it intraday."""
        try:
            day = self.data.boundary_date(at)
        except LedgerError:
            instant = datetime.fromisoformat(at).astimezone(SHANGHAI)
            if not "09:15" <= instant.strftime("%H:%M") < "15:00":
                return {}
            return {s: {**p, "valuation_rule": "cash_flow_tick_v1"} for s, p in ticks.items()
                    if s in symbols and p.get("as_of") and p.get("kind", "last") == "last" and
                    p.get("adjustment", "none") == "none" and
                    0 <= (instant - datetime.fromisoformat(timestamp(p["as_of"]))).total_seconds() <= 300}
        close_at = timestamp(day + "T15:00:00")
        if close_at > at:
            return {}
        try:
            prices = self.data.close_prices(sorted(symbols), day)["prices"]
        except LedgerError:
            return {}
        return {s: {**p, "valuation_rule": "cash_flow_close_v1", "close_at": close_at}
                for s, p in prices.items() if s in symbols and p.get("session_date") == day and
                p.get("adjustment") == "none" and p.get("kind", "close") == "close" and
                (not p.get("as_of") or timestamp(p["as_of"]) <= at)}

    def capital_plan(self, strategy_id, *, funding=True):
        with self.store.transaction() as tx:
            strategy = tx.get("strategy", strategy_id)
            require(strategy["account_id"] is not None, "not started", "ledger_conflict")
        account = self._snapshot(strategy["account_id"])
        positions = account["current"]["strategies"][str(strategy_id)]["positions"]
        try:
            quotes = self.data.quotes([p["symbol"] for p in positions])["prices"] if positions else {}
        except LedgerError:
            quotes = {}
        # A provider can observe another tick while the request is in flight.
        at = self.now()
        prices = self._current_prices(quotes, at)
        if funding and positions:
            prices = self._flow_prices({p["symbol"] for p in positions}, at, prices)
        return dict(at=at, prices=prices, ledger_revision=account["ledger_revision"])

    def strategy_cash_flow(self, strategy_id, kind, amount, reason, expected_revision, request_id=None):
        inputs = dict(strategy_id=strategy_id, kind=kind, amount=amount, reason=reason,
                      expected_revision=expected_revision)
        previous = self._recover("strategy.cash_flow", inputs, request_id)
        if previous is not None:
            return previous
        return recoverable_write(self.store, "strategy.cash_flow", self._strategy_cash_flow, request_id,
                                 context=self.capital_plan(strategy_id), **inputs)

    def liquidate_strategy(self, strategy_id, expected_revision, reason, request_id=None):
        inputs = dict(strategy_id=strategy_id, expected_revision=expected_revision, reason=reason)
        previous = self._recover("strategy.liquidate", inputs, request_id)
        if previous is not None:
            return previous
        return recoverable_write(self.store, "strategy.liquidate", self._liquidate, request_id,
                                 context=self.liquidation_plan(strategy_id), **inputs)

    def complete_valuation(self, strategy_id):
        plan = self.boundary_plan(strategy_id)
        with self.store.transaction(write=True) as tx:
            self._complete_boundaries(tx, plan)
        return self.strategies(strategy_id)

    def pending_valuations(self):
        # A handoff appears on both sides. Its successor owns the retry, even after closing.
        pending = set()
        missing_marks = []
        for account in self.accounts():
            for key, strategy in account["current"]["strategies"].items():
                # Re-fetching the same previous close cannot restore a mark invalidated by a later event.
                if set(strategy["opening_unpriced"]).difference(strategy.get("opening_invalidated", [])):
                    pending.add(int(key))
                missing_marks.extend(dict(strategy_id=int(key), effective_at=f["effective_at"], funding=True)
                                     for f in strategy.get("cash_flows", [])
                                     if set(f["missing"]).difference(f.get("invalidated_prices", [])))
        with self.store.transaction() as tx:
            exits = [event for event in tx.find("strategy_state_event", status="liquidating")
                     if exit_mark(tx, event["strategy_id"])["missing"]]
        now = datetime.fromisoformat(self.now())
        for event in exits + missing_marks:
            instant = datetime.fromisoformat(event["effective_at"])
            local = instant.astimezone(SHANGHAI)
            # Allow late cached ticks for 30 minutes. Funding marks outside the
            # session can still recover the last completed close on a later day.
            if (now - instant).total_seconds() <= 1800:
                pending.add(event["strategy_id"])
            elif event.get("funding") or local.hour >= 15:
                try:
                    day = self.data.boundary_date(event["effective_at"])
                    if event.get("funding") or day == local.date().isoformat():
                        pending.add(event["strategy_id"])
                except LedgerError as exc:
                    if exc.code != "invalid_input":
                        pending.add(event["strategy_id"])  # calendar temporarily unavailable
        return sorted(pending)

    def boundary_plan(self, strategy_id, *, incoming_only=False):
        """Read missing boundary marks and price them before any write transaction."""
        with self.store.transaction() as tx:
            strategy = tx.get('strategy', strategy_id)
            require(strategy["account_id"] is not None, "strategy not started", "ledger_conflict")
            account = tx.get('account', strategy['account_id'])
            mark = exit_mark(tx, strategy_id)
            opening = tx.find('opening_position', strategy_id=strategy_id)
            boundaries = [e for e in tx.find('ledger_event', account_id=account['id']) if e['kind'] == 'close' and
                          (e['successor_strategy_id'] == strategy_id or (not incoming_only and e['strategy_id'] == strategy_id))]
        requests = [(strategy['started_at'], [p['symbol'] for p in opening if p['valuation_price'] is None])]
        for event in boundaries:
            positions = account['current']['strategies'][str(event['strategy_id'])]['closing']['positions']
            event['missing_symbols'] = {p['symbol'] for p in positions if p['valuation'] is None
                                        and p['symbol'] not in event['details']['valuations']}
            requests.append((event['effective_at'], event['missing_symbols']))
        grouped = {}
        for at, symbols in requests:
            if at and symbols:
                grouped.setdefault(at, set()).update(symbols)
        prices = {at: self.boundary_quote(at, symbols)['prices'] for at, symbols in grouped.items()}
        flows = account["current"]["strategies"][str(strategy_id)].get("cash_flows", [])
        flow_prices = {}
        for flow in flows:
            missing = sorted(set(flow["missing"]).difference(flow.get("invalidated_prices", [])))
            if missing:
                flow_prices[flow["event_id"]] = self._recover_mark(dict(flow, missing=missing))
        exit_prices = self._recover_mark(mark) if mark and mark["missing"] else {}
        return dict(strategy=strategy, account=account, opening=opening, boundaries=boundaries, prices=prices,
                    exit_mark=mark, exit_prices=exit_prices, flow_prices=flow_prices)

    def _recover_mark(self, mark):
        # Never substitute yesterday's close for an intraday valuation.
        at = mark["effective_at"]
        instant = datetime.fromisoformat(at).astimezone(SHANGHAI)
        try:
            prices = self.data.recent_prices(mark["missing"], at)["prices"]
        except LedgerError:
            prices = {}
        if mark.get("kind") in {"allocate", "release"}:
            return self._flow_prices(set(mark["missing"]), at, prices)
        try:
            missing = set(mark["missing"]) - prices.keys()
            if missing and instant.hour >= 15 and self.data.boundary_date(at) == instant.date().isoformat():
                prices.update(self._prices_for(sorted(missing), at, live=False, offline=False))
        except LedgerError:
            pass
        return prices

    def _complete_boundaries(self, tx, plan):
        strategy, account, opening, boundaries, prices = (plan[k] for k in ('strategy', 'account', 'opening', 'boundaries', 'prices'))
        require(tx.get('account', account['id'])['ledger_revision'] == account['ledger_revision'],
                'ledger changed during boundary pricing; retry', 'busy')
        if plan["exit_prices"]:
            mark = plan["exit_mark"]
            if exit_mark(tx, strategy["id"])["revision"] == mark["revision"]:
                save_exit(tx, {"id": mark["state_event_id"]}, mark, {**plan["exit_prices"], **mark["prices"]},
                          self.actor, self.now(), account["ledger_revision"])
        changed = False
        for event_id, updates in plan["flow_prices"].items():
            if updates:
                details = tx.get("ledger_event", event_id)["details"]
                updates = self._verified_flow_prices(tx, account["id"], strategy["id"], updates)
                updates = {symbol: price for symbol, price in updates.items() if symbol not in details["prices"]}
                if updates:
                    details["prices"].update(updates)
                    tx.update("ledger_event", event_id, details=details)
                    changed = True
        for row in opening:
            price = prices.get(strategy['started_at'], {}).get(row['symbol'])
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
