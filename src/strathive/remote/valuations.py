"""Retry missing opening and handoff marks independently of webhook delivery."""
import logging
import threading

from strathive.core.rules import LedgerError

log = logging.getLogger(__name__)


class _PeriodicWorker:
    def __init__(self, app):
        self.app = app
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name=f"strathive-{type(self).__name__}", daemon=True)

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=15)

    def _loop(self):
        while not self._stop.is_set():
            try:
                self.run_once()
            except Exception:
                log.exception("valuation scan failed")
            self._stop.wait(900)


class ValuationWorker(_PeriodicWorker):
    def run_once(self):
        for strategy_id in self.app.pending_valuations():
            if self._stop.is_set():
                return
            try:
                plan = self.app.boundary_plan(strategy_id, incoming_only=True)
                if self._stop.is_set():
                    return
                marks = [plan['exit_prices'], *plan['prices'].values(), *plan['flow_prices'].values()]
                if not any(marks):
                    continue
                with self.app.store.transaction(write=True) as tx:
                    self.app._complete_boundaries(tx, plan)
                log.info("valuation backfill strategy=%s prices=%s", strategy_id,
                         sum(map(len, marks)))
            except LedgerError as exc:
                log.warning("valuation backfill strategy=%s error=%s", strategy_id, exc.code)
            except Exception:
                log.exception("valuation backfill failed strategy=%s", strategy_id)


class CloseWorker(_PeriodicWorker):
    """Independent bounded scans. Earlier history requires a steward's explicit backfill."""

    def _failure(self, account_id, code):
        with self.app.store.transaction(write=True) as tx:
            state = tx.find("close_generation", id=account_id)
            if not state and code is not None:
                tx.add("close_generation", id=account_id, generation=0, failure=code, checked_at=self.app.now())
            elif state and state[0]["failure"] != code:
                tx.update("close_generation", account_id, failure=code, checked_at=self.app.now())

    def run_once(self):
        from strathive.application import close_job
        from strathive.application.archive import cutoff, day_of
        accounts = self.app.accounts()
        if not accounts or self._stop.is_set():
            return
        try:
            sessions = close_job.calendar(self.app)
        except LedgerError as error:
            for account in accounts:
                self._failure(account["id"], error.code)
            return
        now = self.app.now()
        for account in accounts:
            if self._stop.is_set():
                return
            ident = account["id"]
            try:
                known = [day for day in sessions if account["opened_at"] <= cutoff(day) <= now]
                with self.app.store.transaction(write=True) as tx:
                    close_job.retain_calendar(tx, ident, list(sessions))
                    state = tx.get("close_generation", ident)
                    first = state["first_scheduled"]
                    if first is None and known:
                        first = known[-1]
                        tx.update("close_generation", ident, first_scheduled=first)
                    heads = {h["date"]: h for h in tx.find("close_head", account_id=ident)}
                # A manual history import never implicitly opts into backfilling later gaps.
                due = [d for d in known if (d >= first and d not in heads) or (d in heads and heads[d]["dirty"])]
                repairs = [d for d in known if d in heads and heads[d]["missing"] and d not in due]
                repairs.sort(key=lambda d: (heads[d]["attempt"], d))
                targets = sorted(set(due[-1:] + due[:3] + repairs[:2]))
                if targets:
                    todo = {d: sessions[d] for d in targets}
                    plan = close_job.prepare(self.app, ident, todo, stop=self._stop,
                                             expected_generation=state["generation"])
                    if self._stop.is_set():
                        return
                    with self.app.store.transaction(write=True) as tx:
                        close_job.publish(self.app, tx, plan, reason="scheduled close", origin="scheduled")
                if not self._stop.is_set():
                    uncovered = any(head["dirty"] and day not in sessions for day, head in heads.items())
                    self._failure(ident, "calendar_gap" if uncovered or day_of(now) > max(sessions) else None)
            except LedgerError as error:
                self._failure(ident, error.code)
                log.warning("close scan account=%s error=%s", ident, error.code)
            except Exception:
                self._failure(ident, "close_failed")
                log.exception("close scan failed account=%s", ident)
