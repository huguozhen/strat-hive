"""Per-agent grants and token registry for the business service."""
from dataclasses import dataclass, field
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import tempfile

from strathive import settings
from strathive.core.rules import LedgerError, require

# Grant names are what deployers hand out; each expands to the business tools it allows.
GRANTS = {
    "market_read": frozenset({"security_lookup", "data_capabilities", "market_snapshot", "intraday_bars",
                              "history_bars", "reference_quote", "market_calendar", "market_close",
                              "history_export", "history_export_status", "market_bars"}),
    "market_watch": frozenset({"market_watch_set", "market_watch_status"}),
    "run_read": frozenset({"run_query", "trade_query", "instruction_query", "valuation_query",
                           "run_performance", "review_query", "event_feed"}),
    # Strategy agents decide: propose, revise and withdraw instructions. They never record fills.
    "run_decide": frozenset({"run_activity_add", "instruction_submit", "instruction_revise", "instruction_note",
                             "instruction_transition"}),
    # The steward records what the person did: fills, refusals, completion, run state and reviews.
    "run_record": frozenset({"run_activity_add", "trade_record", "instruction_note", "instruction_transition",
                             "run_set_state", "review_save"}),
    "trade_change": frozenset({"trade_correct_preview", "trade_correct", "trade_void_preview", "trade_void"}),
    "account_read": frozenset({"account_query", "pending_fill_query", "reconciliation_query",
                               "reconciliation_compare"}),
    "account_write": frozenset({"account_update", "account_cash_flow", "run_create", "run_start", "run_close",
                                "run_apply_version", "run_monitoring_configure", "pending_fill_receive",
                                "pending_fill_resolve", "reconciliation_record", "valuation_complete"}),
    "strategy_read": frozenset({"strategy_query"}),
    "strategy": frozenset({"strategy_query", "strategy_create", "strategy_update", "strategy_publish"}),
    # Opening accounts and filing new strategies are deployment decisions: the steward files a strategy, its strategy
    # agent then writes and publishes the definition.
    "deployment": frozenset({"account_open", "daily_report", "strategy_create"}),
}
TOOLS = frozenset().union(*GRANTS.values())
# Instruction actions each grant may take through instruction_transition.
TRANSITIONS = {"run_decide": frozenset({"cancel"}), "run_record": frozenset({"reject", "complete", "cancel"})}
# The two agent roles. The steward talks to the person and keeps the books; a strategy agent develops and runs
# one strategy. Object scope (--run, --account, --strategy, --all-objects) is given alongside.
ROLES = {
    "steward": ("market_read", "run_read", "run_record", "trade_change", "account_read", "account_write",
                "strategy_read", "deployment"),
    "strategy": ("market_read", "market_watch", "run_read", "run_decide", "strategy"),
}
# Tools also served as plain HTTP (POST /api/v1/tools/<name>) for scripts: market data, watch lists, ledger reads
# and the instruction decisions of a strategy. Same use case, validation, grants and errors as MCP. Recording
# fills and administration stay MCP-only.
HTTP_GRANTS = frozenset({"market_read", "market_watch", "run_read", "account_read", "strategy_read", "run_decide"})
HTTP_TOOLS = frozenset().union(*(GRANTS[g] for g in HTTP_GRANTS))
# The steward's bookkeeping is MCP-only even where a tool is also a strategy's HTTP tool (run_activity_add).
MCP_ONLY_GRANTS = frozenset({"run_record"})
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")


@dataclass(frozen=True)
class Principal:
    name: str
    grants: frozenset[str]
    runs: frozenset[int] = field(default_factory=frozenset)
    accounts: frozenset[int] = field(default_factory=frozenset)
    all_objects: bool = False
    strategies: frozenset[int] = field(default_factory=frozenset)

    @property
    def tools(self):
        return frozenset().union(*(GRANTS[g] for g in self.grants))

    @property
    def http_tools(self):
        """HTTP tools this agent may call: a steward's run_activity_add and instruction_transition stay MCP."""
        return frozenset().union(*(GRANTS[g] & HTTP_TOOLS for g in self.grants if g not in MCP_ONLY_GRANTS))

    def transition(self, action):
        allowed = frozenset().union(*(TRANSITIONS.get(g, ()) for g in self.grants))
        require(action in allowed, f"instruction {action} is not granted to this agent", "forbidden")

    def allow(self, tool):
        require(tool in self.tools, f"{tool} is not granted to this agent", "forbidden")

    def account(self, account_id):
        require(self.all_objects or account_id in self.accounts, "account outside grant", "forbidden")

    def lookup(self, tx, entity, identifier):
        """Scoped agents cannot tell a missing object from one outside their grant."""
        try:
            return tx.get(entity, identifier)
        except LedgerError as exc:
            if exc.code == "not_found" and not self.all_objects:
                raise LedgerError("forbidden", f"{entity} outside grant") from exc
            raise

    def strategy(self, strategy_id):
        """Strategies are deployment objects: an agent edits one only when it was named in the grant."""
        require(self.all_objects or strategy_id in self.strategies, "strategy outside grant", "forbidden")

    def run(self, tx, run_id):
        run = self.lookup(tx, "run", run_id)
        require(self.all_objects or run_id in self.runs or run["account_id"] in self.accounts,
                "run outside grant", "forbidden")
        return run


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def path():
    return settings.config_dir() / "remote.json"


def load():
    try:
        return json.loads(path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"agents": {}}


def save(config):
    directory = path().parent
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=directory, prefix=".remote-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(config, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path())
    finally:
        Path(temporary).unlink(missing_ok=True)


def preview_key(config):
    """Server-side secret binding previews to their inputs; created once and kept."""
    if "preview_key" not in config:
        config["preview_key"] = secrets.token_hex(32)
        save(config)
    return bytes.fromhex(config["preview_key"])


def principal(name, entry):
    unknown = set(entry["grants"]) - GRANTS.keys()
    require(not unknown, f"agent {name} has retired grants {', '.join(sorted(unknown))}; "
            "grant it again with --role steward or --role strategy", "invalid_config")
    return Principal(name, frozenset(entry["grants"]), frozenset(entry.get("runs", ())),
                     frozenset(entry.get("accounts", ())), bool(entry.get("all_objects", False)),
                     frozenset(entry.get("strategies", ())))


def authenticate(config, token):
    """Return the agent for a bearer token, comparing digests in constant time."""
    if not token:
        return None
    presented = digest(token)
    found = None
    for name, entry in config.get("agents", {}).items():
        if hmac.compare_digest(presented, entry["token_sha256"]):
            found = principal(name, entry)
    return found


def grant(config, name, grants, *, runs=(), accounts=(), strategies=(), all_objects=False, rotate=False,
          deliver=None, roles=()):
    """Create or update an agent; a token is returned only when one is issued.

    roles expand to their grants and add to the explicit ones.
    deliver(token) runs before the table is saved, so a token that could not be handed over never takes effect."""
    require(bool(NAME.fullmatch(name)), "agent name must be 1-64 letters, digits, '.', '_' or '-'")
    unknown_roles = set(roles) - ROLES.keys()
    require(not unknown_roles, f"unknown roles: {', '.join(sorted(unknown_roles))}")
    grants = [*grants, *(g for role in roles for g in ROLES[role])]
    unknown = set(grants) - GRANTS.keys()
    require(not unknown, f"unknown grants: {', '.join(sorted(unknown))}")
    require(bool(grants), "grant at least one permission")
    agents = config.setdefault("agents", {})
    entry = agents.get(name, {})
    token = None
    if rotate or "token_sha256" not in entry:
        token = secrets.token_urlsafe(32)
        entry["token_sha256"] = digest(token)
    entry.update(grants=sorted(set(grants)), runs=sorted(set(runs)), accounts=sorted(set(accounts)),
                 strategies=sorted(set(strategies)), all_objects=all_objects)
    agents[name] = entry
    if token is not None and deliver is not None:
        deliver(token)
    save(config)
    return token


def revoke(config, name):
    require(name in config.get("agents", {}), "unknown agent", "not_found")
    del config["agents"][name]
    save(config)
