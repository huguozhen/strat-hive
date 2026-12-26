"""Build outside write transactions. Publish one atomic, generation-checked set of closes."""
from collections import defaultdict
from decimal import Decimal, localcontext

from strathive.core.close_projection import Projection, cutoff, holdings
from strathive.core.rules import LedgerError, decimal, money_text, require, timestamp
from strathive.core.strategies import method_digest
from .archive import dates, day_of, totals


def calendar(app):
    sessions = app.data.calendar("SH")
    require(sessions and sessions == sorted(set(sessions)), "missing or invalid calendar", "source_unavailable")
    return {day: sessions[i - 1] if i else None for i, day in enumerate(sessions)}


def generation(tx, account_id):
    state = tx.find("close_generation", id=account_id)
    return state[0]["generation"] if state else 0


def preview(app, account_id, start_date, end_date, *, coverage=None):
    dates(start_date, end_date, limit=92)
    sessions = coverage or calendar(app)
    now = app.now()
    with app.store.transaction() as tx:
        account = tx.get("account", account_id)
        first_day = day_of(account["opened_at"])
        require(min(sessions) <= max(start_date, first_day) and end_date <= max(sessions),
                "calendar does not cover the request", "source_unavailable")
        selected = {d: p for d, p in sessions.items() if start_date <= d <= end_date and
                    account["opened_at"] <= cutoff(d) <= now}
        require(len(selected) <= 20, "backfill at most 20 sessions per request")
        rows = tx.range("close_head", "date", start_date, end_date, account_id=account_id)
        strategies = [s["id"] for s in tx.find("strategy", account_id=account_id)
                      if s["started_at"] <= cutoff(end_date)]
        basis = dict(account_id=account_id, generation=generation(tx, account_id),
                     ledger_revision=account["ledger_revision"], sessions=selected, start_date=start_date,
                     end_date=end_date, strategies=strategies, row_limit=len(strategies)*len(selected),
                     archived=[r["date"] for r in rows], pending=[r["date"] for r in rows if r["dirty"]],
                     missing=[r["date"] for r in rows if r["missing"]])
    return dict(basis, signature=method_digest(basis))


def _quotes(app, date, symbols, accepted):
    prices = {s: accepted[s] for s in symbols if s in accepted}
    needed = sorted(symbols.keys() - prices.keys())
    missing = {}
    if needed:
        try:
            result = app.data.close_prices(needed, date)
        except LedgerError as error:
            return prices, {symbol: error.code for symbol in needed}
        for symbol in needed:
            mark = result["prices"].get(symbol)
            if not mark:
                missing[symbol] = "missing_close"
                continue
            try:
                require(mark.get("symbol") == symbol and mark.get("kind") == "close" and
                        mark.get("currency") == "CNY" and mark.get("provider") and mark.get("adjustment") == "none"
                        and mark.get("session_date") == date and mark.get("retrieved_at")
                        and (not mark.get("as_of") or timestamp(mark["as_of"]) <= cutoff(date)),
                        "unusable close")
                decimal(mark.get("price"), "close price", positive=True)
            except LedgerError:
                missing[symbol] = "invalid_close"
                continue
            prices[symbol] = {k: mark[k] for k in ("symbol", "kind", "currency", "provider", "adjustment",
                                                   "session_date", "retrieved_at", "as_of", "price", "version") if k in mark}
    return prices, missing


def _metadata(app, tx, account, projection, sessions, known_at):
    """Only project the strategy's own status, method and trust. Keep account evidence separate."""
    result = defaultdict(dict)
    trust_at = app._trust_reader(tx, account, cutoff(max(sessions)), known_at)
    for sid, strategy in projection.strategies.items():
        states = tx.range("strategy_state_event", "effective_at", None, cutoff(max(sessions)), strategy_id=sid)
        versions = tx.range("strategy_version_event", "effective_at", None, cutoff(max(sessions)), strategy_id=sid)
        for day, previous in sessions.items():
            left = cutoff(previous) if previous else ""
            right = cutoff(day)
            if strategy["started_at"] > right or (strategy["closed_at"] and strategy["closed_at"] <= left):
                continue
            trust, _ = trust_at(right, strategy_id=sid)
            reasons = [name for name in ("pending_facts", "different", "pending_issues") if trust.get(name)]
            history = [r for r in states if r["effective_at"] <= right]
            timeline = [r for r in versions if r["effective_at"] <= right]
            result[day][sid] = dict(status=history[-1]["status"] if history else "unknown",
                                    states=[dict(at=s["effective_at"], status=s["status"]) for s in history
                                            if s["effective_at"] > left],
                                    version_id=timeline[-1]["version_id"] if timeline else None,
                                    versions=[dict(at=v["effective_at"], version_id=v["version_id"])
                                              for v in timeline if v["effective_at"] > left],
                                    provisional=bool(reasons), reasons=reasons)
    return result


def _end_value(cash, lots):
    return cash + sum(p["value"] for p in lots.values()) if all(p["value"] is not None for p in lots.values()) else None


def _money(cents):
    return money_text(cents) if cents is not None else None


def _strategy(projection, sid, day, previous, meta):
    point = projection.points[day]
    source = point["items"][sid]
    strategy = projection.strategies[sid]
    closing = source["closing"]
    left = cutoff(previous) if previous else ""
    right = cutoff(day)
    opening = projection.points.get(previous, {}).get("items", {}).get(sid)
    starts = opening is None
    if starts:
        opened_at, cash, lots = strategy["started_at"], source["initial_cash"], projection.entry[sid]
    else:
        opened_at, cash, lots = left, opening["cash"], opening["lots"]
    ended_at = strategy["closed_at"] if closing else right
    # A first available calendar date cannot stand in for an unknown earlier session.
    require(previous is not None or day_of(opened_at) == day,
            "missing previous session in the supplied calendar", "source_unavailable")
    initial = source["initial_capital"] if starts else _money(_end_value(cash, lots))
    terminal = closing["ending_value"] if closing else _money(_end_value(source["cash"], source["lots"]))
    events = [e for e in projection.actions[sid] if left < e["at"] <= right]
    flows = [{k: v for k, v in flow.items() if k not in {"actor", "reason"}} for flow in source["flows"]
             if left < flow["effective_at"] <= right]
    gains = totals(initial, terminal, flows)
    lifetime = totals(source["initial_capital"], terminal, source["flows"])
    daily = holdings(lots, source["lots"], events, point["cycles"], projection.instruments,
                     int(Decimal(terminal)*100) if terminal else None)
    independent = [e for e in events if e["cycle_id"] is None]
    net = sum(e["net"] for e in independent)
    fees = sum(e.get("fees", 0) for e in events) - sum(e["net"] for e in independent if e["kind"] == "fee")
    if gains["profit"] is not None:
        require(all(p["contribution"] is not None for p in daily)
                and Decimal(gains["profit"]) == Decimal(net)/100 + sum(Decimal(p["contribution"]) for p in daily),
                "daily attribution differs from ledger", "ledger_conflict")
    missing = sorted({p["symbol"] for p in daily if p["contribution"] is None})
    reasons = list(meta["reasons"])
    if missing:
        reasons.append("missing_price")
    if starts and any("conflicting_price" in (lot["mark"] or {}) for lot in lots.values()):
        reasons.append("opening_price_conflict")
        meta = dict(meta, provisional=True)
    if ((starts and source["opening_invalidated"]) or (closing and closing.get("invalidated_prices"))
            or any(f.get("invalidated_prices") for f in flows)):
        reasons.append("invalidated_carried_close")
    if gains["return_reason"]:
        reasons.append(gains["return_reason"])
    return dict(strategy_id=sid, date=day, previous_date=previous, cutoff=right,
                starts_strategy=starts, ends_strategy=bool(closing), opening_at=opened_at, ending_at=ended_at,
                opening_cash=money_text(cash), ending_cash=closing["returned_cash"] if closing else money_text(source["cash"]),
                closing_balance=money_text(source["cash"]), positions=daily, fees=money_text(fees),
                independent_cash=money_text(net), independent_events=[dict(e, net=money_text(e["net"])) for e in independent],
                flows=flows, missing=missing, since_start=lifetime, **gains, **{**meta, "reasons": reasons})


def _calculate(projection, sessions, metadata, prices, missing):
    for day in projection.points:
        projection.price(day, prices[day])
    computed = []
    for day, previous in sorted(sessions.items()):
        point = projection.points[day]
        left = cutoff(previous) if previous else ""
        flows = [dict(event_id=e["event_id"], at=e["at"], amount=money_text(e["delta"]))
                 for e in projection.organization if left < e["at"] <= cutoff(day)]
        items = {sid: _strategy(projection, sid, day, previous, meta) for sid, meta in metadata[day].items()}
        positions = [dict(symbol=s, **{**lot, "value": _money(lot["value"])}) for s, lot in sorted(point["lots"].items())]
        unpriced = missing[day]
        total = _money(_end_value(point["cash"], point["lots"]))
        if total:
            require(Decimal(total) == Decimal(point["free"])/100 +
                    sum(Decimal(row["ending_value"]) for row in items.values() if not row["ends_strategy"]),
                    "account differs from allocated strategy values", "ledger_conflict")
        summary = dict(cash=money_text(point["cash"]), unallocated_cash=money_text(point["free"]),
                       total_assets=total, positions=positions, external_flows=flows, missing=unpriced,
                       opening_prices=prices.get(previous, {}), algorithm="close_v1", market="SH")
        computed.append(dict(date=day, previous_date=previous, cutoff=cutoff(day), prices=prices[day],
                             account=summary, rows=items, missing=bool(unpriced or missing.get(previous))))
    return computed


def prepare(app, account_id, sessions, *, expected_generation=None, correction=None, stop=None, coverage=None):
    """Make a bounded replay plan. Network calls and valuation are outside the ledger transaction."""
    require(sessions and len(sessions) <= 20, "no completed closes, or too many sessions")
    marks = set(sessions) | {day for day in sessions.values() if day}
    known_at = app.now()
    require(cutoff(max(sessions)) <= known_at, "cannot archive future close")
    with app.store.transaction() as tx:
        account = tx.get("account", account_id)
        epoch = generation(tx, account_id)
        require(expected_generation is None or expected_generation == epoch, "preview expired", "revision_conflict")
        require(cutoff(min(sessions)) >= account["opened_at"], "close precedes account")
        projection = Projection(tx, account, marks)
        metadata = _metadata(app, tx, account, projection, sessions, known_at)
        heads = tx.find("close_head", account_id=account_id, date=sorted(marks))
        previous = {b["date"]: b for b in tx.find("close_batch", id=[h["batch_id"] for h in heads])}
        accepted = {day: dict(row["prices"]) for day, row in previous.items()}
        # A correction can move an entire holding away from a date and back.
        # Recover the latest accepted price per symbol, even across empty revisions.
        lookup = [d for d, point in projection.points.items()
                  if point["lots"].keys() - accepted.get(d, {}).keys()]
        if lookup:
            for row in reversed(tx.find("close_batch", account_id=account_id, date=lookup)):
                for symbol, mark in row["prices"].items():
                    accepted.setdefault(row["date"], {}).setdefault(symbol, mark)
            # Reverse backfills may have published just the following opening.
            opening_dates = [d for d in lookup if d not in previous and
                             projection.points[d]["lots"].keys() - accepted.get(d, {}).keys()]
            if opening_dates:
                for row in reversed(tx.find("close_batch", account_id=account_id, previous_date=opening_dates)):
                    for symbol, mark in row["account"]["opening_prices"].items():
                        accepted.setdefault(row["previous_date"], {}).setdefault(symbol, mark)
    if correction:
        day, symbol, mark, revision = correction
        require(day in previous and previous[day]["revision"] == revision, "close changed", "revision_conflict")
        require(symbol in projection.points[day]["lots"], "security not held at close")
        accepted[day] = {**accepted[day], symbol: mark}
    prices, missing = {}, {}
    for day, point in sorted(projection.points.items()):
        require(not stop or not stop.is_set(), "worker stopped", "busy")
        if day not in sessions and day in previous:
            # Only repairing the original close can change an already published opening.
            prices[day] = {s: accepted[day][s] for s in point["lots"] if s in accepted[day]}
            missing[day] = {s: "prior_missing" for s in point["lots"].keys() - prices[day].keys()}
        else:
            prices[day], missing[day] = _quotes(app, day, point["lots"], accepted.get(day, {}))
    with localcontext() as ctx:
        ctx.prec = 50
        batches = _calculate(projection, sessions, metadata, prices, missing)
    return dict(account_id=account_id, generation=epoch, known_at=app.now(), revision=account["ledger_revision"],
                batches=batches, coverage=list(coverage) if coverage else None)


def _owners(record):
    return {(p["symbol"], event["event_id"]): c["id"] for p in record["positions"]
            for c in p["cycles"] for event in c["events"]}


def _persist(tx, prior, day, record, known_at, origin):
    signature = method_digest(record)
    saved = tx.get("strategy_close", prior) if prior else None
    if saved and saved["signature"] == signature:
        return saved["id"]
    before = _owners(saved["record"]) if saved else {}
    after = _owners(record)
    lineage = [dict(symbol=key[0], event_id=key[1], previous=before.get(key), current=after.get(key))
               for key in sorted(before.keys() | after.keys()) if saved and before.get(key) != after.get(key)]
    return tx.add("strategy_close", strategy_id=record["strategy_id"], date=day, known_at=known_at,
                  revision=saved["revision"]+1 if saved else 1, origin=origin, signature=signature,
                  record=record, lineage=lineage)["id"]


def retain_calendar(tx, ident, sessions):
    """Retain only an observed contiguous source range. Never infer closures across a gap."""
    state = tx.find("close_generation", id=ident)
    prior = state[0]["sessions"] if state else None
    if prior == sessions:
        return
    if prior:
        require(sessions[0] <= prior[-1] and sessions[-1] >= prior[0],
                "new calendar range disconnected from retained dates", "source_unavailable")
        sessions = sorted([d for d in prior if d < sessions[0] or d > sessions[-1]] + sessions)
        if prior == sessions:
            return
        changes = sorted(set(prior).symmetric_difference(sessions))
        if changes and changes[0] <= prior[-1]:
            tx.invalidate_closes(ident, cutoff(changes[0]))
            # A retired session has no new close to publish. Unselect it without
            # deleting immutable revisions. Later sessions now need a new opening.
            removed = sorted(set(prior) - set(sessions))
            for head in tx.find("close_head", account_id=ident, date=removed):
                tx.remove("close_head", head["id"])
            # If the calendar is corrected again, resume the old revision chain
            # and ensure the worker revisits it even before first_scheduled.
            added = sorted(set(sessions) - set(prior))
            restored = {r["date"]: r for r in tx.find("close_batch", account_id=ident, date=added)}
            for day, row in restored.items():
                tx.add("close_head", account_id=ident, date=day, cutoff=row["cutoff"], batch_id=row["id"],
                       previous_date=row["previous_date"], dirty=1, missing=0, attempt=0)
    if state:
        tx.update("close_generation", ident, sessions=sessions)
    else:
        tx.add("close_generation", id=ident, generation=0, sessions=sessions)


def publish(app, tx, plan, *, reason, origin="reconstructed"):
    ident, epoch = plan["account_id"], plan["generation"]
    require(generation(tx, ident) == epoch and tx.get("account", ident)["ledger_revision"] == plan["revision"],
            "facts changed during valuation; retry", "revision_conflict")
    now = app.now()
    if plan["coverage"]:
        retain_calendar(tx, ident, plan["coverage"])
    published = []
    for batch in plan["batches"]:
        day = batch["date"]
        heads = tx.find("close_head", account_id=ident, date=day)
        old = tx.get("close_batch", heads[0]["batch_id"]) if heads else None
        prior = dict(old["strategy_rows"]) if old else {}
        if old:
            # A calendar revision can move the final day of a strategy away and back.
            restored = [sid for sid in batch["rows"] if str(sid) not in prior]
            if restored:
                for historical in tx.find("strategy_close", date=day, strategy_id=restored):
                    prior[str(historical["strategy_id"])] = historical["id"]
        kind = "recalculated" if old else origin
        keys = {str(sid): _persist(tx, prior.get(str(sid)), day, record, plan["known_at"], kind)
                for sid, record in batch["rows"].items()}
        signature = method_digest([batch["account"], batch["prices"], batch["previous_date"], keys])
        same = old and old["signature"] == signature
        if same:
            row = old
        else:
            row = tx.add("close_batch", account_id=ident, date=day, previous_date=batch["previous_date"],
                         cutoff=batch["cutoff"], revision=old["revision"]+1 if old else 1,
                         previous_id=old["id"] if old else None, known_at=plan["known_at"], created_at=now,
                         actor="system" if origin == "scheduled" else app.actor, reason=reason,
                         ledger_revision=plan["revision"], origin=kind,
                         account=batch["account"], prices=batch["prices"], strategy_rows=keys, signature=signature)
            if not old or old["prices"] != batch["prices"]:
                # The next day's opening and any previously missing daily returns must be rechecked.
                for head in tx.find("close_head", account_id=ident, previous_date=day):
                    carried = tx.get("close_batch", head["batch_id"])["account"]["opening_prices"]
                    if carried != batch["prices"]:
                        tx.update("close_head", head["id"], dirty=1)
        fields = dict(batch_id=row["id"], dirty=0, missing=int(batch["missing"]),
                      previous_date=batch["previous_date"], attempt=epoch+1)
        if heads:
            tx.update("close_head", heads[0]["id"], **fields)
        else:
            tx.add("close_head", account_id=ident, date=day, cutoff=batch["cutoff"], **fields)
        published.append(dict(date=day, revision=row["revision"], changed=not bool(same), missing=batch["missing"]))
    if tx.find("close_generation", id=ident):
        tx.update("close_generation", ident, generation=epoch+1, failure=None, checked_at=now)
    else:
        tx.add("close_generation", id=ident, generation=1, checked_at=now)
    return dict(account_id=ident, published=published)


def run(app, account_id, start_date, end_date):
    """Backfill a bounded interval in a local/offline application."""
    coverage = calendar(app)
    plan = preview(app, account_id, start_date, end_date, coverage=coverage)
    work = prepare(app, account_id, plan["sessions"], expected_generation=plan["generation"], coverage=coverage)
    with app.store.transaction(write=True) as tx:
        return publish(app, tx, work, reason="backfill")
