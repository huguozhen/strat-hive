"""离线复算临时情景。仅使用获授权的本地 JSON 文件，不联网、不写账、不修改原稿。"""
import argparse
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP, localcontext
import json
from pathlib import Path


def check(ok, message):
    if not ok:
        raise ValueError(message)


def amount(value):
    return format(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")


def instant(value):
    result = datetime.fromisoformat(value)
    if result.tzinfo is None:  # The ledger treats unzoned observation times as Beijing time.
        result = result.replace(tzinfo=timezone(timedelta(hours=8)))
    return result


def hold(report, rows, prices):
    """Hold the opening units to the same close. Do not simulate fills or cash interest."""
    assets = report["assets"]
    check(assets["status"] == "complete" and rows, "需要完整的收盘区间")
    refs = [{k: r[k] for k in ("date", "revision", "signature", "stale")} for r in rows]
    check(refs == assets["references"] and all(r["strategy_id"] == report["strategy_id"] for r in rows),
          "日档与原稿的策略、区间或版本不一致")
    events = defaultdict(list)
    for row in rows:
        check(not row["flows"] and not row["ends_strategy"], "调资或交接期间不作静态对照")
        for p in row["positions"]:
            events[p["symbol"]].extend(e for c in p["cycles"] for e in c["events"])
    check(set(events) == {p["symbol"] for p in assets["positions"]}, "需要未筛选证券的完整日档")
    marks = {}
    end = instant(assets["ending_at"])
    for p in prices:
        value = Decimal(str(p["price"]))
        check(p["symbol"] not in marks and p["provider"].strip() and p["kind"] == "close"
              and p["adjustment"] == "none" and p["currency"] == "CNY"
              and instant(p["session_date"] + "T15:00:00+08:00") == end
              and end <= instant(p["retrieved_at"]) <= instant(report["known_at"])
              and value.is_finite() and value > 0, "退出价缺少可靠来源或时点不符")
        marks[p["symbol"]] = p
    opening = {p["symbol"]: p["opening"] for p in rows[0]["positions"]}
    ending = {p["symbol"]: p["ending"] for p in rows[-1]["positions"]}
    items = []
    for position in assets["positions"]:
        symbol = position["symbol"]
        first, last = opening.get(symbol, {}), ending.get(symbol, {})
        qty, final = first.get("quantity", 0), last.get("quantity", 0)
        check(final == position["quantity"] and qty + sum(e["quantity_delta"] for e in events[symbol]) == final,
              "日档持仓数量不连续")
        net = sum(Decimal(e["net"]) for e in events[symbol])
        check(Decimal(last.get("value", "0")) - Decimal(first.get("value", "0")) + net
              == Decimal(position["contribution"]), "日档净收支与实际贡献不符")
        trades = [e for e in events[symbol] if e["kind"] in ("buy", "sell")]
        other = [e for e in events[symbol] if e["kind"] not in ("buy", "sell")]
        mark = last.get("mark") or marks.pop(symbol, None)
        item = dict(symbol=symbol, actual=position["contribution"], opening_quantity=qty, mark=mark)
        items.append(item)
        if other and (trades or any(e["quantity_delta"] for e in other)):
            item["unavailable"] = "ambiguous_entitlement"
            continue
        if qty and not mark:
            item["unavailable"] = "missing_exit_close"
            continue
        price = Decimal(str(mark["price"])) if mark else None
        held = Decimal(0)
        if qty:
            held = Decimal(last["value"]) if qty == final else Decimal(amount(price * qty))
        baseline = held - Decimal(first.get("value", "0")) + sum(Decimal(e["net"]) for e in other)
        effect = Decimal(item["actual"]) - baseline
        item.update(static=amount(baseline), trading_effect=amount(effect))
        if price is not None:
            residual = effect
            for side in ("buy", "sell"):
                value = amount(sum((Decimal(e["net"]) + price * e["quantity_delta"]
                                    for e in trades if e["kind"] == side), Decimal(0)))
                item[side + "_effect"] = value
                residual -= Decimal(value)
            item["rounding_residual"] = amount(residual)
    check(not marks, "补充价格与日档重复或无对应证券")
    complete = not any(i.get("unavailable") for i in items)
    return dict(items=items, independent_cash=assets["period"]["independent_cash"], complete=complete,
                **{k: amount(sum((Decimal(i[k]) for i in items), Decimal(0))) if complete else None
                   for k in ("static", "trading_effect")})


def price(report):
    """Positive basis points mean adverse movement relative to the recorded decision input."""
    research = report["research"]
    decisions = {(d["decision_id"], d["revision"]): d for d in research["decisions"] + research["earlier_decisions"]}
    coverage = research["target_coverage"]
    eligible = set(coverage["assessed"] + coverage["missing_target"])
    unknown = {t["id"] for t in report["execution"]["fills"]}
    groups = defaultdict(list)
    for group in research["executions"]:
        for t in group["fills"]:
            if t["trade_id"] in eligible and t["revision"] == t["target_revision"]:
                groups[group["decision_id"], t["revision"]].append(t)
    items = []
    for key, trades in groups.items():
        decision = decisions[key]
        refs = [i for i in decision["payload"]["inputs"] if i["key"] == "reference_price"]
        if len(refs) != 1:
            continue
        ref = refs[0]
        if (ref["provenance"] not in ("declared", "signed") or ref.get("scope") != decision["symbol"]
                or ref.get("unit") != "CNY" or not ref.get("observed_at")
                or not instant(ref["observed_at"]) <= instant(ref["available_at"]) <= instant(ref["acquired_at"])
                <= instant(decision["occurred_at"])):
            continue
        try:
            base = Decimal(str(ref["value"]))
        except ArithmeticError:
            continue
        if not base.is_finite() or base <= 0:
            continue
        qty = sum(t["quantity"] for t in trades)
        mean = sum(Decimal(t["price"]) * t["quantity"] for t in trades) / qty
        side = decision["action"]
        bps = (mean / base - 1) * (10000 if side == "buy" else -10000)
        ids = [t["trade_id"] for t in trades]
        unknown.difference_update(ids)
        items.append(dict(decision_id=key[0], revision=key[1], symbol=decision["symbol"], side=side,
                          trade_ids=ids, reference=ref, quantity=qty, vwap=format(mean, ".8f"),
                          adverse_bps=format(bps, ".4f")))
    return dict(items=items, unknown_trade_ids=sorted(unknown))


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    for key, label in (("hold", "期初仓位不变，同一收盘计价，独立收支另列"), ("price", "对实际采用的参考价计算成交偏离，不含费用，费用查原稿")):
        cmd = modes.add_parser(key, help=label)
        cmd.add_argument("report", help="performance_period 的完整私有原稿 JSON")
        if key == "hold":
            cmd.add_argument("history", help="position_history 同策略同期间的完整 items 数组")
            cmd.add_argument("--prices", help="已退出证券的有来源未复权收盘价数组")
    args = parser.parse_args()
    try:
        report = read(args.report)
        check(report["format_version"] == 2 and not report["blocked"], "需要有效的第 2 版原稿")
        with localcontext() as ctx:
            ctx.prec = 50
            result = (hold(report, read(args.history), read(args.prices) if args.prices else [])
                      if args.mode == "hold" else price(report))
        print(json.dumps(dict(scenario=args.mode, version=1, report_signature=report["signature"],
                              strategy_id=report["strategy_id"], window=report["window"], **result), ensure_ascii=False))
    except (ArithmeticError, KeyError, TypeError, ValueError, OSError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
