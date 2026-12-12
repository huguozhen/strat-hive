"""Performance and review snapshots using the existing market data module."""

from datetime import datetime, time
from decimal import Decimal
from hashlib import sha256
import json

from strathive.core.replay import snapshot_at
from strathive.core.requests import recoverable_write
from strathive.core.rules import SHANGHAI, LedgerError, money, money_text, require, timestamp

from .valuation import market_values


class ReportUseCases:
    @staticmethod
    def _report_signature(tx, run):
        account = tx.get("account", run["account_id"])
        ident = run["id"]
        material = [account["ledger_revision"], run["revision"],
                    tx.find("instruction", run_id=ident), tx.find("run_activity", run_id=ident),
                    tx.find("run_monitoring_policy", run_id=ident),
                    tx.find("reconciliation", account_id=account["id"]),
                    [(fact["id"], fact["resolved_trade_id"]) for fact in tx.find("trade_fact", account_id=account["id"])]]
        return sha256(json.dumps(material, sort_keys=True, ensure_ascii=False).encode()).hexdigest()

    def _performance_context(self, run_id, at):
        with self.store.transaction() as tx:
            run = tx.get("run", run_id)
            account = tx.get("account", run["account_id"])
            started = run["started_at"] is not None and run["started_at"] <= at
            current = snapshot_at(tx, account["id"], at) if started else None
            versions = [event for event in self._run_version_timeline(tx, run) if event["effective_at"] <= at]
            assessment = self._assess(tx, run, at) if started else None
            return run, current, versions, assessment, self._report_signature(tx, run)

    def _prices_for(self, symbols, at, *, live, offline):
        if not symbols:
            return {}
        if live:
            priced = self.data.quotes(symbols, offline=offline)["prices"]
            return {symbol: value for symbol, value in priced.items() if value["freshness"] == "current" and
                    value.get("as_of") and timestamp(value["as_of"]) <= at}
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

    def _performance(self, run_id, as_of, offline):
        at = timestamp(as_of) if as_of is not None else self.now()
        require(at <= self.now(), "performance cannot be calculated in the future")
        for _ in range(2):
            run, current, versions, assessment, signature = self._performance_context(run_id, at)
            assets = current["runs"][str(run_id)] if current else None
            symbols = [row["symbol"] for row in assets["positions"]] if assets and not assets["closing"] else []
            prices = self._prices_for(symbols, at, live=as_of is None, offline=offline)
            with self.store.transaction() as tx:
                if self._report_signature(tx, tx.get("run", run_id)) == signature:
                    break
        else:
            raise LedgerError("busy", "run changed during valuation; retry")
        market = market_values(current, prices)[1][str(run_id)] if current else 0
        return self._performance_values(run, assets, versions, assessment, at, prices, market), signature

    @staticmethod
    def _performance_values(run, assets, versions, assessment, at, prices, market):
        opening = assets["initial_capital"] if assets else None
        closing = assets["closing"] if assets else None
        missing = sorted(row["symbol"] for row in assets["positions"] if row["symbol"] not in prices) if assets else []
        end_value = None
        reasons = []
        if assets is None:
            reasons.append("run_not_started")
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
                end_value = money_text(money(assets["cash"], "run cash") + market)
        profit = None
        rate = None
        if not reasons:
            base = Decimal(opening)
            delta = Decimal(end_value) - base
            profit = format(delta, ".2f")
            if base > 0:
                rate = format(delta / base, ".8f")
            else:
                reasons.append("zero_initial_capital")
        trust = assessment["ledger_trust"] if assessment else None
        completeness = ("unavailable" if profit is None else "provisional" if trust and
                        (trust["pending_facts"] or trust["different"]) else "calculated")
        points = ([{"kind": "opening", "at": run["started_at"], "assets": opening}] if assets else [])
        points.extend({"kind": "version", "at": e["effective_at"], "event": e} for e in versions)
        points.append({"kind": "ending" if closing else "valuation", "at": run["closed_at"] if closing else at, "assets": end_value, "profit": profit})
        return {"run_id": run["id"], "as_of": at, "rule_version": 1, "return_basis": "since_run_opening", "opening_value": opening,
                "ending_value" if closing else "current_value": end_value, "profit": profit, "return_rate": rate,
                "status": completeness, "reason_codes": reasons, "missing_prices": missing, "prices": prices,
                "assets": assets, "ledger_trust": trust, "version_timeline": versions,
                "timeline": sorted(points, key=lambda item: item["at"])}

    def run_performance(self, run_id, *, as_of=None, offline=False):
        return self._performance(run_id, as_of, offline)[0]

    def _execution_summary(self, tx, run_id, at, start=None):
        trades = self._trade_list(tx, run_id=run_id, start=start, end=at)
        instructions = [self._instruction_view(tx, row, at) for row in tx.find("instruction", run_id=run_id)
                        if (start is None or start <= row["created_at"]) and row["created_at"] <= at]
        trade_ids = {row["id"] for row in trades}
        plans = {row["id"]: row for row in instructions}
        for trade in trades:
            plan_id = trade.get("instruction_id")
            if plan_id is not None and plan_id not in plans:
                plans[plan_id] = self._instruction_view(tx, tx.get("instruction", plan_id), at)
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
                "activities": [row for row in tx.find("run_activity", run_id=run_id) if (start is None or start <= row["occurred_at"]) and row["occurred_at"] <= at]}

    def save_review(self, run_id, *, kind="review", as_of=None, content=None, offline=False,
                    previous_id=None, request_id=None):
        require(kind in {"review", "performance"} and (content is None or isinstance(content, dict)),
                "invalid review kind or content")
        inputs = dict(run_id=run_id, kind=kind, as_of=as_of, content=content, offline=offline, previous_id=previous_id)
        previous = self._recover("run.review.save", inputs, request_id)
        if previous is not None:
            return previous
        performance, signature = self._performance(run_id, as_of, offline)
        return recoverable_write(self.store, "run.review.save", self._save_review, request_id,
                                 context={"performance": performance, "signature": signature}, **inputs)

    def _save_review(self, tx, run_id, kind, as_of, content, offline, previous_id, performance, signature):
        run = tx.get("run", run_id)
        require(self._report_signature(tx, run) == signature, "run changed during review; retry", "busy")
        require(previous_id is None or tx.get("run_review", previous_id)["run_id"] == run_id,
                "previous review belongs to a different run")
        at = performance["as_of"]
        start = (content or {}).get("start")
        execution = self._execution_summary(tx, run_id, at, start=timestamp(start) if start is not None else None)
        return tx.add("run_review", run_id=run_id, kind=kind, created_at=self.now(), as_of=at, signature=signature,
                      previous_id=previous_id, content=content or {},
                      snapshot={"performance": performance, "execution": execution})

    def reviews(self, run_id=None, *, review_id=None):
        with self.store.transaction() as tx:
            if review_id is not None:
                row = tx.get("run_review", review_id)
                return {**row, "stale": row["signature"] != self._report_signature(tx, tx.get("run", row["run_id"]))}
            filters = {"run_id": run_id} if run_id is not None else {}
            return [{**row, "stale": row["signature"] != self._report_signature(tx, tx.get("run", row["run_id"]))}
                    for row in tx.find("run_review", **filters)]

    def assess_run(self, run_id, as_of=None, *, offline=False):
        result = super().assess_run(run_id, as_of)
        policy = result["monitoring_policy"]
        if policy and policy["configuration"].get("max_position_weight") and result["business_status"] in {"active", "paused"}:
            perf = self.run_performance(run_id, as_of=as_of, offline=offline)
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
        result["issues"].extend(self._format_issues(issues, {"id": result["run_id"]},
                                                  {"id": result["account_id"]}, result.get("as_of", perf["as_of"])))

    def daily_report(self, day, *, offline=False):
        report = super().daily_report(day)
        for run in report["runs"]:
            perf = self.run_performance(run["run_id"], as_of=report["as_of"], offline=offline)
            run["valuation"] = {key: perf[key] for key in ("status", "reason_codes", "prices", "missing_prices")}
            run["valuation"].update({key: perf[key] for key in ("current_value", "ending_value", "profit") if key in perf})
            self._add_concentration(run, perf, run["monitoring_policy"])
        return report
