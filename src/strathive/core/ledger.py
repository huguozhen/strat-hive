"""策略运行账本的应用用例，持久化由存储适配器提供。"""

from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal, localcontext

from .requests import recoverable_write
from .instructions import InstructionUseCases, trade_identity
from .trade_facts import TradeFactUseCases
from .monitoring import MonitoringUseCases
from .replay import rebuild
from .rules import (
    COST_BASIS, SHANGHAI, LedgerError, decimal, fees_for, money,
    money_text, quantity, require, timestamp, to_cents,
)

from .strategies import (StrategyUseCases, check_revision, record_start_version, resolve_version,
                         state_at, utc_now, version_at, version_events)

TRANSITIONS = {"active": {"paused"}, "paused": {"active"}}


def name(value, label="name"):
    require(isinstance(value, str) and bool(value.strip()), f"{label} is required")
    return value.strip()


def commission(value):
    rate = decimal(value, "commission rate")
    require(rate <= Decimal("0.003"), "commission rate must be at most 0.003")
    return str(rate)


def require_trade_reason(link, reason):
    """A trade without an instruction carries the trader's own reason: plan and execution were one act."""
    require(isinstance(reason, str), "reason must be text")
    require(link is not None or bool(reason.strip()), "a trade without an instruction needs the reason for it")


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


class Ledger(StrategyUseCases, InstructionUseCases, TradeFactUseCases, MonitoringUseCases):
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
        require(not allocations, "opening holdings belong to the account's carryover run; omit allocations")
        assigned_cash = money(opening_cash if opening_cash is not None else "0", "opening run cash")
        require(assigned_cash <= initial_cash and (holdings or not assigned_cash), "invalid carryover cash")
        account = tx.add("account", name=name(title), commission_rate=stock_rate, etf_commission_rate=etf_rate,
                         opened_at=opened_at, initial_cash=initial_cash, current={}, ledger_revision=0)
        if holdings:
            now = self.now()
            carryover = tx.find("strategy", system_key="opening_holdings")
            strategy = carryover[0] if carryover else tx.add(
                "strategy", name="存量承接", description="承接资金账户期初持仓", definition={}, revision=1,
                created_at=now, updated_at=now, system_key="opening_holdings")
            run = tx.add("run", account_id=account["id"], strategy_id=strategy["id"], name=f"{account['name']} · 存量承接",
                         status="active", started_at=opened_at, opening_cash=assigned_cash, revision=1, purpose="carryover")
            self._state(tx, run["id"], "active", opened_at, now, "account opening")
            for symbol, (count, unit_cost, position_date) in holdings.items():
                mark = (market_prices or {}).get(symbol)
                tx.add("opening_position", run_id=run["id"], symbol=symbol, quantity=count,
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

    def create_run(self, strategy_id, account_id, title, version=None):
        """创建时解析版本；启动或恢复时仍使用同一条版本记录。"""
        with self.store.transaction(write=True) as tx:
            tx.get("account", account_id)
            selected = resolve_version(tx, strategy_id, version)
            strategy = tx.get("strategy", strategy_id)
            require(strategy["system_key"] != "opening_holdings", "carryover runs are created by account opening")
            run = tx.add("run", account_id=account_id, strategy_id=strategy_id,
                         strategy_version_id=selected["id"] if selected else None,
                         name=name(title), status="draft", opening_cash=0, revision=1)
            rebuild(tx, account_id)
            return {**run, "version": selected, "has_unpublished_changes":
                    self._present_strategy(tx, strategy)["has_unpublished_changes"]}

    @staticmethod
    def _state(tx, run_id, status, at, now, reason=""):
        return tx.add("run_state_event", run_id=run_id, status=status, effective_at=at,
                      recorded_at=now, reason=reason, source="user")

    @staticmethod
    def _touch_account(tx, account_id):
        account = tx.get("account", account_id)
        tx.update("account", account_id, ledger_revision=account["ledger_revision"] + 1)

    def runs(self, run_id=None):
        with self.store.transaction() as tx:
            if run_id is None:
                return [{**run, "version": version_at(tx, run)} for run in tx.find("run")]
            run = tx.get("run", run_id)
            account = tx.get("account", run["account_id"])
            version = version_at(tx, run)
            return {**run, "version": version, "basis": "versioned" if version else "unversioned",
                    "version_timeline": self._run_version_timeline(tx, run),
                    "state_history": tx.find("run_state_event", run_id=run_id),
                    "monitoring": self._assess(tx, run, self.now()),
                    "current": account["current"]["runs"].get(str(run_id)),
                    "trades": self._trade_list(tx, run_id=run_id)}

    def transition(self, run_id, status, *, reason="", expected_revision=None, request_id=None):
        return recoverable_write(self.store, "run.status", self._transition, request_id, run_id=run_id,
                                 status=status, reason=reason, expected_revision=expected_revision)

    def _transition(self, tx, run_id, status, reason, expected_revision):
        run = tx.get("run", run_id)
        check_revision(run, expected_revision)
        require(status in TRANSITIONS.get(run["status"], ()), "invalid run status transition", "ledger_conflict")
        now = self.now()
        require(run["started_at"] <= now, "run has not started at the current time", "ledger_conflict")
        self._state(tx, run_id, status, now, now, reason)
        updated = tx.update("run", run_id, status=status, revision=run["revision"] + 1)
        self._instruction_run_state(tx, updated, status, now)
        return updated

    def start_run(self, run_id, cash, effective_at, *, request_id=None, expected_revision=None):
        return recoverable_write(self.store, "run.start", self._start_run, request_id, run_id=run_id, cash=cash,
                                 effective_at=effective_at, expected_revision=expected_revision)

    def _start_run(self, tx, run_id, cash, effective_at, expected_revision):
        run = tx.get("run", run_id)
        check_revision(run, expected_revision)
        require(run["status"] == "draft", "only draft runs can start", "ledger_conflict")
        account = tx.get("account", run["account_id"])
        at = self._after_open(account, effective_at)
        self._event(tx, account["id"], "start", at, money(cash, "starting cash"), run_id)
        run = tx.update("run", run_id, status="active", started_at=at, revision=run["revision"] + 1)
        now = self.now()
        self._state(tx, run_id, "active", at, now)
        record_start_version(tx, run, at, now)
        self._touch_account(tx, account["id"])
        current = rebuild(tx, account["id"])["current"]["runs"][str(run_id)]
        return {**run, "current": current, "version": version_at(tx, run)}

    def close_run(self, run_id, effective_at, successor_run_id=None, successor_cash="0", valuations=(),
                  *, request_id=None, cancel_open_instructions=False, expected_revision=None):
        """原运行归零、现金归还和新运行承接在同一个事务内完成。"""
        options = self._close_options(cancel_open_instructions, expected_revision)
        return recoverable_write(self.store, "run.close", self._close_run, request_id, run_id=run_id, effective_at=effective_at,
                                 successor_run_id=successor_run_id, successor_cash=successor_cash,
                                 valuations=valuations, **options)

    @staticmethod
    def _close_options(cancel_open_instructions, expected_revision):
        options = {}
        if cancel_open_instructions:
            options["cancel_open_instructions"] = True
        if expected_revision is not None:
            options["expected_revision"] = expected_revision
        return options

    def _close_run(self, tx, run_id, effective_at, successor_run_id, successor_cash, valuations, market_prices=None,
                   cancel_open_instructions=False, expected_revision=None, account_revision=None):
        run = tx.get("run", run_id)
        check_revision(run, expected_revision)
        require(run["status"] in {"active", "paused"}, "only started runs can close", "ledger_conflict")
        account = tx.get("account", run["account_id"])
        at = self._after_open(account, effective_at)
        require(at >= run["started_at"], "close is before run start")
        existing = tx.find("ledger_event", run_id=run_id)
        require(all(event["effective_at"] <= at for event in existing),
                "close is before a recorded run event", "ledger_conflict")
        if account_revision is not None:
            require(account["ledger_revision"] == account_revision, "ledger changed during handoff pricing; retry", "busy")
        cancelled = self._close_instructions(tx, run, at, cancel_open_instructions)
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
        if successor_run_id is not None:
            successor = tx.get("run", successor_run_id)
            require(successor["status"] == "draft" and successor["account_id"] == account["id"],
                    "successor must be a draft run in the same account", "ledger_conflict")
            successor = tx.update("run", successor_run_id, status="active", started_at=at,
                                  revision=successor["revision"] + 1)
            self._state(tx, successor_run_id, "active", at, self.now(), "handoff")
            record_start_version(tx, successor, at, self.now())
        else:
            require(not cash and not marks, "successor cash and valuations require a successor")
        event = self._event(tx, account["id"], "close", at, cash, run_id,
                            {"successor_run_id": successor_run_id, "valuations": marks})
        changes = [event for event in version_events(tx, run_id) if event["source"] == "applied"]
        require(not changes or changes[-1]["effective_at"] < at, "close precedes a version change", "ledger_conflict")
        run = tx.update("run", run_id, status="closed", closed_at=at, revision=run["revision"] + 1)
        self._state(tx, run_id, "closed", at, self.now())
        self._touch_account(tx, account["id"])
        projections = rebuild(tx, account["id"])["current"]["runs"]
        current = projections[str(run_id)]
        transferred = {row["symbol"] for row in current["closing"]["positions"]}
        require(marks.keys() <= transferred, "valuations must refer to transferred holdings")
        return {**run, "event_id": event["id"], "current": current,
                "successor_run_id": successor_run_id,
                "successor": projections.get(str(successor_run_id)), "cancelled_instruction_ids": cancelled}

    @staticmethod
    def _event(tx, account_id, kind, at, amount=0, run_id=None, details=None):
        return tx.add("ledger_event", account_id=account_id, run_id=run_id,
                      kind=kind, amount=amount, effective_at=at, details=details or {})

    def move(self, account_id, kind, amount, effective_at):
        require(kind in {"deposit", "withdraw"}, "unknown cash operation")
        amount = money(amount, "cash amount", positive=True)
        with self.store.transaction(write=True) as tx:
            account = tx.get("account", account_id)
            event = self._event(tx, account_id, kind, self._after_open(account, effective_at), amount)
            self._touch_account(tx, account_id)
            rebuild(tx, account_id)
            return {**event, "amount": money_text(amount)}

    def record_trade(self, run_id, security, side, count, price, effective_at, overrides=None,
                     reason="", note="", *, request_id=None, instruction_id=None,
                     instruction_revision_id=None, external_source=None, external_trade_id=None):
        """记录真实成交并在同一事务重算受影响的运行。"""
        optional = {k: v for k, v in dict(instruction_id=instruction_id, instruction_revision_id=instruction_revision_id,
                                        external_source=external_source, external_trade_id=external_trade_id).items()
                    if v is not None}
        return recoverable_write(self.store, "trade.add", self._record_trade, request_id, run_id=run_id, security=security,
                                 side=side, count=count, price=price, effective_at=effective_at,
                                 overrides=overrides, reason=reason, note=note, **optional)

    def _record_trade(self, tx, run_id, security, side, count, price, effective_at, overrides, reason, note,
                      instruction_id=None, instruction_revision_id=None, external_source=None, external_trade_id=None):
        run = tx.get("run", run_id)
        account = tx.get("account", run["account_id"])
        effective_at = self._trade_time(account, run, effective_at)
        instrument = self._instrument(tx, security, capture=True)
        rate = account["etf_commission_rate"] if instrument["kind"] == "etf" else account["commission_rate"]
        details = self._trade_details(instrument, side, count, price, effective_at,
                                      rate, overrides or {})
        link = self._instruction_link(tx, run, details, effective_at, instruction_id, instruction_revision_id)
        require_trade_reason(link, reason)
        previous = trade_identity(tx, run, external_source, external_trade_id)
        if previous is not None:
            event = tx.get("ledger_event", previous["id"])
            require(previous["run_id"] == run_id and event["effective_at"] == effective_at and
                    all(previous[key] == details[key] for key in ("symbol", "side", "quantity", "overrides")) and
                    Decimal(previous["price"]) == Decimal(details["price"]) and
                    (link is None or link == previous["instruction_revision_id"]),
                    "external trade ID has different content", "request_conflict")
            return self._trade_result(tx, previous, event, instrument)
        event = self._event(tx, account["id"], "trade", effective_at, run_id=run_id)
        trade = tx.add("trade", id=event["id"], run_id=run_id, reason=reason, note=note, instruction_revision_id=link,
                       external_source=external_source, external_trade_id=external_trade_id, **details)
        self._touch_account(tx, account["id"])
        rebuild(tx, account["id"])
        now = self.now()
        self._touch_instruction_progress(tx, link, now, trade["id"])
        return self._trade_result(tx, trade, event, instrument)

    def _trade_result(self, tx, trade, event, instrument):
        result = self._present_trade(trade, event, instrument, tx)
        if result.get("instruction_id") is not None:
            instruction = tx.get("instruction", result["instruction_id"])
            as_of = max(self.now(), event["effective_at"])
            evidence = self._instruction_view(tx, instruction, as_of)["fills"]
            result["instruction_deviations"] = next((f["deviations"] for f in evidence if f["trade_id"] == trade["id"]), [])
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
        run = tx.get("run", trade["run_id"])
        effective_at = self._trade_time(account, run, changes.get("effective_at", event["effective_at"]),
                                        existing_at=event["effective_at"])
        instrument = self._instrument(tx, changes.get("security", trade["symbol"]), capture=True)
        previous_kind = tx.get("instrument", previous_symbol)["kind"]
        rate = trade["commission_rate"]
        if instrument["kind"] != previous_kind:
            rate = account["etf_commission_rate"] if instrument["kind"] == "etf" else account["commission_rate"]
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
            link = self._instruction_link(tx, run, {**trade, **details}, effective_at, changes["instruction_id"])
        elif link is not None:
            self._instruction_link(tx, run, {**trade, **details}, effective_at, instruction_revision_id=link)
        if changes.keys() & {"reason", "instruction_id", "instruction_revision_id"}:
            require_trade_reason(link, changes.get("reason", trade["reason"]))
        trade = tx.update("trade", trade_id, **details, instruction_revision_id=link,
                              reason=changes.get("reason", trade["reason"]),
                          note=changes.get("note", trade["note"]))
        event = tx.update("ledger_event", trade_id, effective_at=effective_at)
        if trade["symbol"] != previous_symbol:
            tx.remove_unused_instrument(previous_symbol)
        now = self.now()
        for revision_id in sorted({current_link, link} - {None}):
            self._touch_instruction_progress(tx, revision_id, now, trade_id, changed=True,
                                             notify=bool(details) or link != current_link)
        self._touch_account(tx, account["id"])
        rebuild(tx, account["id"])
        tx.add("trade_audit", account_id=account["id"], run_id=run["id"], trade_id=trade_id,
               action="edit", reason=correction_reason, recorded_at=now,
               previous={**previous, "effective_at": old_at}, result={**trade, "effective_at": effective_at})
        return self._present_trade(trade, event, instrument, tx)

    def delete_trade(self, trade_id, *, reason="", request_id=None):
        return recoverable_write(self.store, "trade.void", self._void_trade, request_id,
                                 trade_id=trade_id, reason=reason)

    def _void_trade(self, tx, trade_id, reason):
        trade = tx.get("trade", trade_id)
        event = tx.get("ledger_event", trade_id)
        for fact in tx.find("trade_fact", resolved_trade_id=trade_id):
            tx.update("trade_fact", fact["id"], resolved_trade_id=None)
        tx.remove("trade", trade_id)
        tx.remove("ledger_event", trade_id)
        tx.remove_unused_instrument(trade["symbol"])
        now = self.now()
        self._touch_instruction_progress(tx, trade["instruction_revision_id"], now, trade_id, changed=True)
        self._touch_account(tx, event["account_id"])
        rebuild(tx, event["account_id"])
        tx.add("trade_audit", account_id=event["account_id"], run_id=trade["run_id"], trade_id=trade_id,
               action="void", reason=reason, recorded_at=now,
               previous={**trade, "effective_at": event["effective_at"]})
        return {"id": trade_id, "deleted": True}

    def trade_audit(self, trade_id):
        with self.store.transaction() as tx:
            return tx.find("trade_audit", trade_id=trade_id)

    def trade(self, trade_id):
        with self.store.transaction() as tx:
            trade = tx.get("trade", trade_id)
            return self._present_trade(trade, tx.get("ledger_event", trade_id),
                                       tx.get("instrument", trade["symbol"]), tx)

    def trades(self, run_id=None, security=None, start=None, end=None):
        with self.store.transaction() as tx:
            return self._trade_list(tx, run_id=run_id, security=security, start=start, end=end)

    def reconcile(self, account_id, cash, positions, cost_basis=None):
        with self.store.transaction() as tx:
            current = tx.get("account", account_id)["current"]
            return self._compare_reconciliation(tx, account_id, current, cash, positions, cost_basis)

    def _compare_reconciliation(self, tx, account_id, current, cash, positions, cost_basis):
        cash = money(cash, "broker cash")
        require(isinstance(positions, (list, tuple)), "positions must be an array")
        expected = {p["symbol"]: p for p in current["positions"]}
        external = {}
        for row in positions:
            symbol = self._instrument(tx, row["security"])["symbol"]
            require(symbol not in external, f"duplicate broker position: {symbol}")
            count = quantity(row["quantity"], positive=False)
            unit_cost = row.get("unit_cost")
            external[symbol] = (count, None if unit_cost in (None, "") else decimal(unit_cost, "unit cost"))
        differences = []
        incomparable = []
        if cash != money(current["cash"], "account cash"):
            differences.append({"field": "cash", "ledger": current["cash"], "broker": money_text(cash)})
        run_totals = defaultdict(int)
        for run in current["runs"].values():
            for row in run["positions"]:
                run_totals[row["symbol"]] += row["quantity"]
        for symbol in sorted(expected.keys() | external.keys() | run_totals.keys()):
            ledger = expected.get(symbol, {})
            ledger_qty = ledger.get("quantity", 0)
            broker_qty, broker_cost = external.get(symbol, (0, None))
            if ledger_qty != broker_qty:
                differences.append({"field": "quantity", "symbol": symbol, "ledger": ledger_qty,
                                    "broker": broker_qty})
            if ledger_qty != run_totals[symbol]:
                differences.append({"field": "run_quantity", "symbol": symbol, "ledger": ledger_qty,
                                    "runs": run_totals[symbol]})
            if ledger_qty and broker_qty:
                if cost_basis != COST_BASIS or broker_cost is None:
                    incomparable.append(symbol)
                elif Decimal(ledger["unit_cost"]) != broker_cost:
                    differences.append({"field": "unit_cost", "symbol": symbol, "ledger": ledger["unit_cost"],
                                        "broker": str(broker_cost)})
        run_cash = money(current["unallocated_cash"], "unallocated cash") + sum(
            money(run["cash"], "run cash") for run in current["runs"].values()
        )
        if run_cash != money(current["cash"], "account cash"):
            differences.append({"field": "run_cash", "ledger": current["cash"],
                                "runs_and_unallocated": money_text(run_cash)})
        return {"account_id": account_id,
                "status": "different" if differences else "partial" if incomparable else "matched",
                "differences": differences, "cost_incomparable": incomparable}

    @classmethod
    def _trade_time(cls, account, run, value, *, existing_at=None):
        at = cls._after_open(account, value)
        require(run["started_at"] is not None and at >= run["started_at"],
                "trade is before run start", "ledger_conflict")
        require(run["closed_at"] is None or at < run["closed_at"] or at == existing_at,
                "trade is at or after run close", "ledger_conflict")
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
            run = tx.get("run", trade["run_id"])
            at = event["effective_at"]
            version = version_at(tx, run, at)
            basis = {"execution_version_id": version["id"] if version else None,
                     "executed_while_paused": state_at(tx, run, at) == "paused",
                     "carryover_buy": run["purpose"] == "carryover" and trade["side"] == "buy"}
            if trade["instruction_revision_id"] is not None:
                revision = tx.get("instruction_revision", trade["instruction_revision_id"])
                basis["decision_version_id"] = revision["decision_version_id"]
                basis["instruction_id"] = revision["instruction_id"]
        return {**trade, **basis, "effective_at": event["effective_at"], "security_name": instrument["name"],
                "gross": money_text(gross), "total_fees": money_text(sum(trade["fees"].values())),
                **{key: {name: money_text(value) if value is not None else None for name, value in trade[key].items()}
                   for key in ("fees", "calculated")}}

    def _trade_list(self, tx, run_id=None, security=None, start=None, end=None):
        where = {}
        if run_id is not None:
            tx.get("run", run_id)
            where["run_id"] = run_id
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
