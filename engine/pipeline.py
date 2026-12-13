"""Two-tier reconciliation pipeline: Tier 1 gate first, LLM judge only if needed."""

from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from .invariants import evaluate_tier1, parse_case
from .llm_judge import LOW_CONFIDENCE, LLMJudge, cache_key, judge_payload
from .schemas import JudgeResult, Outcome, ReconCase, Tier1Result

ROOT = Path(__file__).resolve().parent.parent
SEED_PATH = ROOT / "seed_data" / "adversarial_20.json"
GOLDEN_PATH = ROOT / "tests" / "evals" / "golden_dataset.jsonl"


def load_seed_cases(path: Path = SEED_PATH) -> list[ReconCase]:
    data = json.loads(path.read_text())
    return [ReconCase.model_validate(c) for c in data["cases"]]


def load_golden_cases(path: Path = GOLDEN_PATH) -> list[ReconCase]:
    if not path.exists():
        return []
    return [ReconCase.model_validate(json.loads(l)) for l in path.read_text().splitlines()
            if l.strip()]


def reconcile(
    case: ReconCase | dict[str, Any],
    judge: Optional[LLMJudge] = None,
    *,
    seen_settlement_ids: Optional[set[str]] = None,
    known_erp_pos: Optional[set[str]] = None,
    acting_role: Optional[str] = None,
) -> Outcome:
    if isinstance(case, dict):
        parsed, _ = parse_case(case)
        if parsed is None:
            t1 = evaluate_tier1(case)
            return Outcome(case_id=str(case.get("case_id", "?")), triage_status=t1.status,
                           invariant_violations=t1.violations, review_flags=[],
                           proposed_action=None, action_source="none", confidence=None,
                           adjustment_usd=None, llm_called=False, tier1=t1)
        case = parsed

    t1: Tier1Result = evaluate_tier1(case, seen_settlement_ids=seen_settlement_ids,
                                     known_erp_pos=known_erp_pos, acting_role=acting_role)
    out = Outcome(case_id=case.case_id, triage_status=t1.status,
                  invariant_violations=list(t1.violations), review_flags=list(t1.review_flags),
                  proposed_action=t1.deterministic_action,
                  action_source="tier1" if t1.deterministic_action else "none",
                  confidence=1.0 if t1.deterministic_action else None,
                  adjustment_usd=None, llm_called=False, tier1=t1)
    if t1.status != "needs_review":
        return out  # deterministic decision: the LLM is never called

    judge = judge or LLMJudge()
    jr = judge.judge(case, t1)
    out.judge = jr
    out.llm_called = jr.mode in ("live", "replay")
    if jr.verdict is None:
        out.review_flags.append("JUDGE_ERROR")
        return out
    v = jr.verdict
    out.proposed_action = v.proposed_action
    out.action_source = "tier2"
    out.adjustment_usd = v.adjustment_usd
    conf = v.confidence
    if not jr.citations_verified:
        out.review_flags.append("UNVERIFIED_CITATION")
        conf = min(conf, 0.5)
    if conf < LOW_CONFIDENCE:
        out.review_flags.append("LOW_CONFIDENCE_JUDGE")
    out.confidence = round(conf, 3)
    return out


# ---------------------------------------------------------------------------
# Concurrent judging
# ---------------------------------------------------------------------------
# Tier 1 has to run in row order (idempotency keys accumulate), but the judge
# calls it routes to are independent of each other. So a batch runs Tier 1 once
# up front to find the needs_review rows, judges those concurrently, and the
# normal serial loop then picks each answer up by cache key. A key the prepass
# did not predict just falls through to an ordinary judge call, so the prepass
# changes speed, never outcomes.
DEFAULT_CONCURRENCY = 8


def judge_concurrency() -> int:
    try:
        return max(1, int(os.environ.get("JUDGE_CONCURRENCY", DEFAULT_CONCURRENCY)))
    except ValueError:
        return DEFAULT_CONCURRENCY


class PrefetchedJudge:
    """Wraps an LLMJudge and serves verdicts computed ahead of time."""

    def __init__(self, inner: LLMJudge, results: Optional[dict[str, JudgeResult]] = None):
        self.inner = inner
        self.results: dict[str, JudgeResult] = dict(results or {})

    @property
    def mode(self) -> str:
        return self.inner.mode

    @property
    def model(self) -> str:
        return self.inner.model

    def describe(self) -> str:
        return self.inner.describe()

    def judge(self, case: ReconCase, t1: Tier1Result, *, record: bool = False) -> JudgeResult:
        hit = self.results.get(cache_key(judge_payload(case, t1), self.inner.model))
        return hit if hit is not None else self.inner.judge(case, t1, record=record)


def plan_judge_calls(cases: Iterable[ReconCase | dict[str, Any]], *, model: str,
                     known_erp_pos: Optional[set[str]] = None,
                     seen_settlement_ids: Optional[set[str]] = None,
                     acting_role: Optional[str] = None,
                     ) -> dict[str, tuple[ReconCase, Tier1Result]]:
    """Run Tier 1 in row order, as the serial loop will, and return the distinct
    judge calls it is going to make, keyed by cache key."""
    seen = set(seen_settlement_ids or ())
    todo: dict[str, tuple[ReconCase, Tier1Result]] = {}
    for c in cases:
        if isinstance(c, dict):
            c, _ = parse_case(c)
            if c is None:
                continue  # malformed rows are blocked and never judged
        try:
            t1 = evaluate_tier1(c, seen_settlement_ids=seen, known_erp_pos=known_erp_pos,
                                acting_role=acting_role)
            if t1.status == "needs_review":
                todo.setdefault(cache_key(judge_payload(c, t1), model), (c, t1))
        except Exception:  # noqa: BLE001 - the serial loop quarantines this row
            pass
        seen.add(c.pos.pos_settlement_id)
    return todo


def judge_all(todo: dict[str, tuple[ReconCase, Tier1Result]], judge: LLMJudge, *,
              max_workers: Optional[int] = None,
              on_result: Optional[Callable[[int, int], None]] = None) -> PrefetchedJudge:
    """Make the planned judge calls on a thread pool. ``on_result(done, total)``
    is called from the calling thread as each one finishes."""
    results: dict[str, JudgeResult] = {}
    if todo:
        workers = min(len(todo), max_workers or judge_concurrency())
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="judge") as pool:
            futures = {pool.submit(judge.judge, c, t1): k for k, (c, t1) in todo.items()}
            for i, fut in enumerate(as_completed(futures), start=1):
                results[futures[fut]] = fut.result()  # judge() returns errors, never raises
                if on_result:
                    on_result(i, len(todo))
    return PrefetchedJudge(judge, results)


def prefetch_judgements(cases: Iterable[ReconCase | dict[str, Any]], judge: LLMJudge, *,
                        known_erp_pos: Optional[set[str]] = None,
                        seen_settlement_ids: Optional[set[str]] = None,
                        acting_role: Optional[str] = None,
                        max_workers: Optional[int] = None) -> PrefetchedJudge:
    """Judge every needs_review row of a batch concurrently, ahead of the serial loop."""
    if isinstance(judge, PrefetchedJudge):
        return judge
    todo = plan_judge_calls(cases, model=judge.model, known_erp_pos=known_erp_pos,
                            seen_settlement_ids=seen_settlement_ids, acting_role=acting_role)
    return judge_all(todo, judge, max_workers=max_workers)


def run_batch(cases: Iterable[ReconCase], judge: Optional[LLMJudge] = None,
              *, acting_role: Optional[str] = None,
              prior_settlement_ids: Optional[set[str]] = None,
              max_workers: Optional[int] = None) -> list[Outcome]:
    """Reconcile a batch: idempotency keys accumulate across rows, and the ERP
    PO index is the whole batch's shipment table. Judge calls run concurrently."""
    cases = list(cases)
    known_pos = {c.erp.po_number for c in cases if c.erp is not None}
    seen = set(prior_settlement_ids or set())
    judge = prefetch_judgements(cases, judge or LLMJudge(), known_erp_pos=known_pos,
                                seen_settlement_ids=seen, acting_role=acting_role,
                                max_workers=max_workers)
    outcomes = []
    for c in cases:
        outcomes.append(reconcile(c, judge, seen_settlement_ids=seen, known_erp_pos=known_pos,
                                  acting_role=acting_role))
        seen.add(c.pos.pos_settlement_id)
    return outcomes
