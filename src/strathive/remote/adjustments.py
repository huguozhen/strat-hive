"""Account-side receipt writes and independently authorized, non-financial evidence."""

from typing import Literal, TypedDict

from pydantic import with_config

from strathive.application.review_costs import receipt_preview
from strathive.core.adjustments import issue_history, present
from strathive.core.rules import require, timestamp

from .pagination import page
from .research_inputs import Number
from .schemas import Amount, Count, Day, Security, Time, STRICT


@with_config(STRICT)
class ReceiptFees(TypedDict, total=False):
    commission: Amount
    stamp_duty: Amount
    transfer_fee: Amount


@with_config(STRICT)
class Allocation(TypedDict):
    trade_id: Number
    fees: ReceiptFees


class AdjustmentTools:
    def trade_fee_preview(self, strategy_id: int, broker_order: str, reference: str,
                          trade_ids: list[Number], totals: ReceiptFees, allocations: list[Allocation] | None = None):
        """核对一张脱敏券商委托的成交和分项费用。未指定分摊时按成交额试分，不作订正。"""
        with self.app.store.transaction() as tx:
            self.principal.strategy(tx, strategy_id)
            return receipt_preview(tx, strategy_id, trade_ids, broker_order, reference, totals, allocations)

    def asset_adjustment_record(self, strategy_id: int,
                                kind: Literal["dividend", "tax", "income", "fee", "bonus", "split", "consolidation"],
                                effective_at: Time, source: str, reference: str, expected_revision: int, request_id: str,
                                amount: Amount | None = None, security: Security | None = None,
                                record_date: Day | None = None, ex_date: Day | None = None,
                                entitled_quantity: Count | None = None, changed_quantity: Count | None = None,
                                dividend_id: int | None = None):
        """凭唯一回单行入账。分红和送转拆合填证券、登记日及归属数量，补税指向原分红。
        金额、增减量均填正数。现金收付、送转拆合按实际发生时间生效。无法归属时改用 issue_record。"""
        self.principal.account(self._strategy(strategy_id)["account_id"])
        args = dict(strategy_id=strategy_id, kind=kind, effective_at=effective_at, source=source,
                    reference=reference, expected_revision=expected_revision, amount=amount, security=security,
                    record_date=record_date, ex_date=ex_date, entitled_quantity=entitled_quantity,
                    changed_quantity=changed_quantity, dividend_id=dividend_id)
        return self._write("adjustment.record", request_id, args, lambda app, tx: app.record_adjustment(**args),
                           catalog=False)

    def asset_adjustment_void(self, strategy_id: int, event_id: int, expected_revision: int,
                              reason: str, request_id: str):
        """凭更正依据作废权益或独立收付。保留原回单。依赖未解除或重放失败时整笔回滚。"""
        self.principal.account(self._strategy(strategy_id)["account_id"])
        args = dict(strategy_id=strategy_id, event_id=event_id, expected_revision=expected_revision, reason=reason)
        return self._write("adjustment.void", request_id, args, lambda app, tx: app.void_adjustment(**args),
                           catalog=False)

    def _receipt_scope(self, account_id, strategy_id):
        require((account_id is None) != (strategy_id is None), "choose account or strategy")
        if account_id is not None:
            require("account_read" in self.principal.grants, "account_read required", "forbidden")
            self.principal.account(account_id)
            return account_id, True
        strategy = self._strategy(strategy_id)
        require(strategy["account_id"] is not None, "strategy has not started")
        return strategy["account_id"], "account_read" in self.principal.grants and self._account_view(strategy)

    def asset_adjustment_query(self, strategy_id: int | None = None, account_id: int | None = None,
                               start: Time | None = None, end: Time | None = None,
                               limit: int = 50, cursor: str | None = None):
        """按实际收付或数量变动时间查询有效记录。账户读者另可见已作废的记录及依据。"""
        account_id, full = self._receipt_scope(account_id, strategy_id)
        filters = ["adjustments", account_id, strategy_id, full, start, end]
        start = timestamp(start) if start else None
        end = timestamp(end) if end else self.app.now()
        require(not start or start <= end, "invalid period")
        scope = {"account_id": account_id}
        if strategy_id is not None:
            scope["strategy_id"] = strategy_id
        with self.app.store.transaction() as tx:
            records = [present(e) for e in tx.range("ledger_event", "effective_at", start, end,
                                                   kind="adjustment", **scope)]
            if full:
                for void in tx.find("adjustment_void", **scope):
                    if (start or "") <= void["previous"]["effective_at"] <= end:
                        detail = {k: void[k] for k in ("reason", "actor", "recorded_at")}
                        records.append(dict(present(void["previous"]), void=detail))
            else:
                records = [{k: v for k, v in row.items() if k not in {"account_id", "actor", "reference", "source"}}
                           for row in records]
        records.sort(key=lambda r: (r["effective_at"], r["event_id"]))
        items = [dict(r, status="void" if "void" in r else "posted") for r in records]
        return page(self, items, filters, items, limit, cursor)

    def issue_record(self, kind: Literal["correction", "entitlement", "reconciliation", "unassigned", "other"],
                     source: str, reference: str, occurred_at: Time, reason: str, evidence: str, request_id: str,
                     strategy_id: int | None = None, account_id: int | None = None,
                     symbol: Security | None = None, supersedes_id: int | None = None):
        """登记有凭据的待核事项。经理或助理只能提交本策略线索。管家可用新凭据取代旧记录。"""
        require((account_id is None) != (strategy_id is None), "choose account or strategy")
        steward = "account_write" in self.principal.grants
        is_lead = not steward and "instruction_record" not in self.principal.grants
        require(steward or supersedes_id is None, "only steward can replace evidence", "forbidden")
        if strategy_id is not None:
            account_id = self._strategy(strategy_id)["account_id"]
            require(account_id is not None, "strategy has not started")
            if steward:
                self.principal.account(account_id)
        else:
            require(not is_lead, "strategy required", "forbidden")
            self.principal.account(account_id)
        args = dict(strategy_id=strategy_id, account_id=account_id, source=source, reference=reference,
                    kind=kind, occurred_at=occurred_at, reason=reason, evidence=evidence, symbol=symbol,
                    is_lead=is_lead, supersedes_id=supersedes_id)

        def record(app, tx):
            row = app._record_issue(tx, **args)
            return dict(id=row["id"], strategy_id=strategy_id, recorded_at=row["recorded_at"],
                        status="lead" if is_lead else "pending")

        return self._write("issue.record", request_id, args, record, catalog=False)

    def issue_resolve(self, account_id: int, issue_id: int, outcome: Literal["verified", "withdrawn"],
                      evidence: str, request_id: str):
        """管家凭核对结论或撤销凭据解除待核，不会自动更改账本资产。"""
        self.principal.account(account_id)
        args = dict(account_id=account_id, issue_id=issue_id, outcome=outcome, evidence=evidence)
        return self._write("issue.resolve", request_id, args, lambda app, tx: app._resolve_issue(tx, **args),
                           catalog=False)

    def issue_query(self, strategy_id: int | None = None, account_id: int | None = None,
                    as_of: Time | None = None, known_at: Time | None = None, include_resolved: bool = False,
                    limit: int = 50, cursor: str | None = None):
        """按业务截止和资料截止查看线索及待核记录。单策略不返回账户、凭据或其他策略信息。"""
        account_id, full = self._receipt_scope(account_id, strategy_id)
        now = self.app.now()
        at = timestamp(as_of) if as_of else now
        known = timestamp(known_at) if known_at else now
        require(at <= now and known <= now, "future cutoff")
        with self.app.store.transaction() as tx:
            rows = [row for row in issue_history(tx, account_id, known, strategy_id)
                    if row["occurred_at"] <= at and (include_resolved or row["resolution"] is None)]
        rows.sort(key=lambda r: (r["occurred_at"], r["id"]))
        items = []
        for row in rows:
            if not full and row["strategy_id"] != strategy_id:
                continue
            status = (row["resolution"] or {}).get("outcome") or ("lead" if row["is_lead"] else "pending")
            fields = row if full else {k: row[k] for k in ("id", "kind", "symbol", "occurred_at", "recorded_at")}
            items.append(dict(fields, status=status))
        filters = ["issues", account_id, strategy_id, full, as_of, known_at, include_resolved]
        return page(self, items, filters, items, limit, cursor)
