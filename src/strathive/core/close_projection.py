"""Build repeatable close boundaries and cycle attribution from one ledger replay."""
from bisect import bisect_right
from collections import defaultdict
from decimal import Decimal, ROUND_FLOOR, localcontext

from .replay import cycle_id as _cycle, snapshot_at
from .rules import LedgerError, decimal, money_text, position_values, require, timestamp, to_cents


def cutoff(day):
    return timestamp(day + "T15:00:00+08:00")


def _transfers(lots):
    """Opening and terminal values round the entire transfer, not each security."""
    raw = {symbol: Decimal(row["mark"]["price"]) * row["quantity"] * 100
           for symbol, row in lots.items() if row["mark"]}
    cents = {k: int(v.to_integral_value(rounding=ROUND_FLOOR)) for k, v in raw.items()}
    extra = to_cents(sum(raw.values(), Decimal(0)) / 100) - sum(cents.values())
    for symbol in sorted(raw, key=lambda k: (cents[k] - raw[k], k))[:extra]:
        cents[symbol] += 1
    return {k: {**v, "value": cents.get(k)} for k, v in lots.items()}


def _lots(balance):
    return {symbol: dict(quantity=p.quantity, book_cost=format(p.basis, "f"),
                         unit_cost=format(p.basis / p.quantity, ".8f"))
            for symbol, p in balance.positions.items()}


class Projection:
    """Capture only requested boundaries. No second implementation of trade cost or balances."""

    def __init__(self, tx, account, dates):
        self.points = {}
        self.entry = defaultdict(dict)
        self.actions = defaultdict(list)
        self.cycles = {}
        self.organization = []
        self.owner = {}
        ident = account["id"]
        self.strategies = {r["id"]: r for r in tx.find("strategy", account_id=ident)
                           if r["started_at"] <= cutoff(max(dates))}
        self.openings = tx.find("opening_position", strategy_id=list(self.strategies))
        self.targets = defaultdict(list)
        ordered = tx.range("ledger_event", "effective_at", None, cutoff(max(dates)), account_id=ident)
        instants = [e["effective_at"] for e in ordered]
        for day in dates:
            at = cutoff(day)
            if at < account["opened_at"]:
                continue
            count = bisect_right(instants, at)
            self.targets[ordered[count - 1]["id"] if count else None].append(day)
        snapshot_at(tx, ident, cutoff(max(dates)), observer=self.observe)
        self.instruments = {row["symbol"]: row for row in tx.find(
            "instrument", symbol=sorted({c["symbol"] for c in self.cycles.values()}))}

    def _open(self, sid, symbol, start, at, quantity, basis=0):
        ident = _cycle(sid, symbol, start)
        self.owner[sid, symbol] = ident
        self.cycles[ident] = dict(id=ident, symbol=symbol, started_at=at, initial_quantity=quantity,
                                  origin=start, ending_at=None, ended_by=None, net=basis)
        return ident

    def _action(self, sid, event, ident, kind, delta, net, **fields):
        action = dict(event_id=event["id"], at=event["effective_at"], kind=kind, quantity_delta=delta,
                      net=net, cycle_id=ident, recorded_at=event["details"].get("recorded_at"), **fields)
        self.actions[sid].append(action)
        if ident:
            cycle = self.cycles[ident]
            cycle["net"] = cycle["net"] + net if None not in (cycle["net"], net) else None

    def _end(self, sid, symbol, event):
        ident = self.owner.pop((sid, symbol))
        self.cycles[ident].update(ending_at=event["effective_at"], ended_by=event["id"])

    def _opening(self, strategies):
        grouped = defaultdict(dict)
        for row in self.openings:
            # Older rows kept the amount in a dedicated column and only provenance
            # in metadata. Never infer a missing amount from provenance alone.
            price, meta = row["valuation_price"], row["valuation_meta"] or {"source": "opening"}
            mark = {**meta, "price": price} if price is not None else None
            if mark and meta.get("price") is not None:
                try:
                    conflict = decimal(meta["price"], "quoted price") != Decimal(price)
                except LedgerError:
                    conflict = True
                if conflict:
                    mark["conflicting_price"] = meta["price"]
            grouped[row["strategy_id"]][row["symbol"]] = dict(quantity=row["quantity"], mark=mark,
                                                               position_date=row["position_date"])
        for sid, lots in grouped.items():
            assets = strategies[sid]
            costs = _lots(assets.balance)
            for symbol, lot in _transfers(lots).items():
                basis = -lot["value"] if lot["value"] is not None else None
                ident = self._open(sid, symbol, assets.cycles[symbol], self.strategies[sid]["started_at"],
                                   lot["quantity"], basis)
                self.entry[sid][symbol] = dict(**costs[symbol], cycle_id=ident, value=lot["value"],
                                               mark=lot["mark"], position_date=lot["position_date"])

    def _close(self, event, strategies):
        sid, successor = event["strategy_id"], event["successor_strategy_id"]
        lots = {p["symbol"]: dict(quantity=p["quantity"], mark=p["valuation"])
                for p in strategies[sid].closing["positions"]}
        incoming = _lots(strategies[successor].balance) if lots else {}
        for symbol, lot in _transfers(lots).items():
            count, value = lot["quantity"], lot["value"]
            self._action(sid, event, self.owner[sid, symbol], "transfer_out", -count, value, mark=lot["mark"])
            self._end(sid, symbol, event)
            ident = self._open(successor, symbol, strategies[successor].cycles[symbol],
                               event["effective_at"], count, -value if value is not None else None)
            self.entry[successor][symbol] = dict(**incoming[symbol], cycle_id=ident, mark=lot["mark"], value=value)

    def _trade(self, event, trade, strategies):
        sid, symbol = trade["strategy_id"], trade["symbol"]
        count = trade["quantity"]
        gross = to_cents(Decimal(trade["price"]) * count)
        fees = sum(trade["fees"].values())
        if (sid, symbol) not in self.owner:
            self._open(sid, symbol, strategies[sid].cycles[symbol], event["effective_at"], count)
        sign = 1 if trade["side"] == "buy" else -1
        self._action(sid, event, self.owner[sid, symbol], trade["side"], sign * count,
                     -sign * gross - fees, price=trade["price"], gross=gross, fees=fees,
                     fee_details={k: dict(amount=money_text(v), source="actual" if k in trade["overrides"]
                                          else "estimated") for k, v in trade["fees"].items()})
        if symbol not in strategies[sid].cycles:
            self._end(sid, symbol, event)

    def observe(self, event, trade, balance, unallocated, strategies):
        if event is None:
            self._opening(strategies)
        elif trade:
            self._trade(event, trade, strategies)
        elif event["kind"] == "adjustment":
            sid, details = event["strategy_id"], event["details"]
            symbol = details["symbol"]
            ident = _cycle(sid, symbol, details["cycle_start"]) if symbol else None
            self._action(sid, event, ident, details["kind"], details["quantity_delta"], event["amount"],
                         record_date=details.get("record_date"), entitled_quantity=details.get("entitled_quantity"))
        elif event["kind"] == "close":
            self._close(event, strategies)
        elif event["kind"] in {"deposit", "withdraw"}:
            self.organization.append(dict(at=event["effective_at"], event_id=event["id"],
                                          delta=event["amount"] * (1 if event["kind"] == "deposit" else -1)))
        for day in self.targets.get(event["id"] if event else None, ()):
            at = cutoff(day)
            items = {}
            for sid, assets in strategies.items():
                if self.strategies[sid]["started_at"] > at:
                    continue
                positions = {s: dict(**lot, cycle_id=self.owner[sid, s]) for s, lot in _lots(assets.balance).items()}
                items[sid] = dict(cash=assets.balance.cash, lots=positions, initial_cash=assets.initial_cash,
                                  initial_capital=assets.snapshot()["initial_capital"], flows=list(assets.flows),
                                  opening_invalidated=assets.opening_invalidated,
                                  closing=assets.closing)
            self.points[day] = dict(cash=balance.cash, lots=_lots(balance), free=unallocated.cash,
                                    items=items, cycles={k: dict(v) for k, v in self.cycles.items()})

    def price(self, day, quotes):
        """Allocate the rounded account value once per security. Quotes must have passed SPI checks."""
        point = self.points[day]
        items = point["items"]
        require(point["cash"] == point["free"] + sum(row["cash"] for row in items.values()),
                "cash differs from strategy balances", "ledger_conflict")
        for symbol, lot in point["lots"].items():
            counts = {sid: row["lots"][symbol]["quantity"] for sid, row in items.items() if symbol in row["lots"]}
            require(sum(counts.values()) == lot["quantity"], "position ownership differs", "ledger_conflict")
            mark = quotes.get(symbol)
            cents = position_values(mark["price"], counts) if mark else {}
            lot.update(mark=mark, value=sum(cents.values()) if mark else None)
            for sid in counts:
                items[sid]["lots"][symbol].update(mark=mark, value=cents.get(sid))
        return point


def _format(action):
    return {k: money_text(v) if k in {"gross", "net", "fees"} and v is not None else v
            for k, v in action.items()}


def _difference(ending, opening, net):
    if None not in (ending, opening, net):
        return money_text(ending - opening + net)


def _amounts(lot):
    return {**lot, "value": money_text(lot["value"]) if lot["value"] is not None else None}


def _contribution(cid, start, end, entries, cycle):
    initial = start["value"] if cid == start.get("cycle_id") else 0
    final = end["value"] if cid == end.get("cycle_id") else 0
    net = None if any(e["net"] is None for e in entries) else sum(e["net"] for e in entries)
    return {**cycle, "net": money_text(net) if net is not None else None,
            "opening_value": money_text(initial) if initial is not None else None,
            "ending_value": money_text(final) if final is not None else None,
            "opening_quantity": start["quantity"] if cid == start.get("cycle_id") else 0,
            "quantity": end["quantity"] if cid == end.get("cycle_id") else 0,
            "contribution": _difference(final, initial, net),
            "cycle_profit": _difference(final, 0, cycle["net"]),
            "events": [_format(e) for e in entries]}


def holdings(start, end, changes, cycles, instruments, ending_value):
    """Every cent is attached to one event, each effective fill to one opening identity."""
    grouped = defaultdict(lambda: defaultdict(list))
    for action in changes:
        cid = action["cycle_id"]
        if cid:
            grouped[cycles[cid]["symbol"]][cid].append(action)
    for lot in [*start.values(), *end.values()]:
        cid = lot["cycle_id"]
        grouped[cycles[cid]["symbol"]].setdefault(cid, [])
    rows = []
    empty = {"quantity": 0, "book_cost": "0", "value": 0}
    with localcontext() as ctx:
        ctx.prec = 50
        for symbol, by_cycle in sorted(grouped.items()):
            before, after = start.get(symbol, empty), end.get(symbol, empty)
            actions = [e for sequence in by_cycle.values() for e in sequence]
            require(after["quantity"] == before["quantity"] + sum(e["quantity_delta"] for e in actions),
                    "quantity drift in daily attribution", "ledger_conflict")
            parts = [_contribution(cid, before, after, seq, cycles[cid]) for cid, seq in by_cycle.items()]
            parts.sort(key=lambda c: (c["started_at"], int(c["origin"].split(":")[-1])))
            value = after["value"]
            floating = value - to_cents(Decimal(after["book_cost"])) if value is not None else None
            profit = None if any(c["contribution"] is None for c in parts) else format(
                sum(Decimal(c["contribution"]) for c in parts), ".2f")
            buys = [e for e in actions if e["kind"] == "buy"]
            sales = [e for e in actions if e["kind"] == "sell"]
            rights = [e for e in actions if e["kind"] not in {"buy", "sell", "transfer_out"}]
            rows.append(dict(symbol=symbol, instrument=instruments[symbol], currency="CNY", opening=_amounts(before),
                             ending=_amounts(after), quantity=after["quantity"], contribution=profit, cycles=parts,
                             weight=format(Decimal(value) / ending_value, ".8f") if ending_value and value is not None else None,
                             floating_profit=money_text(floating) if floating is not None else None,
                             bought=sum(e["quantity_delta"] for e in buys), sold=-sum(e["quantity_delta"] for e in sales),
                             adjusted=sum(e["quantity_delta"] for e in rights),
                             spent=money_text(-sum(e["net"] for e in buys)), proceeds=money_text(sum(e["net"] for e in sales)),
                             income=money_text(sum(e["net"] for e in rights)),
                             fees=money_text(sum(e.get("fees", 0) for e in actions))))
    return rows


def cycle_ref(tx, sid, symbol, cycle_id, cycle_revision):
    rows = tx.find("strategy_close", strategy_id=sid, id=cycle_revision)
    return any(c["id"] == cycle_id for r in rows for p in r["record"]["positions"]
               if p["symbol"] == symbol for c in p["cycles"])
