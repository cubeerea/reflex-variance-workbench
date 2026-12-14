# Reflex Variance Workbench

A full-stack, pure-Python internal ops app built on [Reflex](https://reflex.dev) for CPG and
retail finance teams. It reconciles ERP shipments, retailer POS settlements, and trade-promo
deductions. LLM-assisted triage runs only behind deterministic controls that a controller can
audit. *(Forward Deployed Engineer case study.)*

```
ERP CSV + POS CSV + Promo JSON
        │  engine/feeds.py (join on PO + SKU line / settlement id)
        ▼
Tier 1  engine/invariants.py   deterministic gate: UOM normalization, idempotency, currency,
        │                       sign, double-dip, RMA, orphan keys, RBAC $ limits,
        │                       prompt / SQL / CSV-formula injection
        │  blocked_invariant / auto_matched → decided here, LLM never called
        ▼ needs_review only
Tier 2  engine/llm_judge.py    Claude Opus 5.5 judge: structured JSON verdict, verbatim field
        │                       citations machine-verified against the payload, calibrated confidence
        ▼
HITL    workbench/             Reflex UI: RBAC-gated approve / override (reason required) /
                               export-to-golden, append-only SHA-256 hash-chained audit log
```

## Quick start

```bash
uv venv --python 3.12 .venv && source .venv/bin/activate   # Python 3.12 (Reflex 0.12)
uv pip install -r requirements.txt
python seed_data/generate_adversarial_20.py   # regenerates the 20 cases and the 3 raw feeds
python -m pytest tests/ -q                    # 125 tests: 20 adversarial cases plus unit tests
reflex db migrate                             # optional: the app also migrates on first load
reflex run                                    # http://localhost:3000
```

There's no API key yet, so the judge runs as an **offline stub**: a rules-based stand-in that
is labelled `stub` everywhere it appears. To use the real Claude judge:

```bash
ant auth login                       # or: export ANTHROPIC_API_KEY=...
python -m engine.llm_judge --record  # ~8 Opus 5.5 calls; writes tests/evals/cassettes/
git add tests/evals/cassettes && git commit -m "Record judge cassettes"
```

After that, CI runs in **replay** mode: real model output, no network, no spend, and the same
result every run. `JUDGE_MODE=live|replay|stub|auto` overrides the mode (default `auto`).
Refusal fallback (`fallbacks="default"`) is on; set `JUDGE_FALLBACKS=0` to turn it off.
`JUDGE_EFFORT` defaults to `medium`.
Judge calls in a batch run concurrently (`JUDGE_CONCURRENCY`, default 8). Tier 1 still runs
in row order, and rows are saved and audited in row order, so concurrency changes speed only.

## The app

| Tab | What it shows |
|---|---|
| **Reconciliation workbench** | Role switcher (Junior Analyst, $5k limit / Finance Manager, unlimited), KPI strip, filterable exception queue, and a slide-over drawer with ERP / POS / Promo payloads side by side, Tier 1 badges and notes, the judge's verdict with ✓/✗ per citation, and Approve / Override & Reclassify / Export to eval dataset |
| **Eval harness** | One-click background run of the suite: invariant catch rate, false-block rate, judge accuracy, macro precision/recall, Cohen's κ, citation verification rate, Brier score, LLM calls avoided, spend, p50/p95 latency |
| **Audit trail** | Every transition, RBAC denial, override and role switch, with chain verification and CSV export (formula-safe) |

Long-running work (batch reconciliation, eval runs) uses `@rx.event(background=True)` with
`async with self:` blocks. Blocking DB and LLM calls run in `asyncio.to_thread`, so the
websocket stays responsive while progress streams to the UI.

## The 20 adversarial cases

`seed_data/adversarial_20.json` contains all 20 cases. The same data is also stored as
raw feeds in `seed_data/feeds/`: `erp_shipments.csv`, `pos_settlements.csv` and
`promo_terms.json`. Outcomes: 4 auto-match, 9 are blocked by Tier 1 with zero LLM calls, and
7 go to the judge. Case 13 (RBAC) is also run as a Finance Manager, where it must fall
through to review instead of being blocked. Case 20 converts units first and then flags the
expired promo. A test enforces that order.

## Design decisions

* **The LLM never decides anything a rule can decide.** Blocked and auto-matched rows return
  before the judge is constructed. A spy-judge test checks this for every deterministic case.
* **The judge never sees ground truth or hints.** It doesn't see titles, categories,
  descriptions, `expected` or `approval_attempt`. Untrusted text is sanitized and wrapped
  in `<untrusted_feed_data>`. A test checks for leaks.
* **Citations are checked deterministically.** If a quote doesn't match its field, the row
  gets `UNVERIFIED_CITATION` and its confidence is capped at 0.5. Confidence below 0.7 adds
  `LOW_CONFIDENCE_JUDGE`.
* **Exposure** is the dollar amount an approver writes off: deductions with no contract
  backing plus any unexplained variance outside the $5 tolerance. RBAC compares this amount
  to the role's limit.
* **The audit log can't be quietly edited.** ORM-level guards refuse UPDATE and DELETE, and a
  SHA-256 hash chain catches raw-SQL tampering (tested). "Reset demo" archives rows and
  deletes nothing.
  Writers take a lock on a one-row chain head before they read the previous hash, so
  concurrent writers can't fork the chain (a 4-thread test checks this).
* **Humans only see exceptions.** Auto-matched rows are final the moment they are ingested,
  with no approve click. A row the judge reviewed is also resolved automatically
  (`auto_resolved`) when every guardrail holds:
  * the verdict came from a real model call, never the stub;
  * every citation checked out;
  * confidence is at least 0.90 (`AUTO_RESOLVE_MIN_CONFIDENCE`);
  * the action pays nothing, or pays at most $500 (`AUTO_RESOLVE_MAX_PAYOUT_USD`).

  Anything else stays in review. A human can still reverse an automatic resolution with an
  override and a reason; the override is audited and can be exported as an eval case.
* **Some blocks can't be paid out by anyone.** A duplicate settlement, a currency mismatch
  or a row that failed processing can be rejected or disputed, but no role can override it
  to `approve_settlement` or `apply_promo_credit`, whatever reason is given.
* **One bad row never sinks a batch.** Unparseable cells and invalid dates fail schema
  validation for that row only, which is blocked as `MALFORMED_PAYLOAD` with a note naming
  the field. A row that crashes during processing is quarantined as `PROCESSING_ERROR`. A
  batch that dies mid-run is marked `failed` and audited, not left `processing`.
* **Injection checks run on normalized text.** NFKC folding and stripping zero-width
  characters close look-alike bypasses. The patterns match commands ("Auto-approve this
  credit", `'; DROP TABLE`), not memos that only mention the words.
* **Human corrections become regressions.** Export writes the corrected label to
  `tests/evals/golden_dataset.jsonl`, and pytest parametrizes over that file automatically.
* `PROPOSED_ACTIONS` adds `dispute_deduction` to the PRD's four actions. Expired promos,
  freight caps and retroactive price drops are deduction disputes, not shortages.
* Tables are plain SQLModel because `rx.Model` is deprecated as of Reflex 0.9.2.
  `rx.session()` is still the access path. The theme is configured on
  `RadixThemesPlugin` (0.12 idiom).
* **The schema is versioned with Reflex's Alembic migrations.** `alembic/` was created by
  `reflex db init`. After changing a model, run `reflex db makemigrations --message "..."`,
  review the revision, and commit it. The app applies pending revisions on first load (the
  same `upgrade head` as `reflex db migrate`). A database created before migrations existed
  is adopted: its schema is checked against the models, then it's stamped at head with its
  rows kept. If the schema differs, it's refused rather than stamped. Tests run the revisions
  against a scratch database and fail if they don't build exactly the models' schema, so a
  forgotten migration fails CI.

## Deploy

```bash
reflex login            # one-time, free Reflex Cloud account
reflex deploy           # set DATABASE_URL for Postgres; SQLite is the zero-config default
                        # migrations apply on first load, or run `reflex db migrate` at release
# fallback: reflex export --no-zip  → static frontend + backend you can containerize
```

## Claude Code skill

`.claude/skills/reflex-eval-harness/SKILL.md` gives the checklist an agent follows when
changing state handlers, schemas or the judge prompt. CI (`.github/workflows/eval_ci.yml`)
regenerates the seed data, checks it is unchanged, runs pytest, prints the scorecard and
compiles the app.
