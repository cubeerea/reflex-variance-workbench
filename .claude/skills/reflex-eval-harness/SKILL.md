---
name: reflex-eval-harness
description: Audit Reflex rx.State event handlers, SQLModel mutations, and AI agent outputs against deterministic invariants and adversarial edge-case suites. Use whenever editing workbench/state.py, workbench/services.py, workbench/models.py, engine/*.py, the judge prompt, or seed_data/.
---

# Reflex FDE Verification & Eval Workflow

Whenever modifying `rx.State` handlers, table schemas, or LLM triage prompts in this repository:

1. **Inspect state mutations.** Every DB write from `workbench/state.py` must go through a
   `workbench/services.py` function called inside `with rx.session() as session:`, and that
   function must call `write_audit(...)` in the same transaction. Grep for `session.add(` in
   `state.py`: there should be none. `AuditLog` rows are never updated or deleted
   (`install_audit_guards`); use `verify_audit_chain` after any audit change.
2. **Verify deterministic gates run first.** `engine/pipeline.reconcile` must call
   `engine/invariants.evaluate_tier1` before `LLMJudge.judge`, and must return early for
   anything not `needs_review`. Rules covered: UOM normalization, idempotency keys,
   currency, sign invariants, RBAC dollar limits, prompt/SQL/formula injection sanitization.
   `tests/evals/test_reconciliation_evals.py::test_deterministic_rows_never_reach_llm` enforces it.
3. **Run the adversarial regression suite.**
   `python -m pytest tests/ -q` (all) or `python -m pytest tests/evals/test_reconciliation_evals.py -v`.
   Must be 100% green. CI uses `JUDGE_MODE=replay` when cassettes exist, else `stub`.
   If you change `SYSTEM_PROMPT`, `JUDGE_JSON_SCHEMA`, `judge_payload`, or the seed data, cassette
   keys change: re-record with `python -m engine.llm_judge --record` (needs `ANTHROPIC_API_KEY`,
   costs real money, ask the user first) and commit `tests/evals/cassettes/`.
4. **Update the golden dataset.** A new bug or human override becomes a case: add it to
   `seed_data/generate_adversarial_20.py` (then run it) or export it from the app drawer to
   `tests/evals/golden_dataset.jsonl`. Both files are parametrized into the suite automatically.
   Never weaken an `expected` block to make a test pass; fix the engine or document why the label changed.
5. **Compile the app.** `reflex compile --dry` must succeed after any UI or state change.
