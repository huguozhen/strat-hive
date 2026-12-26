"""Authorized ledger use cases shared by the HTTP adapter and local callers."""
from contextlib import nullcontext
import hashlib
import hmac
import json
from typing import Literal

from strathive.adapters.files import broker_text
from strathive.application import Application
from strathive.core import ownership, trader_watch
from strathive.core.instructions import OPEN
from strathive.core.execution import today_open, check_execution
from strathive.core.liquidation import exit_mark, handoff_chain
from strathive.core.requests import recoverable_write
from strathive.core.review_format import is_period
from strathive.core.rules import require

from .access import Principal, TOOLS
from .archive import ArchiveTools
from .adjustments import AdjustmentTools
from .research import ResearchTools, can_research
from .performance import PerformanceTools, Window, public_period
from .research_inputs import Decision, Number
from .ownership import OwnerTools
from .advisory import AdvisoryTools
from .market import MARKET_TOOLS, Market, MarketTools
from .schemas import (Amount, BrokerPosition, FillFact, Fees, Handoff, InstructionReason, InstructionTerms, MonitoringPolicy,
                      OpeningPosition, ReviewContent, StrategyDefinition, TradeChanges, arguments)


class _Preview(Exception):
    """Carries a preview result out of the write transaction so that it rolls back."""
    def __init__(self, result):
        self.result = result


class TransactionStore:
    """Use the caller's transaction for Core methods which manage their own scope."""
    def __init__(self, store, tx):
        self.catalog = store.catalog
        self.tx = tx

    def transaction(self, *, write=False, deferred=False):
        return nullcontext(self.tx)


class Business(OwnerTools, MarketTools, AdvisoryTools, AdjustmentTools, ArchiveTools, ResearchTools, PerformanceTools):
    def __init__(self, app, principal: Principal, preview_key: bytes, market: Market | None = None, *,
                 ledger: bool = True):
        self.app = app
        self.ledger = ledger
        self.market = market
        self.principal = principal
        self.preview_key = preview_key

    def call(self, tool, arguments):
        """Single entry for every adapter: check the action grant, then execute the use case."""
        values = self.check(tool, arguments)
        if self.ledger and self.principal.grants & {"strategy_decide", "strategy_edit", "strategy_assist"}:
            with self.app.store.transaction() as tx:
                ownership.check_credentials(tx, self.principal)
        if tool in MARKET_TOOLS and hasattr(self.market, 'call'):
            if tool == 'market_watch_set' and values.get('strategy_id') is not None:
                require(self.ledger, 'omit strategy_id', 'ledger_unavailable')
                self._strategy(values['strategy_id'])
            return self.market.call(self.principal, tool, values, self.preview_key, self.ledger)
        return getattr(self, tool)(**values)

    def check(self, tool, values):
        """Action grant first, then argument shape; returns the validated arguments."""
        require(tool in TOOLS, f"unknown tool {tool}", "not_found")
        self.principal.allow(tool)
        require(self.ledger or tool in MARKET_TOOLS, "this deployment serves market data only", "ledger_unavailable")
        return arguments(getattr(type(self), tool), values)

    def _scoped(self, tx, references):
        app = Application(TransactionStore(self.app.store, tx), self.app.data)
        app.clock = self.app.clock
        app.performance_stage = self.app.performance_stage
        app.actor = self.principal.name
        # Securities new to the ledger resolve through the catalog, as in the local use cases.
        app.references = references
        app.references_prepared = True
        return app

    def _write(self, operation, request_id, inputs, apply, prepare=None, *, catalog=True):
        require(isinstance(request_id, str) and 0 < len(request_id.strip()) <= 128, "invalid request ID")
        def commit(tx, **kwargs):
            ownership.check_credentials(tx, self.principal)
            if operation == "strategy.activity.add" and inputs["kind"] in {"decision", "pre_trade_review"}:
                require(ownership.decision_owner(tx, inputs["strategy_id"]) != "user",
                        "use the verified user entry", "forbidden")
            app = self._scoped(tx, references)
            return dict(actor=self.principal.name, request_id=request_id, operation=operation, result=apply(app, tx, **context))
        # Keep caller and request visible in the durable ledger receipt.
        key = json.dumps([self.principal.name, request_id], ensure_ascii=False)
        receipt_id = hashlib.sha256(key.encode()).hexdigest()
        data = dict(actor=self.principal.name, business_request_id=request_id, protocol_version=2, **inputs)
        context = {}
        if prepare:
            previous = self.app._recover(operation, data, receipt_id)
            if previous is not None:
                return previous["result"]
            context = prepare()
        references = self.app.data.references() if catalog else []
        return recoverable_write(self.app.store, operation, commit, receipt_id,
                                 defer_write=operation == "period.save", **data)["result"]

    def _strategy(self, strategy_id):
        with self.app.store.transaction() as tx:
            return self.principal.strategy(tx, strategy_id)

    def strategy_fee_query(self, strategy_id: int, security: str | None = None,
                           side: Literal['buy', 'sell'] | None = None, quantity: int | None = None,
                           price: Amount | None = None, effective_at: str | None = None):
        """Read Core's fee schedule for this strategy. Supply all four order fields for a single-fill estimate.
        Uses current account commission even for historical dates. Actual receipts take precedence."""
        self._strategy(strategy_id)
        if security is not None:
            self.app.prepare_references()
        return self.app.strategy_fees(strategy_id, security=security, side=side, count=quantity,
                                      price=price, effective_at=effective_at)

    def strategy_query(self, strategy_id: int | None = None,
                       view: Literal['detail', 'definition', 'activities', 'versions', 'monitoring', 'history'] = 'detail',
                       version: int | None = None, as_of: str | None = None, offline: bool = False):
        """List accessible strategies or read one by ID. Methods and versions have separate views."""
        require(view == 'monitoring' or (as_of is None and not offline), "as_of and offline require monitoring")
        require(view == 'versions' or version is None, "version requires versions view")
        if strategy_id is None:
            require(view == "detail", "choose a strategy")
            return [self._identity(r) for r in self.app.strategies() if self.principal.all_objects or
                    r['id'] in self.principal.strategies or r['account_id'] in self.principal.accounts]
        strategy = self._strategy(strategy_id)
        if view == 'activities':
            return self._activity_view(strategy_id, self.app.activities(strategy_id))
        if view == 'definition':
            return strategy['definition']
        if view == 'versions':
            return self.app.versions(strategy_id, version)
        if view == 'monitoring':
            return self._monitoring_view(strategy, self.app.assess_strategy(strategy_id, as_of, offline=offline))
        result = self.app.strategies(strategy_id)
        if view == "history":
            return {"versions": result["version_timeline"], "states": result["state_history"]}
        origin = result["origin"]
        if origin and not self.principal.all_objects and origin["source_strategy_id"] not in self.principal.strategies:
            origin = {"snapshot_digest": origin["snapshot_digest"]}
        from strathive.core.strategies import method_digest
        history = result["version_timeline"]
        return dict(identity=self._identity(result), assets=self._assets_view(strategy, result["current"]), origin=origin, exit=result["exit"],
                    method=dict(version=(result["version"] or {}).get("number"), digest=method_digest(result["definition"]),
                                effective_at=history[-1]["effective_at"] if history else None),
                    monitoring=self._monitoring_view(strategy, result["monitoring"]),
                    opening_valuations=result["opening_valuations"], incoming_valuations=result["incoming_valuations"])

    def _activity_view(self, strategy_id, rows):
        """An account scope can check activity coverage. Even legacy rows can contain private evidence."""
        if can_research(self.principal, strategy_id):
            return rows
        fields = ("id", "strategy_id", "kind", "occurred_at", "received_at", "version_id")
        return [{key: row[key] for key in fields if key in row} for row in rows]

    def _assets_view(self, strategy, assets):
        closing = (assets or {}).get("closing")
        if closing and not self._account_view(strategy) and closing.get("successor_strategy_id") not in self.principal.strategies:
            return {**assets, "closing": {k: v for k, v in closing.items() if k != "successor_strategy_id"}}
        return assets

    def _identity(self, strategy):
        keys = ["id", "name", "description", "status", "revision", "purpose", "started_at", "closed_at"]
        if self._account_view(strategy):
            keys.append("account_id")
        with self.app.store.transaction() as tx:
            return {**{k: strategy[k] for k in keys}, "version": (strategy["version"] or {}).get("number"),
                    "decision_owner": ownership.decision_owner(tx, strategy["id"]),
                    "advisor": ownership.incumbent(tx, strategy["id"])}

    def _health_view(self, status):
        health = status.get("execution_health") or {}
        last = health.get("last_activity")
        if not last:
            return status
        visible, = self._activity_view(status["strategy_id"], [last])
        return dict(status, execution_health=dict(health, last_activity=visible))

    def _monitoring_view(self, strategy, status):
        """Reconciliation and unassigned broker fills are account-wide; strategy-only agents see their own issues."""
        status = self._health_view(status)
        if self._account_view(strategy):
            return status
        issues = [{k: v for k, v in i.items() if k != "account_id"} for i in status["issues"]
                  if "reconciliation_id" not in i and "fact_id" not in i]
        return {**{k: v for k, v in status.items() if k not in ('ledger_trust', 'account_id')}, 'issues': issues}

    def strategy_activity_add(self, strategy_id: int, kind: str, request_id: str, summary: str = '',
                         evidence: dict | None = None, occurred_at: str | None = None,
                         execution_id: str | None = None, external_event_id: str | None = None,
                         decisions: list[Decision] | None = None):
        """记录活动。kind=decision 可附策略私有 decisions，各标的一项，按来源事件号整组防重。"""
        self._strategy(strategy_id)
        args = dict(strategy_id=strategy_id, kind=kind, source=self.principal.name, summary=summary, evidence=evidence,
                    occurred_at=occurred_at, execution_id=execution_id, external_event_id=external_event_id)
        if decisions is None:
            return self._write('strategy.activity.add', request_id, args, lambda app, tx: app.add_activity(**args))
        from strathive.core import research
        self.principal.allow("instruction_submit")
        with self.app.store.transaction() as tx:
            self._research_scope(tx, strategy_id)
        symbols = [item["symbol"] for item in decisions]
        return self._write("strategy.activity.add", request_id, dict(args, decisions=decisions),
                           lambda app, tx, prices: research.manager_activity(app, tx, args, decisions, prices),
                           lambda: self._research_prices(strategy_id, symbols), catalog=False)

    def trade_record(self, strategy_id: int, security: str, side: Literal['buy','sell'], quantity: int,
                     price: Amount, effective_at: str, request_id: str, overrides: Fees | None = None,
                     reason: str = '', note: str = '', instruction_id: int | None = None,
                     instruction_revision_id: int | None = None, external_source: str | None = None,
                     external_trade_id: str | None = None,
                     expected_instruction_revision: int | None = None, finish_reason: str | None = None,
                     warn_on_duplicate: bool | None = None, seen: str | None = None,
                     intent_id: int | None = None, intent_revision: int | None = None):
        """Record a fill. Exact matches warn by default. Only retry with
        a fresh request and warn_on_duplicate=false for a verified separate fill. Optional intent
        links identify a prior check and never count as instruction execution."""
        self._strategy(strategy_id)
        args = dict(strategy_id=strategy_id, security=security, side=side, count=quantity, price=price, effective_at=effective_at,
                    overrides=overrides, reason=reason, note=note, instruction_id=instruction_id,
                    instruction_revision_id=instruction_revision_id, external_source=external_source,
                    external_trade_id=external_trade_id)
        if warn_on_duplicate:
            args["warn_on_duplicate"] = True
        inputs = dict(args)
        if intent_id is not None or intent_revision is not None:
            inputs.update(intent_id=intent_id, intent_revision=intent_revision)
        # Keep the fingerprint of a pre-upgrade request without this option.
        if warn_on_duplicate is None:
            args["warn_on_duplicate"] = True
        if seen is not None:
            inputs["seen"] = seen
        if expected_instruction_revision is not None:
            require(instruction_id is not None, "instruction ID required for revision check")
            inputs["expected_instruction_revision"] = expected_instruction_revision

        if finish_reason is not None:
            require(expected_instruction_revision is not None and finish_reason.strip(),
                    "finishing the remainder requires a verified instruction revision and reason")
            self.principal.allow("instruction_transition")
            inputs["finish_reason"] = finish_reason

        def record(app, tx):
            if expected_instruction_revision is not None:
                row = self.principal.lookup(tx, "instruction", instruction_id)
                require(row["strategy_id"] == strategy_id and row["revision"] == expected_instruction_revision,
                        "instruction changed, check the receipt again", "revision_conflict")
            if seen is not None:
                require(instruction_id is not None, "missing instruction")
                linked = self.principal.lookup(tx, "instruction", instruction_id)
                require(linked["strategy_id"] == strategy_id, "instruction outside strategy", "forbidden")
                check_execution(app.instructions(instruction_id), seen)
            result = app.record_trade(**args)
            if result.get("status") == "warning":
                return result
            if "intent_id" in inputs:
                from strathive.core.advisory import associate_receipt
                associate_receipt(app, tx, result, self.principal.name, request_id, intent_id, intent_revision)
            if finish_reason is not None:
                require(result.get("instruction_id") == instruction_id, "receipt belongs to another instruction")
                current = app.instructions(instruction_id)
                if current["status"] == "executing":
                    target = current["revision_record"]["terms"]["quantity_min"]
                    action = "complete" if current["filled_quantity"] >= target else "cancel"
                    self.principal.transition(action)
                    app.change_instruction(instruction_id, action, expected_revision=current["revision"],
                                           reason=finish_reason, source=self.principal.name)
            return result

        return self._write('trade.add', request_id, inputs, record)

    def _trade_scope(self, tx, trade_id):
        audit = tx.find('trade_audit', trade_id=trade_id)
        row = audit[-1] if audit else self.principal.lookup(tx, 'trade', trade_id)
        return self.principal.strategy(tx, row['strategy_id'])

    def trade_query(self, strategy_id: int | None = None, trade_id: int | None = None,
                    view: Literal['detail','audit']='detail'):
        require((strategy_id is None) != (trade_id is None), "choose one target")
        if trade_id is not None:
            from .correction import audit_view
            with self.app.store.transaction() as tx:
                strategy = self._trade_scope(tx, trade_id)
                if view == "audit":
                    rows = tx.find("trade_audit", trade_id=trade_id)
                    full = "account_read" in self.principal.grants and self._account_view(strategy)
                    return rows if full else [audit_view(row) for row in rows]
            return self.app.trade(trade_id)
        require(view == 'detail', "audit requires trade_id")
        self._strategy(strategy_id)
        return self.app.trades(strategy_id)

    def _affected_strategies(self, tx, strategy):
        affected = handoff_chain(tx, strategy["id"])
        for ident in affected:
            self.principal.strategy(tx, ident)
        return affected

    def _change(self, trade_id, reason, changes, preview_id=None, request_id=None):
        require(bool(reason.strip()), "change requires a reason")
        if changes is not None:
            require(bool(changes) and changes.keys() <= {'security','side','quantity','price','effective_at',
                    'overrides','instruction_id','instruction_revision_id','reason','note'}, "invalid corrections")
        from .correction import CorrectionImpact, correction_view
        with self.app.store.transaction() as tx:
            strategy = self._trade_scope(tx, trade_id)
            self._affected_strategies(tx, strategy)
            account_reader = "account_read" in self.principal.grants and self._account_view(strategy)
        needs_catalog = bool(changes and "security" in changes)
        inputs = dict(trade_id=trade_id, reason=reason, changes=changes)
        def execute(app, tx):
            strategy = self._trade_scope(tx, trade_id)
            account = tx.get('account', strategy['account_id'])
            # A correction may link the trade to another instruction: the preview shows and binds that one too,
            # so approving or changing it after the preview requires a new preview.
            targets = set()
            if changes and changes.get('instruction_id') is not None:
                targets.add(changes['instruction_id'])
            if changes and changes.get('instruction_revision_id') is not None:
                found = tx.find('instruction_revision', id=changes['instruction_revision_id'])
                targets.update(r['instruction_id'] for r in found)

            # The instructions the trade is linked to now and after the change, fixed before the change so both
            # snapshots show the same set: a relink shows the old instruction's fill falling back.
            linked = [t['instruction_revision_id'] for t in tx.find('trade', id=trade_id) if t['instruction_revision_id']]
            instructions = sorted({tx.get('instruction_revision', r)['instruction_id'] for r in linked} | targets)

            for ident in instructions:
                require(self.principal.lookup(tx, "instruction", ident)["strategy_id"] == strategy["id"],
                        "instruction outside strategy", "forbidden")
            affected = self._affected_strategies(tx, strategy)
            # Even an unlinked fill can suspend other sell orders in the exit phase.
            exiting = [i for i in affected if tx.get("strategy", i)["status"] == "liquidating"]
            if exiting:
                orders = tx.find("instruction", strategy_id=exiting, status=sorted(OPEN))
                instructions = sorted(set(instructions) | {o["id"] for o in orders})

            def state():
                assets = tx.get("account", account["id"])["current"]["strategies"]
                return dict(assets=assets[str(strategy['id'])],
                            affected_strategies={str(i): assets[str(i)] for i in affected},
                            exit_marks={str(i): mark for i in affected if (mark := exit_mark(tx, i))},
                            instructions=[app.instructions(i) for i in instructions],
                            fact_ids=[f['id'] for f in tx.find('trade_fact', resolved_trade_id=trade_id)])
            before = state()
            # The preview covers everything the user saw: the account revision alone misses a pending fill
            # claimed into this trade, or an instruction change, after the preview.
            impact = CorrectionImpact(app, tx, account["id"], affected, trade_id, changes)
            material = [2, self.principal.name, account['id'], account['ledger_revision'], inputs,
                        tx.find('trade', id=trade_id), before, impact.basis]
            marker = hmac.new(self.preview_key, json.dumps(material, sort_keys=True, default=str).encode(),
                              'sha256').hexdigest()
            if request_id is not None and (changes is None or changes.keys() != {'note'}):
                require(isinstance(preview_id, str) and hmac.compare_digest(marker, preview_id),
                        'preview again before applying', 'revision_conflict')
            result = (app.delete_trade(trade_id, reason=reason) if changes is None else
                      app.edit_trade(trade_id, changes, correction_reason=reason))
            receipt = dict(strategy_id=strategy['id'], before=before, after=state(), result=result,
                           preview_id=marker, impact=impact.finish(tx))
            return correction_view(receipt, account_reader)
        if request_id is not None:
            receipt = self._write('trade.void' if changes is None else 'trade.edit', request_id,
                                  {**inputs, 'preview_id': preview_id}, execute, catalog=needs_catalog)
            return correction_view(receipt, account_reader)
        references = self.app.data.references() if needs_catalog else []
        try:
            with self.app.store.transaction(write=True) as tx:
                raise _Preview(execute(self._scoped(tx, references), tx))
        except _Preview as preview:
            return preview.result

    def trade_void_preview(self, trade_id: int, reason: str):
        return self._change(trade_id, reason, None)

    def trade_void(self, trade_id: int, reason: str, preview_id: str, request_id: str):
        """Apply a previously previewed and confirmed void."""
        return self._change(trade_id, reason, None, preview_id, request_id)

    def trade_correct_preview(self, trade_id: int, changes: TradeChanges, reason: str):
        return self._change(trade_id, reason, changes)

    def trade_correct(self, trade_id: int, changes: TradeChanges, reason: str, request_id: str, preview_id: str | None = None):
        return self._change(trade_id, reason, changes, preview_id, request_id)

    def _global(self):
        require(self.principal.all_objects, "deployment-wide grant required", "forbidden")

    def _command(self, method, request_id, **args):
        return self._write(method, request_id, args, lambda app, tx: getattr(app, method)(**args))

    def account_query(self, account_id: int | None = None):
        if account_id is not None:
            self.principal.account(account_id)
            return self.app.accounts(account_id)
        return [a for a in self.app.accounts() if self.principal.all_objects or a['id'] in self.principal.accounts]

    def account_open(self, title: str, cash: Amount, stock_rate: Amount, request_id: str, as_of: str | None = None,
                     positions: list[OpeningPosition] | None = None, etf_rate: Amount | None = None,
                     opening_cash: Amount | None = None):
        """Open an account; existing holdings go to its carryover strategy."""
        self._global()
        args = dict(title=title, cash=cash, rate=None, as_of=as_of, positions=positions or [], allocations=[],
                    stock_rate=stock_rate, etf_rate=etf_rate, opening_cash=opening_cash)
        return self._write('account.open', request_id, args,
                           lambda app, tx, quote: app._open_account_presented(tx, **args, quote=quote),
                           prepare=lambda: dict(quote=self.app.opening_quote(as_of, args['positions'])))

    def account_update(self, account_id: int, request_id: str, title: str | None = None,
                       stock_rate: Amount | None = None, etf_rate: Amount | None = None):
        self.principal.account(account_id)
        return self._command('edit_account', request_id, account_id=account_id, title=title,
                             stock_rate=stock_rate, etf_rate=etf_rate)

    def account_cash_flow(self, account_id: int, kind: Literal['deposit','withdraw'], amount: Amount,
                          effective_at: str, request_id: str):
        self.principal.account(account_id)
        return self._command('move', request_id, account_id=account_id, kind=kind, amount=amount, effective_at=effective_at)

    def _draft(self, method, request_id, decision_owner, **fields):
        if decision_owner is None:  # Keep the fingerprints of legacy callers stable.
            return self._command(method, request_id, **fields)

        def create(app, tx):
            row = getattr(app, method)(**fields)
            ownership.record(tx, row["id"], app.now(), self.principal.name,
                             "decision_owner", "新建策略决策归属", owner=decision_owner)
            return dict(row, decision_owner=decision_owner)

        return self._write(method, request_id, dict(fields, decision_owner=decision_owner), create)

    def strategy_create(self, title: str, request_id: str, description: str = '',
                        decision_owner: Literal['manager', 'user'] | None = None):
        """Create a draft. Use user for user decisions or manager for autonomous management."""
        self._global()
        return self._draft('create_strategy', request_id, decision_owner, title=title, description=description)

    def strategy_fork(self, source_strategy_id: int, title: str, request_id: str,
                      from_version: int | None = None, from_revision: int | None = None, description: str = '',
                      decision_owner: Literal['manager', 'user'] | None = None):
        """Copy a method only. Choose decision ownership independently for the draft."""
        self._global()
        self.principal.allow("strategy_query")
        self._strategy(source_strategy_id)
        return self._draft('fork_strategy', request_id, decision_owner, source_strategy_id=source_strategy_id,
                           title=title, description=description, from_version=from_version, from_revision=from_revision)

    def strategy_update(self, strategy_id: int, expected_revision: int, request_id: str,
                        title: str | None = None, description: str | None = None,
                        definition: StrategyDefinition | None = None, restore_version: int | None = None,
                        reason: str = "", review_id: int | None = None):
        """Changed methods take effect immediately as a new version. Restore copies an earlier definition."""
        self.principal.edit_scope(strategy_id)
        result = self._command('edit_strategy', request_id, strategy_id=strategy_id, expected_revision=expected_revision,
                             title=title, description=description, definition=definition, reason=reason,
                             restore_version=restore_version, review_id=review_id)
        return self._strategy_result(result)

    def strategy_start(self, strategy_id: int, account_id: int, cash: Amount, effective_at: str,
                       expected_revision: int, request_id: str):
        """Bind the draft to an account and allocate cash once."""
        self.principal.account(account_id)
        self.principal.edit_scope(strategy_id)
        return self._command('start_strategy', request_id, strategy_id=strategy_id, account_id=account_id,
                             cash=cash, effective_at=effective_at, expected_revision=expected_revision)

    def strategy_cash_flow(self, strategy_id: int, kind: Literal["allocate", "release"], amount: Amount,
                           reason: str, expected_revision: int, request_id: str):
        """Move cash between an active or paused strategy and unallocated cash in its account now.
        Confirm external orders before releasing. Never sells holdings or changes account total cash."""
        self.principal.account(self._strategy(strategy_id)["account_id"])
        args = dict(strategy_id=strategy_id, kind=kind, amount=amount, reason=reason,
                    expected_revision=expected_revision)
        return self._write("strategy.cash_flow", request_id, args,
                           lambda app, tx, plan: app._strategy_cash_flow(tx, **args, **plan),
                           prepare=lambda: dict(plan=self.app.capital_plan(strategy_id)))

    def strategy_set_state(self, strategy_id: int, status: Literal['active','paused'], expected_revision: int,
                      request_id: str, reason: str = ''):
        self._strategy(strategy_id)
        result = self._command('transition', request_id, strategy_id=strategy_id, status=status, expected_revision=expected_revision,
                             reason=reason)
        return self._strategy_result(result)

    def _strategy_result(self, result):
        if self._account_view(result):
            return result
        return {k: v for k, v in result.items() if k != "account_id"}

    def strategy_liquidate(self, strategy_id: int, expected_revision: int, request_id: str, reason: str):
        """Irreversibly end exploration. Confirm with user. Only reductions allowed until explicit close."""
        self.principal.account(self._strategy(strategy_id)['account_id'])
        args = dict(strategy_id=strategy_id, expected_revision=expected_revision, reason=reason)
        return self._write('strategy.liquidate', request_id, args, lambda app, tx, plan: app._liquidate(tx, **args, **plan),
                           prepare=lambda: dict(plan=self.app.liquidation_plan(strategy_id)))

    def strategy_close(self, strategy_id: int, effective_at: str, expected_revision: int, request_id: str,
                       handoff: Handoff | None = None, cancel_open_instructions: bool = False):
        """Close an empty strategy or transfer holdings to a draft. Missing prices do not undo the write."""
        self.principal.account(self._strategy(strategy_id)['account_id'])
        target = handoff["strategy_id"] if handoff else None
        if target is not None:
            self.principal.edit_scope(target)
        args = dict(strategy_id=strategy_id, effective_at=effective_at, successor_strategy_id=target,
                    successor_cash=handoff["cash"] if handoff else "0", valuations=(handoff or {}).get("valuations", []),
                    successor_revision=(handoff or {}).get("expected_revision"),
                    cancel_open_instructions=cancel_open_instructions, expected_revision=expected_revision)
        return self._write('strategy.close', request_id, args,
                           lambda app, tx, context: app._close_strategy_presented(tx, **args, **context),
                           prepare=lambda: dict(context=self.app.handoff_context(strategy_id, effective_at, target)))

    def strategy_monitoring_configure(self, strategy_id: int, configuration: MonitoringPolicy, expected_policy_revision: int, request_id: str):
        self.principal.account(self._strategy(strategy_id)["account_id"])
        return self._command('configure_monitoring', request_id, strategy_id=strategy_id, configuration=configuration,
                             expected_revision=expected_policy_revision)

    def trader_watch_request(self, strategy_id: int, start: str, end: str, reason: str, request_id: str):
        """登记盯盘申请。至少提前 1 小时，建议不超过 20 分钟。另向用户发送编号、时段和理由，等待确认。"""
        self._strategy(strategy_id)
        return self._write("trader_watch_request", request_id, dict(strategy_id=strategy_id, start=start, end=end, reason=reason),
                           lambda app, tx: trader_watch.request(tx, strategy_id, app.now(), self.principal.name, start, end, reason))

    def trader_watch_query(self, strategy_id: int, watch_id: int):
        """核实盯盘时段，只有 confirmed 可用于依赖人工盯盘的指令。"""
        with self.app.store.transaction() as tx:
            self.principal.strategy(tx, strategy_id)
            return trader_watch.query(tx, strategy_id, watch_id, self.app.now())

    def trader_watch_decide(self, strategy_id: int, watch_id: int, decision: Literal["confirm", "decline"], request_id: str):
        """仅按用户对指定盯盘申请的明确答复，确认或拒绝。预约不授权交易。"""
        self._strategy(strategy_id)
        return self._write("trader_watch_decide", request_id, dict(strategy_id=strategy_id, watch_id=watch_id, decision=decision),
                           lambda app, tx: trader_watch.decide(tx, strategy_id, app.now(), self.principal.name, watch_id, decision))

    def instruction_submit(self, strategy_id: int, security: str, side: Literal['buy','sell'], terms: InstructionTerms,
                           request_id: str, reason: InstructionReason = '', evidence: dict | None = None,
                           decision: Decision | None = None, decision_id: Number | None = None,
                           decision_revision: Number | None = None):
        """提交人工执行的交易指令。reason 先用 100 字以内通俗中文说明原因、风险与时效。
        每策略每日建议不超过 10 条。重大异动才用 terms.urgent，依赖盯盘须填已确认的 terms.watch_id。
        terms.trigger_condition 仅说明人工设置的条件，系统不会自动下单。
        私有研究另填 decision 或引用 decision_id + decision_revision。reason 和普通 evidence 对执行方可见。"""
        self._strategy(strategy_id)
        args = dict(strategy_id=strategy_id, security=security, side=side, terms=terms,
                    reason=reason, source=self.principal.name, evidence=evidence)
        return self._research_order("submit_instruction", request_id, strategy_id, args,
                                    decision, decision_id, decision_revision)

    def _instruction(self, instruction_id):
        with self.app.store.transaction() as tx:
            self.principal.strategy(tx, self.principal.lookup(tx, 'instruction', instruction_id)['strategy_id'])

    def instruction_query(self, strategy_id: int | None = None, instruction_id: int | None = None,
                          today_unfinished: bool = False):
        """按编号、策略查询，或传 today_unfinished=true 查看北京时间今日仍未结的指令。"""
        if today_unfinished:
            from .notify import visible_strategies
            require(instruction_id is None, "omit instruction_id for daily summary")
            with self.app.store.transaction() as tx:
                if strategy_id is not None:
                    self.principal.strategy(tx, strategy_id)
                return today_open(self.app, tx, {strategy_id} if strategy_id is not None
                                  else visible_strategies(tx, self.principal))
        require((strategy_id is None) != (instruction_id is None), "choose one target")
        if strategy_id is not None:
            self._strategy(strategy_id)
        else:
            self._instruction(instruction_id)
        return self.app.instructions(instruction_id, strategy_id=strategy_id)

    def event_feed(self, after: int | None = None, strategy_id: int | None = None, names: list[str] | None = None,
                   limit: int = 100):
        """Strategy cash flows and instruction events after a cursor, oldest first: submitted, revised, filled, completed, rejected,
        cancelled, expiring, expired, suspended, resumed. Pass next_after back as after on the next call; without
        after the reply only gives the current cursor. Only events of strategies in the grant are returned."""
        if strategy_id is not None:
            self._strategy(strategy_id)
            strategies = {strategy_id}
        elif self.principal.all_objects:
            strategies = None
        else:
            with self.app.store.transaction() as tx:
                owned = tx.find('strategy', account_id=sorted(self.principal.accounts)) if self.principal.accounts else []
            strategies = set(self.principal.strategies) | {row['id'] for row in owned}
        return self.app.events(after=after, strategies=strategies, names=names, limit=limit)

    def _instruction_change(self, instruction_id, action, expected_revision, request_id, reason, terms=None):
        self._instruction(instruction_id)
        return self._command('change_instruction', request_id, instruction_id=instruction_id, action=action,
                             expected_revision=expected_revision, reason=reason, terms=terms, source=self.principal.name)

    def instruction_revise(self, instruction_id: int, terms: InstructionTerms, expected_revision: int,
                           request_id: str, reason: InstructionReason, decision: Decision | None = None,
                           decision_id: Number | None = None, decision_revision: Number | None = None):
        """修订指令并完整重填条款。reason 先用 100 字以内的通俗中文说明变更原因，并提醒处理旧委托。
        可通过 decision 更新判断，或引用已有 decision_id 与 decision_revision。"""
        with self.app.store.transaction() as tx:
            sid = self.principal.lookup(tx, "instruction", instruction_id)["strategy_id"]
            self.principal.strategy(tx, sid)
        args = dict(instruction_id=instruction_id, action="revise", expected_revision=expected_revision, reason=reason,
                    terms=terms, source=self.principal.name)
        return self._research_order("change_instruction", request_id, sid, args,
                                    decision, decision_id, decision_revision)

    def instruction_note(self, instruction_id: int, expected_revision: int, request_id: str, reason: str,
                         order_status: Literal["working","cancelling","cleared"] | None = None,
                         outstanding: int | None = None, seen: str | None = None):
        """备注。仅交易员可报告券商挂单、撤单中或已无在途。outstanding 为全部未成交挂单量。"""
        if order_status:
            self.principal.allow("trade_record")
            self._instruction(instruction_id)
            params = dict(instruction_id=instruction_id, expected_revision=expected_revision, seen=seen,
                          status=order_status, outstanding=outstanding, reason=reason)
            return self._write("instruction.order", request_id, params,
                               lambda app, tx: app.report_order(tx, **params))
        require(outstanding is None, "missing order status")
        return self._instruction_change(instruction_id, 'note', expected_revision, request_id, reason)

    def instruction_transition(self, instruction_id: int, action: Literal['reject','cancel','complete'],
                               expected_revision: int, request_id: str, reason: str, seen: str | None = None):
        """End an instruction. reject: the person will not do it (only before any fill). complete: stop with the
        quantity target met. cancel: withdraw the rest. A strategy may only cancel; refusing and completing record
        the person's reply."""
        self.principal.transition(action)
        if seen is not None:
            self._instruction(instruction_id)
            def transition(app, tx):
                check_execution(app.instructions(instruction_id), seen)
                return app.change_instruction(instruction_id, action, expected_revision=expected_revision,
                                              reason=reason, source=self.principal.name)
            return self._write("instruction.checked_transition", request_id,
                               dict(instruction_id=instruction_id, action=action, reason=reason,
                                    expected_revision=expected_revision, seen=seen), transition)
        return self._instruction_change(instruction_id, action, expected_revision, request_id, reason)

    def pending_fill_receive(self, account_id: int, payload: FillFact, source: str, reason: str, request_id: str,
                             candidate_strategy_id: int | None = None, external_trade_id: str | None = None):
        self.principal.account(account_id)
        return self._command('receive_trade_fact', request_id, account_id=account_id, payload=payload, source=source,
                             reason=reason, candidate_strategy_id=candidate_strategy_id, external_trade_id=external_trade_id)

    def pending_fill_query(self, account_id: int):
        self.principal.account(account_id)
        return self.app.trade_facts(account_id)

    def pending_fill_resolve(self, fact_id: int, strategy_id: int, request_id: str, trade_id: int | None = None):
        with self.app.store.transaction() as tx:
            self.principal.account(self.principal.lookup(tx, 'trade_fact', fact_id)['account_id'])
        self._strategy(strategy_id)
        return self._command('resolve_trade_fact', request_id, fact_id=fact_id, strategy_id=strategy_id, trade_id=trade_id)

    @staticmethod
    def _broker(cash, positions, csv_text):
        """Broker books as fields, or as the broker CSV (type,cash,security,quantity,unit_cost) text."""
        if csv_text is not None:
            require(cash is None and positions is None, "give csv_text or cash and positions, not both")
            return broker_text(csv_text)
        require(cash is not None and positions is not None, "give cash and positions, or csv_text")
        return cash, positions

    def reconciliation_compare(self, account_id: int, cash: Amount | None = None,
                               positions: list[BrokerPosition] | None = None, csv_text: str | None = None,
                               cost_basis: Literal['moving_average_v1'] | None = None):
        """Compare broker cash and holdings with the ledger without saving anything."""
        self.principal.account(account_id)
        return self.app.reconcile(account_id, *self._broker(cash, positions, csv_text), cost_basis)

    def reconciliation_record(self, account_id: int, snapshot_at: str, source: str, request_id: str,
                              cash: Amount | None = None, positions: list[BrokerPosition] | None = None,
                              csv_text: str | None = None, cost_basis: Literal['moving_average_v1'] | None = None):
        """Save a timestamped broker snapshot as reconciliation evidence."""
        self.principal.account(account_id)
        cash, positions = self._broker(cash, positions, csv_text)
        return self._command('record_reconciliation', request_id, account_id=account_id, cash=cash, positions=positions,
                             snapshot_at=snapshot_at, source=source, cost_basis=cost_basis)

    def reconciliation_query(self, account_id: int, reconciliation_id: int | None = None):
        self.principal.account(account_id)
        rows = self.app.reconciliations(account_id)
        if reconciliation_id is None:
            return rows
        return next((r for r in rows if r['id'] == reconciliation_id), None)

    def valuation_query(self, account_id: int | None = None, strategy_id: int | None = None, offline: bool = False):
        require((account_id is None) != (strategy_id is None), "choose one target")
        if strategy_id is not None:
            strategy = self._strategy(strategy_id)
            assets = self.app.valuation(strategy_id=strategy_id, offline=offline)['current']
            return self._assets_view(strategy, assets)
        self.principal.account(account_id)
        return self.app.valuation(account_id=account_id, offline=offline)

    def valuation_complete(self, strategy_id: int, request_id: str):
        self.principal.account(self._strategy(strategy_id)['account_id'])
        def apply(app, tx, plan):
            app._complete_boundaries(tx, plan)
            return app.strategies(strategy_id)
        result = self._write('strategy.valuation.complete', request_id, dict(strategy_id=strategy_id), apply,
                             prepare=lambda: dict(plan=self.app.boundary_plan(strategy_id)))
        return dict(result, monitoring=self._monitoring_view(result, result["monitoring"]))

    def daily_report(self, day: str, offline: bool = False):
        self._global()
        report = self.app.daily_report(day, offline=offline)
        report["strategies"] = [dict(self._health_view(row),
                                     activities=self._activity_view(row["strategy_id"], row["activities"]))
                                for row in report["strategies"]]
        return report

    def strategy_performance(self, strategy_id: int, as_of: str | None = None, offline: bool = False):
        strategy = self._strategy(strategy_id)
        result = self.app.strategy_performance(strategy_id, as_of=as_of, offline=offline)
        if not self._account_view(strategy):
            result.pop('ledger_trust', None)
            result['assets'] = self._assets_view(strategy, result.get('assets'))
        return result

    def review_save(self, strategy_id: int, request_id: str, kind: Literal['review','performance']='review',
                    as_of: str | None = None, content: ReviewContent | None = None, offline: bool = False,
                    previous_id: int | None = None, window: Window | None = None,
                    expected_signature: str | None = None):
        """旧调用保留累计语义。区间报告传 performance_period 的 window 和 expected_signature。"""
        if window is not None or expected_signature is not None:
            require(window and expected_signature and as_of is None and not (content or {}).get("start"),
                    "use window and expected_signature, omit duplicate timing")
            return self._period_save(strategy_id, request_id, window, content or {}, previous_id,
                                     expected_signature, kind=kind)
        require(kind in {'review', 'performance'} and (content is None or isinstance(content, dict)),
                "invalid review kind or content")
        args = dict(strategy_id=strategy_id, kind=kind, as_of=as_of, content=content, offline=offline, previous_id=previous_id)
        strategy = self._strategy(strategy_id)
        def prepare():
            performance, signature = self.app._performance(strategy_id, as_of, offline)
            return dict(performance=performance, signature=signature)
        result = self._write('strategy.review.save', request_id, args,
                             lambda app, tx, **context: app._save_review(tx, **args, **context), prepare)
        return self._review_view(strategy, result)

    def _account_view(self, strategy):
        return self.principal.all_objects or strategy['account_id'] in self.principal.accounts

    def _review_view(self, strategy, row):
        """Account-wide reconciliation trust stays with account-level agents."""
        if row is None:
            return None
        sid = strategy["id"]
        private = can_research(self.principal, sid)
        if row["content"].get("scheduled_by") and not self.app.performance_stage.can_deliver(row["snapshot"]):
            row = dict(row, delivery_enabled=False)
        if is_period(row["snapshot"]):
            if private:
                return row
            return {**row, "content": {}, "snapshot": public_period(row["snapshot"])}
        if not private:
            # Old advisory reviews contain the same research twice, including in the execution summary.
            snapshot = dict(row["snapshot"])
            snapshot.pop("advisory", None)
            if "execution" in snapshot:
                execution = snapshot["execution"]
                snapshot["execution"] = dict(execution, activities=self._activity_view(sid, execution.get("activities", [])))
            row = dict(row, content={}, snapshot=snapshot)
        if self._account_view(strategy):
            return row
        performance = {k: v for k, v in row['snapshot']['performance'].items() if k not in ('ledger_trust', 'account_id')}
        performance['assets'] = self._assets_view(strategy, performance.get('assets'))
        return {**row, 'snapshot': {**row['snapshot'], 'performance': performance}}

    def review_query(self, strategy_id: int, review_id: int | None = None, compare_id: int | None = None,
                     limit: int | None = None, before_id: int | None = None):
        """查原始报告及有效性。传同策略两稿的编号对照修订。传 limit 分页，按编号倒序，用 next_before_id 续查。"""
        from strathive.application.periods import changes, status
        with self.app.store.transaction() as tx:
            ownership.check_credentials(tx, self.principal)
            strategy = self.principal.strategy(tx, strategy_id)
            cache = {}
            if review_id is not None:
                require(limit is None and before_id is None, "omit pagination for a single review")
                def read(key):
                    found = tx.find("strategy_review", strategy_id=strategy_id, id=key)
                    return self._review_view(strategy, status(self.app, tx, found[0], cache=cache)) if found else None
                row = read(review_id)
                if compare_id is None:
                    return row
                other = read(compare_id)
                require(row and other and can_research(self.principal, strategy_id), "review outside scope", "forbidden")
                old, new = row["snapshot"], other["snapshot"]
                require(old.get("window") and old.get("window") == new.get("window"), "select two versions of one report")
                return dict(before=row, after=other, changed_sections=changes(old, new))
            require(compare_id is None, "specify review_id")
            require(limit is not None or before_id is None, "supply limit with before_id")
            require(limit is None or 1 <= limit <= 100, "limit must be between 1 and 100")
            size = limit or 100
            items = []
            while True:
                rows = tx.review_page(strategy_id, before_id, size + 1)
                items.extend(self._review_view(strategy, status(self.app, tx, row, cache=cache))
                             for row in rows[:size])
                before_id = items[-1]["id"] if len(rows) > size else None
                if limit is not None:
                    return dict(items=items, next_before_id=before_id)
                if before_id is None:
                    # Legacy clients expect the entire list in creation order.
                    items.reverse()
                    return items
