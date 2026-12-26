"""从不可变的资金边界与成交事实重算账户及运行状态。"""

from collections import deque
from dataclasses import dataclass, field
from decimal import Decimal, localcontext

from .rules import Balance, money_text, position_values, require, to_cents, timestamp


def cycle_id(sid, symbol, origin):
    """Stable position identity from the opening ledger fact, including handoffs."""
    return f"{sid}/{symbol}/{origin}"


@dataclass
class StrategyAssets:
    """运行当前资产与单独计量的期初投入、期末归还。"""

    balance: Balance
    initial_cash: int
    opening_value: Decimal = Decimal(0)
    opening_unpriced: list = field(default_factory=list)
    opening_invalidated: list = field(default_factory=list)
    closing: dict | None = None
    legacy_funding: bool = False
    flows: list = field(default_factory=list)
    # Compact references are sufficient to validate entitlement after a backdated correction.
    cycles: dict = field(default_factory=dict)
    last_change: dict = field(default_factory=dict)

    def usable_mark(self, symbol, mark, at):
        """A close carried over to a handoff or cash flow must still describe this holding."""
        if not mark or mark.get("valuation_rule") not in {"cash_flow_close_v1", "boundary_close_v1"}:
            return mark  # Explicit transfer valuations are supplied for the actual boundary.
        day = mark.get("session_date")
        close_at = timestamp(day + "T15:00:00+08:00") if day else None
        if close_at and self.last_change.get(symbol, "") <= close_at <= at:
            return mark

    def fund(self, event, delta, strategies):
        # Revalue at the event's exact place in replay, including earlier same-timestamp fills.
        details = event["details"]
        positions = self.balance.positions
        # A late fill or corporate action may invalidate a carried close on replay.
        marks = {k: v for k, v in details["prices"].items()
                 if k in positions and self.usable_mark(k, v, event["effective_at"])}
        missing = sorted(positions.keys() - marks.keys())
        invalidated = [s for s in missing if s in details["prices"]]
        value = self.balance.cash
        for symbol, mark in marks.items():
            counts = {sid: assets.balance.positions[symbol].quantity for sid, assets in strategies.items()
                      if symbol in assets.balance.positions}
            value += position_values(mark["price"], counts)[event["strategy_id"]]
        self.balance.change_cash(delta)
        self.flows.append(dict(event_id=event["id"], kind=event["kind"], effective_at=event["effective_at"],
                               recorded_at=details["recorded_at"], actor=details["actor"], reason=details["reason"],
                               amount=money_text(event["amount"]), cash_delta=money_text(delta),
                               cash_after=money_text(self.balance.cash), prices=marks, missing=missing,
                               value_before=None if missing else money_text(value),
                               value_after=None if missing else money_text(value + delta),
                               **({"invalidated_prices": invalidated} if invalidated else {})))

    def add_opening(self, symbol, quantity, basis, mark):
        self.balance.buy(symbol, quantity, basis)
        if mark is None:
            self.opening_unpriced.append(symbol)
        else:
            self.opening_value += Decimal(mark) * quantity

    def snapshot(self, *, include_legacy_flows=False):
        snapshot = self.balance.snapshot()
        # The frozen 0007 asset projection has no legacy cash flow list. Archives
        # use the full ordered list without changing that migration invariant.
        flows = self.flows
        if self.legacy_funding and not include_legacy_flows:
            flows = [f for f in flows if not f["kind"].startswith("legacy_")]
        return {**snapshot, "available_cash": snapshot["cash"], "initial_cash": money_text(self.initial_cash),
                "initial_capital": None if self.opening_unpriced or self.legacy_funding else
                money_text(to_cents(self.opening_value) + self.initial_cash),
                "opening_unpriced": sorted(self.opening_unpriced), "legacy_funding": self.legacy_funding,
                **({"opening_invalidated": self.opening_invalidated} if self.opening_invalidated else {}),
                "closing": self.closing, **({"cash_flows": flows} if flows else {})}


def close(event, strategies, unallocated):
    """交接只改变运行归属，账户级证券数量和成本不参与此次更新。"""
    source = strategies[event["strategy_id"]]
    cash = source.balance.cash
    unallocated.change_cash(cash)
    source.balance.cash = 0
    details = event["details"]
    successor_id = event["successor_strategy_id"]
    positions = []
    missing = []
    invalidated = []
    outgoing_value = Decimal(0)
    if successor_id is None:
        require(not source.balance.positions, "sell or hand off all holdings before closing", "ledger_conflict")
    else:
        target = strategies[successor_id]
        starting_cash = event["amount"]
        unallocated.change_cash(-starting_cash)
        target.balance.change_cash(starting_cash)
        target.initial_cash = starting_cash
        for symbol, position in sorted(source.balance.positions.items()):
            mark = source.usable_mark(symbol, details["valuations"].get(symbol), event["effective_at"])
            if mark is None and symbol in details["valuations"]:
                invalidated.append(symbol)
                target.opening_invalidated.append(symbol)
            if symbol in source.last_change:
                target.last_change[symbol] = source.last_change[symbol]
            price = mark["price"] if mark else None
            target.add_opening(symbol, position.quantity, position.basis, price)
            target.cycles[symbol] = f"handoff:{event['id']}"
            if price is None:
                missing.append(symbol)
            else:
                outgoing_value += Decimal(price) * position.quantity
            positions.append({"symbol": symbol, "quantity": position.quantity,
                              "book_cost": format(position.basis, "f"), "valuation": mark})
        source.balance.positions.clear()
        source.cycles.clear()
    source.closing = {"returned_cash": money_text(cash), "successor_strategy_id": successor_id,
                      "positions": positions, "unpriced": missing,
                      **({"invalidated_prices": invalidated} if invalidated else {}),
                      "ending_value": None if missing else money_text(cash + to_cents(outgoing_value))}


def rebuild(tx, account_id):
    """按固定精度重放并写入当前投影，由调用方管理事务。"""
    current = snapshot_at(tx, account_id)
    return tx.update("account", account_id, current=current)


def snapshot_at(tx, account_id, as_of=None, *, event_id=None, observer=None, known_at=None, include_legacy_flows=False):
    """Project through (as_of, event_id). Observers see live balances at opening and after each event."""
    require(event_id is None or as_of is not None, "an event cutoff needs a timestamp")
    with localcontext() as ctx:
        ctx.prec = 50
        return _snapshot(tx, account_id, timestamp(as_of) if as_of is not None else None, event_id, observer,
                         timestamp(known_at) if known_at is not None else None, include_legacy_flows)


def holding_at(tx, account_id, strategy_id, symbol, as_of, *, event_id=None):
    """Return the cycle origin and actual share count at a business boundary."""
    result = None, 0

    def observe(event, trade, account, unallocated, strategies):
        nonlocal result
        holder = strategies.get(strategy_id)
        position = holder.balance.positions.get(symbol) if holder else None
        result = (holder.cycles[symbol], position.quantity) if position else (None, 0)

    snapshot_at(tx, account_id, as_of, event_id=event_id, observer=observe)
    return result


def cycle_at(tx, account_id, strategy_id, symbol, as_of, *, event_id=None):
    return holding_at(tx, account_id, strategy_id, symbol, as_of, event_id=event_id)[0]


def _visible(tx, account_id, as_of, event_id, known_at):
    """Reconstruct cash and share movements for a broker reconciliation, before any later corrections."""
    def included(row):
        return (as_of is None or row["effective_at"] < as_of or
                (row["effective_at"] == as_of and (event_id is None or row["id"] <= event_id)))
    events = {e["id"]: e for e in tx.range("ledger_event", "effective_at", None, as_of, account_id=account_id)
              if included(e)}
    trades = {t["id"]: t for t in tx.find("trade", id=[i for i, e in events.items() if e["kind"] == "trade"])}
    if known_at is not None:
        for row in tx.range("adjustment_void", "recorded_at", known_at, None, account_id=account_id):
            if row["recorded_at"] > known_at and included(row["previous"]):
                events[row["event_id"]] = row["previous"]
        audits = tx.range("trade_audit", "recorded_at", known_at, None, account_id=account_id)
        for row in reversed(audits):
            if row["recorded_at"] > known_at:
                old = row["previous"]
                ident = row["trade_id"]
                events.pop(ident, None)
                if included(old):
                    trades[ident] = old
                    events[ident] = dict(id=ident, kind="trade", amount=0,
                                         strategy_id=row["strategy_id"], effective_at=old["effective_at"],
                                         details=old.get("event_details", {}))
        events = {i: e for i, e in events.items() if e["details"].get("recorded_at", "") <= known_at}
    return list(events.values()), trades


def _snapshot(tx, account_id, as_of, event_id, observer, known_at, include_legacy_flows):
    account = tx.get("account", account_id)
    if as_of is not None:
        require(as_of >= account["opened_at"], "snapshot precedes the account opening", "ledger_conflict")
    account_balance = Balance(cash=account["initial_cash"])
    unallocated = Balance(cash=account["initial_cash"])
    strategies = {row["id"]: StrategyAssets(Balance(cash=0), 0)
                  for row in tx.find("strategy", account_id=account_id)
                  if as_of is None or row["started_at"] <= as_of}
    for row in tx.find("opening_position", strategy_id=list(strategies)):
        symbol, count = row["symbol"], row["quantity"]
        basis = Decimal(row["unit_cost"]) * count
        account_balance.buy(symbol, count, basis)
        opening = strategies[row["strategy_id"]]
        opening.add_opening(symbol, count, basis, row["valuation_price"])
        opening.cycles[symbol] = f"opening:{row['id']}"
    if observer:
        observer(None, None, account_balance, unallocated, strategies)
    events, trades = _visible(tx, account_id, as_of, event_id, known_at)
    # Validate entitlements at each record-date close, including corrections made after payout.
    checkpoints = deque(sorted((e["details"]["record_at"], e["id"], e)
                               for e in events if e["kind"] == "adjustment" and e["details"]["record_at"]))
    # 同一时刻沿用原始记账顺序；先启动、后成交、再交接的顺序可重放。
    for event in sorted(events, key=lambda row: (row["effective_at"], row["id"])):
        while checkpoints and checkpoints[0][0] < event["effective_at"]:
            _, _, payout = checkpoints.popleft()
            details = payout["details"]
            holder = strategies[payout["strategy_id"]]
            symbol = details["symbol"]
            require(holder.cycles.get(symbol) == details["cycle_start"] and
                    holder.balance.positions[symbol].quantity == details["entitled_quantity"],
                    "record-date holdings changed; review the original entitlement", "ledger_conflict")
        kind, amount = event["kind"], event["amount"]
        trade = None
        if kind in {"deposit", "withdraw"}:
            delta = amount if kind == "deposit" else -amount
            account_balance.change_cash(delta)
            unallocated.change_cash(delta)
        elif kind in {"start", "legacy_allocate", "legacy_release"}:
            strategy = strategies[event["strategy_id"]]
            require(strategy.closing is None, "funding cannot follow the close event", "ledger_conflict")
            delta = -amount if kind == "legacy_release" else amount
            unallocated.change_cash(-delta)
            strategy.balance.change_cash(delta)
            if kind == "start":
                strategy.initial_cash = delta
            else:
                strategy.legacy_funding = True
                # The cash amount is known, the valuation at that boundary is not.
                strategy.flows.append(dict(event_id=event["id"], kind=kind, effective_at=event["effective_at"],
                                           recorded_at=event["details"].get("recorded_at"), amount=money_text(amount),
                                           cash_delta=money_text(delta), cash_after=money_text(strategy.balance.cash),
                                           prices={}, missing=[], value_before=None, value_after=None))
        elif kind in {"allocate", "release"}:
            strategy = strategies[event["strategy_id"]]
            require(strategy.closing is None, "funding cannot follow the close event", "ledger_conflict")
            delta = amount if kind == "allocate" else -amount
            unallocated.change_cash(-delta)
            strategy.fund(event, delta, strategies)
        elif kind == "close":
            close(event, strategies, unallocated)
        elif kind == "adjustment":
            details = event["details"]
            strategy = strategies[event["strategy_id"]]
            require(not strategy.closing, "adjustment after close", "ledger_conflict")
            if details["symbol"]:
                strategy.last_change[details["symbol"]] = event["effective_at"]
            if details["quantity_delta"]:
                symbol = details["symbol"]
                require(strategy.cycles.get(symbol) == details["cycle_start"],
                        "review quantity change after cycle end", "ledger_conflict")
                for balance in (strategy.balance, account_balance):
                    balance.adjust_quantity(symbol, details["quantity_delta"])
            else:
                strategy.balance.change_cash(amount)
                account_balance.change_cash(amount)
        elif kind == "trade":
            trade = trades[event["id"]]
            strategy = strategies[event["strategy_id"]]
            require(strategy.closing is None, "trade cannot follow the close event", "ledger_conflict")
            count, symbol = trade["quantity"], trade["symbol"]
            strategy.last_change[symbol] = event["effective_at"]
            gross = to_cents(Decimal(trade["price"]) * count)
            fees = sum(trade["fees"].values())
            if trade["side"] == "buy" and symbol not in strategy.balance.positions:
                strategy.cycles[symbol] = f"trade:{event['id']}"
            for balance in (account_balance, strategy.balance):
                if trade["side"] == "buy":
                    balance.change_cash(-gross - fees)
                    balance.buy(symbol, count, Decimal(gross + fees).scaleb(-2))
                else:
                    balance.sell(symbol, count)
                    balance.change_cash(gross - fees)
            if symbol not in strategy.balance.positions:
                strategy.cycles.pop(symbol)
        else:
            require(False, f"unsupported ledger event: {kind}", "ledger_conflict")
        if observer:
            observer(event, trade, account_balance, unallocated, strategies)
    return {**account_balance.snapshot(), "unallocated_cash": money_text(unallocated.cash),
            "strategies": {str(key): strategy.snapshot(include_legacy_flows=include_legacy_flows)
                           for key, strategy in strategies.items()}}
