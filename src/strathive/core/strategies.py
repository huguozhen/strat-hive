"""Independent strategies with immutable, immediately effective methods."""

from datetime import datetime, timezone
import json

from hashlib import sha256
from .rules import require, quantity


def utc_now():
    return datetime.now(timezone.utc)


def check_revision(row, expected):
    if expected is not None:
        require(expected == row["revision"], f"record changed (current revision {row['revision']})", "revision_conflict")


def method_digest(data):
    return sha256(json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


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


def version_events(tx, strategy_id, as_of=None):
    events = tx.find("strategy_version_event", strategy_id=strategy_id)
    return sorted((e for e in events if as_of is None or e["effective_at"] <= as_of),
                  key=lambda e: (e["effective_at"], e["id"]))


def version_at(tx, strategy, as_of=None):
    history = version_events(tx, strategy["id"], as_of)
    ident = history[-1]["version_id"] if history else None
    return tx.get("strategy_version", ident) if ident is not None else None


def state_at(tx, strategy, at):
    if strategy["started_at"] is None or at < strategy["started_at"]:
        return "draft"
    if strategy["closed_at"] is not None and at >= strategy["closed_at"]:
        return "closed"
    history = [e for e in tx.find("strategy_state_event", strategy_id=strategy["id"])
               if e["effective_at"] <= at]
    event = max(history, key=lambda e: (e["effective_at"], e["id"]), default=None)
    return event["status"] if event else None


class StrategyUseCases:
    def _draft(self, tx, title, description, definition):
        require(isinstance(title, str) and title.strip(), "name is required")
        require(isinstance(description, str), "description must be text")
        now = self.now()
        return tx.add("strategy", name=title.strip(), description=description, definition=definition,
                      purpose="normal", status="draft", revision=1, created_at=now, updated_at=now)

    def create_strategy(self, title, description=""):
        with self.store.transaction(write=True) as tx:
            return {**self._draft(tx, title, description, {}), "version": None}

    def _commit_method(self, tx, strategy, reason, source, *, restored=None, review_id=None):
        ident = strategy["id"]
        require(reason and reason.strip(), "method changes require a reason")
        if review_id is not None:
            require(tx.get("strategy_review", review_id)["strategy_id"] == ident, "foreign review")
        now = strategy["updated_at"]
        latest = resolve_version(tx, ident)
        prior = version_events(tx, ident)
        require(not prior or prior[-1]["effective_at"] <= now, "version time conflict", "ledger_conflict")
        version = tx.add("strategy_version", strategy_id=ident, number=1 if not latest else latest["number"] + 1,
                         created_at=now, created_by=self.actor, name=strategy["name"], description=strategy["description"],
                         definition=strategy["definition"], reason=reason, source=source, review_id=review_id,
                         restored_from_version_id=restored)
        tx.add("strategy_version_event", strategy_id=ident, version_id=version["id"], effective_at=now,
               recorded_at=now, source=source, reason=reason, review_id=review_id)
        return version

    def edit_strategy(self, strategy_id, title=None, description=None, *, definition=None, expected_revision=None,
                      restore_version=None, reason="", review_id=None):
        with self.store.transaction(write=True) as tx:
            row = tx.get("strategy", strategy_id)
            check_revision(row, expected_revision)
            require(row["status"] in {"draft", "active", "paused"}, "strategy is frozen", "ledger_conflict")
            changes = {}
            if title is not None:
                require(isinstance(title, str) and title.strip(), "name is required")
                changes["name"] = title.strip()
            if description is not None:
                require(isinstance(description, str), "description must be text")
                changes["description"] = description
            restored = None
            if restore_version is not None:
                require(definition is None and not changes, "restore only replaces the method")
                original = resolve_version(tx, strategy_id, restore_version)
                definition, restored = original["definition"], original["id"]
            if definition is not None:
                changes["definition"] = definition_payload(definition)
            require(changes, "no updates")
            changes = {k: v for k, v in changes.items() if method_digest(row[k]) != method_digest(v)}
            if changes:
                row = tx.update("strategy", strategy_id, **changes, updated_at=self.now(), revision=row["revision"] + 1)
                if "definition" in changes:
                    self._commit_method(tx, row, reason, "restore" if restored else "update",
                                        restored=restored, review_id=review_id)
            return {**row, "version": version_at(tx, row)}

    def fork_strategy(self, source_strategy_id, title, *, from_version=None, from_revision=None, description=""):
        require((from_version is None) != (from_revision is None), "choose one source snapshot")
        with self.store.transaction(write=True) as tx:
            parent = tx.get("strategy", source_strategy_id)
            require(parent["purpose"] != "carryover", "cannot fork a carryover")
            check_revision(parent, from_revision)
            source = resolve_version(tx, source_strategy_id, from_version) if from_version is not None else parent
            definition = source["definition"]
            require(definition, "empty method; create a blank strategy")
            child = self._draft(tx, title, description, definition)
            version = self._commit_method(tx, child, "Fork", "fork")
            origin = tx.add("strategy_origin", strategy_id=child["id"], source_strategy_id=source_strategy_id,
                            source_version_id=source["id"] if from_version is not None else None,
                            source_revision=from_revision, created_at=child["created_at"], created_by=self.actor,
                            snapshot_digest=method_digest(definition))
            return {**child, "version": version, "origin": origin}

    def versions(self, strategy_id, version=None):
        with self.store.transaction() as tx:
            if version is not None:
                return resolve_version(tx, strategy_id, version)
            tx.get("strategy", strategy_id)
            return sorted(tx.find("strategy_version", strategy_id=strategy_id), key=lambda row: row["number"])

    def strategy_versions(self, strategy_id):
        with self.store.transaction() as tx:
            strategy = tx.get("strategy", strategy_id)
            return self._strategy_version_timeline(tx, strategy)

    @staticmethod
    def _strategy_version_timeline(tx, strategy):
        return [{**event, "version": tx.get("strategy_version", event["version_id"])}
                for event in version_events(tx, strategy["id"])]
