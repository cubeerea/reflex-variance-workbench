"""rx.State: session role, HITL queue, eval runner and audit trail.

Handlers stay thin: they open ``rx.session()``, call ``services`` (which writes
the AuditLog row in the same transaction) and refresh view models. Long work
(batch reconciliation, eval suite) runs in ``@rx.event(background=True)``
tasks so the websocket stays responsive.
"""

from __future__ import annotations

import asyncio
import csv
import dataclasses
import io
import json
from typing import Any, Optional

import reflex as rx
from sqlmodel import SQLModel, col, func, select

from engine.evals import run_suite
from engine.feeds import ERP_FILE, POS_FILE, PROMO_FILE, cases_from_feeds, load_feed_dir
from engine.llm_judge import LLMJudge
from engine.pipeline import PrefetchedJudge, judge_concurrency, plan_judge_calls
from engine.schemas import PROPOSED_ACTIONS, ROLE_LABELS, ROLE_LIMITS_USD

from . import services as svc
from .models import AuditLog, ReconciliationBatch, VarianceRecord

svc.install_audit_guards()
_DB_READY = False


def ensure_db() -> None:
    """Zero-config bootstrap: create tables if they don't exist yet."""
    global _DB_READY
    if not _DB_READY:
        from reflex.model import get_engine

        SQLModel.metadata.create_all(get_engine())
        _DB_READY = True


def usd(x: Optional[float]) -> str:
    if x is None:
        return "—"
    return f"-${abs(x):,.2f}" if x < 0 else f"${x:,.2f}"


def pct(x: Optional[float]) -> str:
    return "—" if x is None else f"{x * 100:.1f}%"


# ---------------------------------------------------------------------------
# View models
# ---------------------------------------------------------------------------
@dataclasses.dataclass
class RowView:
    id: int = 0
    case_id: str = ""
    title: str = ""
    category: str = ""
    retailer: str = ""
    sku: str = ""
    po: str = ""
    erp_total: str = ""
    pos_settled: str = ""
    deductions: str = ""
    net_variance: str = ""
    exposure: str = ""
    status: str = ""
    violations: list[str] = dataclasses.field(default_factory=list)
    flags: list[str] = dataclasses.field(default_factory=list)
    action: str = ""
    action_source: str = ""
    confidence: str = ""
    judge_mode: str = ""
    exported: bool = False


@dataclasses.dataclass
class CitationView:
    source: str = ""
    field: str = ""
    quoted: str = ""
    actual: str = ""
    verified: bool = False


@dataclasses.dataclass
class AuditView:
    id: int = 0
    ts: str = ""
    actor: str = ""
    action: str = ""
    record: str = ""
    transition: str = ""
    reason: str = ""
    detail: str = ""
    hash: str = ""


@dataclasses.dataclass
class EvalRow:
    case_id: str = ""
    variant: str = ""
    category: str = ""
    expected: str = ""
    actual: str = ""
    expected_action: str = ""
    actual_action: str = ""
    violations: str = ""
    passed: bool = False
    reasons: str = ""
    judge_mode: str = ""
    confidence: str = ""
    cost: str = ""
    latency: str = ""


@dataclasses.dataclass
class Metric:
    label: str = ""
    value: str = ""
    hint: str = ""


PAGE_SIZE = 50
AUDIT_PAGE_SIZE = 100

FLAG_TO_STATUS = {
    "all": None,
    "blocked_invariant": ("blocked_invariant",),
    "needs_review": ("needs_review",),
    "auto_matched": ("auto_matched",),
    "resolved": ("approved", "overridden", "rejected"),
}


def _row_view(r: VarianceRecord) -> RowView:
    return RowView(
        id=r.id or 0, case_id=r.case_id, title=r.title, category=r.category,
        retailer=r.retailer_name, sku=r.sku_code, po=r.po_number,
        erp_total=usd(r.erp_total_usd), pos_settled=usd(r.pos_settled_usd),
        deductions=usd(r.promo_deduction_usd), net_variance=usd(r.net_variance_usd),
        exposure=usd(r.exposure_usd), status=r.triage_status,
        violations=json.loads(r.invariant_violations or "[]"),
        flags=[f for f in json.loads(r.review_flags or "[]")],
        action=(r.resolved_action or r.ai_proposed_action or "—").replace("_", " "),
        action_source=r.action_source,
        confidence="" if r.ai_confidence is None else f"{r.ai_confidence:.2f}",
        judge_mode=r.judge_mode, exported=r.exported_to_golden,
    )


class WorkbenchState(rx.State):
    # session ---------------------------------------------------------------
    role: str = "junior_analyst"
    judge_label: str = ""

    # queue -----------------------------------------------------------------
    rows: list[RowView] = []
    status_filter: str = "all"
    page: int = 0
    page_count: int = 1
    page_label: str = ""
    counts: dict[str, int] = {}
    kpi_reconciled: str = "$0.00"
    kpi_unresolved: str = "$0.00"
    kpi_block_rate: str = "—"
    kpi_judge_precision: str = "—"
    kpi_judge_hint: str = "run the eval suite"
    batch_label: str = "No batch yet"

    processing: bool = False
    progress: int = 0
    progress_total: int = 0
    progress_phase: str = ""

    # drawer ----------------------------------------------------------------
    drawer_open: bool = False
    sel_id: int = 0
    sel: RowView = RowView()
    sel_erp: str = ""
    sel_pos: str = ""
    sel_promo: str = ""
    sel_notes: list[str] = []
    sel_citations: list[CitationView] = []
    sel_rationale: str = ""
    sel_adjustment: str = ""
    sel_description: str = ""
    sel_tier1_status: str = ""
    sel_resolved_by: str = ""
    override_action: str = "dispute_deduction"
    override_reason: str = ""

    # evals -----------------------------------------------------------------
    eval_running: bool = False
    eval_metrics: list[Metric] = []
    eval_cost: list[Metric] = []
    eval_rows: list[EvalRow] = []
    eval_summary: str = ""
    eval_judge: str = ""

    # audit -----------------------------------------------------------------
    audit_rows: list[AuditView] = []
    audit_page: int = 0
    audit_page_count: int = 1
    audit_page_label: str = ""
    chain_ok: bool = True
    chain_msg: str = ""

    # ------------------------------------------------------------------ vars
    @rx.var
    def role_label(self) -> str:
        return ROLE_LABELS.get(self.role, self.role)

    @rx.var
    def role_limit(self) -> str:
        lim = ROLE_LIMITS_USD.get(self.role)
        return "Unlimited approval" if lim is None else f"Approval limit ${lim:,.0f}"

    @rx.var
    def progress_pct(self) -> int:
        return int(100 * self.progress / self.progress_total) if self.progress_total else 0

    @rx.var
    def action_options(self) -> list[str]:
        return list(PROPOSED_ACTIONS)

    @rx.var
    def sel_is_open(self) -> bool:
        return self.sel.status in ("needs_review", "blocked_invariant", "auto_matched")

    @rx.var
    def sel_is_resolved(self) -> bool:
        return self.sel.status in ("approved", "overridden", "rejected")

    # -------------------------------------------------------------- loaders
    def _load_rows(self) -> None:
        """Counts and KPIs are SQL aggregates; only the visible page of rows is
        loaded, so the queue stays fast however many rows the batches hold."""
        wanted = FLAG_TO_STATUS.get(self.status_filter)
        with rx.session() as s:
            summary = svc.queue_summary(s)
            counts = {k: (sum(summary.by_status.values()) if sts is None
                          else sum(summary.by_status.get(x, 0) for x in sts))
                      for k, sts in FLAG_TO_STATUS.items()}
            shown = counts.get(self.status_filter, counts["all"])
            self.page_count = max(1, -(-shown // PAGE_SIZE))
            self.page = min(max(self.page, 0), self.page_count - 1)
            recs = svc.queue_page(s, wanted, offset=self.page * PAGE_SIZE, limit=PAGE_SIZE)
            batch = s.exec(select(ReconciliationBatch).where(
                ReconciliationBatch.archived == False)  # noqa: E712
                .order_by(ReconciliationBatch.id.desc()).limit(1)).first()
        self.counts = counts
        self.rows = [_row_view(r) for r in recs]
        first = self.page * PAGE_SIZE
        self.page_label = (f"{first + 1}–{first + len(recs)} of {shown}" if recs else "")
        total = counts["all"]
        self.kpi_reconciled = usd(summary.reconciled_usd)
        self.kpi_unresolved = usd(summary.unresolved_usd)
        self.kpi_block_rate = pct(summary.tier1_blocked / total) if total else "—"
        if batch:
            self.batch_label = (f"{batch.batch_name} · {batch.total_records} rows · "
                                f"{batch.llm_calls} LLM calls · ${batch.llm_cost_usd:.4f}"
                                + (" · FAILED (see audit log)" if batch.status == "failed" else ""))
        else:
            self.batch_label = "No batch yet. Run reconciliation to ingest the sample feeds."

    def _load_audit(self) -> None:
        with rx.session() as s:
            ok, n, bad = svc.verify_audit_chain(s)
            total = s.exec(select(func.count()).select_from(AuditLog)).one()
            self.audit_page_count = max(1, -(-total // AUDIT_PAGE_SIZE))
            self.audit_page = min(max(self.audit_page, 0), self.audit_page_count - 1)
            logs = s.exec(select(AuditLog).order_by(col(AuditLog.id).desc())
                          .offset(self.audit_page * AUDIT_PAGE_SIZE).limit(AUDIT_PAGE_SIZE)).all()
            rec_ids = {e.variance_record_id for e in logs if e.variance_record_id}
            case_ids = dict(s.exec(select(VarianceRecord.id, VarianceRecord.case_id)
                                   .where(col(VarianceRecord.id).in_(rec_ids))).all()
                            ) if rec_ids else {}
        first = self.audit_page * AUDIT_PAGE_SIZE
        self.audit_page_label = f"{first + 1}–{first + len(logs)} of {total}" if logs else ""
        self.chain_ok = ok
        self.chain_msg = (f"Hash chain verified across {n} entries." if ok
                          else f"Hash chain BROKEN at entry #{bad}. The log was altered outside the app.")
        self.audit_rows = [AuditView(
            id=e.id or 0, ts=e.timestamp.strftime("%Y-%m-%d %H:%M:%S"),
            actor=e.actor_role, action=e.action,
            record=(f"{case_ids.get(e.variance_record_id, '')} #{e.variance_record_id}"
                    if e.variance_record_id else (f"batch {e.batch_id}" if e.batch_id else "—")),
            transition=(f"{e.previous_state or '∅'} → {e.new_state or '∅'}"
                        if (e.previous_state or e.new_state) else ""),
            reason=e.override_reason or "", detail=e.detail, hash=e.entry_hash[:12],
        ) for e in logs]

    def _refresh(self) -> None:
        self._load_rows()
        self._load_audit()

    def _load_detail(self, record_id: int) -> None:
        with rx.session() as s:
            r = s.get(VarianceRecord, record_id)
        if r is None:
            return
        self.sel_id = record_id
        self.sel = _row_view(r)
        p = json.loads(r.payload_json or "{}")
        self.sel_erp = json.dumps(p.get("erp"), indent=2)
        self.sel_pos = json.dumps(p.get("pos"), indent=2)
        self.sel_promo = json.dumps({"deductions": p.get("deductions", []),
                                     "contracts": p.get("contracts", {}),
                                     "context": {k: v for k, v in (p.get("context") or {}).items()
                                                 if v}}, indent=2)
        self.sel_notes = json.loads(r.tier1_notes or "[]")
        self.sel_citations = [CitationView(
            source=c["citation"]["source"], field=c["citation"]["field"],
            quoted=c["citation"]["quoted_value"], actual=str(c.get("actual_value") or ""),
            verified=bool(c["verified"])) for c in json.loads(r.ai_evidence_citations or "[]")]
        self.sel_rationale = r.ai_rationale
        self.sel_adjustment = usd(r.ai_adjustment_usd) if r.ai_adjustment_usd is not None else "—"
        self.sel_description = r.title
        self.sel_tier1_status = r.tier1_status
        self.sel_resolved_by = ROLE_LABELS.get(r.resolved_by_role or "", "")
        if r.ai_proposed_action in PROPOSED_ACTIONS:
            others = [a for a in PROPOSED_ACTIONS if a != r.ai_proposed_action]
            self.override_action = others[0]
        self.override_reason = ""

    # --------------------------------------------------------------- events
    @rx.event
    def on_load(self):
        ensure_db()
        self.judge_label = LLMJudge().describe()
        self._refresh()
        if not self.eval_metrics and not self.judge_label.startswith("live"):
            return WorkbenchState.run_evals  # free in stub/replay mode

    @rx.event
    def set_role(self, role: str | list[str]):
        role = role[0] if isinstance(role, list) else role
        if role == self.role or role not in ("junior_analyst", "finance_manager"):
            return
        with rx.session() as s:
            svc.log_role_switch(s, self.role, role)
        self.role = role
        self._load_audit()
        return rx.toast.info(f"Acting as {ROLE_LABELS[role]}", duration=2000)

    @rx.event
    def set_status_filter(self, value: str | list[str]):
        value = value[0] if isinstance(value, list) else value
        self.status_filter = value
        self.page = 0
        self._load_rows()

    @rx.event
    def prev_page(self):
        self.page -= 1
        self._load_rows()

    @rx.event
    def next_page(self):
        self.page += 1
        self._load_rows()

    @rx.event
    def prev_audit_page(self):
        self.audit_page -= 1
        self._load_audit()

    @rx.event
    def next_audit_page(self):
        self.audit_page += 1
        self._load_audit()

    @rx.event
    def set_drawer_open(self, value: bool):
        self.drawer_open = value

    @rx.event
    def set_override_action(self, value: str):
        self.override_action = value

    @rx.event
    def set_override_reason(self, value: str):
        self.override_reason = value

    @rx.event
    def select_row(self, record_id: int):
        self._load_detail(record_id)
        self.drawer_open = True

    def _after_action(self, msg: str):
        self._refresh()
        self._load_detail(self.sel_id)
        return rx.toast.success(msg, duration=2500)

    @rx.event
    def approve_selected(self):
        try:
            with rx.session() as s:
                rec = svc.approve(s, self.sel_id, self.role)
                msg = f"{rec.case_id} approved: {rec.resolved_action}"
        except svc.ActionDenied as e:
            self._refresh()
            return rx.toast.error(str(e), duration=5000)
        return self._after_action(msg)

    @rx.event
    def override_selected(self):
        try:
            with rx.session() as s:
                rec = svc.override(s, self.sel_id, self.role, self.override_action,
                                   self.override_reason)
                msg = f"{rec.case_id} reclassified to {rec.resolved_action}"
        except svc.ActionDenied as e:
            self._refresh()
            return rx.toast.error(str(e), duration=5000)
        return self._after_action(msg)

    @rx.event
    def export_selected(self):
        try:
            with rx.session() as s:
                case = svc.export_to_golden(s, self.sel_id, self.role)
        except svc.ActionDenied as e:
            return rx.toast.error(str(e), duration=5000)
        return self._after_action(f"Appended {case['case_id']} to tests/evals/golden_dataset.jsonl")

    @rx.event
    def reset_demo(self):
        with rx.session() as s:
            n = svc.reset_demo(s, self.role)
        self.drawer_open = False
        self._refresh()
        return rx.toast.info(f"Archived {n} rows. The audit log is retained.")

    @rx.event
    def download_audit_csv(self):
        with rx.session() as s:
            logs = s.exec(select(AuditLog).order_by(AuditLog.id)).all()
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["id", "timestamp_utc", "actor_role", "action", "variance_record_id",
                    "batch_id", "previous_state", "new_state", "override_reason", "detail",
                    "prev_hash", "entry_hash"])
        for e in logs:
            w.writerow([svc.sanitize_text(str(x)) if isinstance(x, str) else x for x in (
                e.id, e.timestamp.isoformat(), e.actor_role, e.action, e.variance_record_id,
                e.batch_id, e.previous_state, e.new_state, e.override_reason or "", e.detail,
                e.prev_hash, e.entry_hash)])
        return rx.download(data=buf.getvalue(), filename="audit_log.csv")

    # ----------------------------------------------------- background work
    _pending_cases: list[dict[str, Any]] = []
    _pending_name: str = ""
    _pending_source: str = ""

    @rx.event
    def run_reconciliation(self):
        if self.processing:
            return
        self._pending_cases = load_feed_dir()
        self._pending_name = "Sample feeds · adversarial_20"
        self._pending_source = "seed"
        return WorkbenchState.process_pending

    @rx.event
    async def handle_upload(self, files: list[rx.UploadFile]):
        if self.processing:
            return
        texts: dict[str, str] = {}
        for f in files:
            name = (getattr(f, "name", None) or getattr(f, "filename", None) or "").lower()
            data = (await f.read()).decode("utf-8", errors="replace")
            if name.endswith(".json"):
                texts["promo"] = data
            elif "erp" in name:
                texts["erp"] = data
            elif "pos" in name:
                texts["pos"] = data
        if "pos" not in texts:
            return rx.toast.error(f"Upload needs a POS settlement CSV (file name containing "
                                  f"'pos'). Expected: {ERP_FILE}, {POS_FILE}, {PROMO_FILE}")
        try:
            cases = cases_from_feeds(texts.get("erp", "po_number\n"), texts["pos"],
                                     texts.get("promo", "{}"))
        except Exception as e:  # noqa: BLE001
            return rx.toast.error(f"Could not parse feeds: {e}")
        self._pending_cases = cases
        self._pending_name = f"Upload · {len(cases)} rows"
        self._pending_source = "upload"
        return WorkbenchState.process_pending

    @rx.event(background=True)
    async def process_pending(self):
        judge = LLMJudge()
        async with self:
            if self.processing or not self._pending_cases:
                return
            cases, name, source = self._pending_cases, self._pending_name, self._pending_source
            self._pending_cases = []
            self.processing = True
            self.progress = 0
            self.progress_total = len(cases)
            self.progress_phase = "Tier 1"
            role = self.role
            self.judge_label = judge.describe()

        def start():
            ensure_db()
            with rx.session() as s:
                b = svc.create_batch(s, name, source=source, acting_role=role,
                                     judge_mode=judge.describe(), total=len(cases))
                seen = svc.posted_settlement_ids(s)
                s.commit()
                return b.id, seen

        batch_id = None
        try:
            batch_id, seen = await asyncio.to_thread(start)
            known = svc.erp_po_index(cases)

            # Judge every needs_review row concurrently, then save rows in order.
            todo = await asyncio.to_thread(plan_judge_calls, cases, model=judge.model,
                                           known_erp_pos=known, seen_settlement_ids=seen)
            async with self:
                self.progress_phase = "Judging"
                self.progress = 0
                self.progress_total = len(todo)
            gate = asyncio.Semaphore(judge_concurrency())

            async def judge_one(key, case, t1):
                async with gate:
                    return key, await asyncio.to_thread(judge.judge, case, t1)

            results = {}
            for i, fut in enumerate(asyncio.as_completed(
                    [judge_one(k, c, t1) for k, (c, t1) in todo.items()]), start=1):
                key, res = await fut
                results[key] = res
                async with self:
                    self.progress = i
            judge = PrefetchedJudge(judge, results)
            async with self:
                self.progress_phase = "Saving"
                self.progress = 0
                self.progress_total = len(cases)

            def one(raw):
                with rx.session() as s:
                    b = s.get(ReconciliationBatch, batch_id)
                    svc.ingest_case(s, b, raw, judge, known_erp_pos=known, seen_ids=seen)
                    s.commit()

            for i, raw in enumerate(cases, start=1):
                await asyncio.to_thread(one, raw)
                async with self:
                    self.progress = i
                    if i % 4 == 0 or i == len(cases):
                        self._load_rows()

            def finish():
                with rx.session() as s:
                    b = svc.finalize_batch(s, s.get(ReconciliationBatch, batch_id))
                    s.commit()
                    return (b.auto_approved_count, b.flagged_count, b.blocked_count, b.llm_calls)

            auto, review, blocked, calls = await asyncio.to_thread(finish)
            async with self:
                self.processing = False
                self._refresh()
            yield rx.toast.success(
                f"{name}: {auto} auto-matched, {review} to review, {blocked} blocked · "
                f"{calls} LLM calls", duration=5000)
        except Exception as e:  # noqa: BLE001
            if batch_id is not None:
                def fail():
                    with rx.session() as s:
                        svc.fail_batch(s, batch_id, e)
                try:
                    await asyncio.to_thread(fail)
                except Exception:  # noqa: BLE001 - never mask the original error
                    pass
            async with self:
                self.processing = False
                self._refresh()
            yield rx.toast.error(f"Reconciliation failed: {type(e).__name__}: {e}")

    @rx.event(background=True)
    async def run_evals(self):
        async with self:
            if self.eval_running:
                return
            self.eval_running = True
        try:
            rep = await asyncio.to_thread(run_suite, LLMJudge())
        except Exception as e:  # noqa: BLE001
            async with self:
                self.eval_running = False
            yield rx.toast.error(f"Eval run failed: {e}")
            return
        async with self:
            self.eval_running = False
            self.eval_judge = rep.judge
            self.eval_summary = (f"{rep.passed}/{rep.n_cases} passed · {rep.wall_clock_s:.2f}s "
                                 f"wall clock · judge: {rep.judge}")
            self.eval_metrics = [
                Metric("Invariant catch rate", pct(rep.invariant_catch_rate),
                       f"{rep.invariant_cases} hard violations caught before any LLM call"),
                Metric("False block rate", pct(rep.false_block_rate),
                       "legit rows wrongly blocked"),
                Metric("Triage accuracy", pct(rep.triage_accuracy), "status matches ground truth"),
                Metric("Judge accuracy", pct(rep.judge_accuracy),
                       f"{rep.judge_cases} needs_review cases"),
                Metric("Judge precision / recall", f"{pct(rep.judge_precision_macro)} / "
                       f"{pct(rep.judge_recall_macro)}", "macro-averaged over actions"),
                Metric("Cohen's κ", f"{rep.judge_kappa:.3f}", "judge vs ground-truth labels"),
                Metric("Citations verified", pct(rep.citation_verified_rate),
                       "verbatim quotes match the source field"),
                Metric("Brier score", "—" if rep.brier_score is None else f"{rep.brier_score:.3f}",
                       "confidence calibration (lower is better)"),
            ]
            self.eval_cost = [
                Metric("LLM calls avoided", pct(rep.llm_calls_avoided_pct),
                       f"{rep.llm_calls} of {rep.n_cases} rows reached the judge"),
                Metric("Judge spend", f"${rep.total_cost_usd:.4f}",
                       f"{rep.total_input_tokens:,} in / {rep.total_output_tokens:,} out tokens"),
                Metric("Latency p50 / p95", f"{rep.latency_p50_ms:,.0f} / "
                       f"{rep.latency_p95_ms:,.0f} ms", "per judged row"),
                Metric("Cost per 1k rows", f"${(rep.total_cost_usd / rep.n_cases * 1000):,.2f}"
                       if rep.n_cases else "—", "at this suite's routing mix"),
            ]
            self.eval_rows = [EvalRow(
                case_id=r.case_id, variant=r.variant, category=r.category,
                expected=r.expected_status, actual=r.actual_status,
                expected_action=r.expected_action or "—", actual_action=r.actual_action or "—",
                violations=", ".join(r.actual_violations) or "—", passed=r.passed,
                reasons="; ".join(r.failure_reasons), judge_mode=r.judge_mode,
                confidence="" if r.confidence is None else f"{r.confidence:.2f}",
                cost=f"${r.cost_usd:.4f}" if r.cost_usd else "—",
                latency=f"{r.latency_ms:,.0f} ms" if r.latency_ms else "—",
            ) for r in rep.results]
            self.kpi_judge_precision = pct(rep.judge_precision_macro)
            self.kpi_judge_hint = f"{rep.judge_cases} golden cases · {rep.judge.split(' ·')[0]}"
