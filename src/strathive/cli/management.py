"""CLI commands for run versions, instructions, supervision and reviews."""

from pathlib import Path

import typer

from strathive.adapters.files import broker_csv, json_file
from strathive.core.rules import require


def subgroup(parent, name, help_text):
    app = typer.Typer(help=help_text, no_args_is_help=True)
    parent.add_typer(app, name=name)
    return app


def install(root, groups, output):
    run = groups["run"]
    version = subgroup(run, "version", "应用已发布版本并查看时间线。")
    instruction = subgroup(root, "instruction", "管理交易指令和授权。")
    fact = subgroup(groups["trade"], "fact", "保存和处理尚未完成入账的成交事实。")
    activity = subgroup(run, "activity", "管理运行活动与执行事实。")
    monitoring = subgroup(run, "monitoring", "配置并查看运行监督。")
    reconciliation = subgroup(root, "reconciliation", "保存并查询券商对账。")
    review = subgroup(run, "review", "保存运行复盘。")
    report = subgroup(root, "report", "输出投资报告。")

    @version.command("apply")
    def apply(ctx: typer.Context, run_id: int = typer.Option(...), version: int = typer.Option(...),
              at: str | None = typer.Option(None), reason: str = typer.Option(""),
              review_id: int | None = typer.Option(None), expected_revision: int | None = typer.Option(None),
              request_id: str | None = typer.Option(None)):
        output(ctx.obj.ledger.apply_run_version(run_id, version, effective_at=at, reason=reason, review_id=review_id,
                                                 expected_revision=expected_revision, request_id=request_id))

    @version.command("list")
    def run_versions(ctx: typer.Context, run_id: int = typer.Option(...)):
        output(ctx.obj.ledger.run_versions(run_id))

    def register_transition(action, status):
        @run.command(action)
        def transition(ctx: typer.Context, run_id: int = typer.Option(...), reason: str = typer.Option(""),
                       expected_revision: int | None = typer.Option(None), request_id: str | None = typer.Option(None)):
            output(ctx.obj.ledger.transition(run_id, status, reason=reason, expected_revision=expected_revision,
                                             request_id=request_id))

    register_transition("pause", "paused")
    register_transition("resume", "active")

    @instruction.command("submit")
    def submit(ctx: typer.Context, run_id: int = typer.Option(...), security: str = typer.Option(...),
               side: str = typer.Option(...), file: Path = typer.Option(..., "--file", "-f"),
               reason: str = typer.Option(""), source: str = typer.Option("human"),
               evidence: Path | None = typer.Option(None), request_id: str | None = typer.Option(None)):
        output(ctx.obj.ledger.submit_instruction(run_id, security, side, json_file(file), reason=reason, source=source,
                                                 evidence=json_file(evidence) if evidence else None, request_id=request_id))

    def register_action(action):
        @instruction.command(action)
        def change(ctx: typer.Context, instruction_id: int = typer.Option(...), reason: str = typer.Option(""),
                   expected_revision: int | None = typer.Option(None), request_id: str | None = typer.Option(None)):
            output(ctx.obj.ledger.change_instruction(instruction_id, action, reason=reason,
                                                      expected_revision=expected_revision, request_id=request_id))

    for action in ("accept", "reject", "cancel", "complete", "reconfirm", "note"):
        register_action(action)

    @instruction.command("revise")
    def revise(ctx: typer.Context, instruction_id: int = typer.Option(...),
               file: Path = typer.Option(..., "--file", "-f"), reason: str = typer.Option(""),
               source: str = typer.Option("human"), evidence: Path | None = typer.Option(None),
               expected_revision: int | None = typer.Option(None), request_id: str | None = typer.Option(None)):
        output(ctx.obj.ledger.change_instruction(instruction_id, "revise", terms=json_file(file), reason=reason,
                                                  source=source, evidence=json_file(evidence) if evidence else None,
                                                  expected_revision=expected_revision, request_id=request_id))

    @instruction.command("show")
    def instruction_show(ctx: typer.Context, instruction_id: int):
        output(ctx.obj.ledger.instructions(instruction_id))

    @instruction.command("list")
    def instruction_list(ctx: typer.Context, run_id: int | None = typer.Option(None)):
        output(ctx.obj.ledger.instructions(run_id=run_id))

    @groups["trade"].command("void")
    def void(ctx: typer.Context, trade_id: int = typer.Option(...), reason: str = typer.Option(...),
             request_id: str | None = typer.Option(None)):
        require(reason.strip(), "void reason is required")
        output(ctx.obj.ledger.delete_trade(trade_id, reason=reason, request_id=request_id))

    @groups["trade"].command("audit")
    def audit(ctx: typer.Context, trade_id: int = typer.Option(...)):
        output(ctx.obj.ledger.trade_audit(trade_id))

    @fact.command("receive")
    def receive(ctx: typer.Context, account_id: int = typer.Option(...), file: Path = typer.Option(..., "--file", "-f"),
                source: str = typer.Option(...), reason: str = typer.Option(...),
                candidate_run_id: int | None = typer.Option(None), external_trade_id: str | None = typer.Option(None),
                request_id: str | None = typer.Option(None)):
        output(ctx.obj.ledger.receive_trade_fact(account_id, json_file(file), source=source, reason=reason,
                                                 candidate_run_id=candidate_run_id, external_trade_id=external_trade_id,
                                                 request_id=request_id))

    @fact.command("list")
    def facts(ctx: typer.Context, account_id: int | None = typer.Option(None)):
        output(ctx.obj.ledger.trade_facts(account_id))

    @fact.command("resolve")
    def resolve(ctx: typer.Context, fact_id: int = typer.Option(...), run_id: int = typer.Option(...),
                trade_id: int | None = typer.Option(None), request_id: str | None = typer.Option(None)):
        output(ctx.obj.ledger.resolve_trade_fact(fact_id, run_id, trade_id=trade_id, request_id=request_id))

    @activity.command("add")
    def add_activity(ctx: typer.Context, run_id: int = typer.Option(...), kind: str = typer.Option(...),
                     source: str = typer.Option("human"), at: str | None = typer.Option(None),
                     summary: str = typer.Option(""), evidence: Path | None = typer.Option(None),
                     execution_id: str | None = typer.Option(None), external_event_id: str | None = typer.Option(None),
                     request_id: str | None = typer.Option(None)):
        output(ctx.obj.ledger.add_activity(run_id, kind, source=source, occurred_at=at, summary=summary,
                                            evidence=json_file(evidence) if evidence else None, execution_id=execution_id,
                                            external_event_id=external_event_id, request_id=request_id))

    @activity.command("list")
    def activities(ctx: typer.Context, run_id: int = typer.Option(...)):
        output(ctx.obj.ledger.activities(run_id))

    @monitoring.command("configure")
    def configure(ctx: typer.Context, run_id: int = typer.Option(...), file: Path = typer.Option(..., "--file", "-f"),
                  expected_revision: int | None = typer.Option(None), request_id: str | None = typer.Option(None)):
        output(ctx.obj.ledger.configure_monitoring(run_id, json_file(file), expected_revision=expected_revision,
                                                    request_id=request_id))

    @monitoring.command("status")
    def status(ctx: typer.Context, run_id: int = typer.Option(...), as_of: str | None = typer.Option(None),
               offline: bool = typer.Option(False)):
        output(ctx.obj.ledger.assess_run(run_id, as_of, offline=offline))

    @reconciliation.command("record")
    def reconcile(ctx: typer.Context, account_id: int = typer.Option(...), file: Path = typer.Option(..., "--file", "-f"),
                  at: str = typer.Option(...), source: str = typer.Option(...), cost_basis: str | None = typer.Option(None),
                  request_id: str | None = typer.Option(None)):
        cash, positions = broker_csv(file)
        output(ctx.obj.ledger.record_reconciliation(account_id, cash, positions, snapshot_at=at, source=source,
                                                     cost_basis=cost_basis, request_id=request_id))

    @reconciliation.command("show")
    def reconciliation_show(ctx: typer.Context, reconciliation_id: int):
        output(ctx.obj.ledger.reconciliations(reconciliation_id=reconciliation_id))

    @reconciliation.command("list")
    def reconciliation_list(ctx: typer.Context, account_id: int | None = typer.Option(None)):
        output(ctx.obj.ledger.reconciliations(account_id))

    @run.command("performance")
    def performance(ctx: typer.Context, run_id: int = typer.Option(...), as_of: str | None = typer.Option(None),
                    offline: bool = typer.Option(False), save: bool = typer.Option(False),
                    previous_id: int | None = typer.Option(None), request_id: str | None = typer.Option(None)):
        require(save or (request_id is None and previous_id is None), "request ID and previous report require --save")
        if save:
            output(ctx.obj.ledger.save_review(run_id, kind="performance", as_of=as_of, offline=offline,
                                              previous_id=previous_id, request_id=request_id))
        else:
            output(ctx.obj.ledger.run_performance(run_id, as_of=as_of, offline=offline))

    @review.command("create")
    def review_create(ctx: typer.Context, run_id: int = typer.Option(...), file: Path = typer.Option(..., "--file", "-f"),
                      as_of: str | None = typer.Option(None), offline: bool = typer.Option(False),
                      previous_id: int | None = typer.Option(None), request_id: str | None = typer.Option(None)):
        output(ctx.obj.ledger.save_review(run_id, content=json_file(file), as_of=as_of, offline=offline,
                                          previous_id=previous_id, request_id=request_id))

    @review.command("show")
    def review_show(ctx: typer.Context, review_id: int):
        output(ctx.obj.ledger.reviews(review_id=review_id))

    @review.command("list")
    def review_list(ctx: typer.Context, run_id: int | None = typer.Option(None)):
        output(ctx.obj.ledger.reviews(run_id))

    @report.command("daily")
    def daily(ctx: typer.Context, day: str = typer.Option(..., "--date"), offline: bool = typer.Option(False)):
        output(ctx.obj.ledger.daily_report(day, offline=offline))
