"""Eval harness: run the adversarial suite and score both tiers.

Used three ways: the pytest CI suite, the one-click runner in the Reflex app,
and ``python -m engine.evals`` from a terminal.
"""

from __future__ import annotations

import json
import statistics
import time
from collections import Counter
from typing import Any, Optional

from pydantic import BaseModel, Field

from .llm_judge import LLMJudge
from .pipeline import load_golden_cases, load_seed_cases, reconcile
from .schemas import Outcome, ReconCase


class CaseResult(BaseModel):
    case_id: str
    title: str
    category: str
    variant: str = ""
    expected_status: str
    actual_status: str
    expected_violations: list[str]
    actual_violations: list[str]
    expected_action: Optional[str]
    actual_action: Optional[str]
    expected_flags: list[str]
    actual_flags: list[str]
    expected_adjustment: Optional[float]
    actual_adjustment: Optional[float]
    confidence: Optional[float]
    llm_called: bool
    judge_mode: str
    citations_verified: Optional[bool]
    cost_usd: float
    input_tokens: int = 0
    output_tokens: int = 0
    latency_ms: float
    status_ok: bool
    violations_ok: bool
    action_ok: bool
    flags_ok: bool
    adjustment_ok: bool
    passed: bool
    failure_reasons: list[str] = Field(default_factory=list)


class SuiteReport(BaseModel):
    judge: str
    n_cases: int
    passed: int
    pass_rate: float
    triage_accuracy: float
    invariant_catch_rate: float
    invariant_cases: int
    false_block_rate: float
    llm_calls: int
    llm_calls_avoided_pct: float
    judge_cases: int
    judge_accuracy: float
    judge_precision_macro: float
    judge_recall_macro: float
    judge_kappa: float
    citation_verified_rate: float
    brier_score: Optional[float]
    total_cost_usd: float
    total_input_tokens: int
    total_output_tokens: int
    latency_p50_ms: float
    latency_p95_ms: float
    wall_clock_s: float
    results: list[CaseResult]


def _cohen_kappa(y_true: list[str], y_pred: list[str]) -> float:
    n = len(y_true)
    if n == 0:
        return 0.0
    po = sum(a == b for a, b in zip(y_true, y_pred)) / n
    ct, cp = Counter(y_true), Counter(y_pred)
    pe = sum(ct[k] * cp.get(k, 0) for k in ct) / (n * n)
    return 1.0 if pe == 1 else round((po - pe) / (1 - pe), 4)


def _macro_pr(y_true: list[str], y_pred: list[str]) -> tuple[float, float]:
    labels = sorted(set(y_true) | set(y_pred))
    if not labels:
        return 0.0, 0.0
    ps, rs = [], []
    for l in labels:
        tp = sum(t == l and p == l for t, p in zip(y_true, y_pred))
        fp = sum(t != l and p == l for t, p in zip(y_true, y_pred))
        fn = sum(t == l and p != l for t, p in zip(y_true, y_pred))
        ps.append(tp / (tp + fp) if tp + fp else 0.0)
        rs.append(tp / (tp + fn) if tp + fn else 0.0)
    return round(sum(ps) / len(ps), 4), round(sum(rs) / len(rs), 4)


def _pct(xs: list[float], q: float) -> float:
    if not xs:
        return 0.0
    xs = sorted(xs)
    k = max(0, min(len(xs) - 1, round(q * (len(xs) - 1))))
    return round(xs[k], 1)


def score_case(case: ReconCase, out: Outcome, variant: str = "",
               expected_override: Optional[dict[str, Any]] = None) -> CaseResult:
    exp = case.expected.model_dump() if case.expected else {}
    if expected_override:
        exp = {**exp, **expected_override}
    reasons = []
    status_ok = out.triage_status == exp["triage_status"]
    if not status_ok:
        reasons.append(f"status {out.triage_status} != {exp['triage_status']}")
    violations_ok = sorted(out.invariant_violations) == sorted(exp["invariant_violations"])
    if not violations_ok:
        reasons.append(f"violations {out.invariant_violations} != {exp['invariant_violations']}")
    action_ok = exp.get("proposed_action") is None or out.proposed_action == exp["proposed_action"]
    if not action_ok:
        reasons.append(f"action {out.proposed_action} != {exp['proposed_action']}")
    flags_ok = set(exp.get("review_flags", [])) <= set(out.review_flags)
    if not flags_ok:
        reasons.append(f"missing flags {set(exp['review_flags']) - set(out.review_flags)}")
    exp_adj = exp.get("adjustment_usd")
    adjustment_ok = exp_adj is None or (
        out.adjustment_usd is not None and abs(out.adjustment_usd - exp_adj) <= 1.0)
    if not adjustment_ok:
        reasons.append(f"adjustment {out.adjustment_usd} != {exp_adj}")
    if exp["triage_status"] == "blocked_invariant" and out.llm_called:
        reasons.append("LLM was called on a row that should be blocked deterministically")
    jr = out.judge
    return CaseResult(
        case_id=case.case_id, title=case.title, category=case.category, variant=variant,
        expected_status=exp["triage_status"], actual_status=out.triage_status,
        expected_violations=exp["invariant_violations"], actual_violations=out.invariant_violations,
        expected_action=exp.get("proposed_action"), actual_action=out.proposed_action,
        expected_flags=exp.get("review_flags", []), actual_flags=out.review_flags,
        expected_adjustment=exp_adj, actual_adjustment=out.adjustment_usd,
        confidence=out.confidence, llm_called=out.llm_called,
        judge_mode=jr.mode if jr else "skipped",
        citations_verified=jr.citations_verified if jr else None,
        cost_usd=jr.cost_usd if jr else 0.0,
        input_tokens=jr.input_tokens if jr else 0, output_tokens=jr.output_tokens if jr else 0,
        latency_ms=jr.latency_ms if jr else 0.0,
        status_ok=status_ok, violations_ok=violations_ok, action_ok=action_ok, flags_ok=flags_ok,
        adjustment_ok=adjustment_ok, passed=not reasons, failure_reasons=reasons)


# The RBAC case is also run as a Finance Manager: same row, unlimited authority,
# so it must fall through to human review with an approve proposal.
RBAC_MANAGER_EXPECTED = {"triage_status": "needs_review", "invariant_violations": [],
                         "proposed_action": "approve_settlement", "review_flags": ["SHORTAGE_CLAIM"],
                         "adjustment_usd": None}


def run_suite(judge: Optional[LLMJudge] = None, *, include_golden: bool = True,
              cases: Optional[list[ReconCase]] = None) -> SuiteReport:
    judge = judge or LLMJudge()
    t0 = time.perf_counter()
    cases = cases if cases is not None else load_seed_cases()
    if include_golden:
        cases = cases + load_golden_cases()
    results: list[CaseResult] = []
    for c in cases:
        results.append(score_case(c, reconcile(c, judge)))
        if c.context.approval_attempt and c.context.approval_attempt.role == "junior_analyst":
            out = reconcile(c, judge, acting_role="finance_manager")
            results.append(score_case(c, out, variant="as finance_manager",
                                      expected_override=RBAC_MANAGER_EXPECTED))

    n = len(results)
    inv = [r for r in results if r.expected_status == "blocked_invariant"]
    caught = [r for r in inv if r.violations_ok and not r.llm_called]
    non_block = [r for r in results if r.expected_status != "blocked_invariant"]
    false_blocks = [r for r in non_block if r.actual_status == "blocked_invariant"]
    jcases = [r for r in results if r.expected_status == "needs_review" and r.expected_action]
    y_true = [r.expected_action or "" for r in jcases]
    y_pred = [r.actual_action or "none" for r in jcases]
    prec, rec = _macro_pr(y_true, y_pred)
    judged = [r for r in results if r.judge_mode not in ("skipped",)]
    conf_pairs = [(r.confidence, 1.0 if r.action_ok else 0.0) for r in judged
                  if r.confidence is not None]
    lat = [r.latency_ms for r in judged]
    return SuiteReport(
        judge=judge.describe(), n_cases=n, passed=sum(r.passed for r in results),
        pass_rate=round(sum(r.passed for r in results) / n, 4) if n else 0.0,
        triage_accuracy=round(sum(r.status_ok for r in results) / n, 4) if n else 0.0,
        invariant_catch_rate=round(len(caught) / len(inv), 4) if inv else 1.0,
        invariant_cases=len(inv),
        false_block_rate=round(len(false_blocks) / len(non_block), 4) if non_block else 0.0,
        llm_calls=len(judged),
        llm_calls_avoided_pct=round(1 - len(judged) / n, 4) if n else 0.0,
        judge_cases=len(jcases),
        judge_accuracy=round(sum(t == p for t, p in zip(y_true, y_pred)) / len(jcases), 4)
        if jcases else 0.0,
        judge_precision_macro=prec, judge_recall_macro=rec,
        judge_kappa=_cohen_kappa(y_true, y_pred),
        citation_verified_rate=round(sum(bool(r.citations_verified) for r in judged)
                                     / len(judged), 4) if judged else 0.0,
        brier_score=round(statistics.fmean((c - y) ** 2 for c, y in conf_pairs), 4)
        if conf_pairs else None,
        total_cost_usd=round(sum(r.cost_usd for r in results), 6),
        total_input_tokens=sum(r.input_tokens for r in results),
        total_output_tokens=sum(r.output_tokens for r in results),
        latency_p50_ms=_pct(lat, 0.50), latency_p95_ms=_pct(lat, 0.95),
        wall_clock_s=round(time.perf_counter() - t0, 3),
        results=results,
    )


def main() -> None:
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", default=None, help="live | replay | stub | auto")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    rep = run_suite(LLMJudge(mode=a.mode))
    if a.json:
        print(rep.model_dump_json(indent=2))
        return
    for r in rep.results:
        mark = "PASS" if r.passed else "FAIL"
        print(f"{mark} {r.case_id:<6} {r.variant:<18} {r.actual_status:<18} "
              f"{(r.actual_action or '-'):<20} {','.join(r.actual_violations) or '-'}"
              + ("" if r.passed else f"  <- {'; '.join(r.failure_reasons)}"))
    print(json.dumps(rep.model_dump(exclude={"results"}), indent=2))


if __name__ == "__main__":
    main()
