"""策略运行账本的应用用例，持久化由存储适配器提供。"""

from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal, localcontext

from .adjustments import Adjustments, issue_history
from .requests import recoverable_write
from . import events
from .instructions import OPEN, InstructionUseCases, trade_identity
from .trade_facts import TradeFactUseCases
from .monitoring import MonitoringUseCases
from .replay import rebuild
from .liquidation import Liquidation, exit_mark
from .rules import (
    COST_BASIS, SHANGHAI, LedgerError, commission_rate, decimal, fee_rules, fees_for, money,
    money_text, quantity, require, timestamp, to_cents,
)

from .strategies import (StrategyUseCases, check_revision,
                         state_at, utc_now, version_at, version_events)

TRANSITIONS = {"active": {"paused"}, "paused": {"active"}}


def name(value, label="name"):
    require(isinstance(value, str) and bool(value.strip()), f"{label} is required")
    return value.strip()


def commission(value):
    rate = decimal(value, "commission rate")
    require(rate <= Decimal("0.003"), "commission rate must be at most 0.003")
    return str(rate)


def resolve(find, value):
    value = name(value, "security")
    candidates = find(symbol=value.upper())
    if not candidates:
        field = "code" if value.isascii() and value.isdigit() else "name"
        candidates = find(**{field: value})
        if field == "name":
            by_symbol = {row["symbol"]: row for row in (*candidates, *find(full_name=value))}
            candidates = list(by_symbol.values())
    require(bool(candidates), f"unknown security: {value}", "not_found")
    require(len(candidates) == 1, f"ambiguous security: {value}; use SH.###### or SZ.######")
    return candidates[0]


class Ledger(Adjustments, Liquidation, StrategyUseCases, InstructionUseCases, TradeFactUseCases, MonitoringUseCases):
    """统一的账本业务入口，CLI 和其他客户端共用这里的校验与事务。"""

    def __init__(self, store):
        self.store = store
        self.references = []
        self.clock = utc_now
        self.actor = "user"

    def now(self):
        return timestamp(self.clock().isoformat())

    def instrument(self, security):
        return resolve(lambda **filters: [r for r in self.references if all(r.get(k) == v for k, v in filters.items())], security)

    def _instrument(self, tx, security, *, capture=False):
        """账本优先使用已入账的证券身份，首次入账时保存独立快照。"""
        def find(**filters):
            local = tx.find("instrument", **filters)
            if local and "symbol" in filters:
                return local
            by_symbol = {row["symbol"]: row for row in [r for r in self.references if all(r.get(k) == v for k, v in filters.items())]}
            by_symbol.update((row["symbol"], row) for row in local)
            return list(by_symbol.values())

        instrument = resolve(find, security)
        if not capture:
            return instrument
        existing = tx.find("instrument", symbol=instrument["symbol"])
        if existing:
            return existing[0]
        return tx.add("instrument", **{key: instrument[key] for key in
                      ("symbol", "code", "market", "kind", "name", "full_name")})

    def open_account(self, title, cash, rate=None, as_of=None, positions=(), allocations=(), *,
                     stock_rate=None, etf_rate=None, opening_cash=None, request_id=None):
        """在同一事务创建账户和承接存量持仓的运行。"""
        inputs = dict(title=title, cash=cash, rate=rate, as_of=as_of, positions=positions, allocations=allocations)
        # 保持旧调用的请求指纹，使升级前的建账请求仍可恢复。
        if stock_rate is not None:
            inputs["stock_rate"] = stock_rate
        if etf_rate is not None:
            inputs["etf_rate"] = etf_rate
        if opening_cash is not None:
            inputs["opening_cash"] = opening_cash
        return recoverable_write(self.store, "account.open", self._open_account, request_id, **inputs)

    def _open_account(self, tx, title, cash, rate, as_of, positions, allocations, stock_rate=None, etf_rate=None, opening_cash=None, market_prices=None):
        stock_rate = stock_rate if stock_rate is not None else rate
        etf_rate = etf_rate if etf_rate is not None else rate
        require(stock_rate is not None, "stock commission rate is required")
        if etf_rate is None:
            etf_rate = stock_rate
        stock_rate, etf_rate = commission(stock_rate), commission(etf_rate)
        opened_at = timestamp(as_of)
        opened_date = datetime.fromisoformat(opened_at).astimezone(SHANGHAI).date()
        initial_cash = money(cash, "cash")
        require(isinstance(positions, (list, tuple)) and isinstance(allocations, (list, tuple)),
                "positions and allocations must be arrays")
        holdings = {}
        for row in positions:
            symbol = self._instrument(tx, row["security"], capture=True)["symbol"]
            require(symbol not in holdings, "duplicate opening security")
            position_date = row.get("position_date")
            if position_date is not None:
                try:
                    parsed = date.fromisoformat(position_date)
                except (TypeError, ValueError) as exc:
                    raise LedgerError("invalid_input", "position_date must be an ISO date") from exc
                require(parsed <= opened_date, "position date is after account opening")
                position_date = parsed.isoformat()
            holdings[symbol] = (quantity(row["quantity"]), str(decimal(row["unit_cost"], "unit cost")), position_date)
        require(not allocations, "opening holdings belong to the account's carryover strategy; omit allocations")
        assigned_cash = money(opening_cash if opening_cash is not None else "0", "opening strategy cash")
        require(assigned_cash <= initial_cash and (holdings or not assigned_cash), "invalid carryover cash")
        account = tx.add("account", name=name(title), commission_rate=stock_rate, etf_commission_rate=etf_rate,
                         opened_at=opened_at, initial_cash=initial_cash, current={}, ledger_revision=0)
        if holdings:
            now = self.now()
            strategy = tx.add("strategy", account_id=account["id"], name=f"{account['name']} · 存量承接",
                              status="active", started_at=opened_at, revision=1, purpose="carryover",
                              definition={}, description="", created_at=now, updated_at=now)
            self._event(tx, account["id"], "start", opened_at, assigned_cash, strategy["id"])
            self._state(tx, strategy["id"], "active", opened_at, now, "account opening")
            for symbol, (count, unit_cost, position_date) in holdings.items():
                mark = (market_prices or {}).get(symbol)
                tx.add("opening_position", strategy_id=strategy["id"], symbol=symbol, quantity=count,
                       position_date=position_date, unit_cost=unit_cost, valuation_meta=mark,
                       valuation_price=mark["price"] if mark else None)
        return rebuild(tx, account["id"])

    def accounts(self, account_id=None):
        with self.store.transaction() as tx:
            return tx.get("account", account_id) if account_id is not None else tx.find("account")

    def edit_account(self, account_id, title=None, rate=None, *, stock_rate=None, etf_rate=None):
        changes = {}
        if title is not None:
            changes["name"] = name(title)
        if rate is not None:
            changes["commission_rate"] = commission(rate)
            changes["etf_commission_rate"] = commission(rate)
        if stock_rate is not None:
            changes["commission_rate"] = commission(stock_rate)
        if etf_rate is not None:
            changes["etf_commission_rate"] = commission(etf_rate)
        with self.store.transaction(write=True) as tx:
            return tx.update("account", account_id, **changes)

    @staticmethod
    def _state(tx, strategy_id, status, at, now, reason=""):
        return tx.add("strategy_state_event", strategy_id=strategy_id, status=status, effective_at=at,
                      recorded_at=now, reason=reason, source="user")

    @staticmethod
    def _touch_account(tx, account_id):
        account = tx.get("account", account_id)
        tx.update("account", account_id, ledger_revision=account["ledger_revision"] + 1)

    def strategies(self, strategy_id=None):
        with self.store.transaction() as tx:
            if strategy_id is None:
                return [{**strategy, "version": version_at(tx, strategy)} for strategy in tx.find("strategy")]
            strategy = tx.get("strategy", strategy_id)
            account = tx.get("account", strategy["account_id"]) if strategy["account_id"] else None
            version = version_at(tx, strategy)
            return {**strategy, "version": version, "basis": "versioned" if version else "unversioned",
                    "version_timeline": self._strategy_version_timeline(tx, strategy),
                    "exit": exit_mark(tx, strategy_id),
                    "state_history": tx.find("strategy_state_event", strategy_id=strategy_id),
                    "monitoring": self._assess(tx, strategy, self.now()),
                    "current": account["current"]["strategies"].get(str(strategy_id)) if account else None,
                    "origin": next(iter(tx.find("strategy_origin", strategy_id=strategy_id)), None),
                    "trades": self._trade_list(tx, strategy_id=strategy_id)}

    def transition(self, strategy_id, status, *, reason="", expected_revision=None, request_id=None):
        return recoverable_write(self.store, "strategy.status", self._transition, request_id, strategy_id=strategy_id,
                                 status=status, reason=reason, expected_revision=expected_revision)

    def _transition(self, tx, strategy_id, status, reason, expected_revision):
        strategy = tx.get("strategy", strategy_id)
        check_revision(strategy, expected_revision)
        require(status in TRANSITIONS.get(strategy["status"], ()), "invalid strategy status transition", "ledger_conflict")
        now = self.now()
        require(strategy["started_at"] <= now, "strategy has not started at the current time", "ledger_conflict")
        self._state(tx, strategy_id, status, now, now, reason)
        updated = tx.update("strategy", strategy_id, status=status, revision=strategy["revision"] + 1)
        self._instruction_strategy_state(tx, updated, status, now)
        return updated

    def start_strategy(self, strategy_id, account_id, cash, effective_at, *, request_id=None, expected_revision=None):
        return recoverable_write(self.store, "strategy.start", self._start_strategy, request_id, strategy_id=strategy_id, account_id=account_id, cash=cash,
                                 effective_at=effective_at, expected_revision=expected_revision)

    def _start_strategy(self, tx, strategy_id, account_id, cash, effective_at, expected_revision):
        strategy = tx.get("strategy", strategy_id)
        check_revision(strategy, expected_revision)
        require(strategy["status"] == "draft", "only draft strategies can start", "ledger_conflict")
        account = tx.get("account", account_id)
        at = self._after_open(account, effective_at)
        require(at <= self.now(), "future start")
        strategy = tx.update("strategy", strategy_id, account_id=account["id"], status="active", started_at=at, revision=strategy["revision"] + 1)
        now = self.now()
        self._event(tx, account["id"], "start", at, money(cash, "starting cash"), strategy_id)
        self._state(tx, strategy_id, "active", at, now)
        self._touch_account(tx, account["id"])
        current = rebuild(tx, account["id"])["current"]["strategies"][str(strategy_id)]
        return {**strategy, "current": current, "version": version_at(tx, strategy)}

    def close_strategy(self, strategy_id, effective_at, successor_strategy_id=None, successor_cash="0", valuations=(),
                  *, request_id=None, cancel_open_instructions=False, expected_revision=None):
        """原运行归零、现金归还和新运行承接在同一个事务内完成。"""
        options = self._close_options(cancel_open_instructions, expected_revision)
        return recoverable_write(self.store, "strategy.close", self._close_strategy, request_id, strategy_id=strategy_id, effective_at=effective_at,
                                 successor_strategy_id=successor_strategy_id, successor_cash=successor_cash,
                                 valuations=valuations, **options)

    @staticmethod
    def _close_options(cancel_open_instructions, expected_revision):
        options = {}
        if cancel_open_instructions:
            options["cancel_open_instructions"] = True
        if expected_revision is not None:
            options["expected_revision"] = expected_revision
        return options

    def _close_strategy(self, tx, strategy_id, effective_at, successor_strategy_id, successor_cash, valuations, market_prices=None,
                   cancel_open_instructions=False, expected_revision=None, account_revision=None, successor_revision=None):
        strategy = tx.get("strategy", strategy_id)
        check_revision(strategy, expected_revision)
        require(strategy["status"] in {"active", "paused", "liquidating"}, "only started strategies can close", "ledger_conflict")
        account = tx.get("account", strategy["account_id"])
        at = self._after_open(account, effective_at)
        require(at >= strategy["started_at"], "close is before strategy start")
        require(at <= self.now(), "future close")
        require(all(row["effective_at"] <= at for row in tx.find("strategy_state_event", strategy_id=strategy_id)),
                "close precedes state change", "ledger_conflict")
        if strategy["status"] == "liquidating":
            require(successor_strategy_id is None, "cannot hand off during liquidation", "ledger_conflict")
            require(not tx.find("trade_fact", account_id=account["id"], resolved_trade_id=None,
                                candidate_strategy_id=None), "unresolved account fills", "ledger_conflict")
        existing = tx.find("ledger_event", strategy_id=strategy_id)
        require(all(event["effective_at"] <= at for event in existing),
                "close is before a recorded strategy event", "ledger_conflict")
        if account_revision is not None:
            require(account["ledger_revision"] == account_revision, "ledger changed during handoff pricing; retry", "busy")
        cancelled = self._close_instructions(tx, strategy, at, cancel_open_instructions)
        cash = money(successor_cash, "successor cash")
        require(isinstance(valuations, (list, tuple)), "valuations must be an array")
        marks = {symbol: {**p, "source": p["provider"]} for symbol, p in (market_prices or {}).items()}
        supplied = set()
        for row in valuations:
            symbol = self._instrument(tx, row["security"])["symbol"]
            require(symbol not in supplied, f"duplicate valuation: {symbol}")
            supplied.add(symbol)
            marks[symbol] = {"price": str(decimal(row["price"], "valuation price", positive=True)),
                             "source": name(row["source"], "valuation source")}
        if successor_strategy_id is not None:
            successor = tx.get("strategy", successor_strategy_id)
            check_revision(successor, successor_revision)
            require(successor["status"] == "draft",
                    "successor must be a draft strategy in the same account", "ledger_conflict")
            successor = tx.update("strategy", successor_strategy_id, account_id=account["id"], status="active", started_at=at,
                                  revision=successor["revision"] + 1)
            self._state(tx, successor_strategy_id, "active", at, self.now(), "handoff")
        else:
            require(not cash and not marks, "successor cash and valuations require a successor")
        event = self._event(tx, account["id"], "close", at, cash, strategy_id,
                            {"valuations": marks}, successor_strategy_id=successor_strategy_id)
        changes = [event for event in version_events(tx, strategy_id) if event["source"] in {"update", "restore"}]
        require(not changes or changes[-1]["effective_at"] <= at, "close precedes a version change", "ledger_conflict")
        strategy = tx.update("strategy", strategy_id, status="closed", closed_at=at, revision=strategy["revision"] + 1)
        self._state(tx, strategy_id, "closed", at, self.now())
        self._touch_account(tx, account["id"])
        projections = rebuild(tx, account["id"])["current"]["strategies"]
        current = projections[str(strategy_id)]
        transferred = {row["symbol"] for row in current["closing"]["positions"]}
        require(marks.keys() <= transferred, "valuations must refer to transferred holdings")
        return {**strategy, "event_id": event["id"], "current": current,
                "successor_strategy_id": successor_strategy_id,
                "successor": projections.get(str(successor_strategy_id)), "cancelled_instruction_ids": cancelled}

    def _event(self, tx, account_id, kind, at, amount=0, strategy_id=None, details=None, successor_strategy_id=None):
        details = {"recorded_at": self.now(), "actor": self.actor, **(details or {})}
        return tx.add("ledger_event", account_id=account_id, strategy_id=strategy_id,
                      kind=kind, amount=amount, effective_at=at, details=details, successor_strategy_id=successor_strategy_id)

    def move(self, account_id, kind, amount, effective_at):
        require(kind in {"deposit", "withdraw"}, "unknown cash operation")
        amount = money(amount, "cash amount", positive=True)
        with self.store.transaction(write=True) as tx:
            account = tx.get("account", account_id)
            event = self._event(tx, account_id, kind, self._after_open(account, effective_at), amount)
            self._touch_account(tx, account_id)
            rebuild(tx, account_id)
            return {**event, "amount": money_text(amount)}

    def _verified_flow_prices(self, tx, account_id, strategy_id, prices):
        if not any(p.get("valuation_rule") == "cash_flow_close_v1" for p in prices.values()):
            return prices
        # Unposted events can invalidate a carried mark. A valid receipt will
        # be checked a second time by ordered replay at the actual flow event.
        blocked = {r["symbol"] for r in issue_history(tx, account_id, self.now(), strategy_id)
                   if not r["is_lead"] and not r["resolution"]}
        if any(f["candidate_strategy_id"] in (None, strategy_id)
               for f in tx.find("trade_fact", account_id=account_id, resolved_trade_id=None)):
            blocked.add(None)
        return {s: p for s, p in prices.items() if None not in blocked and s not in blocked}

    def _strategy_cash_flow(self, tx, strategy_id, kind, amount, reason, expected_revision,
                            *, at, prices, ledger_revision):
        strategy = tx.get("strategy", strategy_id)
        check_revision(strategy, expected_revision)
        require(strategy["status"] in {"active", "paused"} and strategy["started_at"] <= at,
                "only active or paused strategies can adjust cash", "ledger_conflict")
        require(kind in {"allocate", "release"}, "unknown strategy cash operation")
        amount = money(amount, "cash amount", positive=True)
        reason = name(reason, "funding reason")
        account = tx.get("account", strategy["account_id"])
        require(account["ledger_revision"] == ledger_revision, "ledger changed during pricing", "busy")
        require(all(e["effective_at"] <= at for e in tx.find("ledger_event", account_id=account["id"])),
                "cannot adjust cash with future ledger events", "ledger_conflict")
        if kind == "release":
            for order in tx.find("instruction", strategy_id=strategy_id, side="buy", status=sorted(OPEN | {"suspended"})):
                view = self._instruction_view(tx, order, at)
                require(view["status"] == "expired" or not view["remaining_quantity"],
                        f"check outstanding buy instruction {order['id']} before releasing cash", "ledger_conflict")
            pending = tx.find("trade_fact", account_id=account["id"], resolved_trade_id=None)
            require(not any(f["candidate_strategy_id"] in (None, strategy_id) for f in pending),
                    "resolve outstanding fills before releasing cash", "ledger_conflict")
        prices = self._verified_flow_prices(tx, account["id"], strategy_id, prices)
        details = dict(prices=prices, recorded_at=self.now(), actor=self.actor, reason=reason)
        event = self._event(tx, account["id"], kind, at, amount, strategy_id, details)
        updated = tx.update("strategy", strategy_id, revision=strategy["revision"] + 1)
        self._touch_account(tx, account["id"])
        current = rebuild(tx, account["id"])["current"]
        assets = current["strategies"][str(strategy_id)]
        flow = next(f for f in assets["cash_flows"] if f["event_id"] == event["id"])
        events.emit(tx, "strategy.cash_flow", strategy_id=strategy_id, at=at, source=self.actor,
                    data={k: flow[k] for k in ("event_id", "kind", "amount", "cash_after", "reason")})
        return dict(strategy_id=strategy_id, revision=updated["revision"], flow=flow,
                    cash=assets["cash"], unallocated_cash=current["unallocated_cash"])

    def strategy_fees(self, strategy_id, *, security=None, side=None, count=None, price=None, effective_at=None):
        order = (security, side, count, price)
        require(all(x is None for x in order) or all(x is not None for x in order),
                "provide security, side, quantity and price together")
        at = timestamp(effective_at) if effective_at is not None else self.now()
        with self.store.transaction() as tx:
            strategy = tx.get("strategy", strategy_id)
            if strategy["account_id"] is None:
                return {"strategy_id": strategy_id, "status": "unbound"}
            account = tx.get("account", strategy["account_id"])
            result = dict(strategy_id=strategy_id, status="bound", rule_version=1, basis="gross_per_fill",
                          currency="CNY", rounding="half_up_per_fee_to_cent",
                          commission_source="current_account", minimum_and_tax_source="core_estimate",
                          unitemized={"handling_fee": "inclusion_unknown", "regulatory_fee": "inclusion_unknown"},
                          rules=[fee_rules(k, direction, at, commission_rate(account, k))
                                 for k in ("stock", "etf") for direction in ("buy", "sell")])
            if security is not None:
                instrument = self._instrument(tx, security)
                rate = commission_rate(account, instrument["kind"])
                trade = self._trade_details(instrument, side, count, price, at, rate, {})
                estimate = self._present_trade(trade, {"effective_at": at}, instrument)
                gross = money(estimate["gross"], "gross")
                net = (gross if side == "sell" else -gross) - sum(trade["fees"].values())
                result["estimate"] = dict(estimate, cash_delta=money_text(net))
            return result

    def record_trade(self, strategy_id, security, side, count, price, effective_at, overrides=None,
                     reason="", note="", *, request_id=None, instruction_id=None,
                     instruction_revision_id=None, external_source=None, external_trade_id=None,
                     warn_on_duplicate=False):
        """记录真实成交并在同一事务重算受影响的运行。"""
        optional = {k: v for k, v in dict(instruction_id=instruction_id, instruction_revision_id=instruction_revision_id,
                                        external_source=external_source, external_trade_id=external_trade_id).items()
                    if v is not None}
        if warn_on_duplicate:
            optional["warn_on_duplicate"] = True
        return recoverable_write(self.store, "trade.add", self._record_trade, request_id, strategy_id=strategy_id, security=security,
                                 side=side, count=count, price=price, effective_at=effective_at,
                                 overrides=overrides, reason=reason, note=note, **optional)

    def _record_trade(self, tx, strategy_id, security, side, count, price, effective_at, overrides, reason, note,
                      instruction_id=None, instruction_revision_id=None, external_source=None, external_trade_id=None,
                      warn_on_duplicate=False):
        strategy = tx.get("strategy", strategy_id)
        require(strategy["account_id"] is not None, "before strategy start", "ledger_conflict")
        account = tx.get("account", strategy["account_id"])
        effective_at = self._trade_time(account, strategy, effective_at)
        instrument = self._instrument(tx, security, capture=True)
        rate = commission_rate(account, instrument["kind"])
        details = self._trade_details(instrument, side, count, price, effective_at,
                                      rate, overrides or {})
        link = self._instruction_link(tx, strategy, details, effective_at, instruction_id, instruction_revision_id)
        require(isinstance(reason, str), "reason must be text")
        previous = trade_identity(tx, strategy, external_source, external_trade_id)
        if previous is not None:
            event = tx.get("ledger_event", previous["id"])
            require(previous["strategy_id"] == strategy_id and event["effective_at"] == effective_at and
                    all(previous[key] == details[key] for key in ("symbol", "side", "quantity", "overrides")) and
                    Decimal(previous["price"]) == Decimal(details["price"]) and
                    (link is None or link == previous["instruction_revision_id"]),
                    "external trade ID has different content", "request_conflict")
            return self._trade_result(tx, previous, event, instrument)
        if warn_on_duplicate:
            # Compare normalized facts inside the same transaction as the insert.
            events = tx.find("ledger_event", kind="trade", strategy_id=strategy_id, effective_at=effective_at)
            matches = []
            for row in events:
                trade = tx.get("trade", row["id"])
                if (external_trade_id and trade.get("external_trade_id") and
                        external_source == trade["external_source"]):
                    # Identical broker IDs were already handled by trade_identity above.
                    continue
                if (all(trade[k] == details[k] for k in ("symbol", "side", "quantity")) and
                        Decimal(trade["price"]) == Decimal(details["price"])):
                    matches.append(trade["id"])
            if matches:
                return dict(status="warning", warning="possible_duplicate", recorded=False,
                            trade_ids=matches, effective_at=effective_at, strategy_id=strategy_id,
                            symbol=details["symbol"], side=side, quantity=count, price=details["price"])
        event = self._event(tx, account["id"], "trade", effective_at, strategy_id=strategy_id)
        trade = tx.add("trade", id=event["id"], strategy_id=strategy_id, reason=reason, note=note, instruction_revision_id=link,
                       external_source=external_source, external_trade_id=external_trade_id, **details)
        self._touch_account(tx, account["id"])
        rebuild(tx, account["id"])
        now = self.now()
        self._touch_instruction_progress(tx, link, now, trade["id"])
        self._after_fill_change(tx, account["id"], trade["strategy_id"])
        return self._trade_result(tx, trade, event, instrument)

    def _trade_result(self, tx, trade, event, instrument):
        result = self._present_trade(trade, event, instrument, tx)
        if result.get("instruction_id") is not None:
            instruction = tx.get("instruction", result["instruction_id"])
            as_of = max(self.now(), event["effective_at"])
            evidence = self._instruction_view(tx, instruction, as_of)["fills"]
            result["instruction_deviations"] = next((f["deviations"] for f in evidence if f["trade_id"] == trade["id"]), [])
        if trade["side"] == "buy" and state_at(tx, tx.get("strategy", trade["strategy_id"]), event["effective_at"]) == "liquidating":
            result["warning"] = "清仓期间实际增仓，已入账，请核对委托和待退出数量。"
        if result.get("instruction_id") is None:
            from .advisory import open_orders
            orders = tx.find("instruction", strategy_id=trade["strategy_id"], symbol=trade["symbol"],
                             side=trade["side"])
            matches = [o["id"] for o in open_orders(self, tx, orders, self.now())]
            if matches:
                result["unlinked_instruction_ids"] = matches
                refs = "、".join(f"#{i}" for i in matches)
                result["warning"] = (result.get("warning", "") +
                    f"同策略同方向有未结指令或在途委托 {refs}。本笔已入账，未冲减指令。请先核对关联、余量和券商挂单，避免重复执行。")
        return result

    def edit_trade(self, trade_id, changes, *, correction_reason="", request_id=None):
        return recoverable_write(self.store, "trade.edit", self._edit_trade, request_id,
                                 trade_id=trade_id, changes=changes, correction_reason=correction_reason)

    def _edit_trade(self, tx, trade_id, changes, correction_reason):
        trade = tx.get("trade", trade_id)
        previous = trade
        previous_symbol = trade["symbol"]
        event = tx.get("ledger_event", trade_id)
        old_at = event["effective_at"]
        account = tx.get("account", event["account_id"])
        strategy = tx.get("strategy", trade["strategy_id"])
        effective_at = self._trade_time(account, strategy, changes.get("effective_at", event["effective_at"]),
                                        existing_at=event["effective_at"])
        instrument = self._instrument(tx, changes.get("security", trade["symbol"]), capture=True)
        previous_kind = tx.get("instrument", previous_symbol)["kind"]
        rate = trade["commission_rate"]
        if instrument["kind"] != previous_kind:
            rate = commission_rate(account, instrument["kind"])
        details = {}
        if changes.keys() & {"effective_at", "security", "side", "quantity", "price", "overrides"}:
            overrides = {**trade["overrides"], **changes.get("overrides", {})}
            overrides = {key: value for key, value in overrides.items() if value is not None}
            details = self._trade_details(instrument, changes.get("side", trade["side"]),
                                          changes.get("quantity", trade["quantity"]),
                                          changes.get("price", trade["price"]), effective_at,
                                          rate, overrides)
        current_link = trade["instruction_revision_id"]
        link = changes.get("instruction_revision_id", current_link)
        if "instruction_id" in changes:
            require("instruction_revision_id" not in changes, "choose one instruction reference")
            link = self._instruction_link(tx, strategy, {**trade, **details}, effective_at, changes["instruction_id"])
        elif link is not None and effective_at != old_at and "instruction_revision_id" not in changes:
            ident = tx.get("instruction_revision", link)["instruction_id"]
            link = self._instruction_link(tx, strategy, {**trade, **details}, effective_at, instruction_id=ident)
        elif link is not None:
            self._instruction_link(tx, strategy, {**trade, **details}, effective_at, instruction_revision_id=link)
        if changes.keys() & {"reason", "instruction_id", "instruction_revision_id"}:
            require(isinstance(changes.get("reason", trade["reason"]), str), "reason must be text")
        trade = tx.update("trade", trade_id, **details, instruction_revision_id=link,
                              reason=changes.get("reason", trade["reason"]),
                          note=changes.get("note", trade["note"]))
        event = tx.update("ledger_event", trade_id, effective_at=effective_at)
        if trade["symbol"] != previous_symbol:
            tx.remove_unused_instrument(previous_symbol)
        now = self.now()
        for revision_id in {tx.get("instruction_revision", rid)["instruction_id"]: rid
                            for rid in sorted({current_link, link} - {None})}.values():
            self._touch_instruction_progress(tx, revision_id, now, trade_id, changed=True,
                                             notify=bool(details) or link != current_link)
        self._touch_account(tx, account["id"])  # preserve the legacy review signature
        if details:
            rebuild(tx, account["id"])
            self._after_fill_change(tx, account["id"], trade["strategy_id"])
        tx.add("trade_audit", account_id=account["id"], strategy_id=strategy["id"], trade_id=trade_id,
               action="edit", reason=correction_reason, recorded_at=now,
               previous={**previous, "effective_at": old_at, "event_details": event["details"]},
               result={**trade, "effective_at": effective_at})
        return self._present_trade(trade, event, instrument, tx)

    def delete_trade(self, trade_id, *, reason="", request_id=None):
        return recoverable_write(self.store, "trade.void", self._void_trade, request_id,
                                 trade_id=trade_id, reason=reason)

    def _void_trade(self, tx, trade_id, reason):
        trade = tx.get("trade", trade_id)
        event = tx.get("ledger_event", trade_id)
        for fact in tx.find("trade_fact", resolved_trade_id=trade_id):
            tx.update("trade_fact", fact["id"], resolved_trade_id=None)
            tx.add("trade_fact_link", account_id=fact["account_id"], fact_id=fact["id"],
                   trade_id=None, recorded_at=self.now())
        tx.remove("trade", trade_id)
        tx.remove("ledger_event", trade_id)
        tx.remove_unused_instrument(trade["symbol"])
        now = self.now()
        self._touch_instruction_progress(tx, trade["instruction_revision_id"], now, trade_id, changed=True)
        self._touch_account(tx, event["account_id"])
        rebuild(tx, event["account_id"])
        self._after_fill_change(tx, event["account_id"], trade["strategy_id"])
        tx.add("trade_audit", account_id=event["account_id"], strategy_id=trade["strategy_id"], trade_id=trade_id,
               action="void", reason=reason, recorded_at=now,
               previous={**trade, "effective_at": event["effective_at"], "event_details": event["details"]})
        return {"id": trade_id, "deleted": True}

    def trade_audit(self, trade_id):
        with self.store.transaction() as tx:
            return tx.find("trade_audit", trade_id=trade_id)

    def trade(self, trade_id):
        with self.store.transaction() as tx:
            trade = tx.get("trade", trade_id)
            return self._present_trade(trade, tx.get("ledger_event", trade_id),
                                       tx.get("instrument", trade["symbol"]), tx)

    def trades(self, strategy_id=None, security=None, start=None, end=None):
        with self.store.transaction() as tx:
            return self._trade_list(tx, strategy_id=strategy_id, security=security, start=start, end=end)

    def reconcile(self, account_id, cash, positions, cost_basis=None):
        with self.store.transaction() as tx:
            current = tx.get("account", account_id)["current"]
            return self._compare_reconciliation(tx, account_id, current, cash, positions, cost_basis)

    def _compare_reconciliation(self, tx, account_id, current, cash, positions, cost_basis, *, normalized=False):
        cash = money(cash, "broker cash")
        require(isinstance(positions, (list, tuple)), "positions must be an array")
        expected = {p["symbol"]: p for p in current["positions"]}
        external = {}
        for row in positions:
            symbol = row["security"] if normalized else self._instrument(tx, row["security"])["symbol"]
            require(symbol not in external, f"duplicate broker position: {symbol}")
            count = quantity(row["quantity"], positive=False)
            unit_cost = row.get("unit_cost")
            external[symbol] = (count, None if unit_cost in (None, "") else decimal(unit_cost, "unit cost"))
        differences = []
        incomparable = []
        if cash != money(current["cash"], "account cash"):
            differences.append({"field": "cash", "ledger": current["cash"], "broker": money_text(cash)})
        strategy_totals = defaultdict(int)
        for strategy in current["strategies"].values():
            for row in strategy["positions"]:
                strategy_totals[row["symbol"]] += row["quantity"]
        for symbol in sorted(expected.keys() | external.keys() | strategy_totals.keys()):
            ledger = expected.get(symbol, {})
            ledger_qty = ledger.get("quantity", 0)
            broker_qty, broker_cost = external.get(symbol, (0, None))
            if ledger_qty != broker_qty:
                differences.append({"field": "quantity", "symbol": symbol, "ledger": ledger_qty,
                                    "broker": broker_qty})
            if ledger_qty != strategy_totals[symbol]:
                differences.append({"field": "strategy_quantity", "symbol": symbol, "ledger": ledger_qty,
                                    "strategies": strategy_totals[symbol]})
            if ledger_qty and broker_qty:
                if cost_basis != COST_BASIS or broker_cost is None:
                    incomparable.append(symbol)
                elif Decimal(ledger["unit_cost"]) != broker_cost:
                    differences.append({"field": "unit_cost", "symbol": symbol, "ledger": ledger["unit_cost"],
                                        "broker": str(broker_cost)})
        strategy_cash = money(current["unallocated_cash"], "unallocated cash") + sum(
            money(strategy["cash"], "strategy cash") for strategy in current["strategies"].values()
        )
        if strategy_cash != money(current["cash"], "account cash"):
            differences.append({"field": "strategy_cash", "ledger": current["cash"],
                                "strategies_and_unallocated": money_text(strategy_cash)})
        return {"account_id": account_id,
                "status": "different" if differences else "partial" if incomparable else "matched",
                "differences": differences, "cost_incomparable": incomparable}

    @classmethod
    def _trade_time(cls, account, strategy, value, *, existing_at=None):
        at = cls._after_open(account, value)
        require(strategy["started_at"] is not None and at >= strategy["started_at"],
                "trade is before strategy start", "ledger_conflict")
        require(strategy["closed_at"] is None or at < strategy["closed_at"] or at == existing_at,
                "trade is at or after strategy close", "ledger_conflict")
        return at

    @staticmethod
    def _after_open(account, effective_at):
        effective_at = timestamp(effective_at)
        require(effective_at > account["opened_at"], "operation must be later than the opening cutoff")
        return effective_at

    @staticmethod
    def _trade_details(instrument, side, count, price, effective_at, rate, overrides):
        require(side in {"buy", "sell"}, "side must be buy or sell")
        count = quantity(count)
        price = decimal(price, "price", positive=True)
        with localcontext() as ctx:
            ctx.prec = 50
            gross = price * count
            to_cents(gross)
            calculated, fees = fees_for(instrument["kind"], side, effective_at, gross, Decimal(rate), overrides)
        return {"symbol": instrument["symbol"], "side": side, "quantity": count, "price": str(price),
                "commission_rate": rate, "calculated": calculated, "fees": fees,
                "overrides": {key: str(value) for key, value in overrides.items()}}

    def _present_trade(self, trade, event, instrument, tx=None):
        with localcontext() as ctx:
            ctx.prec = 50
            gross = to_cents(Decimal(trade["price"]) * trade["quantity"])
        basis = {}
        if tx is not None:
            strategy = tx.get("strategy", trade["strategy_id"])
            at = event["effective_at"]
            version = version_at(tx, strategy, at)
            basis = {"execution_version_id": version["id"] if version else None,
                     "executed_while_paused": state_at(tx, strategy, at) == "paused",
                     "carryover_buy": strategy["purpose"] == "carryover" and trade["side"] == "buy"}
            if trade["instruction_revision_id"] is not None:
                revision = tx.get("instruction_revision", trade["instruction_revision_id"])
                basis["decision_version_id"] = revision["decision_version_id"]
                basis["instruction_id"] = revision["instruction_id"]
        return {**trade, **basis, "effective_at": event["effective_at"], "security_name": instrument["name"],
                "gross": money_text(gross), "total_fees": money_text(sum(trade["fees"].values())),
                **{key: {name: money_text(value) if value is not None else None for name, value in trade[key].items()}
                   for key in ("fees", "calculated")}}

    def _trade_list(self, tx, strategy_id=None, security=None, start=None, end=None):
        where = {}
        if strategy_id is not None:
            tx.get("strategy", strategy_id)
            where["strategy_id"] = strategy_id
        if security is not None:
            try:
                instrument = resolve(lambda **filters: tx.find("instrument", **filters), security)
            except LedgerError as exc:
                if exc.code != "not_found":
                    raise
                instrument = self.instrument(security)
            where["symbol"] = instrument["symbol"]
        start = timestamp(start) if start is not None else ""
        end = timestamp(end) if end is not None else "~"
        require(start <= end, "start must be at or before end")
        trades = tx.find("trade", **where)
        events = {row["id"]: row for row in tx.find("ledger_event", id=[trade["id"] for trade in trades])}
        instruments = {row["symbol"]: row for row in tx.find("instrument",
                       symbol=list({trade["symbol"] for trade in trades}))}
        results = [self._present_trade(trade, events[trade["id"]], instruments[trade["symbol"]], tx) for trade in trades
                   if start <= events[trade["id"]]["effective_at"] <= end]
        return sorted(results, key=lambda trade: (trade["effective_at"], trade["id"]))
