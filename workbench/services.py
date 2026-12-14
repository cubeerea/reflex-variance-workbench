"""Business logic behind the rx.State event handlers.

Every function takes an open SQLModel ``Session`` so the exact same code runs
inside ``with rx.session() as session:`` in the app and against an in-memory
SQLite engine in the test suite. Every state mutation writes an AuditLog row in
the same transaction as the change it describes.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from datetime import timezone
from pathlib import Path
from typing import Any, Iterable, Optional

import sqlalchemy as sa
from sqlmodel import Session, col, func, select

from engine.invariants import rbac_violation, sanitize_text
from engine.llm_judge import LLMJudge
from engine.pipeline import GOLDEN_PATH, prefetch_judgements, reconcile
from engine.schemas import PROPOSED_ACTIONS, ROLE_LIMITS_USD, Outcome, ReconCase

from .models import AuditChainHead, AuditLog, ReconciliationBatch, VarianceRecord, utcnow

# Rows a human still has to decide. Auto-resolved rows are final but a human may
# still reverse one with an override (that is how a judge mistake becomes an
# eval case).
OPEN_STATUSES = ("needs_review", "blocked_invariant")
AUTO_STATUSES = ("auto_matched", "auto_resolved")
OVERRIDABLE_STATUSES = OPEN_STATUSES + AUTO_STATUSES
MIN_REASON_LEN = 10

# Actions that release money to the retailer.
PAYING_ACTIONS = frozenset({"approve_settlement", "apply_promo_credit"})
# Hard blocks no role may resolve with a paying action, reason or not: paying
# a duplicate is a double payment, a currency mismatch has no FX rate on file,
# and a row that failed processing was never actually checked.
NO_PAYOUT_VIOLATIONS = ("DUPLICATE_IDEMPOTENCY_KEY", "CURRENCY_MISMATCH_", "PROCESSING_ERROR")

# Straight-through processing for rows the LLM judged. A judged row skips human
# review only when every guardrail holds; anything else stays in the queue.
AUTO_RESOLVE_MIN_CONFIDENCE = float(os.environ.get("AUTO_RESOLVE_MIN_CONFIDENCE", "0.90"))
AUTO_RESOLVE_MAX_PAYOUT_USD = float(os.environ.get("AUTO_RESOLVE_MAX_PAYOUT_USD", "500"))
JUDGE_DOUBT_FLAGS = ("JUDGE_ERROR", "UNVERIFIED_CITATION", "LOW_CONFIDENCE_JUDGE")


def auto_resolve_refusal(out: Outcome) -> Optional[str]:
    """None when a judged row may be resolved without a human, else the reason
    it stays in review. Stub verdicts never qualify: only a real model call."""
    jr = out.judge
    if out.triage_status != "needs_review" or out.action_source != "tier2":
        return "not a judged row"
    if jr is None or jr.verdict is None or jr.mode not in ("live", "replay"):
        return "no model verdict"
    if not jr.citations_verified:
        return "citations not verified"
    doubts = [f for f in out.review_flags if f in JUDGE_DOUBT_FLAGS]
    if doubts:
        return ", ".join(doubts)
    if out.confidence is None or out.confidence < AUTO_RESOLVE_MIN_CONFIDENCE:
        return f"confidence below {AUTO_RESOLVE_MIN_CONFIDENCE:.2f}"
    if out.proposed_action in PAYING_ACTIONS \
            and out.tier1.exposure_usd > AUTO_RESOLVE_MAX_PAYOUT_USD:
        return f"pays out more than ${AUTO_RESOLVE_MAX_PAYOUT_USD:,.0f}"
    return None


def allowed_override_actions(rec: VarianceRecord) -> list[str]:
    """Actions a human may reclassify this row to (RBAC limits are checked on submit)."""
    hard = any(v.startswith(NO_PAYOUT_VIOLATIONS)
               for v in json.loads(rec.invariant_violations or "[]"))
    return [a for a in PROPOSED_ACTIONS if not (hard and a in PAYING_ACTIONS)]


def default_override_action(rec: VarianceRecord) -> str:
    """The most likely correction: never the action already chosen, never a payout
    the row can't take."""
    allowed = allowed_override_actions(rec)
    current = rec.resolved_action or rec.ai_proposed_action
    violations = json.loads(rec.invariant_violations or "[]")
    prefer = ["reject_duplicate"] if "DUPLICATE_IDEMPOTENCY_KEY" in violations else []
    prefer += ["dispute_deduction", "dispute_shortage", "reject_duplicate", "approve_settlement"]
    for a in prefer:
        if a in allowed and a != current:
            return a
    return allowed[0]


def can_approve(rec: VarianceRecord) -> bool:
    """Whether 'Approve proposal' can succeed for some human role."""
    if rec.triage_status not in OPEN_STATUSES or not rec.ai_proposed_action:
        return False
    if rec.triage_status == "blocked_invariant":
        return _only_rbac_block(rec) or rec.ai_proposed_action not in PAYING_ACTIONS
    return True


class ActionDenied(Exception):
    """Raised when a human action is refused (RBAC, missing reason, bad state)."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------
# Immutable, hash-chained audit log
# ---------------------------------------------------------------------------
class AuditImmutableError(RuntimeError):
    pass


_GUARDS_INSTALLED = False


def install_audit_guards() -> None:
    """Refuse UPDATE / DELETE of AuditLog rows at the ORM layer."""
    global _GUARDS_INSTALLED
    if _GUARDS_INSTALLED:
        return

    @sa.event.listens_for(AuditLog, "before_update")
    def _no_update(mapper, connection, target):  # noqa: ANN001
        raise AuditImmutableError("AuditLog is append-only: UPDATE refused")

    @sa.event.listens_for(AuditLog, "before_delete")
    def _no_delete(mapper, connection, target):  # noqa: ANN001
        raise AuditImmutableError("AuditLog is append-only: DELETE refused")

    @sa.event.listens_for(Session, "do_orm_execute")
    def _no_bulk(state):  # noqa: ANN001
        if (state.is_update or state.is_delete) and any(
                getattr(m, "class_", None) is AuditLog for m in state.all_mappers):
            raise AuditImmutableError("AuditLog is append-only: bulk UPDATE/DELETE refused")

    _GUARDS_INSTALLED = True


def _ts(dt) -> str:  # noqa: ANN001
    """Timezone-stable timestamp string (SQLite drops tzinfo on read-back)."""
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%f")


def _entry_digest(e: AuditLog) -> str:
    body = json.dumps({
        "variance_record_id": e.variance_record_id, "batch_id": e.batch_id,
        "actor_role": e.actor_role, "action": e.action, "previous_state": e.previous_state,
        "new_state": e.new_state, "override_reason": e.override_reason, "detail": e.detail,
        "timestamp": _ts(e.timestamp), "prev_hash": e.prev_hash,
    }, sort_keys=True)
    return hashlib.sha256(body.encode()).hexdigest()


def _lock_chain(session: Session) -> None:
    """Serialize audit writers until the caller's transaction ends.

    Without this, two sessions can read the same last entry and both chain
    onto it, which forks the log and makes ``verify_audit_chain`` fail. The
    UPDATE takes SQLite's write lock (other writers wait on the busy timeout)
    or a Postgres row lock (under READ COMMITTED the waiter's next SELECT then
    sees the committed entry), so the read-then-insert below is atomic.
    """
    res = session.execute(sa.update(AuditChainHead).where(AuditChainHead.id == 1)
                          .values(seq=AuditChainHead.seq + 1))
    if res.rowcount == 0:  # table predates the after_create seed row
        session.add(AuditChainHead(id=1, seq=1))
        session.flush()


def write_audit(session: Session, *, actor_role: str, action: str,
                variance_record_id: Optional[int] = None, batch_id: Optional[int] = None,
                previous_state: str = "", new_state: str = "",
                override_reason: Optional[str] = None, detail: str | dict = "") -> AuditLog:
    _lock_chain(session)
    last = session.exec(select(AuditLog).order_by(AuditLog.id.desc()).limit(1)).first()
    entry = AuditLog(
        variance_record_id=variance_record_id, batch_id=batch_id, actor_role=actor_role,
        action=action, previous_state=previous_state, new_state=new_state,
        override_reason=override_reason,
        detail=detail if isinstance(detail, str) else json.dumps(detail, sort_keys=True),
        timestamp=utcnow(), prev_hash=last.entry_hash if last else "GENESIS",
    )
    entry.entry_hash = _entry_digest(entry)
    session.add(entry)
    session.flush()
    return entry


def verify_audit_chain(session: Session) -> tuple[bool, int, Optional[int]]:
    """Return (ok, entries_checked, first_bad_id)."""
    prev = "GENESIS"
    n = 0
    for e in session.exec(select(AuditLog).order_by(AuditLog.id)):
        n += 1
        if e.prev_hash != prev or _entry_digest(e) != e.entry_hash:
            return False, n, e.id
        prev = e.entry_hash
    return True, n, None


# ---------------------------------------------------------------------------
# Ingest
# ---------------------------------------------------------------------------
def posted_settlement_ids(session: Session) -> set[str]:
    rows = session.exec(select(VarianceRecord.pos_settlement_id).where(
        VarianceRecord.archived == False)).all()  # noqa: E712
    return {r for r in rows if r}


def _sanitized_payload(case: ReconCase, out: Outcome, prior_ids: set[str]) -> str:
    feeds = case.model_dump(mode="json", exclude={"expected"})
    for path, clean in out.tier1.sanitized_fields.items():
        head, _, rest = path.partition(".")
        if head.startswith("deductions["):
            idx = int(head[len("deductions["):-1])
            feeds["deductions"][idx][rest] = clean
        elif head in feeds and isinstance(feeds[head], dict):
            feeds[head][rest] = clean
    if "DUPLICATE_IDEMPOTENCY_KEY" in out.invariant_violations:
        ids = feeds["context"].setdefault("ledger_settlement_ids", [])
        if case.pos.pos_settlement_id not in ids:
            ids.append(case.pos.pos_settlement_id)  # keep the row reproducible standalone
    return json.dumps(feeds, sort_keys=True)


def record_from_outcome(batch_id: int, case: ReconCase, out: Outcome, payload: str) -> VarianceRecord:
    t1, jr = out.tier1, out.judge
    v = jr.verdict if jr else None
    return VarianceRecord(
        batch_id=batch_id, case_id=case.case_id, category=case.category, title=case.title,
        sku_code=sanitize_text(case.pos.sku_code), retailer_name=sanitize_text(case.pos.retailer_name),
        po_number=sanitize_text(case.pos.po_number),
        pos_settlement_id=sanitize_text(case.pos.pos_settlement_id),
        erp_shipped_qty=t1.erp_qty_each, erp_unit_price=t1.erp_unit_price_each,
        erp_total_usd=t1.erp_total_usd, pos_settled_qty=t1.pos_qty_each,
        pos_settled_usd=t1.pos_settled_usd, promo_deduction_usd=t1.deductions_usd,
        net_variance_usd=t1.net_variance_usd, exposure_usd=t1.exposure_usd,
        triage_status=out.triage_status, tier1_status=t1.status,
        invariant_violations=json.dumps(out.invariant_violations),
        review_flags=json.dumps(out.review_flags), tier1_notes=json.dumps(t1.notes),
        ai_proposed_action=out.proposed_action, action_source=out.action_source,
        ai_confidence=out.confidence, ai_adjustment_usd=out.adjustment_usd,
        ai_rationale=(v.rationale if v else (jr.error or "") if jr else ""),
        ai_evidence_citations=json.dumps([c.model_dump() for c in jr.citation_checks] if jr else []),
        judge_mode=jr.mode if jr else "skipped",
        judge_cost_usd=jr.cost_usd if jr else 0.0, judge_latency_ms=jr.latency_ms if jr else 0.0,
        payload_json=payload,
    )


def create_batch(session: Session, name: str, *, source: str, acting_role: str,
                 judge_mode: str, total: int) -> ReconciliationBatch:
    batch = ReconciliationBatch(batch_name=name, status="processing", source=source,
                                acting_role=acting_role, judge_mode=judge_mode, total_records=total)
    session.add(batch)
    session.flush()
    write_audit(session, actor_role="system_ai", action="BATCH_STARTED", batch_id=batch.id,
                new_state="processing", detail={"name": name, "source": source, "rows": total,
                                                "judge": judge_mode})
    return batch


def ingest_case(session: Session, batch: ReconciliationBatch, raw: dict[str, Any] | ReconCase,
                judge: LLMJudge, *, known_erp_pos: set[str], seen_ids: set[str]) -> VarianceRecord:
    """Reconcile one row and persist it with its audit trail. ``seen_ids`` is
    mutated so idempotency holds across the batch and across prior batches."""
    case = raw if isinstance(raw, ReconCase) else None
    if case is None:
        try:
            case = ReconCase.model_validate(raw)
        except Exception:  # noqa: BLE001 - malformed rows are recorded, not dropped
            out = reconcile(raw, judge)
            rec = VarianceRecord(batch_id=batch.id, case_id=str(raw.get("case_id", "MALFORMED")),
                                 title="Malformed row", triage_status="blocked_invariant",
                                 tier1_status="blocked_invariant",
                                 invariant_violations=json.dumps(out.invariant_violations),
                                 tier1_notes=json.dumps(out.tier1.notes),
                                 payload_json=json.dumps({"raw": sanitize_text(json.dumps(raw)[:400])}))
            session.add(rec)
            session.flush()
            write_audit(session, actor_role="system_ai", action="TIER1_BLOCKED",
                        variance_record_id=rec.id, batch_id=batch.id, new_state=rec.triage_status,
                        detail={"violations": out.invariant_violations})
            return rec
    try:
        # Pure computation: nothing has touched the session yet, so a failure
        # here quarantines this one row instead of aborting the batch.
        out = reconcile(case, judge, seen_settlement_ids=seen_ids, known_erp_pos=known_erp_pos)
        rec = record_from_outcome(batch.id, case, out, _sanitized_payload(case, out, seen_ids))
    except Exception as e:  # noqa: BLE001
        return quarantine_row(session, batch, case, e, seen_ids=seen_ids)
    if out.triage_status == "needs_review" and auto_resolve_refusal(out) is None:
        rec.triage_status = "auto_resolved"
    if rec.triage_status in AUTO_STATUSES:  # final without a human click
        rec.resolved_action, rec.resolved_by_role = out.proposed_action, "system_ai"
    session.add(rec)
    session.flush()
    seen_ids.add(case.pos.pos_settlement_id)

    t1 = out.tier1
    if t1.status == "blocked_invariant":
        write_audit(session, actor_role="system_ai", action="TIER1_BLOCKED",
                    variance_record_id=rec.id, batch_id=batch.id, new_state=rec.triage_status,
                    detail={"violations": t1.violations, "llm_called": False})
        for v in t1.violations:
            if v.startswith("RBAC_"):
                attempt = case.context.approval_attempt
                write_audit(session, actor_role=attempt.role if attempt else "system_ai",
                            action="RBAC_DENIED", variance_record_id=rec.id, batch_id=batch.id,
                            previous_state="needs_review", new_state="blocked_invariant",
                            detail={"violation": v, "exposure_usd": t1.exposure_usd})
    elif t1.status == "auto_matched":
        write_audit(session, actor_role="system_ai", action="TIER1_AUTO_MATCHED",
                    variance_record_id=rec.id, batch_id=batch.id, new_state=rec.triage_status,
                    detail={"flags": t1.review_flags, "net_variance_usd": t1.net_variance_usd})
    else:
        jr = out.judge
        write_audit(session, actor_role="system_ai", action="TIER2_JUDGED",
                    variance_record_id=rec.id, batch_id=batch.id, previous_state="needs_review",
                    new_state=rec.triage_status,
                    detail={"proposed_action": out.proposed_action, "confidence": out.confidence,
                            "judge_mode": jr.mode if jr else None,
                            "citations_verified": jr.citations_verified if jr else None,
                            "flags": out.review_flags})
        if rec.triage_status == "auto_resolved":
            write_audit(session, actor_role="system_ai", action="AUTO_RESOLVED",
                        variance_record_id=rec.id, batch_id=batch.id,
                        previous_state="needs_review", new_state="auto_resolved",
                        detail={"action": rec.resolved_action, "confidence": out.confidence,
                                "exposure_usd": rec.exposure_usd,
                                "policy": {"min_confidence": AUTO_RESOLVE_MIN_CONFIDENCE,
                                           "max_payout_usd": AUTO_RESOLVE_MAX_PAYOUT_USD}})
    return rec


def quarantine_row(session: Session, batch: ReconciliationBatch, case: ReconCase,
                   error: BaseException, *, seen_ids: set[str]) -> VarianceRecord:
    """Record a row that crashed during processing as a hard block a human must
    look at, so one bad row never stops or hides the rest of the batch."""
    msg = sanitize_text(f"{type(error).__name__}: {error}")[:300]
    rec = VarianceRecord(
        batch_id=batch.id, case_id=case.case_id, category=case.category,
        title=case.title or "Row failed processing",
        sku_code=sanitize_text(case.pos.sku_code), retailer_name=sanitize_text(case.pos.retailer_name),
        po_number=sanitize_text(case.pos.po_number),
        pos_settlement_id=sanitize_text(case.pos.pos_settlement_id),
        pos_settled_usd=round(case.pos.settled_amount, 2),
        triage_status="blocked_invariant", tier1_status="blocked_invariant",
        invariant_violations=json.dumps(["PROCESSING_ERROR"]),
        tier1_notes=json.dumps([f"PROCESSING_ERROR: {msg}"]),
        judge_mode="skipped",
        payload_json=json.dumps({"raw": sanitize_text(case.model_dump_json(exclude={"expected"}))[:400]}),
    )
    session.add(rec)
    session.flush()
    seen_ids.add(case.pos.pos_settlement_id)
    write_audit(session, actor_role="system_ai", action="ROW_QUARANTINED",
                variance_record_id=rec.id, batch_id=batch.id, new_state=rec.triage_status,
                detail={"error": msg})
    return rec


def fail_batch(session: Session, batch_id: int, error: BaseException | str) -> None:
    """Mark a batch that died mid-run as failed (instead of 'processing' forever)."""
    batch = session.get(ReconciliationBatch, batch_id)
    if batch is None or batch.status != "processing":
        return
    msg = sanitize_text(str(error) if isinstance(error, str)
                        else f"{type(error).__name__}: {error}")[:300]
    batch.status = "failed"
    session.add(batch)
    write_audit(session, actor_role="system_ai", action="BATCH_FAILED", batch_id=batch.id,
                previous_state="processing", new_state="failed", detail={"error": msg})
    session.commit()


def finalize_batch(session: Session, batch: ReconciliationBatch) -> ReconciliationBatch:
    recs = session.exec(select(VarianceRecord).where(VarianceRecord.batch_id == batch.id)).all()
    batch.total_records = len(recs)
    batch.flagged_count = sum(r.triage_status == "needs_review" for r in recs)
    batch.blocked_count = sum(r.triage_status == "blocked_invariant" for r in recs)
    batch.auto_approved_count = sum(r.triage_status in AUTO_STATUSES for r in recs)
    batch.llm_calls = sum(r.judge_mode in ("live", "replay") for r in recs)
    batch.llm_cost_usd = round(sum(r.judge_cost_usd for r in recs), 6)
    batch.status = "completed"
    session.add(batch)
    write_audit(session, actor_role="system_ai", action="BATCH_COMPLETED", batch_id=batch.id,
                previous_state="processing", new_state="completed",
                detail={"rows": batch.total_records, "auto_matched": batch.auto_approved_count,
                        "needs_review": batch.flagged_count, "blocked": batch.blocked_count,
                        "llm_calls": batch.llm_calls, "llm_cost_usd": batch.llm_cost_usd})
    return batch


def erp_po_index(cases: Iterable[dict[str, Any] | ReconCase]) -> set[str]:
    """The batch's ERP shipment table, as a set of PO numbers."""
    out: set[str] = set()
    for c in cases:
        if isinstance(c, ReconCase):
            if c.erp is not None:
                out.add(c.erp.po_number)
        elif isinstance(c, dict) and isinstance(c.get("erp"), dict):
            po = c["erp"].get("po_number")
            if isinstance(po, str):
                out.add(po)
    return out


def ingest_cases(session: Session, name: str, cases: Iterable[dict[str, Any] | ReconCase],
                 judge: LLMJudge, *, source: str = "seed",
                 acting_role: str = "junior_analyst") -> ReconciliationBatch:
    """Synchronous convenience wrapper (tests / CLI). The app calls the steps
    individually from a background task so it can stream progress."""
    cases = list(cases)
    batch = create_batch(session, name, source=source, acting_role=acting_role,
                         judge_mode=judge.describe(), total=len(cases))
    known = erp_po_index(cases)
    seen = posted_settlement_ids(session)
    judge = prefetch_judgements(cases, judge, known_erp_pos=known, seen_settlement_ids=seen)
    for c in cases:
        ingest_case(session, batch, c, judge, known_erp_pos=known, seen_ids=seen)
    finalize_batch(session, batch)
    session.commit()
    return batch


# ---------------------------------------------------------------------------
# Queue reads (aggregates in SQL, rows one page at a time)
# ---------------------------------------------------------------------------
RESOLVED_STATUSES = ("auto_matched", "auto_resolved", "approved", "overridden", "rejected")
UNRESOLVED_STATUSES = ("needs_review", "blocked_invariant")


@dataclass
class QueueSummary:
    by_status: dict[str, int]
    reconciled_usd: float
    unresolved_usd: float
    tier1_blocked: int


def queue_summary(session: Session) -> QueueSummary:
    live = col(VarianceRecord.archived) == False  # noqa: E712
    status = col(VarianceRecord.triage_status)

    def total(column, statuses) -> float:  # noqa: ANN001
        return float(session.exec(select(func.coalesce(func.sum(column), 0.0))
                                  .where(live, status.in_(statuses))).one())

    return QueueSummary(
        by_status=dict(session.exec(select(status, func.count()).where(live)
                                    .group_by(status)).all()),
        reconciled_usd=total(VarianceRecord.erp_total_usd, RESOLVED_STATUSES),
        unresolved_usd=total(VarianceRecord.exposure_usd, UNRESOLVED_STATUSES),
        tier1_blocked=session.exec(select(func.count()).where(
            live, col(VarianceRecord.tier1_status) == "blocked_invariant")).one(),
    )


def queue_page(session: Session, statuses: Optional[Iterable[str]], *, offset: int,
               limit: int) -> list[VarianceRecord]:
    q = select(VarianceRecord).where(col(VarianceRecord.archived) == False)  # noqa: E712
    if statuses is not None:
        q = q.where(col(VarianceRecord.triage_status).in_(tuple(statuses)))
    return list(session.exec(q.order_by(VarianceRecord.id).offset(offset).limit(limit)).all())


# ---------------------------------------------------------------------------
# Human-in-the-loop actions
# ---------------------------------------------------------------------------
def _get(session: Session, record_id: int) -> VarianceRecord:
    rec = session.get(VarianceRecord, record_id)
    if rec is None:
        raise ActionDenied("NOT_FOUND", f"variance record {record_id} not found")
    return rec


def _deny(session: Session, rec: VarianceRecord, role: str, code: str, msg: str,
          attempted: str) -> None:
    write_audit(session, actor_role=role, action="RBAC_DENIED" if code.startswith("RBAC")
                else "ACTION_DENIED", variance_record_id=rec.id, batch_id=rec.batch_id,
                previous_state=rec.triage_status, new_state=rec.triage_status,
                detail={"attempted": attempted, "code": code, "exposure_usd": rec.exposure_usd})
    session.commit()
    raise ActionDenied(code, msg)


def _only_rbac_block(rec: VarianceRecord) -> bool:
    v = json.loads(rec.invariant_violations or "[]")
    return bool(v) and all(x.startswith("RBAC_") for x in v)


def approve(session: Session, record_id: int, role: str) -> VarianceRecord:
    rec = _get(session, record_id)
    if role not in ("junior_analyst", "finance_manager"):
        _deny(session, rec, role, "RBAC_AI_CANNOT_APPROVE", "Only humans can approve.", "approve")
    if rec.triage_status not in OPEN_STATUSES:
        _deny(session, rec, role, "ALREADY_RESOLVED",
              f"Row is already {rec.triage_status}.", "approve")
    if not rec.ai_proposed_action:
        _deny(session, rec, role, "NO_PROPOSAL",
              "No proposal to approve. Use Override & reclassify to choose an action.", "approve")
    if rec.triage_status == "blocked_invariant" and not can_approve(rec):
        _deny(session, rec, role, "HARD_INVARIANT",
              "Blocked by a hard invariant: a payout can't be approved. Use Override & "
              "reclassify (Finance Manager).", "approve")
    code = rbac_violation(role, rec.exposure_usd)
    if code:
        limit = ROLE_LIMITS_USD[role] or 0
        _deny(session, rec, role, code,
              f"{code}: exposure ${rec.exposure_usd:,.2f} exceeds your ${limit:,.0f} approval "
              f"limit. Escalate to a Finance Manager.", "approve")
    prev = rec.triage_status
    rec.triage_status = "approved"
    rec.resolved_action = rec.ai_proposed_action
    rec.resolved_by_role = role
    rec.updated_at = utcnow()
    session.add(rec)
    write_audit(session, actor_role=role, action="APPROVED_PROPOSAL", variance_record_id=rec.id,
                batch_id=rec.batch_id, previous_state=prev, new_state="approved",
                detail={"action": rec.ai_proposed_action, "source": rec.action_source,
                        "exposure_usd": rec.exposure_usd})
    session.commit()
    session.refresh(rec)
    return rec


def override(session: Session, record_id: int, role: str, new_action: str,
             reason: str) -> VarianceRecord:
    rec = _get(session, record_id)
    reason = sanitize_text((reason or "").strip())
    if role not in ("junior_analyst", "finance_manager"):
        _deny(session, rec, role, "RBAC_AI_CANNOT_APPROVE", "Only humans can override.", "override")
    if len(reason) < MIN_REASON_LEN:
        raise ActionDenied("REASON_REQUIRED",
                           f"An override reason of at least {MIN_REASON_LEN} characters is required.")
    if new_action not in PROPOSED_ACTIONS:
        raise ActionDenied("BAD_ACTION", f"Unknown action {new_action!r}.")
    if rec.triage_status not in OVERRIDABLE_STATUSES:
        _deny(session, rec, role, "ALREADY_RESOLVED",
              f"Row is already {rec.triage_status}.", "override")
    if rec.triage_status == "blocked_invariant" and role != "finance_manager":
        _deny(session, rec, role, "RBAC_HARD_INVARIANT_MANAGER_ONLY",
              "Only a Finance Manager may override a hard-invariant block.", "override")
    if new_action in PAYING_ACTIONS:
        hard = [v for v in json.loads(rec.invariant_violations or "[]")
                if v.startswith(NO_PAYOUT_VIOLATIONS)]
        if hard:
            _deny(session, rec, role, "NON_OVERRIDABLE_INVARIANT",
                  f"{', '.join(hard)} can't be resolved with {new_action}: no role may release "
                  f"payment on this row. Reject or dispute it instead.", "override")
    if new_action == "approve_settlement":
        code = rbac_violation(role, rec.exposure_usd)
        if code:
            _deny(session, rec, role, code,
                  f"{code}: reclassifying to approve exposes ${rec.exposure_usd:,.2f}.", "override")
    prev = rec.triage_status
    rec.triage_status = "rejected" if new_action == "reject_duplicate" else "overridden"
    rec.resolved_action = new_action
    rec.resolved_by_role = role
    rec.updated_at = utcnow()
    session.add(rec)
    write_audit(session, actor_role=role, action="OVERRIDE_RECLASSIFIED", variance_record_id=rec.id,
                batch_id=rec.batch_id, previous_state=prev, new_state=rec.triage_status,
                override_reason=reason,
                detail={"from_action": rec.ai_proposed_action, "to_action": new_action,
                        "reversed_auto": prev in AUTO_STATUSES})
    session.commit()
    session.refresh(rec)
    return rec


def golden_case(rec: VarianceRecord) -> dict[str, Any]:
    """The human-corrected row as a regression case for the eval suite."""
    feeds = json.loads(rec.payload_json)
    t1_status = rec.tier1_status or rec.triage_status
    violations = json.loads(rec.invariant_violations or "[]")
    flags = [f for f in json.loads(rec.review_flags or "[]")
             if f not in ("UNVERIFIED_CITATION", "LOW_CONFIDENCE_JUDGE", "JUDGE_ERROR")]
    if t1_status == "needs_review":
        exp_action = rec.resolved_action or rec.ai_proposed_action
    else:
        exp_action = rec.ai_proposed_action if rec.action_source == "tier1" else None
    return {
        "case_id": f"{rec.case_id}-GOLD-{rec.id}",
        "category": rec.category, "title": f"[human-corrected] {rec.title}",
        "description": f"Exported from batch {rec.batch_id}, record {rec.id}; resolved by "
                       f"{rec.resolved_by_role or 'n/a'} as {rec.resolved_action or 'n/a'}.",
        **{k: feeds.get(k) for k in ("erp", "pos", "deductions", "contracts", "context")},
        "expected": {"triage_status": t1_status, "invariant_violations": violations,
                     "proposed_action": exp_action, "review_flags": flags,
                     "adjustment_usd": None},
    }


def export_to_golden(session: Session, record_id: int, role: str,
                     path: Path = GOLDEN_PATH) -> dict[str, Any]:
    rec = _get(session, record_id)
    if rec.triage_status not in ("approved", "overridden", "rejected"):
        raise ActionDenied("UNRESOLVED", "Resolve the row (approve or override) before exporting "
                                         "it as a labelled eval case.")
    if "PROCESSING_ERROR" in json.loads(rec.invariant_violations or "[]"):
        raise ActionDenied("NOT_REPRODUCIBLE", "This row failed processing, so Tier 1 can't "
                                               "reproduce its label. Fix the feed and re-run it.")
    case = golden_case(rec)
    ReconCase.model_validate(case)  # never write an invalid case
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = [json.loads(l) for l in path.read_text().splitlines() if l.strip()] \
        if path.exists() else []
    existing = [c for c in existing if c["case_id"] != case["case_id"]] + [case]
    path.write_text("".join(json.dumps(c, sort_keys=True) + "\n" for c in existing))
    rec.exported_to_golden = True
    rec.updated_at = utcnow()
    session.add(rec)
    write_audit(session, actor_role=role, action="EXPORTED_TO_GOLDEN", variance_record_id=rec.id,
                batch_id=rec.batch_id, previous_state=rec.triage_status,
                new_state=rec.triage_status,
                detail={"golden_case_id": case["case_id"], "file": str(path.name)})
    session.commit()
    return case


def log_role_switch(session: Session, from_role: str, to_role: str) -> None:
    write_audit(session, actor_role=to_role, action="ROLE_SWITCH", previous_state=from_role,
                new_state=to_role)
    session.commit()


def reset_demo(session: Session, role: str) -> int:
    """Archive every batch and record for a fresh demo. Nothing is deleted: the
    audit log keeps pointing at real rows, and the reset itself is audited."""
    recs = session.exec(select(VarianceRecord).where(VarianceRecord.archived == False)).all()  # noqa: E712
    for r in recs:
        r.archived = True
        session.add(r)
    for b in session.exec(select(ReconciliationBatch).where(
            ReconciliationBatch.archived == False)).all():  # noqa: E712
        b.archived = True
        session.add(b)
    write_audit(session, actor_role=role, action="DEMO_RESET",
                detail={"records_archived": len(recs)})
    session.commit()
    return len(recs)
