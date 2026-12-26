"""Receive a post-opening execution fact which cannot yet be assigned to the ledger."""

from .instructions import trade_identity
from .requests import recoverable_write
from .rules import decimal, quantity, require, timestamp


class TradeFactUseCases:
    def receive_trade_fact(self, account_id, payload, *, source, reason, candidate_strategy_id=None,
                           external_trade_id=None, request_id=None):
        return recoverable_write(self.store, "trade.fact.receive", self._receive_fact, request_id, account_id=account_id,
                                 payload=payload, source=source, reason=reason, candidate_strategy_id=candidate_strategy_id,
                                 external_trade_id=external_trade_id)

    def _receive_fact(self, tx, account_id, payload, source, reason, candidate_strategy_id, external_trade_id):
        account = tx.get("account", account_id)
        required = {"security", "side", "count", "price", "effective_at"}
        optional = {"overrides", "reason", "note", "instruction_id", "instruction_revision_id"}
        require(isinstance(payload, dict) and required <= payload.keys() <= required | optional, "invalid trade fact")
        require(isinstance(source, str) and source.strip() and isinstance(reason, str) and reason.strip(),
                "source and reason are required")
        require(external_trade_id is None or (isinstance(external_trade_id, str) and external_trade_id.strip()),
                "invalid external trade ID")
        at = self._after_open(account, payload["effective_at"])
        if candidate_strategy_id is not None:
            require(tx.get("strategy", candidate_strategy_id)["account_id"] == account_id, "candidate strategy belongs to another account")
        if external_trade_id is not None:
            existing = tx.find("trade_fact", account_id=account_id, source=source, external_trade_id=external_trade_id)
            if existing:
                require(existing[0]["payload"] == payload, "external trade ID has different content", "request_conflict")
                return existing[0]
            posted = trade_identity(tx, {"account_id": account_id}, source, external_trade_id)
            if posted:
                self._require_matching_trade(tx, posted, payload)
                return {"resolved_trade_id": posted["id"], "already_posted": True}
        return tx.add("trade_fact", account_id=account_id, payload=payload, source=source, reason=reason,
                      candidate_strategy_id=candidate_strategy_id, external_trade_id=external_trade_id, occurred_at=at,
                      received_at=self.now())

    def _require_matching_trade(self, tx, posted, payload):
        event = tx.get("ledger_event", posted["id"])
        instrument = self._instrument(tx, payload["security"])
        require(posted["symbol"] == instrument["symbol"] and posted["side"] == payload["side"] and
                posted["quantity"] == quantity(payload["count"]) and
                decimal(posted["price"], "price") == decimal(payload["price"], "price") and
                event["effective_at"] == timestamp(payload["effective_at"]),
                "posted trade does not match the fact", "request_conflict")

    def trade_facts(self, account_id=None):
        with self.store.transaction() as tx:
            return tx.find("trade_fact", **({"account_id": account_id} if account_id is not None else {}))

    def resolve_trade_fact(self, fact_id, strategy_id, *, trade_id=None, request_id=None):
        return recoverable_write(self.store, "trade.fact.resolve", self._resolve_fact, request_id,
                                 fact_id=fact_id, strategy_id=strategy_id, trade_id=trade_id)

    def _resolve_fact(self, tx, fact_id, strategy_id, trade_id):
        fact = tx.get("trade_fact", fact_id)
        strategy = tx.get("strategy", strategy_id)
        require(strategy["account_id"] == fact["account_id"], "target strategy belongs to another account")
        if fact["resolved_trade_id"] is not None:
            posted = tx.get("trade", fact["resolved_trade_id"])
            require(posted["strategy_id"] == strategy_id and (trade_id is None or trade_id == posted["id"]),
                    "fact already resolved against a different trade", "ledger_conflict")
            return fact
        if trade_id is None:
            body = {"overrides": None, "note": "", **fact["payload"]}
            body["reason"] = body.get("reason") or fact["reason"]
            posted = self._record_trade(tx, strategy_id=strategy_id, **body, external_source=fact["source"],
                                        external_trade_id=fact["external_trade_id"])
            trade_id = posted["id"]
        else:
            posted = tx.get("trade", trade_id)
            require(posted["strategy_id"] == strategy_id, "posted trade belongs to a different strategy")
            self._require_matching_trade(tx, posted, fact["payload"])
            if fact["external_trade_id"] is not None:
                source, ident = fact["source"], fact["external_trade_id"]
                existing = trade_identity(tx, strategy, source, ident)
                require((existing is None or existing["id"] == trade_id) and
                        posted["external_trade_id"] in {None, ident} and posted["external_source"] in {None, source},
                        "external trade identity conflict", "request_conflict")
                tx.update("trade", trade_id, external_source=source, external_trade_id=ident)
        tx.add("trade_fact_link", account_id=fact["account_id"], fact_id=fact_id,
               trade_id=trade_id, recorded_at=self.now())
        return tx.update("trade_fact", fact_id, resolved_trade_id=trade_id)
