"""The exit decision stays attached to the original strategy and its ledger."""
from decimal import Decimal

from .instructions import OPEN
from .replay import snapshot_at
from .rules import money, money_text, require, to_cents
from .strategies import check_revision


def handoff_chain(tx, strategy_id):
    affected = []
    while strategy_id:
        require(strategy_id not in affected, "cyclic handoff", "ledger_conflict")
        affected.append(strategy_id)
        closing = tx.find("ledger_event", strategy_id=strategy_id, kind="close")
        strategy_id = closing[0]["successor_strategy_id"] if closing else None
    return affected


def exit_mark(tx, strategy_id, at=None):
    events = tx.find("strategy_state_event", strategy_id=strategy_id, status="liquidating")
    if not events or (at and events[0]["effective_at"] > at):
        return None
    event = events[0]
    row = tx.find("strategy_exit_snapshot", state_event_id=event["id"])[-1]
    value = None
    if not tx.find("exit_cutoff", id=event["id"]) and tx.find(
            "ledger_event", strategy_id=strategy_id, effective_at=event["effective_at"]):
        # On a legacy ledger an event with the same instant may be on either side.
        return {**row, "value": None, "effective_at": event["effective_at"], "reason": event["reason"],
                "order_unknown": True}
    if not row["missing"]:
        market = sum((Decimal(row["prices"][p["symbol"]]["price"]) * p["quantity"]
                      for p in row["positions"]), Decimal(0))
        value = money_text(money(row["cash"], "cash") + to_cents(market))
    return {**row, "value": value, "effective_at": event["effective_at"], "reason": event["reason"]}


def save_exit(tx, event, assets, prices, actor, now, revision):
    rows = tx.find("strategy_exit_snapshot", state_event_id=event["id"])
    symbols = {p["symbol"] for p in assets["positions"]}
    return tx.add("strategy_exit_snapshot", state_event_id=event["id"], revision=len(rows) + 1,
                  actor=actor, recorded_at=now, ledger_revision=revision, cash=assets["cash"],
                  positions=assets["positions"], prices={k: {"valuation_rule": "exit_v1", **prices[k]}
                                                        for k in sorted(symbols & prices.keys())},
                  missing=sorted(symbols - prices.keys()))


class Liquidation:
    def _liquidate(self, tx, strategy_id, expected_revision, reason, *, at, prices, ledger_revision):
        strategy = tx.get("strategy", strategy_id)
        check_revision(strategy, expected_revision)
        require(reason.strip(), "liquidation requires a reason")
        require(strategy["status"] in {"active", "paused"} and strategy["started_at"] <= at,
                "only active or paused strategies may enter liquidation", "ledger_conflict")
        account = tx.get("account", strategy["account_id"])
        require(account["ledger_revision"] == ledger_revision, "ledger changed during pricing", "busy")
        events = tx.find("ledger_event", account_id=account["id"])
        require(all(row["effective_at"] <= at for row in events), "future ledger events", "ledger_conflict")
        assets = account["current"]["strategies"][str(strategy_id)]
        event = self._state(tx, strategy_id, "liquidating", at, self.now(), reason)
        # State IDs and ledger-event IDs are unrelated. Persist the last included event
        # even if it is later voided. A later same-instant sale belongs to liquidation.
        tx.add("exit_cutoff", id=event["id"], event_id=events[-1]["id"] if events else 0)
        updated = tx.update("strategy", strategy_id, status="liquidating", revision=strategy["revision"] + 1)
        save_exit(tx, event, assets, prices, self.actor, self.now(), ledger_revision)
        cancelled, suspended = self._limit_exit_orders(tx, updated, assets, cancel_all=strategy["status"] == "paused")
        return {**updated, "exit": exit_mark(tx, strategy_id), "cancelled_instruction_ids": cancelled,
                "suspended_instruction_ids": suspended,
                "notice": "清仓不可逆。请核对券商未成交委托，策略清空后仍需确认结束。"}

    def _limit_exit_orders(self, tx, strategy, assets, *, cancel_all=False):
        remaining = {p["symbol"]: p["quantity"] for p in assets["positions"]}
        cancelled, suspended = [], []
        for order in tx.find("instruction", strategy_id=strategy["id"], status=sorted(OPEN)):
            view = self._instruction_view(tx, order, self.now())
            if view["status"] not in OPEN:
                continue
            symbol = order["symbol"]
            left = remaining.get(symbol, 0) - view["remaining_quantity"]
            if not cancel_all and order["side"] == "sell" and left >= 0:
                remaining[symbol] = left
                continue
            if order["side"] == "sell":
                reason = "清仓期间请核对持仓和券商挂单，修订或撤回该指令"
                now = self.now()
                self._instruction_event(tx, order, view["revision_record"], "exit_suspend", now, reason)
                updated = tx.update("instruction", order["id"], status="suspended", revision=order["revision"] + 1)
                self._emit_instruction(tx, updated, "instruction.suspended", now, "system", reason)
                suspended.append(order["id"])
                continue
            self._change_instruction(tx, order["id"], "cancel", order["revision"],
                                     "清仓核对，请检查券商挂单", None, self.actor, {})
            cancelled.append(order["id"])
        return cancelled, suspended

    def _after_fill_change(self, tx, account_id, strategy_id):
        # A correction can change a downstream handoff, even in a different strategy.
        account = tx.get("account", account_id)
        for ident in handoff_chain(tx, strategy_id):
            strategy = tx.get("strategy", ident)
            mark = exit_mark(tx, ident)
            if not mark:
                continue
            if not mark.get("order_unknown"):
                cutoff = tx.find("exit_cutoff", id=mark["state_event_id"])
                boundary = snapshot_at(tx, account_id, mark["effective_at"],
                                       event_id=cutoff[0]["event_id"] if cutoff else None)["strategies"][str(ident)]
                if any(mark[k] != boundary[k] for k in ("cash", "positions")):
                    save_exit(tx, {"id": mark["state_event_id"]}, boundary, mark["prices"],
                              self.actor, self.now(), account["ledger_revision"])
            if strategy["status"] == "liquidating":
                self._limit_exit_orders(tx, strategy, account["current"]["strategies"][str(ident)])
