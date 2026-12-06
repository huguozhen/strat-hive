"""Consistent cent allocation for account and run valuations."""

from decimal import Decimal, ROUND_FLOOR, localcontext

from strathive.core.rules import to_cents


def market_values(current, prices):
    """Round the account value once per symbol and apportion the exact cents."""
    with localcontext() as ctx:
        ctx.prec = 50
        runs = {key: 0 for key in current["runs"]}
        total = 0
        quantities = {}
        for key, run in current["runs"].items():
            for position in run["positions"]:
                quantities.setdefault(position["symbol"], []).append((key, position["quantity"]))
        for position in current["positions"]:
            symbol = position["symbol"]
            if symbol not in prices:
                continue
            price = Decimal(prices[symbol]["price"])
            cents = to_cents(price * position["quantity"])
            total += cents
            allocations = []
            for key, quantity in quantities.get(symbol, ()):
                raw = price * quantity * 100
                floor = int(raw.to_integral_value(rounding=ROUND_FLOOR))
                allocations.append((key, floor, raw - floor))
            remainder = cents - sum(value for _, value, _ in allocations)
            ranked = sorted(allocations, key=lambda row: (-row[2], int(row[0])))
            for index, (key, floor, _) in enumerate(ranked):
                runs[key] += floor + (1 if index < remainder else 0)
        return total, runs
