"""Reserved, append-only records. No inferred ownership for existing strategies."""
from .rules import require
from .strategies import version_at


def latest(tx, sid, kind):
    rows = tx.find("strategy_activity", strategy_id=sid, kind=kind)
    return max(rows, key=lambda r: r["id"], default=None)


def decision_owner(tx, strategy_id, *, as_of=None):
    if as_of is None:
        item = latest(tx, strategy_id, "decision_owner")
    else:
        rows = tx.range("strategy_activity", "received_at", None, as_of,
                        strategy_id=strategy_id, kind="decision_owner")
        item = rows[-1] if rows else None
    return item["evidence"]["owner"] if item else "legacy"


def incumbent(tx, sid):
    item = latest(tx, sid, "advisor_assignment")
    return item["evidence"]["agent"] if item and item["evidence"]["active"] else None


def record(tx, sid, now, source, kind, summary, **evidence):
    strategy = tx.get("strategy", sid)
    version = version_at(tx, strategy, now)
    return tx.add("strategy_activity", strategy_id=sid, source=source, kind=kind, summary=summary,
                  occurred_at=now, received_at=now, version_id=version["id"] if version else None,
                  evidence=evidence)


def assign(tx, sid, now, source, agent, active, *, claim_legacy=False):
    owner = decision_owner(tx, sid)
    # A pending legacy hire can be retired without ever changing ownership.
    require(owner == "user" or (owner == "legacy" and (not active or claim_legacy)),
            "requires user decision ownership", "forbidden")
    current = incumbent(tx, sid)
    retired = any(a["evidence"]["agent"] == agent for a in
                  tx.find("strategy_activity", strategy_id=sid, kind="advisor_retired"))
    if active:
        require(not retired, "retired identity", "forbidden")
        require(tx.get("strategy", sid)["status"] != "closed", "strategy closed")
        require(current in (None, agent), "another advisor is assigned", "revision_conflict")
        if not current:
            require(not any(a["evidence"]["agent"] == agent for a in
                            tx.find("strategy_activity", strategy_id=sid, kind="advisor_assignment")),
                    "retired identity", "forbidden")
            if owner == "legacy":
                record(tx, sid, now, source, "decision_owner", "用户增聘投资助理，由用户决策",
                       owner="user", agent=agent)
    # A timeout may let retirement arrive before activation. Fence this term even
    # when a newer term is already current, without clearing the newer assignment.
    if not active and current != agent and not retired:
        record(tx, sid, now, source, "advisor_retired", "撤销未完成任职", agent=agent)
    if (active and not current) or (not active and current == agent):
        record(tx, sid, now, source, "advisor_assignment", "聘用投资助理" if active else "结束任职",
               agent=agent, active=active)
    return dict(strategy_id=sid, advisor=incumbent(tx, sid))


def check_credentials(tx, principal):
    """Re-read ownership in the write transaction, including requests already in flight."""
    if principal.all_objects or len(principal.strategies) != 1:
        return
    sid, = principal.strategies
    if "strategy_assist" in principal.grants:
        require(decision_owner(tx, sid) == "user" and incumbent(tx, sid) == principal.name
                and tx.get("strategy", sid)["status"] != "closed", "inactive advisor", "forbidden")
    if principal.grants & {"strategy_decide", "strategy_edit"}:
        require(decision_owner(tx, sid) != "user", "user decisions only", "forbidden")
