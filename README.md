# Reflex Variance Workbench

[![eval-ci](https://github.com/cubeerea/reflex-variance-workbench/actions/workflows/eval_ci.yml/badge.svg)](https://github.com/cubeerea/reflex-variance-workbench/actions/workflows/eval_ci.yml)

Reconciles ERP shipments, retailer POS settlements and trade-promo deductions for CPG finance
teams. Deterministic rules decide first. Claude Opus 5.5 judges only the rows rules can't
decide, and a controller can audit every step. The whole app is Python on [Reflex](https://reflex.dev).
*Forward Deployed Engineer case study.*

<a href="https://www.loom.com/share/e8bd0e789f5340b9adf38ebb8a3b7022">
  <img src="docs/demo-preview.gif" alt="4-minute Loom walkthrough of the Variance Workbench" width="720">
</a>

▶ **[Watch the 4-minute demo on Loom](https://www.loom.com/share/e8bd0e789f5340b9adf38ebb8a3b7022)**

## How it works

```
ERP CSV + POS CSV + Promo JSON ── join on PO + SKU
  │
  ├─ Tier 1  engine/invariants.py   rules: UOM, duplicates, currency, RMA, RBAC $ limits, injection
  │                                 → auto_matched / blocked: decided here, LLM never called
  ├─ Tier 2  engine/llm_judge.py    Opus 5.5: JSON verdict, citations checked against the payload
  │                                 → auto_resolved if every guardrail holds, else needs_review
  └─ HITL    workbench/             approve / override with reason / export to eval set
                                    every step lands in a SHA-256 hash-chained audit log
```

## Results (20 adversarial cases + an RBAC re-run, recorded Opus verdicts)

| Triage accuracy | Invariant catch | False blocks | Citations verified | LLM calls avoided | Brier | Cost |
|---|---|---|---|---|---|---|
| 21/21 | 9/9 | 0% | 100% | 62% | 0.018 | $0.18 |

Run it yourself with `JUDGE_MODE=replay python -m engine.evals`. CI prints the same scorecard on every push.

## Guarantees (each one enforced by a test)

- **The LLM never decides what a rule can.** Blocked and matched rows return before the judge exists. A spy-judge test covers this.
- **The judge never sees the answer.** Labels and hints are withheld, and feed text is sanitized and wrapped as untrusted. A leak test covers this.
- **Citations are verified, not trusted.** A quote that doesn't match its field is flagged and caps confidence at 0.5.
- **Rows resolve automatically only within guardrails:** a real model call, all citations verified, confidence ≥ 0.90, payout ≤ $500.
- **Some blocks can't be paid by anyone.** Duplicates, currency mismatches and failed rows can't be overridden into a payout, whatever the role.
- **The audit log can't be edited.** The ORM refuses UPDATE and DELETE, the hash chain catches raw-SQL tampering, and a lock keeps concurrent writers from forking the chain.
- **One bad row never sinks a batch.** Malformed rows are blocked one by one and crashed rows are quarantined.
- **Injection checks run on normalized text.** NFKC folding and zero-width stripping close look-alike bypasses.
- **Human overrides become regression tests.** Exported cases go to `tests/evals/golden_dataset.jsonl`, and pytest runs them all.
- **Changing a model without a migration fails CI.** The schema is versioned with Reflex Alembic migrations.

## Quick start

```bash
uv venv --python 3.12 .venv && source .venv/bin/activate
uv pip install -r requirements.txt
python -m pytest tests/ -q     # 136 tests, no network
reflex run                     # http://localhost:3000 (applies migrations on first load)
```

| `JUDGE_MODE` | Behavior |
|---|---|
| `auto` (default) | `live` if credentials are present, else replays a recorded verdict, else `stub` |
| `replay` | Recorded verdicts only: no network, no spend, the same result every run (CI) |
| `live` | Calls Opus (`ant auth login` or `ANTHROPIC_API_KEY`); `--record` refreshes `tests/evals/cassettes/` |
| `stub` | Rules-based stand-in, labelled `stub` in the UI |

Tuning knobs: `JUDGE_CONCURRENCY` (8), `JUDGE_EFFORT` (`medium`), `JUDGE_FALLBACKS` (on), `AUTO_RESOLVE_MIN_CONFIDENCE`, `AUTO_RESOLVE_MAX_PAYOUT_USD`.

## The app

- **Workbench**: role switcher (Analyst, $5k limit / Manager), exception queue, and a drawer with the three payloads side by side, the verdict and a ✓/✗ per citation. Feeds can be uploaded.
- **Eval harness**: runs the suite in the background: accuracy, Cohen's κ, Brier, cost, p50/p95 latency.
- **Audit trail**: every transition, denial and override, with chain verification and formula-safe CSV export.

Batch and eval runs use `@rx.event(background=True)`, and blocking work runs in `asyncio.to_thread`, so the UI streams progress without stalling.

## Repo map

| Path | What |
|---|---|
| `engine/` | feeds join, Tier 1 invariants, LLM judge, eval scorer |
| `workbench/` | Reflex state, services, SQLModel tables, UI |
| `seed_data/` | 20 adversarial cases plus the raw feeds they generate (reproducible, checked in CI) |
| `tests/evals/` | adversarial suite, golden dataset, judge cassettes |
| `.claude/skills/reflex-eval-harness/` | the checklist an agent follows when changing handlers, schema or the prompt |

## Deploy

```bash
reflex login && reflex deploy --env JUDGE_MODE=auto   # SQLite by default; set DATABASE_URL for Postgres
```
