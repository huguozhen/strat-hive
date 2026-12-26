"""Offline history and explicitly authorized archive operations. Never fetch data on a read."""
from typing import Literal

from strathive.application import archive, close_job
from strathive.core.rules import decimal, require
from .pagination import page as _page
from .schemas import Amount, Day


def _basis(records):
    return [[r["date"], r["revision"], r["is_current"], r["pending_recalculation"], r["withdrawn"]]
            for r in records]


class ArchiveTools:
    def position_history(self, strategy_id: int, start_date: Day, end_date: Day, symbol: str | None = None,
                         revision: int | None = None, limit: int = 30, cursor: str | None = None):
        """按首末交易日查已归档的策略资产和分证券贡献。指定 revision 时仅查一天。symbol 使用完整市场代码。"""
        with self.app.store.transaction() as tx:
            self.principal.strategy(tx, strategy_id)
            rows = archive.history(tx, strategy_id, start_date, end_date, revision)
        if symbol:
            rows = [dict(r, positions=[p for p in r["positions"] if p["symbol"] == symbol]) for r in rows]
        scope = ["positions", strategy_id, start_date, end_date, symbol, revision]
        return _page(self, rows, scope, _basis(rows), limit, cursor)

    def position_cycles(self, strategy_id: int, start_date: Day, end_date: Day, symbol: str | None = None,
                        cycle_id: str | None = None, status: Literal["all", "open", "closed"] = "all",
                        limit: int = 20, cursor: str | None = None, view: Literal["full", "summary"] = "full"):
        """查持仓或收到后续权益的轮次。summary 返回起止、数量、区间和累计盈亏。full 的 additions/reductions 仅统计开仓后买入、清仓前卖出的成交笔数，不能推断决策次数。"""
        with self.app.store.transaction() as tx:
            self.principal.strategy(tx, strategy_id)
            rows = archive.history(tx, strategy_id, start_date, end_date)
            gaps, missing = archive.coverage(tx, strategy_id, start_date, end_date, rows)
        require(not any(r["stale"] for r in rows), "pending recalculation", "revision_conflict")
        # Do not present a shorter window as if it covered the requested period.
        groups = [] if gaps else [g for g in archive.cycles(rows, summary=view == "summary")
                  if (not symbol or symbol == g["symbol"])
                  and (not cycle_id or cycle_id == g["id"])
                  and status in ("all", "closed" if g["ending_at"] else "open")]
        scope = ["cycles", strategy_id, start_date, end_date, symbol, cycle_id, status]
        if view != "full":
            scope.append(view)
        result = _page(self, groups, scope, [_basis(rows), gaps, missing], limit, cursor)
        return dict(result, covered_dates=[r["date"] for r in rows], missing_dates=missing, reasons=gaps,
                    coverage="partial" if gaps else "complete" if rows else "unavailable",
                    lineage=[item for r in rows for item in r["lineage"] if not symbol or item["symbol"] == symbol])

    def account_history(self, account_id: int, start_date: Day, end_date: Day, revision: int | None = None,
                        limit: int = 30, cursor: str | None = None):
        """查询账户收盘核对依据、未分配余额、外部资金流、价格版本和任务状态，不包含研究正文。"""
        self.principal.account(account_id)
        archive.dates(start_date, end_date)
        with self.app.store.transaction() as tx:
            tx.get("account", account_id)
            state = tx.find("close_generation", id=account_id)
            heads = tx.range("close_head", "date", start_date, end_date, account_id=account_id)
            if revision is not None:
                require(start_date == end_date, "specify one date for a historical revision")
                rows = tx.find("close_batch", account_id=account_id, date=start_date, revision=revision)
                require(rows, "close revision not found", "not_found")
            else:
                rows = tx.find("close_batch", id=[h["batch_id"] for h in heads])
        current = {h["date"]: h["batch_id"] for h in heads}
        dirty = {h["date"] for h in heads if h["dirty"]}
        result = []
        for row in sorted(rows, key=lambda r: r["date"]):
            row.pop("strategy_rows")
            result.append(dict(row, **archive.revision_status(current.get(row["date"]), row["id"],
                                                               row["date"] in dirty)))
        page = _page(self, result, ["account", account_id, start_date, end_date, revision], _basis(result), limit, cursor)
        return dict(page, worker={k: state[0][k] for k in ("failure", "checked_at", "first_scheduled")} if state else None)

    def archive_preview(self, account_id: int, start_date: Day, end_date: Day):
        """预览历史回填或重算涉及的交易日和已知缺口。每批至多 20 个交易日，不写档案。"""
        self.principal.account(account_id)
        return close_job.preview(self.app, account_id, start_date, end_date)

    def archive_apply(self, account_id: int, start_date: Day, end_date: Day, expected_signature: str,
                      request_id: str):
        """按 archive_preview 的签名回填或重算，不改账本资产、不重发历史消息。"""
        self.principal.account(account_id)
        args = dict(account_id=account_id, start_date=start_date, end_date=end_date, expected_signature=expected_signature)

        def prepare():
            coverage = close_job.calendar(self.app)
            selection = close_job.preview(self.app, account_id, start_date, end_date, coverage=coverage)
            require(expected_signature == selection["signature"], "archive preview changed", "revision_conflict")
            return dict(plan=close_job.prepare(self.app, account_id, selection["sessions"],
                                               expected_generation=selection["generation"], coverage=coverage))

        return self._write("archive.apply", request_id, args, lambda app, tx, plan: close_job.publish(
            app, tx, plan, reason="authorized backfill"), prepare, catalog=False)

    def archive_correct(self, account_id: int, session_date: Day, symbol: str, price: Amount, source: str,
                        reason: str, expected_revision: int, request_id: str):
        """凭来源、理由和账户档案版本显式订正单只持仓收盘价。保留原版，不修改成交、调资或交接价。"""
        self.principal.account(account_id)
        require(source.strip() and reason.strip() and len(source) <= 256 and len(reason) <= 1024,
                "provide source and reason")
        value = str(decimal(price, "close price", positive=True))
        args = dict(account_id=account_id, session_date=session_date, symbol=symbol, price=value,
                    source=source, reason=reason, expected_revision=expected_revision)

        def prepare():
            with self.app.store.transaction() as tx:
                heads = tx.find("close_head", account_id=account_id, date=session_date)
                require(heads, "close not found", "not_found")
            quote = dict(symbol=symbol, price=value, currency="CNY", adjustment="none", kind="close",
                         source="manual", provider=source, session_date=session_date, retrieved_at=self.app.now())
            return dict(plan=close_job.prepare(self.app, account_id, {session_date: heads[0]["previous_date"]},
                                               correction=(session_date, symbol, quote, expected_revision)))

        return self._write("archive.correct", request_id, args, lambda app, tx, plan: close_job.publish(
            app, tx, plan, reason=reason), prepare, catalog=False)
