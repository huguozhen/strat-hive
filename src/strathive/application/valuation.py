"""Consistent cent allocation for account and strategy valuations."""

from decimal import Decimal, localcontext

from strathive.core.rules import position_values, to_cents


def market_values(current, prices):
    """Round the account value once per symbol and apportion the exact cents."""
    with localcontext() as ctx:
        ctx.prec = 50
        strategies = {key: 0 for key in current["strategies"]}
        total = 0
        quantities = {}
        for key, strategy in current["strategies"].items():
            for position in strategy["positions"]:
                quantities.setdefault(position["symbol"], []).append((key, position["quantity"]))
        for position in current["positions"]:
            symbol = position["symbol"]
            if symbol not in prices:
                continue
            price = Decimal(prices[symbol]["price"])
            cents = to_cents(price * position["quantity"])
            total += cents
            for key, value in position_values(price, dict(quantities.get(symbol, ()))).items():
                strategies[key] += value
        return total, strategies
