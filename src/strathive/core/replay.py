"""从不可变的资金边界与成交事实重算账户及运行状态。"""

from dataclasses import dataclass, field
from decimal import Decimal, localcontext

from .rules import Balance, money_text, position_values, require, to_cents, timestamp


@dataclass
class StrategyAssets:
    """运行当前资产与单独计量的期初投入、期末归还。"""

    balance: Balance
    initial_cash: int
    opening_value: Decimal = Decimal(0)
    opening_unpriced: list = field(default_factory=list)
    closing: dict | None = None
    legacy_funding: bool = False
    flows: list = field(default_factory=list)

    def fund(self, event, delta, strategies):
        # Revalue at the event's exact place in replay, including earlier same-timestamp fills.
        details = event["details"]
        positions = self.balance.positions
        marks = {k: v for k, v in details["prices"].items() if k in positions}
        missing = sorted(positions.keys() - marks.keys())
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
                               value_after=None if missing else money_text(value + delta)))

    def add_opening(self, symbol, quantity, basis, mark):
        self.balance.buy(symbol, quantity, basis)
        if mark is None:
            self.opening_unpriced.append(symbol)
        else:
            self.opening_value += Decimal(mark) * quantity

    def snapshot(self):
        snapshot = self.balance.snapshot()
        return {**snapshot, "available_cash": snapshot["cash"], "initial_cash": money_text(self.initial_cash),
                "initial_capital": None if self.opening_unpriced or self.legacy_funding else
                money_text(to_cents(self.opening_value) + self.initial_cash),
                "opening_unpriced": sorted(self.opening_unpriced), "legacy_funding": self.legacy_funding,
                "closing": self.closing, **({"cash_flows": self.flows} if self.flows else {})}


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
            mark = details["valuations"].get(symbol)
            price = mark["price"] if mark else None
            target.add_opening(symbol, position.quantity, position.basis, price)
            if price is None:
                missing.append(symbol)
            else:
                outgoing_value += Decimal(price) * position.quantity
            positions.append({"symbol": symbol, "quantity": position.quantity,
                              "book_cost": format(position.basis, "f"), "valuation": mark})
        source.balance.positions.clear()
    source.closing = {"returned_cash": money_text(cash), "successor_strategy_id": successor_id,
                      "positions": positions, "unpriced": missing,
                      "ending_value": None if missing else money_text(cash + to_cents(outgoing_value))}


def rebuild(tx, account_id):
    """按固定精度重放并写入当前投影，由调用方管理事务。"""
    current = snapshot_at(tx, account_id)
    return tx.update("account", account_id, current=current)


def snapshot_at(tx, account_id, as_of=None):
    """Project business facts up to an inclusive timestamp without writing."""
    with localcontext() as ctx:
        ctx.prec = 50
        return _snapshot(tx, account_id, timestamp(as_of) if as_of is not None else None)


def _snapshot(tx, account_id, as_of):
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
        strategies[row["strategy_id"]].add_opening(symbol, count, basis, row["valuation_price"])
    events = [event for event in tx.find("ledger_event", account_id=account_id)
              if as_of is None or event["effective_at"] <= as_of]
    trades = {row["id"]: row for row in tx.find("trade", id=[e["id"] for e in events if e["kind"] == "trade"])}
    # 同一时刻沿用原始记账顺序；先启动、后成交、再交接的顺序可重放。
    for event in sorted(events, key=lambda row: (row["effective_at"], row["id"])):
        kind, amount = event["kind"], event["amount"]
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
        elif kind in {"allocate", "release"}:
            strategy = strategies[event["strategy_id"]]
            require(strategy.closing is None, "funding cannot follow the close event", "ledger_conflict")
            delta = amount if kind == "allocate" else -amount
            unallocated.change_cash(-delta)
            strategy.fund(event, delta, strategies)
        elif kind == "close":
            close(event, strategies, unallocated)
        elif kind == "trade":
            trade = trades[event["id"]]
            strategy = strategies[event["strategy_id"]]
            require(strategy.closing is None, "trade cannot follow the close event", "ledger_conflict")
            count, symbol = trade["quantity"], trade["symbol"]
            gross = to_cents(Decimal(trade["price"]) * count)
            fees = sum(trade["fees"].values())
            for balance in (account_balance, strategy.balance):
                if trade["side"] == "buy":
                    balance.change_cash(-gross - fees)
                    balance.buy(symbol, count, Decimal(gross + fees).scaleb(-2))
                else:
                    balance.sell(symbol, count)
                    balance.change_cash(gross - fees)
        else:
            require(False, f"unsupported ledger event: {kind}", "ledger_conflict")
    return {**account_balance.snapshot(), "unallocated_cash": money_text(unallocated.cash),
               "strategies": {str(key): strategy.snapshot() for key, strategy in strategies.items()}}
