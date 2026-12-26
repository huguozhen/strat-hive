"""Role-scoped investment assistant tools. All user decisions enter via the user bridge."""
from typing import Literal

from strathive.core import advisory, ownership
from strathive.core.advisory_review import review, save
from strathive.core.rules import LedgerError, require, timestamp

from .schemas import Amount, Count, ReviewContent, Security, Side, Time


class AdvisoryTools:
    def advisory_note(self, strategy_id: int, summary: str, request_id: str, user_view: str = "",
                      evidence: list[str] | None = None, counterargument: str = "", next_check: str = "",
                      check_at: Time | None = None, intent_id: int | None = None, revision: int | None = None):
        """保存本策略研究记录。用户观点与助理意见分开，附证据来源、反证、待核问题和时间。不会确认决定或启动调度。"""
        self._strategy(strategy_id)
        args = dict(strategy_id=strategy_id, source=self.principal.name, summary=summary, user_view=user_view,
                    evidence=evidence or [], counterargument=counterargument, next_check=next_check,
                    check_at=check_at, intent_id=intent_id, revision=revision)
        return self._write("advisory.note", request_id, args, lambda app, tx: advisory.note(app, tx, **args))

    def advisory_check(self, strategy_id: int, security: Security, side: Side, quantity: Count, price: Amount,
                       request_id: str, intent_id: int | None = None, expected_revision: int | None = None,
                       thesis: str = "", invalidation: str = "", counterargument: str = "",
                       evidence: list[str] | None = None, valid_until: Time | None = None, offline: bool = False):
        """按情景价留存一次复核。重算须带 intent_id 和 expected_revision。试算价不代表限价，不发指令。"""
        args = dict(strategy_id=strategy_id, source=self.principal.name, security=security, side=side, count=quantity,
                    price=price, intent_id=intent_id, expected_revision=expected_revision, thesis=thesis,
                    invalidation=invalidation, counterargument=counterargument, evidence=evidence or [],
                    valid_until=valid_until)

        def eligible(tx):
            self._research_scope(tx, strategy_id)
            strategy = advisory.user_strategy(tx, strategy_id)
            if "strategy_assist" not in self.principal.grants:
                require(self.principal.all_objects and not ownership.incumbent(tx, strategy_id),
                        "use the assigned advisor for this check", "forbidden")
            return strategy

        def prepare():
            # Read only this strategy's holdings. A missing/dropped quote must never turn
            # into a zero valuation. Final holdings and rates come from the write transaction.
            with self.app.store.transaction() as tx:
                strategy = eligible(tx)
                if strategy["account_id"] is None:
                    return {"prices": {}}
                assets = tx.get("account", strategy["account_id"])["current"]["strategies"][str(strategy_id)]
                symbols = [p["symbol"] for p in assets["positions"]]
                if security not in symbols:
                    from strathive.core.research import security as is_symbol
                    if is_symbol(security):
                        symbols.append(security)
            try:
                prices = self.app.data.quotes(symbols, offline=offline)["prices"] if symbols else {}
            except LedgerError:
                prices = {}
            return {"prices": prices}

        def commit(app, tx, prices):
            eligible(tx)
            return advisory.check(app, tx, **args, prices=prices)

        # A matching request can return a private receipt before either prepare or commit runs.
        with self.app.store.transaction() as tx:
            eligible(tx)
        return self._write("advisory.check", request_id, {**args, "offline": offline}, commit, prepare)

    def advisory_query(self, strategy_id: int, intent_id: int | None = None, start: Time | None = None,
                       as_of: Time | None = None):
        """查研究、意图修订、用户表态、执行及成交关联。期间按发生时间统计，迟报和补述单列。"""
        with self.app.store.transaction() as tx:
            self._research_scope(tx, strategy_id)
            return review(self.app, tx, strategy_id, timestamp(start) if start else None,
                          timestamp(as_of) if as_of else self.app.now(), intent_id)

    def advisory_review_save(self, strategy_id: int, start: Time, as_of: Time, request_id: str,
                             period: Literal["daily", "weekly", "monthly", "ad_hoc"] = "weekly",
                             content: ReviewContent | None = None, previous_id: int | None = None, offline: bool = False,
                             expected_signature: str | None = None, series: str | None = None):
        """保存期间复盘和截至期末的累计绩效。按固定起止时间防重。更正时引用上次报告 previous_id。"""
        strategy = self._strategy(strategy_id)
        start, end = timestamp(start), timestamp(as_of)
        require(start <= end <= self.app.now(), "invalid or future review period")
        require(not content or not set(content) & {"start", "period", "advisory"}, "use top-level review period")
        if series is not None:
            from strathive.application.periods import window
            require(expected_signature, "read performance_period first")
            scope = window(self.app.now(), start, end, series=series)
            return self._period_save(strategy_id, request_id, scope, dict(content or {}, start=start, period=period),
                                     previous_id, expected_signature, advisory=True)
        args = dict(strategy_id=strategy_id, start=start, as_of=end, period=period, content=content or {},
                    previous_id=previous_id, offline=offline, expected_signature=expected_signature)

        def prepare():
            performance, signature = self.app._performance(strategy_id, end, offline)
            return dict(performance=performance, signature=signature)

        row = self._write("advisory.review", request_id, args,
                          lambda app, tx, **values: save(app, tx, **args, **values), prepare)
        return self._review_view(strategy, row)
