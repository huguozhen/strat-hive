"""Performance and review snapshots using the existing market data module."""

from datetime import datetime, time
from decimal import Decimal
from hashlib import sha256
import json

from strathive.core.liquidation import exit_mark
from strathive.core.replay import snapshot_at
from strathive.core.review_format import is_period
from strathive.core.requests import recoverable_write
from strathive.core.rules import SHANGHAI, LedgerError, money, money_text, require, timestamp

from .valuation import market_values


def time_weighted_return(opening, ending, flows):
    """Link only invested subperiods. Report separate series after a full withdrawal."""
    if any(f["value_before"] is None for f in flows):
        return None, [], "missing_cash_flow_valuation"
    base = Decimal(opening)
    factor = Decimal(1)
    periods = []
    series = 1
    for flow in [*flows, None]:
        value = Decimal(flow["value_before"] if flow else ending)
        if base:
            growth = value / base
            factor *= growth
            periods.append(dict(series=series, end_event_id=flow["event_id"] if flow else None,
                                opening=format(base, ".2f"), ending=format(value, ".2f"),
                                return_rate=format(growth - 1, ".8f")))
        elif value:
            return None, periods, "zero_initial_capital"
        elif periods and flow:
            series += 1
        if flow:
            base = Decimal(flow["value_after"])
    if not periods:
        return None, [], "zero_initial_capital"
    if series > 1:
        return None, periods, "capital_restarted"
    return format(factor - 1, ".8f"), periods, None


class ReportUseCases:
    @staticmethod
    def _report_signature(tx, strategy, at):
        account = tx.get("account", strategy["account_id"]) if strategy["account_id"] else {"id": None, "ledger_revision": 0}
        ident = strategy["id"]
        material = [account["ledger_revision"], exit_mark(tx, ident, at),
                    [v for v in tx.find("strategy_version_event", strategy_id=ident) if v["effective_at"] <= at],
                    [v for v in tx.find("strategy_state_event", strategy_id=ident) if v["effective_at"] <= at],
                    tx.find("instruction", strategy_id=ident), tx.find("strategy_activity", strategy_id=ident),
                    tx.find("strategy_monitoring_policy", strategy_id=ident),
                    tx.find("reconciliation", account_id=account["id"]),
                    [(fact["id"], fact["resolved_trade_id"]) for fact in tx.find("trade_fact", account_id=account["id"])]]
        if account["id"] is not None:
            issues = [i for i in tx.find("ledger_issue", account_id=account["id"], is_lead=0)
                      if i["strategy_id"] in (None, ident) and i["occurred_at"] <= at]
            if issues:
                material.extend((issues, tx.find("ledger_issue_resolution", issue_id=[i["id"] for i in issues])))
        return sha256(json.dumps(material, sort_keys=True, ensure_ascii=False).encode()).hexdigest()

    def _performance_context(self, strategy_id, at):
        with self.store.transaction() as tx:
            strategy = tx.get("strategy", strategy_id)
            account = tx.get("account", strategy["account_id"]) if strategy["account_id"] else {"id": None, "ledger_revision": 0}
            started = strategy["started_at"] is not None and strategy["started_at"] <= at
            current = snapshot_at(tx, account["id"], at) if started else None
            versions = [event for event in self._strategy_version_timeline(tx, strategy) if event["effective_at"] <= at]
            assessment = self._assess(tx, strategy, at) if started else None
            return strategy, current, versions, assessment, self._report_signature(tx, strategy, at)

    @staticmethod
    def _current_prices(priced, at):
        return {symbol: value for symbol, value in priced.items() if value["freshness"] == "current" and
                value.get("as_of") and timestamp(value["as_of"]) <= at}

    def _prices_for(self, symbols, at, *, live, offline):
        if not symbols:
            return {}
        if live:
            priced = self.data.quotes(symbols, offline=offline)["prices"]
            return self._current_prices(priced, at)
        if offline:
            return {}
        local = datetime.fromisoformat(at).astimezone(SHANGHAI)
        calendar_day = local.date().isoformat()
        try:
            dates = self.data.calendar("SH")
            eligible = [day for day in dates if day < calendar_day or
                        (day == calendar_day and local.time() >= time(15))]
            if not eligible or calendar_day > dates[-1]:
                return {}
            result = self.data.close_prices(symbols, max(eligible))["prices"]
        except LedgerError:
            return {}
        return {symbol: value for symbol, value in result.items()
                if value["adjustment"] == "none" and value["session_date"] == max(eligible) and
                (not value.get("as_of") or timestamp(value["as_of"]) <= at)}

    def _performance(self, strategy_id, as_of, offline):
        at = timestamp(as_of) if as_of is not None else self.now()
        require(at <= self.now(), "performance cannot be calculated in the future")
        for _ in range(2):
            strategy, current, versions, assessment, signature = self._performance_context(strategy_id, at)
            assets = current["strategies"][str(strategy_id)] if current else None
            symbols = [row["symbol"] for row in assets["positions"]] if assets and not assets["closing"] else []
            prices = self._prices_for(symbols, at, live=as_of is None, offline=offline)
            with self.store.transaction() as tx:
                if self._report_signature(tx, tx.get("strategy", strategy_id), at) == signature:
                    mark = exit_mark(tx, strategy_id, at)
                    break
        else:
            raise LedgerError("busy", "strategy changed during valuation; retry")
        market = market_values(current, prices)[1][str(strategy_id)] if current else 0
        result = self._performance_values(strategy, assets, versions, assessment, at, prices, market)
        if mark:
            def difference(end, start, net="0"):
                return format(Decimal(end) - Decimal(start) - Decimal(net), ".2f") if end is not None and start is not None else None
            result["exit"] = mark
            result["phase_profit"] = {
                "exploration": difference(mark["value"], result["opening_value"], result["net_cash_flow"]),
                "liquidation": difference(result.get("ending_value", result.get("current_value")), mark["value"]),
                "lifetime": result["profit"],
            }
        return result, signature

    @staticmethod
    def _performance_values(strategy, assets, versions, assessment, at, prices, market):
        opening = assets["initial_capital"] if assets else None
        closing = assets["closing"] if assets else None
        missing = sorted(row["symbol"] for row in assets["positions"] if row["symbol"] not in prices) if assets else []
        end_value = None
        reasons = []
        if assets is None:
            reasons.append("strategy_not_started")
        else:
            if assets["legacy_funding"]:
                reasons.append("legacy_funding")
            elif opening is None:
                reasons.append("missing_opening_valuation")
            if closing:
                end_value = closing["ending_value"]
                if end_value is None:
                    reasons.append("missing_closing_valuation")
            elif missing:
                reasons.append("missing_current_valuation")
            else:
                end_value = money_text(money(assets["cash"], "strategy cash") + market)
        profit = None
        rate = None
        flows = (assets or {}).get("cash_flows", [])
        net = sum((Decimal(f["cash_delta"]) for f in flows), Decimal(0))
        periods = []
        if not reasons:
            profit = format(Decimal(end_value) - Decimal(opening) - net, ".2f")
            rate, periods, issue = time_weighted_return(opening, end_value, flows)
            if issue:
                reasons.append(issue)
        trust = assessment["ledger_trust"] if assessment else None
        completeness = ("unavailable" if profit is None else "provisional" if trust and
                        (trust["pending_facts"] or trust["different"] or trust.get("pending_issues")) else "calculated")
        points = ([{"kind": "opening", "at": strategy["started_at"], "assets": opening}] if assets else [])
        points.extend({"kind": "cash_flow", "at": f["effective_at"], "event_id": f["event_id"],
                       "cash_delta": f["cash_delta"], "assets": f["value_after"]} for f in flows)
        points.extend({"kind": "version", "at": e["effective_at"], "event": e} for e in versions)
        points.append({"kind": "ending" if closing else "valuation", "at": strategy["closed_at"] if closing else at, "assets": end_value, "profit": profit})
        return {"strategy_id": strategy["id"], "as_of": at, "rule_version": 2 if flows else 1,
                "return_basis": "time_weighted" if flows else "since_strategy_opening", "opening_value": opening,
                "net_cash_flow": format(net, ".2f"), "return_periods": periods,
                "return_status": completeness if rate is not None else "unavailable",
                "missing_flow_valuations": [f["event_id"] for f in flows if f["missing"]],
                "ending_value" if closing else "current_value": end_value, "profit": profit, "return_rate": rate,
                "status": completeness, "reason_codes": reasons, "missing_prices": missing, "prices": prices,
                "assets": assets, "ledger_trust": trust, "version_timeline": versions,
                "timeline": sorted(points, key=lambda item: item["at"])}

    def strategy_performance(self, strategy_id, *, as_of=None, offline=False):
        return self._performance(strategy_id, as_of, offline)[0]

    def _execution_summary(self, tx, strategy_id, at, start=None, *, trades=None, plan_views=None, activities=True):
        if trades is None:
            trades = self._trade_list(tx, strategy_id=strategy_id, start=start, end=at)
        instructions = [self._instruction_view(tx, row, at) for row in
                        tx.range("instruction", "created_at", start, at, strategy_id=strategy_id)]
        trade_ids = {row["id"] for row in trades}
        plans = {row["id"]: row for row in instructions}
        for trade in trades:
            plan_id = trade.get("instruction_id")
            if plan_id is not None and plan_id not in plans:
                plans[plan_id] = self._instruction_view(tx, tx.get("instruction", plan_id), at)
        if plan_views is not None:
            plan_views.update(plans)
        counts = {}
        for row in instructions:
            counts[row["status"]] = counts.get(row["status"], 0) + 1
        decided = sum(counts.get(state, 0) for state in ("completed", "cancelled", "expired"))
        completed = counts.get("completed", 0)
        fees = sum(money(row["total_fees"], "fee") for row in trades)
        return {"start": start, "end": at, "trade_count": len(trades), "unlinked_trade_count": sum(t["instruction_revision_id"] is None for t in trades),
                "fees": money_text(fees), "instruction_counts": counts, "completed_count": completed,
                "completion_denominator": decided,
                "completion_rate": format(Decimal(completed) / decided, ".8f") if decided else None,
                "deviations": [fill for row in plans.values() for fill in row["fills"]
                               if fill["trade_id"] in trade_ids and fill["deviations"]],
                "activities": [row for row in tx.find("strategy_activity", strategy_id=strategy_id)
                               if (start is None or start <= row["occurred_at"]) and row["occurred_at"] <= at]
                              if activities else []}

    def save_review(self, strategy_id, *, kind="review", as_of=None, content=None, offline=False,
                    previous_id=None, request_id=None):
        require(kind in {"review", "performance"} and (content is None or isinstance(content, dict)),
                "invalid review kind or content")
        inputs = dict(strategy_id=strategy_id, kind=kind, as_of=as_of, content=content, offline=offline, previous_id=previous_id)
        previous = self._recover("strategy.review.save", inputs, request_id)
        if previous is not None:
            return previous
        performance, signature = self._performance(strategy_id, as_of, offline)
        return recoverable_write(self.store, "strategy.review.save", self._save_review, request_id,
                                 context={"performance": performance, "signature": signature}, **inputs)

    def _save_review(self, tx, strategy_id, kind, as_of, content, offline, previous_id, performance, signature):
        strategy = tx.get("strategy", strategy_id)
        at = performance["as_of"]
        require(self._report_signature(tx, strategy, at) == signature, "strategy changed during review; retry", "busy")
        require(previous_id is None or tx.get("strategy_review", previous_id)["strategy_id"] == strategy_id,
                "previous review belongs to a different strategy")
        require(previous_id is None or not is_period(tx.get("strategy_review", previous_id)["snapshot"]),
                "use the original period window to revise a period report")
        start = (content or {}).get("start")
        execution = self._execution_summary(tx, strategy_id, at, start=timestamp(start) if start is not None else None)
        return tx.add("strategy_review", strategy_id=strategy_id, kind=kind, created_at=self.now(), as_of=at, signature=signature,
                      previous_id=previous_id, content=content or {},
                      snapshot={"performance": performance, "execution": execution})

    def reviews(self, strategy_id=None, *, review_id=None):
        from .periods import status
        with self.store.transaction() as tx:
            if review_id is not None:
                row = tx.get("strategy_review", review_id)
                require(strategy_id is None or strategy_id == row["strategy_id"], "foreign review", "forbidden")
                return status(self, tx, row)
            filters = {"strategy_id": strategy_id} if strategy_id is not None else {}
            cache = {}
            return [status(self, tx, row, cache=cache) for row in tx.find("strategy_review", **filters)]

    def assess_strategy(self, strategy_id, as_of=None, *, offline=False):
        result = super().assess_strategy(strategy_id, as_of)
        policy = result["monitoring_policy"]
        if policy and policy["configuration"].get("max_position_weight") and result["business_status"] in {"active", "paused"}:
            perf = self.strategy_performance(strategy_id, as_of=as_of, offline=offline)
            self._add_concentration(result, perf, policy)
        return result

    def _add_concentration(self, result, perf, policy):
        if not policy or result["business_status"] not in {"active", "paused"}:
            return
        configured = policy["configuration"].get("max_position_weight")
        if not configured:
            return
        limit = Decimal(configured)
        total = Decimal(perf["current_value"]) if perf.get("current_value") is not None else None
        issues = []
        if total is None:
            issues.append({"code": "concentration_unavailable", "missing_prices": perf["missing_prices"]})
        elif total > 0:
            for position in perf["assets"]["positions"]:
                symbol = position["symbol"]
                weight = Decimal(perf["prices"][symbol]["price"]) * position["quantity"] / total
                if weight > limit:
                    issues.append({"code": "concentration_above_limit", "symbol": symbol,
                                   "weight": format(weight, ".8f"), "limit": configured})
        result["issues"].extend(self._format_issues(issues, {"id": result["strategy_id"]},
                                                  {"id": result["account_id"]}, result.get("as_of", perf["as_of"])))

    def daily_report(self, day, *, offline=False):
        report = super().daily_report(day)
        for strategy in report["strategies"]:
            perf = self.strategy_performance(strategy["strategy_id"], as_of=report["as_of"], offline=offline)
            strategy["valuation"] = {key: perf[key] for key in ("status", "reason_codes", "prices", "missing_prices")}
            strategy["valuation"].update({key: perf[key] for key in ("current_value", "ending_value", "profit",
                "net_cash_flow", "return_rate", "return_basis", "return_status", "missing_flow_valuations") if key in perf})
            self._add_concentration(strategy, perf, strategy["monitoring_policy"])
        return report
