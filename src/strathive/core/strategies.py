"""Editable strategy definitions, immutable releases and effective run versions."""

from datetime import datetime, timezone
import json

from .requests import recoverable_write
from .rules import require, timestamp, quantity


def utc_now():
    return datetime.now(timezone.utc)


def check_revision(row, expected):
    if expected is not None:
        require(expected == row["revision"], f"record changed (current revision {row['revision']})", "revision_conflict")


def definition_payload(data):
    if data is None:
        return {}
    require(isinstance(data, dict) and data.keys() <= {"body", "parameters", "resources"},
            "definition supports body, parameters and resources")
    require(isinstance(data.get("body", ""), str), "definition body must be text")
    require(isinstance(data.get("parameters", {}), dict), "definition parameters must be an object")
    resources = data.get("resources", [])
    require(isinstance(resources, list), "definition resources must be an array")
    for item in resources:
        require(isinstance(item, dict) and {"purpose", "uri"} <= item.keys() <= {"purpose", "uri", "revision", "digest"},
                "resource requires purpose and uri, with optional revision and digest")
        require(all(isinstance(value, str) and value.strip() for value in item.values()),
                "resource values must be nonempty text")
    json.dumps(data, allow_nan=False)
    return data


def resolve_version(tx, strategy_id, version=None):
    tx.get("strategy", strategy_id)
    if version is None:
        versions = tx.find("strategy_version", strategy_id=strategy_id)
        return max(versions, key=lambda row: row["number"], default=None)
    matches = tx.find("strategy_version", strategy_id=strategy_id, number=quantity(version))
    require(matches, "strategy version does not exist", "not_found")
    return matches[0]


def version_events(tx, run_id, as_of=None):
    events = tx.find("run_version_event", run_id=run_id)
    return sorted((e for e in events if as_of is None or e["effective_at"] <= as_of),
                  key=lambda e: (e["effective_at"], e["id"]))


def version_at(tx, run, as_of=None):
    if run["status"] == "draft":
        ident = run["strategy_version_id"] if as_of is None else None
    else:
        history = version_events(tx, run["id"], as_of)
        ident = history[-1]["version_id"] if history else None
    return tx.get("strategy_version", ident) if ident is not None else None


def record_start_version(tx, run, at, now):
    if run["strategy_version_id"] is not None:
        tx.add("run_version_event", run_id=run["id"], version_id=run["strategy_version_id"],
               effective_at=at, recorded_at=now, source="start", reason="")


def state_at(tx, run, at):
    if run["started_at"] is None or at < run["started_at"]:
        return "draft"
    if run["closed_at"] is not None and at >= run["closed_at"]:
        return "closed"
    history = [e for e in tx.find("run_state_event", run_id=run["id"])
               if e["effective_at"] <= at]
    event = max(history, key=lambda e: (e["effective_at"], e["id"]), default=None)
    return event["status"] if event else None


class StrategyUseCases:
    def create_strategy(self, title, description="", *, definition=None):
        require(isinstance(title, str) and bool(title.strip()), "name is required")
        require(isinstance(description, str), "description must be text")
        now = self.now()
        with self.store.transaction(write=True) as tx:
            strategy = tx.add("strategy", name=title.strip(), description=description,
                              definition=definition_payload(definition), revision=1, created_at=now, updated_at=now)
            return {**strategy, "versioning_enabled": False, "version": None}

    @staticmethod
    def _present_strategy(tx, strategy):
        latest = resolve_version(tx, strategy["id"])
        fields = ("name", "description", "definition")
        return {**strategy, "versioning_enabled": latest is not None, "version": latest,
                "has_unpublished_changes": latest is not None and any(strategy[k] != latest[k] for k in fields)}

    def strategies(self, strategy_id=None):
        with self.store.transaction() as tx:
            if strategy_id is not None:
                return self._present_strategy(tx, tx.get("strategy", strategy_id))
            return [self._present_strategy(tx, row) for row in tx.find("strategy")]

    def edit_strategy(self, strategy_id, title=None, description=None, *, definition=None, expected_revision=None):
        with self.store.transaction(write=True) as tx:
            row = tx.get("strategy", strategy_id)
            check_revision(row, expected_revision)
            changes = {}
            if title is not None:
                require(isinstance(title, str) and bool(title.strip()), "name is required")
                changes["name"] = title.strip()
            if description is not None:
                require(isinstance(description, str), "description must be text")
                changes["description"] = description
            if definition is not None:
                changes["definition"] = definition_payload(definition)
            if any(row[k] != value for k, value in changes.items()):
                row = tx.update("strategy", strategy_id, **changes, updated_at=self.now(), revision=row["revision"] + 1)
            return self._present_strategy(tx, row)

    def create_version(self, strategy_id, *, reason="", expected_revision=None, request_id=None, first=False,
                       review_id=None):
        return recoverable_write(self.store, "strategy.version.create", self._publish_version, request_id,
                                 strategy_id=strategy_id, reason=reason, expected_revision=expected_revision, first=first, review_id=review_id)

    def _publish_version(self, tx, strategy_id, reason, expected_revision, first, review_id):
        strategy = tx.get("strategy", strategy_id)
        check_revision(strategy, expected_revision)
        latest = resolve_version(tx, strategy_id)
        require(not first or latest is None, "versioning is already enabled", "ledger_conflict")
        require(isinstance(reason, str), "reason must be text")
        if review_id is not None:
            review = tx.get("run_review", review_id)
            require(tx.get("run", review["run_id"])["strategy_id"] == strategy_id, "review belongs to another strategy")
        now = self.now()
        version = tx.add("strategy_version", strategy_id=strategy_id, number=1 if latest is None else latest["number"] + 1,
                         created_at=now, name=strategy["name"], description=strategy["description"],
                         definition=strategy["definition"], reason=reason, source="created", review_id=review_id)
        tx.update("strategy", strategy_id, revision=strategy["revision"] + 1, updated_at=now)
        return version

    def versions(self, strategy_id, version=None):
        with self.store.transaction() as tx:
            if version is not None:
                return resolve_version(tx, strategy_id, version)
            tx.get("strategy", strategy_id)
            return sorted(tx.find("strategy_version", strategy_id=strategy_id), key=lambda row: row["number"])

    def run_versions(self, run_id):
        with self.store.transaction() as tx:
            run = tx.get("run", run_id)
            return self._run_version_timeline(tx, run)

    @staticmethod
    def _run_version_timeline(tx, run):
        return [{**event, "version": tx.get("strategy_version", event["version_id"])}
                for event in version_events(tx, run["id"])]

    def apply_run_version(self, run_id, version, *, effective_at=None, reason="", review_id=None,
                          expected_revision=None, request_id=None):
        return recoverable_write(self.store, "run.version.apply", self._apply_run_version, request_id, run_id=run_id,
                                 version=version, effective_at=effective_at, reason=reason, review_id=review_id,
                                 expected_revision=expected_revision)

    def _apply_run_version(self, tx, run_id, version, effective_at, reason, review_id, expected_revision):
        run = tx.get("run", run_id)
        check_revision(run, expected_revision)
        require(run["status"] in {"draft", "active", "paused"}, "closed runs cannot apply a version", "ledger_conflict")
        selected = resolve_version(tx, run["strategy_id"], quantity(version))
        require(isinstance(reason, str), "reason must be text")
        if review_id is not None:
            require(tx.get("run_review", review_id)["run_id"] == run_id, "review belongs to a different run")
        if run["status"] == "draft":
            require(effective_at is None and review_id is None, "draft selection takes effect at startup")
            updated = tx.update("run", run_id, strategy_version_id=selected["id"], revision=run["revision"] + 1)
            return {**updated, "version": selected}
        now = self.now()
        at = now if effective_at is None else timestamp(effective_at)
        latest = version_events(tx, run_id)
        require(run["started_at"] <= at <= now and timestamp(selected["created_at"]) <= at,
                "version time must be within the run and at or after publication", "ledger_conflict")
        require(not latest or latest[-1]["effective_at"] <= at,
                "version time precedes the last change", "ledger_conflict")
        require(at == now or bool(reason.strip()), "backdated version applications require a reason")
        if latest and latest[-1]["version_id"] == selected["id"]:
            return {**latest[-1], "version": selected, "run_revision": run["revision"]}
        event = tx.add("run_version_event", run_id=run_id, version_id=selected["id"], effective_at=at,
                       recorded_at=now, source="applied", reason=reason, review_id=review_id)
        tx.update("run", run_id, revision=run["revision"] + 1)
        return {**event, "version": selected, "run_revision": run["revision"] + 1}
