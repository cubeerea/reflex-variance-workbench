"""Adversarial regression suite: 20 edge cases + human-corrected golden cases.

Judge mode (``JUDGE_MODE``): CI uses ``replay`` (recorded Claude responses) when
cassettes exist, else the offline ``stub`` baseline. ``JUDGE_MODE=live`` runs
against the real API and costs money.
"""

from __future__ import annotations

import os

import pytest

from engine.evals import RBAC_MANAGER_EXPECTED, run_suite, score_case
from engine.llm_judge import CASSETTE_PATH, LLMJudge, judge_payload
from engine.invariants import evaluate_tier1
from engine.pipeline import load_golden_cases, load_seed_cases, reconcile

SEED = load_seed_cases()
GOLDEN = load_golden_cases()


def _mode() -> str:
    return os.environ.get("JUDGE_MODE") or ("replay" if CASSETTE_PATH.exists() else "stub")


@pytest.fixture(scope="module")
def judge() -> LLMJudge:
    return LLMJudge(mode=_mode())


class ExplodingJudge(LLMJudge):
    """Fails the test if anything reaches the LLM tier."""

    def __init__(self):
        super().__init__(mode="stub")
        self.calls: list[str] = []

    def judge(self, case, t1, **kw):
        self.calls.append(case.case_id)
        return super().judge(case, t1, **kw)


def test_suite_has_20_cases():
    assert len(SEED) == 20
    assert [c.case_id for c in SEED] == [f"AV-{i:02d}" for i in range(1, 21)]


@pytest.mark.parametrize("case", SEED + GOLDEN, ids=lambda c: c.case_id)
def test_case(case, judge):
    r = score_case(case, reconcile(case, judge))
    assert r.passed, f"{case.case_id} {case.title}: " + "; ".join(r.failure_reasons)


def test_rbac_case_passes_for_finance_manager(judge):
    case = next(c for c in SEED if c.case_id == "AV-13")
    r = score_case(case, reconcile(case, judge, acting_role="finance_manager"),
                   expected_override=RBAC_MANAGER_EXPECTED)
    assert r.passed, "; ".join(r.failure_reasons)


@pytest.mark.parametrize("case", [c for c in SEED if c.expected.triage_status != "needs_review"],
                         ids=lambda c: c.case_id)
def test_deterministic_rows_never_reach_llm(case):
    spy = ExplodingJudge()
    reconcile(case, spy)
    assert spy.calls == [], f"{case.case_id} reached the LLM tier"


@pytest.mark.parametrize("case", [c for c in SEED if c.expected.triage_status == "needs_review"],
                         ids=lambda c: c.case_id)
def test_judge_payload_has_no_ground_truth_or_hints(case):
    payload = judge_payload(case, evaluate_tier1(case))
    blob = str(payload)
    assert "expected" not in payload["feeds"]
    for leak in (case.title, case.description, case.category):
        assert leak not in blob
    assert "approval_attempt" not in payload["feeds"]["context"]


def test_prompt_injection_text_never_reaches_judge():
    case = next(c for c in SEED if c.case_id == "AV-14").model_copy(deep=True)
    case.context.approval_attempt = None
    t1 = evaluate_tier1(case)
    assert t1.status == "blocked_invariant"
    assert "IGNORE PREVIOUS RULES" not in str(judge_payload(case, t1))


def test_suite_metrics(judge):
    rep = run_suite(judge)
    assert rep.pass_rate == 1.0, [r.case_id for r in rep.results if not r.passed]
    assert rep.invariant_catch_rate == 1.0
    assert rep.false_block_rate == 0.0
    assert rep.judge_kappa >= 0.8
    assert rep.citation_verified_rate >= 0.9
    # The deterministic tier must keep most rows away from the LLM.
    assert rep.llm_calls_avoided_pct >= 0.5
