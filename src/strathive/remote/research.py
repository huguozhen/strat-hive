"""Strategy-only research. Account scope and execution grants do not grant research access."""
from strathive.core import ownership, research, research_history
from strathive.core.rules import LedgerError, require

from .pagination import page
from .research_inputs import HypothesisOperation, HypothesisRecord, Number
from .schemas import Time


def can_research(principal, strategy_id):
    return "strategy_read" in principal.grants and (
        strategy_id in principal.strategies or
        (principal.all_objects and "strategy_manage" in principal.grants))


class ResearchTools:
    def _research_scope(self, tx, sid):
        require(can_research(self.principal, sid), "private strategy scope required", "forbidden")
        ownership.check_credentials(tx, self.principal)
        return self.principal.strategy(tx, sid)

    def _research_page(self, sid, kind, number, symbol, start, as_of, limit, cursor, due=False, tracking=None):
        require(1 <= limit <= 100, "invalid page size")
        with self.app.store.transaction() as tx:
            self._research_scope(tx, sid)
            items, executions = research_history.query(tx, sid, self.app.now(), kind, number, symbol,
                                                        start, as_of, due, tracking)
        scope = [sid, kind, number, symbol, start, as_of, due, tracking]
        result = page(self, items, scope, [items, executions], limit, cursor)
        focus = {d["decision_id"] for d in result["items"]} if kind == "decision" else set()
        return dict(result, strategy_id=sid, executions=[e for k, e in executions.items() if k in focus])

    def decision_query(self, strategy_id: int, decision_id: Number | None = None, symbol: str | None = None,
                       start: Time | None = None, as_of: Time | None = None,
                       limit: int = 50, cursor: str | None = None):
        """查本策略决策及修订、证据、分拆指令与去重实成。用 cursor 续查同一版本。"""
        return self._research_page(strategy_id, "decision", decision_id, symbol, start, as_of, limit, cursor)

    def hypothesis_query(self, strategy_id: int, hypothesis_id: Number | None = None, symbol: str | None = None,
                         start: Time | None = None, as_of: Time | None = None, due_only: bool = False,
                         tracking: str | None = None, limit: int = 50, cursor: str | None = None):
        """查本策略假设、采纳与验证历史。due_only 返回跟踪中到期未核验的判断，含空仓。"""
        return self._research_page(strategy_id, "hypothesis", hypothesis_id, symbol, start, as_of,
                                   limit, cursor, due_only, tracking)

    def hypothesis_record(self, strategy_id: int, operation: HypothesisOperation,
                          record: HypothesisRecord, request_id: str):
        """假设建档、从决策提取、补证、登记发布、验证或改变跟踪状态。更新须带假设号和当前修订。"""
        def eligible(tx):
            strategy = self._research_scope(tx, strategy_id)
            if self.principal.grants & {"strategy_decide", "strategy_assist"}:
                require(strategy["status"] != "closed", "strategy closed", "forbidden")
            else:
                require(strategy["status"] == "closed" and operation in {"verify", "observe", "evidence"}
                        and record.get("inputs"), "archive review with evidence only", "forbidden")

        with self.app.store.transaction() as tx:
            eligible(tx)

        def write(app, tx):
            eligible(tx)
            return research.hypothesis(app, tx, strategy_id, self.principal.name, operation, record)

        inputs = dict(strategy_id=strategy_id, operation_name=operation, record=record)
        return self._write("hypothesis.record", request_id, inputs, write, catalog=False)

    def decision_link(self, strategy_id: int, trade_id: Number, decision_id: Number | None,
                      decision_revision: Number | None, reason: str, request_id: str,
                      expected_link_id: Number | None = None):
        """确认或修订自主经理决策与直录成交的关联。解除时决定编号和修订均传 null。"""
        with self.app.store.transaction() as tx:
            self._research_scope(tx, strategy_id)
        args = dict(strategy_id=strategy_id, trade_id=trade_id, decision_id=decision_id,
                    decision_revision=decision_revision, reason=reason, expected_link_id=expected_link_id)
        return self._write("decision.link", request_id, args,
                           lambda app, tx: research.link(app, tx, self.principal.name, **args), catalog=False)

    def _research_prices(self, sid, symbols):
        """Reuse current cached quotes only. A quote gap cannot block an otherwise valid instruction."""
        with self.app.store.transaction() as tx:
            if "owner_bridge" in self.principal.grants:
                strategy = self.principal.strategy(tx, sid)
            else:
                strategy = self._research_scope(tx, sid)
            symbols = set(symbols)
            if strategy["account_id"]:
                account = tx.get("account", strategy["account_id"])
                symbols.update(p["symbol"] for p in account["current"]["strategies"][str(sid)]["positions"])
            symbols = sorted(s for s in symbols if research.security(s))
        try:
            prices = self.app.data.quotes(symbols, offline=True)["prices"] if symbols else {}
            return dict(prices={s: prices[s] for s in symbols if s in prices})
        except LedgerError:
            return dict(prices={})

    def _research_order(self, method, request_id, sid, args, decision, decision_id, decision_revision):
        if decision is decision_id is decision_revision is None:
            return self._command(method, request_id, **args)
        with self.app.store.transaction() as tx:
            self._research_scope(tx, sid)
        symbols = [decision["symbol"]] if decision else []
        inputs = dict(args, decision=decision, decision_id=decision_id, decision_revision=decision_revision)

        def apply(app, tx, prices):
            return research.manager_order(app, tx, method, args, sid, decision, decision_id, decision_revision, prices)
        return self._write(method, request_id, inputs, apply, lambda: self._research_prices(sid, symbols))
