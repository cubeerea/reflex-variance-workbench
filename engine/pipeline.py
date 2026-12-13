"""Two-tier reconciliation pipeline: Tier 1 gate first, LLM judge only if needed."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable, Optional

from .invariants import evaluate_tier1, parse_case
from .llm_judge import LOW_CONFIDENCE, LLMJudge
from .schemas import Outcome, ReconCase, Tier1Result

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


def run_batch(cases: Iterable[ReconCase], judge: Optional[LLMJudge] = None,
              *, acting_role: Optional[str] = None,
              prior_settlement_ids: Optional[set[str]] = None) -> list[Outcome]:
    """Reconcile a batch: idempotency keys accumulate across rows, and the ERP
    PO index is the whole batch's shipment table."""
    cases = list(cases)
    judge = judge or LLMJudge()
    known_pos = {c.erp.po_number for c in cases if c.erp is not None}
    seen = set(prior_settlement_ids or set())
    outcomes = []
    for c in cases:
        outcomes.append(reconcile(c, judge, seen_settlement_ids=seen, known_erp_pos=known_pos,
                                  acting_role=acting_role))
        seen.add(c.pos.pos_settlement_id)
    return outcomes
