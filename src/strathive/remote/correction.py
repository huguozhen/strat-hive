"""Scoped correction previews. Replay facts without retrieving prices or publishing archives."""

from strathive.application.archive import day_of
from strathive.core.replay import cycle_id, snapshot_at
from strathive.core.rules import timestamp


def audit_view(row):
    """A strategy reader can check the receipt timestamps without seeing the account or recording identity."""
    result = {k: v for k, v in row.items() if k != "account_id"}
    for key in ("previous", "result"):
        if result.get(key):
            trade = dict(result[key])
            details = trade.pop("event_details", {})
            if details.get("recorded_at"):
                trade["recorded_at"] = details["recorded_at"]
            result[key] = trade
    return result


def correction_view(receipt, account_reader):
    """Apply the same field policy to returned, including pre-upgrade, write receipts."""
    def revision(r):
        return {k: v for k, v in r.items() if k != "evidence"}

    visible = dict(receipt)
    for key in ("before", "after"):
        state = dict(visible[key])
        if not account_reader:
            state["exit_marks"] = {sid: {k: v for k, v in mark.items() if k not in {"ledger_revision", "actor"}}
                                   for sid, mark in state["exit_marks"].items()}
        instructions = []
        for row in state["instructions"]:
            instructions.append(dict(row, revision_record=revision(row["revision_record"]),
                                     revisions=[revision(r) for r in row["revisions"]]))
        visible[key] = dict(state, instructions=instructions)
    return visible


def _cycle_ownership(tx, account_id, affected, symbols, earliest):
    """Index only relevant events using the same opening identities as the daily archive."""
    owners, movements = {}, {}

    def observe(event, trade, account, unallocated, strategies):
        if event is None:
            sids = affected
        else:
            sids = {event["strategy_id"], event["successor_strategy_id"]} & affected
        for sid in sids:
            holder = strategies[sid]
            for symbol in symbols:
                previous = owners.get((sid, symbol))
                current = holder.cycles.get(symbol)
                owners[sid, symbol] = current
                if not event or event["effective_at"] < earliest:
                    continue
                if trade and trade["symbol"] != symbol:
                    continue
                if not trade and event["kind"] != "close":
                    continue
                origin = current or previous
                if origin:
                    position = holder.balance.positions.get(symbol)
                    movements[event["id"], sid, symbol] = (
                        cycle_id(sid, symbol, origin), position.quantity if position else 0,
                        position.basis if position else 0,
                    )
    snapshot_at(tx, account_id, observer=observe)
    return movements


class CorrectionImpact:
    """Candidates are conservative. Only recalculation can establish the final changes in reported amounts."""

    def __init__(self, app, tx, account_id, affected, trade_id, changes):
        trade = tx.get("trade", trade_id)
        at = tx.get("ledger_event", trade_id)["effective_at"]
        dates = {at}
        symbols = {trade["symbol"]}
        if changes and "effective_at" in changes:
            dates.add(timestamp(changes["effective_at"]))
        if changes and "security" in changes:
            symbols.add(app._instrument(tx, changes["security"])["symbol"])
        self.earliest = min(dates)
        self.trade_id = trade_id
        self.args = (account_id, set(affected), symbols, self.earliest)
        self.original = _cycle_ownership(tx, *self.args)
        size = changes is None or bool(changes.keys() & {"effective_at", "security", "quantity", "side"})
        assets = size or bool(changes.keys() & {"price", "overrides"})
        heads = tx.range("close_head", "cutoff", self.earliest, None, account_id=account_id) if assets else []
        reports = []
        for row in tx.range("strategy_review", "as_of", self.earliest, None, strategy_id=affected):
            # Never pass through report body, research fields or the review's user-supplied content.
            start = row["snapshot"].get("window", {}).get("start")
            if not assets and start and max(dates) < start:
                continue
            reports.append(dict(review_id=row["id"], strategy_id=row["strategy_id"],
                                start=start, as_of=row["as_of"]))
        self.result = dict(earliest_at=self.earliest, effective_dates=sorted({day_of(d) for d in dates}),
                           symbols=sorted(symbols), strategy_ids=affected, shared_rounding_check=size,
                           asset_replay=assets, archive_dates=[r["date"] for r in heads], reports=reports)
        self.basis = [self.result, [(r["batch_id"], r["dirty"]) for r in heads]]

    def finish(self, tx):
        updated = _cycle_ownership(tx, *self.args) if self.result["asset_replay"] else self.original
        keys = {key for key in self.original.keys() | updated.keys()
                if key[0] == self.trade_id or self.original.get(key) != updated.get(key)}

        def affected(rows):
            return sorted({rows[k][0] for k in keys if k in rows})

        return dict(self.result, cycles_before=affected(self.original), cycles_after=affected(updated))
