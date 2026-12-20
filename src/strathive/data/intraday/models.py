"""Validated, source-independent order book frames and minute bars."""
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
import re
from functools import lru_cache

from strathive.core.rules import SHANGHAI
from strathive.data.history.bars import minute_ends

PHASES = {"pre_open", "opening_auction", "continuous", "lunch_break", "closing_auction", "closed", "suspended",
          "unknown"}
SKEW = timedelta(seconds=5)


def decimal_text(value, *, positive=False, optional=False):
    """Vendor floats become decimal strings; zero or missing prices mean 'no valid price'."""
    if value is None or value == "":
        if optional:
            return None
        raise ValueError("missing number")
    try:
        number = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("invalid number") from exc
    if not number.is_finite() or number < 0:
        raise ValueError("invalid number")
    if positive and number == 0:
        if optional:
            return None
        raise ValueError("non-positive price")
    return format(number.normalize(), "f")


def count(value):
    number = Decimal(str(value))
    if not number.is_finite() or number < 0 or number != int(number):
        raise ValueError("invalid quantity")
    return int(number)


def moment(value):
    result = datetime.fromisoformat(value) if isinstance(value, str) else value
    if result.tzinfo is None:
        raise ValueError("timestamp requires timezone")
    return result


def symbol(value):
    if not re.fullmatch(r"(SH|SZ)\.\d{6}", value):
        raise ValueError("invalid symbol")
    return value


def snapshot(raw):
    """Check a normalized frame; fields of one frame come from one source observation."""
    observed, received = moment(raw["as_of"]), moment(raw["received_at"])
    if observed > received + SKEW:
        raise ValueError("frame is from the future")
    if observed.astimezone(SHANGHAI).date().isoformat() != raw["session_date"]:
        raise ValueError("frame outside its session")
    if raw["phase"] not in PHASES:
        raise ValueError("unknown phase")
    result = {"symbol": symbol(raw["symbol"]), "session_date": raw["session_date"], "phase": raw["phase"],
              "as_of": observed.isoformat(), "received_at": received.isoformat(), "source": str(raw["source"]),
              "volume_unit": raw.get("volume_unit", "shares"), "currency": "CNY",
              "source_phase": raw.get("source_phase"), "kind": raw.get("kind", "security")}
    for key in ("last", "pre_close", "open", "high", "low", "high_limit", "low_limit"):
        result[key] = decimal_text(raw.get(key), positive=True, optional=True)
    result["volume"] = count(raw.get("volume", 0))
    result["amount"] = decimal_text(raw.get("amount", 0))
    for side in ("bids", "asks"):
        levels = [{"price": decimal_text(level["price"], positive=True), "volume": count(level["volume"])}
                  for level in raw.get(side, ()) if level.get("price") and level.get("volume")]
        result[side] = levels
    if not 1 <= int(raw.get("depth", 1)) <= 10:
        raise ValueError("invalid depth")
    result["depth"] = int(raw.get("depth", 1))
    return result


@lru_cache(maxsize=128)
def regular_grid(session):
    return frozenset(minute_ends(session))


def bar(raw):
    """Check a normalized unadjusted 1m bar labelled by its interval."""
    start, end = moment(raw["interval_start"]).astimezone(SHANGHAI), moment(raw["interval_end"]).astimezone(SHANGHAI)
    if end - start != timedelta(minutes=1) or start.date().isoformat() != raw["session_date"]:
        raise ValueError("invalid interval")
    prices = {key: decimal_text(raw[key], positive=True) for key in ("open", "high", "low", "close")}
    values = {key: Decimal(value) for key, value in prices.items()}
    if not values["low"] <= min(values["open"], values["close"]) <= max(values["open"], values["close"]) <= values["high"]:
        raise ValueError("invalid OHLC range")
    return {"symbol": symbol(raw["symbol"]), "session_date": raw["session_date"], "period": "1m",
            "interval_start": start.isoformat(), "interval_end": end.isoformat(), **prices,
            "volume": count(raw["volume"]), "amount": decimal_text(raw["amount"]),
            "volume_unit": raw.get("volume_unit", "shares"), "currency": "CNY", "adjustment": "none",
            "source": str(raw["source"]), "received_at": moment(raw["received_at"]).isoformat(),
            # Vendors may add auction prints outside the 240 regular minutes; keep them, flagged.
            "in_session": end.isoformat() in regular_grid(raw["session_date"])}
