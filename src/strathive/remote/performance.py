"""Scoped, offline access to mandates and reproducible investment reviews."""
from typing import Annotated, Literal, NotRequired, TypedDict

from pydantic import Field, with_config

from strathive.application import archive, assessment, periods, review_benchmark
from strathive.core.rules import decimal, require, timestamp
from strathive.core.review_format import is_period
from .research import can_research
from .schemas import Amount, Day, STRICT, Time


@with_config(STRICT)
class Benchmark(TypedDict):
    code: str
    market: Literal["SH", "SZ"]
    kind: Literal["price", "total_return"]
    currency: Literal["CNY"]
    source: str
    calendar: Literal["CN"]


@with_config(STRICT)
class BenchmarkPoint(TypedDict):
    spec: Benchmark
    session: Day
    point: Amount
    retrieved_at: Time
    version: str
    available_at: NotRequired[Time]


@with_config(STRICT)
class Terms(TypedDict, total=False):
    cycle: Literal["window", "daily", "weekly", "monthly", "quarterly"]
    min_return: Annotated[str, Field(pattern=r"^-?[0-9]{1,6}(\.[0-9]{1,12})?$")]
    min_excess_pp: Annotated[str, Field(pattern=r"^-?[0-9]{1,6}(\.[0-9]{1,12})?$")]
    benchmark: Benchmark
    max_position_weight: Amount
    max_drawdown: Amount
    max_deviations: int
    max_decision_overruns: int
    max_missing_evidence: int
    min_service_rate: Amount
    discipline: str
    followup: str


def _check_terms(terms):
    require("min_excess_pp" not in terms or terms.get("benchmark"), "select an agreed benchmark")
    if "benchmark" in terms:
        require(all(v.strip() for v in terms["benchmark"].values()), "specify complete benchmark provenance")
    for k in ("max_drawdown", "max_position_weight", "min_service_rate"):
        if k in terms:
            require(decimal(terms[k], k) <= 1, f"{k} must be at most one")
    for k in ("max_deviations", "max_decision_overruns", "max_missing_evidence"):
        require(terms.get(k, 0) >= 0, f"{k} cannot be negative")


def _next_revision(rows, expected):
    current = rows[-1]["revision"] if rows else 0
    require(expected == current, "version changed; read current record", "revision_conflict")
    return current + 1


def public_period(result):
    return {k: result[k] for k in ("strategy_id", "assets", "performance", "known_at", "blocked", "trust_flags")}


@with_config(STRICT)
class Window(TypedDict):
    start: Time
    as_of: Time
    start_date: Day | None
    end_date: Day | None
    series: str
    mode: Literal["close", "exact"]


class PerformanceTools:
    def _steward(self, sid):
        self.principal.edit_scope(sid)
        return self._strategy(sid)

    def assessment_record(self, strategy_id: int, terms: Terms, confirmation: str,
                          expected_revision: int, request_id: str):
        """按本人明确委托登记完整考核约定。即刻生效，收益率用小数，超额用百分点。缺证和履约阈值仅可沿用或移除。"""
        self._steward(strategy_id)
        _check_terms(terms)
        require(confirmation.strip(), "user confirmation reference required")
        def apply(app, tx):
            require(tx.get("strategy", strategy_id)["status"] != "closed", "strategy closed")
            rows = tx.find("assessment", strategy_id=strategy_id)
            revision = _next_revision(rows, expected_revision)
            # Replay of already committed requests and old agreements remains valid.
            for key in ("max_missing_evidence", "min_service_rate"):
                require(key not in terms or (rows and rows[-1]["terms"].get(key) == terms[key]),
                        "record and service quality are for review, not new thresholds")
            return tx.add("assessment", strategy_id=strategy_id, terms=terms, actor=app.actor,
                          effective_at=app.now(), confirmation=confirmation, revision=revision)
        return self._write("assessment.record", request_id, dict(strategy_id=strategy_id, terms=terms,
                           confirmation=confirmation, expected_revision=expected_revision), apply, catalog=False)

    def tenure_record(self, strategy_id: int, role: Literal["manager", "decision", "execution", "service"],
                      subject: str, scope: str, confirmation: str, expected_revision: int, request_id: str):
        """按职责分别登记任期，subject 留空表示结束任期。此记录不授予任何访问权。"""
        self._steward(strategy_id)
        require(confirmation.strip() and scope.strip(), "mandate scope and user confirmation required")
        fields = dict(strategy_id=strategy_id, role=role, subject=subject.strip(), scope=scope, confirmation=confirmation)
        def apply(app, tx):
            require(tx.get("strategy", strategy_id)["status"] != "closed" or not subject.strip(), "strategy closed")
            rows = tx.find("mandate", strategy_id=strategy_id, role=role)
            return tx.add("mandate", **fields, actor=app.actor, effective_at=app.now(),
                          revision=_next_revision(rows, expected_revision))
        return self._write("mandate.record", request_id, dict(**fields, expected_revision=expected_revision),
                           apply, catalog=False)

    def benchmark_record(self, strategy_id: int, assessment_id: int, session: Day, point: Amount,
                         source: str, reason: str, expected_revision: int, request_id: str,
                         evidence: BenchmarkPoint | None = None):
        """保存有权使用的约定基准收盘点位。只按同一标识、口径及来源比较，订正需引用当前版本。"""
        self._steward(strategy_id)
        require(assessment.close(session) <= self.app.now() and reason.strip() and source.strip(),
                "finished session and evidence required")
        decimal(point, "point", positive=True)
        fields = dict(strategy_id=strategy_id, session=session, point=point, source=source, reason=reason)
        def apply(app, tx):
            rows = tx.find("assessment", strategy_id=strategy_id, id=assessment_id)
            spec = rows[0]["terms"].get("benchmark") if rows else None
            require(spec and spec["source"] == source, "not the agreed benchmark source")
            key = assessment.digest(spec)
            points = tx.find("benchmark_point", strategy_id=strategy_id, benchmark=key, session=session)
            stored = fields
            if evidence is not None:
                cited = review_benchmark.documented_reason(reason, evidence, spec, fields, app.now())
                stored = dict(fields, reason=cited)
            return tx.add("benchmark_point", **stored, actor=app.actor, recorded_at=app.now(),
                          benchmark=key, revision=_next_revision(points, expected_revision))
        return self._write("benchmark.record", request_id,
                           dict(**fields, expected_revision=expected_revision, assessment_id=assessment_id,
                                **({"evidence": evidence} if evidence is not None else {})),
                           apply, catalog=False)

    def service_record(self, strategy_id: int, task: str, due_at: Time, subject: str, evidence: str,
                       state: Literal["expected", "ran", "silent", "delivered", "late", "missed", "unknown"],
                       expected_revision: int, request_id: str):
        """兼容旧履约记录。日常复盘直接核对调度与送达回执，未知时不判断漏报。"""
        self._steward(strategy_id)
        fields = dict(strategy_id=strategy_id, task=task, due_at=timestamp(due_at), subject=subject,
                      evidence=evidence, state=state)
        require(task.strip() and subject.strip() and evidence.strip(), "task, subject and evidence required")
        def apply(app, tx):
            rows = tx.find("service_observation", strategy_id=strategy_id, task=task, due_at=fields["due_at"])
            revision = _next_revision(rows, expected_revision)
            require(bool(rows) != (state == "expected"), "register expectation before its outcome")
            if not rows:
                require(fields["due_at"] >= app.now(), "cannot backdate a service commitment")
            else:
                require(rows[0]["subject"] == subject, "wrong service subject")
                require(state not in {"missed", "late"} or fields["due_at"] < app.now(), "not yet due")
            return tx.add("service_observation", **fields, actor=app.actor, recorded_at=app.now(), revision=revision)
        return self._write("service.record", request_id, dict(**fields, expected_revision=expected_revision),
                           apply, catalog=False)

    def assessment_query(self, strategy_id: int, as_of: Time | None = None):
        """查策略考核约定、任期、服务履约以及已登记基准点位。"""
        end = timestamp(as_of) if as_of else self.app.now()
        with self.app.store.transaction() as tx:
            self._research_scope(tx, strategy_id)
            return {entity: tx.range(entity, column, None, end, strategy_id=strategy_id)
                    for entity, column in (("assessment", "effective_at"), ("mandate", "effective_at"),
                                           ("benchmark_point", "recorded_at"), ("service_observation", "recorded_at"))}

    def performance_period(self, strategy_id: int, start: Time | None = None, as_of: Time | None = None,
                           start_date: Day | None = None, end_date: Day | None = None, series: str = "default",
                           mode: Literal["close", "exact"] = "close",
                           view: Literal["full", "summary", "execution", "methods", "materials"] = "full",
                           materials_until: Time | None = None):
        """日常先查 summary。按需用 execution 查执行与证据，methods 查换版，materials 查盘后材料。保存时取 full 的 window 和 signature。"""
        self.app.performance_stage.require_reviews()
        require(materials_until is None or view == "materials", "materials_until needs the materials view")
        scope = periods.window(self.app.now(), start, as_of, start_date, end_date, series, mode)
        with self.app.store.transaction() as tx:
            private = can_research(self.principal, strategy_id)
            if view in {"execution", "methods", "materials"}:
                strategy = self._research_scope(tx, strategy_id)
            else:
                strategy = self.principal.strategy(tx, strategy_id)
            if view != "full":
                return periods.read_view(self.app, tx, strategy, scope, view, private, materials_until)
            result = periods.analysis(self.app, tx, strategy, scope)
            return result if private else public_period(result)

    def _period_save(self, strategy_id, request_id, scope, content, previous_id, expected_signature,
                     *, advisory=False, kind="review"):
        require(can_research(self.principal, strategy_id), "private strategy scope required", "forbidden")
        strategy = self._strategy(strategy_id)
        self.app.performance_stage.require_reviews()
        scheduled = advisory and "delivery" in content
        if scheduled and content["delivery"] != "silent":
            require(self.app.performance_stage.delivery_enabled, "scheduled delivery disabled", "unavailable")
        require(scope and scope.get("start") and scope.get("as_of"), "use the returned review window")
        dates = scope.get("start_date"), scope.get("end_date")
        times = (None, None) if any(dates) else (scope["start"], scope["as_of"])
        clean = periods.window(self.app.now(), *times, *dates, scope["series"], scope["mode"])
        require(clean == scope, "changed window")
        args = dict(strategy_id=strategy_id, scope=scope, content=content, previous_id=previous_id,
                    expected_signature=expected_signature, advisory=advisory, kind=kind)
        # A recovered receipt must never look like an authorization for a new send.
        first_save = False
        def apply(app, tx):
            nonlocal first_save
            self._research_scope(tx, strategy_id)
            first_save = True
            return periods.save(app, tx, strategy_id, scope, expected_signature, previous_id, content,
                                advisory=advisory, kind=kind)
        result = self._write("period.save", request_id, args, apply, catalog=False)
        view = self._review_view(strategy, result)
        return dict(view, first_save=first_save) if scheduled else view

    def performance_compare(self, strategy_ids: list[int], start_date: Day, end_date: Day,
                            reference: list[BenchmarkPoint] | None = None,
                            view: Literal["full", "summary"] = "full"):
        """用 summary 比较共同完整区间、排除原因、基准与风险。reference 仅供事后参照，不生成账户收益。"""
        self.app.performance_stage.require_reviews()
        require(1 <= len(strategy_ids) <= 30 and len(set(strategy_ids)) == len(strategy_ids),
                "select up to thirty distinct strategies")
        scope = periods.window(self.app.now(), start_date=start_date, end_date=end_date)
        with self.app.store.transaction() as tx:
            strategies = [self.principal.strategy(tx, sid) for sid in strategy_ids]
            dates = {}
            excluded = []
            for strategy in strategies:
                sid = strategy["id"]
                rows = archive.history(tx, sid, start_date, end_date)
                if rows:
                    dates[sid] = {r["date"]: (r["opening_at"], r["ending_at"]) for r in rows}
                else:
                    excluded.append(dict(strategy_id=sid, reason="no_closes"))
            result = dict(requested=scope, included=[], excluded=excluded)
            if not dates:
                return result
            days = sorted(set.intersection(*(set(entries) for entries in dates.values())))
            # A launch or handoff can shorten just the first/last session. Find the
            # widest shared endpoints independently of the order of strategy IDs.
            first = next((d for d in days if len({rows[d][0] for rows in dates.values()}) == 1), None)
            last = next((d for d in reversed(days) if len({rows[d][1] for rows in dates.values()}) == 1), None)
            if not first or not last or last < first:
                reason = "different_boundaries" if days else "no_common_period"
                result["excluded"].extend(dict(strategy_id=s, reason=reason) for s in dates)
                return result
            aligned = periods.window(self.app.now(), start_date=first, end_date=last)
            result["common"] = aligned
            for strategy in strategies:
                sid = strategy["id"]
                if sid not in dates:
                    continue
                private = can_research(self.principal, sid)
                facts = periods.comparison(self.app, tx, strategy, aligned, private, view == "summary")
                assets = facts["assets"]
                boundary = (assets.get("opening_at"), assets.get("ending_at"))
                if assets["status"] != "complete" or facts["blocked"]:
                    excluded.append(dict(strategy_id=sid, reason="provisional" if facts["blocked"] and
                                         assets["status"] == "complete" else assets["status"],
                                         gaps=assets["reasons"] + facts["trust_flags"]))
                elif "boundaries" in result and result["boundaries"] != boundary:
                    excluded.append(dict(strategy_id=sid, reason="different_boundaries"))
                else:
                    result["boundaries"] = boundary
                    row = dict(strategy_id=sid, **assets["period"])
                    if view == "summary":
                        row["daily_volatility"] = facts["attribution"]["daily_volatility"]
                        if private:
                            row["benchmark"] = facts["benchmark"]
                    else:
                        row["attribution"] = facts["attribution"]
                        if private:
                            row["assessment"] = facts["assessment"]
                    if reference is not None:
                        row["reference"] = review_benchmark.describe(reference, assets, facts["known_at"])
                    result["included"].append(row)
            return result

    def review_visualization(self, strategy_id: int, review_id: int):
        """兼容旧版私有 HTML 导出。新复盘使用 review_query 读取已存原稿。"""
        from strathive.application.review_page import render
        with self.app.store.transaction() as tx:
            self._research_scope(tx, strategy_id)
            rows = tx.find("strategy_review", strategy_id=strategy_id, id=review_id)
            require(rows and is_period(rows[0]["snapshot"]), "period review not found", "not_found")
            row = periods.status(self.app, tx, rows[0])
            return dict(review_id=review_id, stale=row["stale"], mime_type="text/html", html=render(row))
