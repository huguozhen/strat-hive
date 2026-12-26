"""Prepare reference points separately. Period reads never query Data or create a mandate."""
import json
from decimal import Decimal

from strathive.core.rules import LedgerError, decimal, require, timestamp
from strathive.data.indices import is_index
from . import archive
from .assessment import close, digest, relative_return


def validate(point, now):
    spec = point["spec"]
    require(all(v.strip() for v in spec.values()), "incomplete benchmark specification")
    require("." not in spec["code"] or spec["code"].startswith(spec["market"] + "."),
            "benchmark market differs from code")
    session = point["session"]
    archive.dates(session, session)
    decimal(point["point"], "reference", positive=True)
    at = timestamp(point["retrieved_at"])
    require(close(session) <= at <= now, "invalid benchmark retrieval time")
    if "available_at" in point:
        require(close(session) <= timestamp(point["available_at"]) <= at, "invalid availability")
    require(point["version"].strip(), "missing reference version")


def prepare(app, spec, opening, ending):
    archive.dates(opening, ending)
    require(opening < ending and close(ending) <= app.now(), "select two completed closes")
    symbol = spec["code"] if "." in spec["code"] else spec["market"] + "." + spec["code"]
    require(symbol.startswith(spec["market"] + ".") and is_index(symbol) and spec["source"].strip(),
            "select an index and its exact source")
    require(spec["kind"] == "price", "close SPI cannot certify total return series")
    result = dict(points=[], gaps=[], saved=False)
    for session in (opening, ending):
        try:
            quote = app.data.close_prices([symbol], session)["prices"].get(symbol)
            require(quote, "missing close", "missing_point")
            require(quote.get("symbol") == symbol and quote.get("session_date") == session
                    and quote.get("provider") == spec["source"] and quote.get("currency") == spec["currency"]
                    and quote.get("kind") == "close" and quote.get("adjustment") == "none"
                    and (not quote.get("as_of") or timestamp(quote["as_of"]) == close(session)),
                    "mismatched benchmark quote", "mismatched_point")
            point = dict(spec=spec, session=session, point=str(quote["price"]),
                         retrieved_at=quote["retrieved_at"],
                         version=str(quote.get("version") or digest(quote)))
            if quote.get("available_at"):
                point["available_at"] = quote["available_at"]
            validate(point, app.now())
            result["points"].append(point)
        except (KeyError, TypeError, LedgerError) as exc:
            result["gaps"].append(dict(session=session, reason=getattr(exc, "code", "invalid_point")))
    return result


def describe(points, assets, now):
    """User-supplied or prepared observations cannot satisfy a formal benchmark check."""
    require(len(points) <= 2, "expected two reference closes")
    for point in points:
        validate(point, now)
    points = sorted(points, key=lambda p: p["session"])
    result = dict(descriptive=True, points=points, return_rate=None, excess_pp=None)
    if len(points) != 2:
        return dict(result, unavailable="missing_point")
    require(points[0]["spec"] == points[1]["spec"] and points[0]["session"] < points[1]["session"],
            "use distinct closes for the same reference")
    for p, key in zip(points, ("opening_at", "ending_at")):
        if assets.get(key) != close(p["session"]):
            return dict(result, unavailable="unaligned_boundaries")
    if assets["status"] != "complete":
        return dict(result, unavailable="unverified_period")
    return relative_return(result, assets["period"].get("return_rate"))


def documented_reason(reason, point, spec, fields, now):
    """Retain a versioned source citation in the existing immutable evidence text."""
    validate(point, now)
    require(point["spec"] == spec and fields["session"] == point["session"]
            and Decimal(fields["point"]) == Decimal(point["point"]), "benchmark evidence differs")
    return json.dumps(dict(reason=reason, benchmark_evidence_v1=point),
                      ensure_ascii=False, sort_keys=True, separators=(",", ":"))
