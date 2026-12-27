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
    "history_route": frozenset({"history_route_change"}),
    "history_repair": frozenset({"history_extend_preview", "history_repair_preview", "history_repair_apply"}),
    "market_read": frozenset({"history_routes", "market_close_review", "history_directory", "history_minutes", "history_quality", "security_lookup", "data_capabilities", "market_snapshot", "intraday_bars",
                              "history_bars", "reference_quote", "market_calendar", "market_close",
                              "history_export", "history_export_status", "market_bars"}),
    "market_watch": frozenset({"market_watch_set", "market_watch_status"}),
    "strategy_assist": frozenset({"hypothesis_record", "issue_record",
                                  "advisory_note", "advisory_check", "advisory_review_save"}),
    "owner_bridge": frozenset({"owner_preview", "owner_confirm", "owner_assignment", "owner_message", "owner_execute"}),
    "strategy_read": frozenset({"assessment_query", "performance_period", "performance_compare",
                                 "decision_query", "hypothesis_query", "position_history", "position_cycles", "issue_query", "asset_adjustment_query",
                                  "advisory_query", "strategy_query", "trader_watch_query", "strategy_fee_query", "trade_query", "instruction_query", "valuation_query",
                           "strategy_performance", "review_query", "event_feed"}),
    # Strategy agents decide: propose, revise and withdraw instructions. They never record fills.
    "strategy_decide": frozenset({"hypothesis_record", "decision_link", "issue_record",
                                  "trader_watch_request", "strategy_activity_add", "instruction_submit", "instruction_revise", "instruction_note",
                             "instruction_transition"}),
    "strategy_manage": frozenset({"assessment_record", "tenure_record", "benchmark_record", "hypothesis_record",
                                  "trader_watch_decide", "strategy_activity_add", "strategy_set_state", "review_save",
                                  "advisory_check"}),
    "instruction_read": frozenset({"instruction_query", "event_feed", "trade_query", "pending_fill_query"}),
    "instruction_record": frozenset({"issue_record",
                                  "trade_record", "instruction_note", "instruction_transition",
                                    "pending_fill_receive", "pending_fill_resolve"}),
    "trade_change": frozenset({"trade_correct_preview", "trade_correct", "trade_void_preview", "trade_void"}),
    "account_read": frozenset({"account_history", "issue_query", "asset_adjustment_query",
                                  "account_query", "pending_fill_query", "reconciliation_query",
                               "reconciliation_compare"}),
    "account_write": frozenset({"archive_preview", "archive_apply", "archive_correct", "asset_adjustment_record", "asset_adjustment_void", "issue_record", "issue_resolve",
                                  "account_update", "account_cash_flow", "strategy_cash_flow", "strategy_start", "strategy_close",
                                "strategy_liquidate", "strategy_monitoring_configure", "reconciliation_record", "valuation_complete"}),
    "strategy_edit": frozenset({"strategy_update"}),
    # Opening accounts and filing new strategies are deployment decisions: the assistant files a strategy, its strategy
    # agent then updates the definition.
    "deployment": frozenset({"account_open", "daily_report", "strategy_create", "strategy_fork"}),
}
TOOLS = frozenset().union(*GRANTS.values())
# Instruction actions each grant may take through instruction_transition.
TRANSITIONS = {"strategy_decide": frozenset({"cancel"}),
               "instruction_record": frozenset({"reject", "complete", "cancel"})}
ROLES = {
    "assistant": ("market_read", "strategy_read", "strategy_manage", "account_read", "account_write",
                  "market_watch", "deployment"),
    "instruction": ("instruction_read", "instruction_record", "trade_change"),
    "advisor": ("market_read", "market_watch", "strategy_read", "strategy_assist"),
    "strategy": ("market_read", "market_watch", "strategy_read", "strategy_decide", "strategy_edit"),
}
# Tools also served as plain HTTP (POST /api/v2/tools/<name>) for scripts: market data, watch lists, ledger reads
# and the instruction decisions of a strategy. Same use case, validation, grants and errors as MCP. Recording
# fills and administration stay MCP-only.
HTTP_ONLY = GRANTS["history_route"] | GRANTS["history_repair"] | {"history_routes", "market_close_review", "history_directory", "history_minutes"}
HTTP_GRANTS = frozenset({"history_route", "history_repair", "market_read", "market_watch", "strategy_read", "account_read", "strategy_decide"})
# Household reads are for general business identities. A strategy mandate
# stays local even on previously issued credentials and unattended runs.
BUSINESS_GRANTS = frozenset(GRANTS) - {"market_read", "market_watch", "owner_bridge", "history_route", "history_repair"}
# Explicit read operations only. Starting an export, subscribing and signed
# write previews have side effects or confer capabilities.
READ_TOOLS = (GRANTS["strategy_read"] | GRANTS["account_read"] | GRANTS["instruction_read"]
              | (GRANTS["market_read"] - {"history_export"}) | {"daily_report", "market_watch_status"})
HTTP_TOOLS = READ_TOOLS.union(*(GRANTS[g] for g in HTTP_GRANTS))
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")


@dataclass(frozen=True)
class Principal:
    name: str
    grants: frozenset[str]
    strategies: frozenset[int] = field(default_factory=frozenset)
    accounts: frozenset[int] = field(default_factory=frozenset)
    all_objects: bool = False

    @property
    def shared_reads(self):
        if self.grants & {"strategy_decide", "strategy_edit", "strategy_assist"}:
            return frozenset()
        # Also respect explicitly scoped strategy readers without write rights.
        if self.strategies and not self.accounts and not self.all_objects and "strategy_read" in self.grants:
            return frozenset()
        return READ_TOOLS if self.grants & BUSINESS_GRANTS else frozenset()

    @property
    def tools(self):
        return self.shared_reads.union(*(GRANTS[g] for g in self.grants))

    def reader(self):
        """Request-local read view. Never alter the actor used by later writes."""
        return Principal(self.name, frozenset({"strategy_read", "instruction_read", "account_read"}), all_objects=True)

    @property
    def http_tools(self):
        """HTTP tools this agent may call: role-specific writes stay MCP-only."""
        return self.shared_reads.union(*(GRANTS[g] for g in self.grants & HTTP_GRANTS))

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

    def edit_scope(self, strategy_id):
        """Strategies are deployment objects: an agent edits one only when it was named in the grant."""
        require(self.all_objects or strategy_id in self.strategies, "只能访问所负责的策略，跨策略查询请由本人联系管家。", "forbidden")

    def strategy(self, tx, strategy_id):
        strategy = self.lookup(tx, "strategy", strategy_id)
        require(self.all_objects or strategy_id in self.strategies or strategy["account_id"] in self.accounts,
                "只能访问所负责的策略，跨策略查询请由本人联系管家。", "forbidden")
        return strategy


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


def _validate_scope(grants, strategies, accounts, all_objects, code):
    if "owner_bridge" in grants:
        require(grants == {"owner_bridge"} and all_objects and not strategies and not accounts,
                "dedicated owner bridge credential required", code)
    if "strategy_assist" in grants:
        require(len(strategies) == 1 and not accounts and not all_objects and grants <= set(ROLES["advisor"]),
                "an advisor needs a single strategy and only advisor grants", code)
    if "history_route" in grants:
        require(grants <= {"history_route", "market_read"} and not (strategies or accounts or all_objects),
                "use separate history routing credentials", code)
    if "history_repair" in grants:
        require(grants <= {"history_repair", "market_read"} and not (strategies or accounts or all_objects),
                "use separate history operator credentials", code)
    if grants & {"strategy_edit", "strategy_decide"}:
        require(len(strategies) == 1 and not accounts and not all_objects and grants <= set(ROLES["strategy"]),
                "an investment manager needs one --strategy and only strategy grants", code)
    if grants & {"instruction_record", "trade_change"}:
        require(not grants & {"strategy_manage", "account_write", "deployment"},
                "separate instruction and assistant credentials required", code)


def principal(name, entry):
    require(entry.get("format_version") == 2 or set(entry["grants"]) <= {"market_read", "market_watch"},
            "legacy business token must be reissued", "invalid_config")
    unknown = set(entry["grants"]) - GRANTS.keys()
    require(not unknown, f"agent {name} has retired grants {', '.join(sorted(unknown))}; "
            "reissue separate assistant, instruction or strategy credentials", "invalid_config")
    _validate_scope(set(entry["grants"]), set(entry.get("strategies", ())), entry.get("accounts"),
                    entry.get("all_objects"), "invalid_config")
    return Principal(name, frozenset(entry["grants"]), frozenset(entry.get("strategies", ())),
                     frozenset(entry.get("accounts", ())), bool(entry.get("all_objects", False)))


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


def grant(config, name, grants, *, strategies=(), accounts=(), all_objects=False, rotate=False,
          deliver=None, roles=()):
    """Create or update an agent; a token is returned only when one is issued.

    roles expand to their grants and add to the explicit ones.
    deliver(token) is called before the table is saved, so a token that could not be handed over never takes effect."""
    require(bool(NAME.fullmatch(name)), "agent name must be 1-64 letters, digits, '.', '_' or '-'")
    unknown_roles = set(roles) - ROLES.keys()
    require(not unknown_roles, f"unknown roles: {', '.join(sorted(unknown_roles))}")
    require(len(set(roles)) <= 1, "choose one role per credential")
    if roles:
        require(set(grants) <= set(ROLES[roles[0]]), "extra grants outside the selected role")
    grants = [*grants, *(g for role in roles for g in ROLES[role])]
    unknown = set(grants) - GRANTS.keys()
    require(not unknown, f"unknown grants: {', '.join(sorted(unknown))}")
    require(bool(grants), "grant at least one permission")
    strategies, accounts = set(strategies), set(accounts)
    _validate_scope(set(grants), strategies, accounts, all_objects, "invalid_input")
    agents = config.setdefault("agents", {})
    entry = agents.get(name, {})
    token = None
    if entry.get("format_version") != 2:
        entry.pop("runs", None)
        rotate = True
    if rotate or "token_sha256" not in entry:
        token = secrets.token_urlsafe(32)
        entry["token_sha256"] = digest(token)
    entry.update(grants=sorted(set(grants)), strategies=sorted(set(strategies)), accounts=sorted(set(accounts)),
                 format_version=2, all_objects=all_objects)
    agents[name] = entry
    if token is not None and deliver is not None:
        deliver(token)
    save(config)
    return token


def revoke(config, name):
    require(name in config.get("agents", {}), "unknown agent", "not_found")
    del config["agents"][name]
    save(config)
