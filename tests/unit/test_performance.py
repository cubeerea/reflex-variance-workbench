"""Step 3 of the review: concurrent judge calls and a paginated queue. The
concurrency must change wall-clock time only, never a single outcome."""

import threading
import time

from sqlmodel import select

from engine.invariants import evaluate_tier1
from engine.llm_judge import LLMJudge
from engine.pipeline import (
    PrefetchedJudge, plan_judge_calls, prefetch_judgements, reconcile, run_batch,
)
from workbench import services as svc
from workbench.models import AuditLog, VarianceRecord


class SlowCountingJudge(LLMJudge):
    """The offline stub with a fixed network-like delay, counting calls and the
    peak number running at once."""

    def __init__(self, delay: float = 0.0):
        super().__init__(mode="stub")
        self.delay = delay
        self.calls = 0
        self.running = 0
        self.peak = 0
        self._lock = threading.Lock()

    def judge(self, case, t1, *, record=False):  # noqa: ANN001
        with self._lock:
            self.calls += 1
            self.running += 1
            self.peak = max(self.peak, self.running)
        try:
            time.sleep(self.delay)
            return super().judge(case, t1, record=record)
        finally:
            with self._lock:
                self.running -= 1


def _serial(cases, judge):  # noqa: ANN001
    """The pre-change loop: one judge call at a time, in row order."""
    known = {c.erp.po_number for c in cases if c.erp is not None}
    seen, outs = set(), []
    for c in cases:
        outs.append(reconcile(c, judge, seen_settlement_ids=seen, known_erp_pos=known))
        seen.add(c.pos.pos_settlement_id)
    return outs


def _fingerprint(outs):  # noqa: ANN001
    return [o.model_dump(exclude={"judge": {"latency_ms"}}) for o in outs]


# --- Concurrent judging -----------------------------------------------------
def test_concurrent_batch_matches_serial_exactly(seed_cases):
    serial = _serial(seed_cases, LLMJudge(mode="stub"))
    for workers in (1, 3, 8):
        assert _fingerprint(run_batch(seed_cases, LLMJudge(mode="stub"),
                                      max_workers=workers)) == _fingerprint(serial)


def test_replayed_batch_matches_serial_exactly(seed_cases):
    """Same check with the recorded Opus answers: every key the prepass
    predicts is the key the serial loop asks for."""
    serial = _serial(seed_cases, LLMJudge(mode="replay"))
    assert all(o.judge is None or o.judge.mode == "replay" for o in serial)
    assert _fingerprint(run_batch(seed_cases, LLMJudge(mode="replay"))) == _fingerprint(serial)


def test_each_needs_review_row_is_judged_once(seed_cases):
    judge = SlowCountingJudge()
    outs = run_batch(seed_cases, judge)
    assert judge.calls == sum(o.judge is not None for o in outs) > 0


def test_judge_calls_overlap_and_finish_faster(seed_cases):
    delay = 0.2
    judge = SlowCountingJudge(delay)
    t0 = time.perf_counter()
    run_batch(seed_cases, judge, max_workers=8)
    elapsed = time.perf_counter() - t0
    assert judge.calls >= 4
    assert judge.peak > 1
    assert elapsed < judge.calls * delay / 2  # serial would take calls * delay


def test_concurrency_is_bounded(seed_cases):
    judge = SlowCountingJudge(0.05)
    run_batch(seed_cases, judge, max_workers=2)
    assert judge.peak <= 2


def test_plan_skips_duplicates_and_blocked_rows(seed_cases):
    """A row Tier 1 blocks (including a duplicate later in the same batch) is
    never sent to the judge."""
    known = {c.erp.po_number for c in seed_cases if c.erp is not None}
    judged = next(c for c in seed_cases
                  if evaluate_tier1(c, known_erp_pos=known).status == "needs_review")
    # Same settlement id, different payload: only the idempotency check stops it.
    ctx = judged.context.model_copy(update={"catalog_notes": "resubmitted by retailer portal"})
    dup = judged.model_copy(update={"case_id": "DUP-1", "context": ctx})
    cases = seed_cases + [dup]
    todo = plan_judge_calls(cases, model="m", known_erp_pos=known)
    planned = {c.case_id for c, _ in todo.values()}
    outs = _serial(cases, LLMJudge(mode="stub"))
    assert planned == {o.case_id for o in outs if o.judge is not None}
    assert "DUP-1" not in planned
    judge = SlowCountingJudge()
    run_batch(cases, judge)
    assert judge.calls == len(planned)  # no paid call wasted on the duplicate


def test_unplanned_row_falls_through_to_the_real_judge(seed_cases):
    inner = SlowCountingJudge()
    pre = PrefetchedJudge(inner, {})  # nothing prefetched
    outs = run_batch(seed_cases, pre)
    assert inner.calls == sum(o.judge is not None for o in outs) > 0


def test_ingest_cases_judges_concurrently_and_audits_in_row_order(session, seed_cases):
    judge = SlowCountingJudge(0.05)
    batch = svc.ingest_cases(session, "concurrent", seed_cases, judge)
    recs = session.exec(select(VarianceRecord).where(VarianceRecord.batch_id == batch.id)
                        .order_by(VarianceRecord.id)).all()
    assert [r.case_id for r in recs] == [c.case_id for c in seed_cases]
    assert judge.calls == sum(r.judge_mode == "stub" for r in recs) > 0
    assert judge.peak > 1
    assert svc.verify_audit_chain(session)[0]
    assert session.exec(select(AuditLog).where(AuditLog.action == "TIER2_JUDGED")).all()


def test_prefetch_is_idempotent(seed_cases):
    pre = prefetch_judgements(seed_cases, LLMJudge(mode="stub"))
    assert prefetch_judgements(seed_cases, pre) is pre


# --- Paginated queue ----------------------------------------------------------
def test_queue_summary_matches_python_totals(session, seed_cases, stub_judge):
    svc.ingest_cases(session, "a", seed_cases, stub_judge)
    recs = session.exec(select(VarianceRecord)).all()
    summ = svc.queue_summary(session)
    by_status = {}
    for r in recs:
        by_status[r.triage_status] = by_status.get(r.triage_status, 0) + 1
    assert summ.by_status == by_status
    assert abs(summ.reconciled_usd - sum(r.erp_total_usd for r in recs
                                         if r.triage_status in svc.RESOLVED_STATUSES)) < 0.01
    assert abs(summ.unresolved_usd - sum(r.exposure_usd for r in recs
                                         if r.triage_status in svc.UNRESOLVED_STATUSES)) < 0.01
    assert summ.tier1_blocked == sum(r.tier1_status == "blocked_invariant" for r in recs)


def test_queue_pages_cover_every_row_once(session, seed_cases, stub_judge):
    svc.ingest_cases(session, "a", seed_cases, stub_judge)
    every = [r.id for r in session.exec(select(VarianceRecord).order_by(VarianceRecord.id))]
    paged, offset = [], 0
    while page := svc.queue_page(session, None, offset=offset, limit=7):
        paged += [r.id for r in page]
        offset += 7
    assert paged == every
    blocked = svc.queue_page(session, ("blocked_invariant",), offset=0, limit=100)
    assert blocked and all(r.triage_status == "blocked_invariant" for r in blocked)


def test_archived_rows_leave_the_queue(session, seed_cases, stub_judge):
    svc.ingest_cases(session, "a", seed_cases, stub_judge)
    svc.reset_demo(session, "finance_manager")
    assert svc.queue_summary(session).by_status == {}
    assert svc.queue_page(session, None, offset=0, limit=50) == []
