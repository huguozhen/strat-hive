"""Retry missing opening and handoff marks independently of webhook delivery."""
import logging
import threading

from strathive.core.rules import LedgerError

log = logging.getLogger(__name__)


class ValuationWorker:
    def __init__(self, app):
        self.app = app
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="strathive-valuations", daemon=True)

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
