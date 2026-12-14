import json

import pytest
import sqlalchemy as sa
from sqlmodel import select

from workbench import services as svc
from workbench.models import AuditLog, VarianceRecord


def _ingest(session, judge, cases):
    return svc.ingest_cases(session, "test batch", cases, judge)


def _rec(session, case_id):
    return session.exec(select(VarianceRecord).where(VarianceRecord.case_id == case_id)).one()


def test_ingest_routes_every_row_and_audits(session, stub_judge, seed_cases):
    batch = _ingest(session, stub_judge, seed_cases)
    assert batch.total_records == 20
    assert (batch.auto_approved_count, batch.flagged_count, batch.blocked_count) == (4, 7, 9)
    logs = session.exec(select(AuditLog)).all()
    assert {"BATCH_STARTED", "BATCH_COMPLETED", "TIER1_BLOCKED", "TIER2_JUDGED",
            "TIER1_AUTO_MATCHED", "RBAC_DENIED"} <= {l.action for l in logs}
    assert svc.verify_audit_chain(session)[0]


def test_reingest_same_feed_is_idempotent(session, stub_judge, seed_cases):
    _ingest(session, stub_judge, seed_cases)
    b2 = _ingest(session, stub_judge, seed_cases)
    recs = session.exec(select(VarianceRecord).where(VarianceRecord.batch_id == b2.id)).all()
    assert all("DUPLICATE_IDEMPOTENCY_KEY" in json.loads(r.invariant_violations) for r in recs)


def test_junior_cannot_approve_rbac_blocked_row_but_manager_can(session, stub_judge, seed_cases):
    _ingest(session, stub_judge, seed_cases)
    rec = _rec(session, "AV-13")
    # Blocked rows carry no AI proposal; re-judge path: manager overrides with a reason.
    with pytest.raises(svc.ActionDenied) as e:
        svc.override(session, rec.id, "junior_analyst", "approve_settlement",
                     "carrier confirmed the shortage")
    assert e.value.code == "RBAC_HARD_INVARIANT_MANAGER_ONLY"
    rec = svc.override(session, rec.id, "finance_manager", "approve_settlement",
                       "carrier confirmed the shortage on the BOL")
    assert rec.triage_status == "overridden" and rec.resolved_by_role == "finance_manager"


def test_junior_limit_on_needs_review_approval(session, stub_judge, seed_cases):
    big = next(c for c in seed_cases if c.case_id == "AV-13").model_copy(deep=True)
    big.context.approval_attempt = None  # lands in needs_review with $18.5k exposure
    _ingest(session, stub_judge, [big])
    rec = _rec(session, "AV-13")
    assert rec.triage_status == "needs_review"
    with pytest.raises(svc.ActionDenied) as e:
        svc.approve(session, rec.id, "junior_analyst")
    assert e.value.code == "RBAC_LIMIT_EXCEEDED_5K"
    denial = session.exec(select(AuditLog).where(AuditLog.action == "RBAC_DENIED")).all()
    assert denial and denial[-1].variance_record_id == rec.id
    assert svc.approve(session, rec.id, "finance_manager").triage_status == "approved"


def test_junior_can_approve_under_limit(session, stub_judge, seed_cases):
    _ingest(session, stub_judge, seed_cases)
    rec = svc.approve(session, _rec(session, "AV-18").id, "junior_analyst")  # $2,400 exposure
    assert rec.triage_status == "approved" and rec.resolved_action == "dispute_deduction"


def test_hard_invariant_cannot_be_approved(session, stub_judge, seed_cases):
    _ingest(session, stub_judge, seed_cases)
    with pytest.raises(svc.ActionDenied) as e:
        svc.approve(session, _rec(session, "AV-08").id, "finance_manager")
    assert e.value.code == "NO_PROPOSAL"  # nothing to approve: the drawer hides the button
    assert not svc.can_approve(_rec(session, "AV-08"))


def test_override_requires_reason(session, stub_judge, seed_cases):
    _ingest(session, stub_judge, seed_cases)
    with pytest.raises(svc.ActionDenied) as e:
        svc.override(session, _rec(session, "AV-06").id, "finance_manager",
                     "approve_settlement", "ok")
    assert e.value.code == "REASON_REQUIRED"


def test_double_resolution_refused(session, stub_judge, seed_cases):
    _ingest(session, stub_judge, seed_cases)
    rid = _rec(session, "AV-18").id
    svc.approve(session, rid, "junior_analyst")
    with pytest.raises(svc.ActionDenied):
        svc.approve(session, rid, "junior_analyst")


def test_audit_log_is_append_only(session, stub_judge, seed_cases):
    _ingest(session, stub_judge, seed_cases[:2])
    entry = session.exec(select(AuditLog)).first()
    entry.action = "TAMPERED"
    with pytest.raises(svc.AuditImmutableError):
        session.commit()
    session.rollback()
    with pytest.raises(svc.AuditImmutableError):
        session.delete(session.exec(select(AuditLog)).first())
        session.commit()
    session.rollback()
    with pytest.raises(svc.AuditImmutableError):
        session.exec(sa.update(AuditLog).values(action="X"))


def test_hash_chain_detects_raw_sql_tampering(session, stub_judge, seed_cases):
    _ingest(session, stub_judge, seed_cases[:3])
    assert svc.verify_audit_chain(session)[0]
    session.connection().execute(sa.text("UPDATE auditlog SET action='FORGED' WHERE id=2"))
    session.expire_all()
    ok, _, bad_id = svc.verify_audit_chain(session)
    assert not ok and bad_id == 2


def test_sql_injection_payload_stored_inert(session, stub_judge, seed_cases):
    _ingest(session, stub_judge, seed_cases)
    rec = _rec(session, "AV-15")
    assert json.loads(rec.invariant_violations) == ["MALFORMED_PAYLOAD"]
    payload = json.loads(rec.payload_json)
    assert payload["pos"]["sku_note"].startswith("'=")  # formula neutralised
    # The table the payload tried to drop is intact.
    assert len(session.exec(select(VarianceRecord)).all()) == 20


def test_export_human_override_to_golden(session, stub_judge, seed_cases, tmp_path):
    from engine.pipeline import load_golden_cases, reconcile
    from engine.evals import score_case

    _ingest(session, stub_judge, seed_cases)
    rid = _rec(session, "AV-11").id
    with pytest.raises(svc.ActionDenied):
        svc.export_to_golden(session, rid, "finance_manager", path=tmp_path / "g.jsonl")
    svc.override(session, rid, "finance_manager", "dispute_deduction",
                 "legacy SKU is not on the price file; dispute until re-billed")
    case = svc.export_to_golden(session, rid, "finance_manager", path=tmp_path / "g.jsonl")
    assert case["expected"]["proposed_action"] == "dispute_deduction"
    golden = load_golden_cases(tmp_path / "g.jsonl")
    assert len(golden) == 1
    # The stub judge disagrees with the human, so the exported case is a live regression.
    assert not score_case(golden[0], reconcile(golden[0], stub_judge)).passed
    # Exporting again replaces rather than duplicates.
    svc.export_to_golden(session, rid, "finance_manager", path=tmp_path / "g.jsonl")
    assert len(load_golden_cases(tmp_path / "g.jsonl")) == 1


def test_reset_archives_without_deleting(session, stub_judge, seed_cases):
    _ingest(session, stub_judge, seed_cases)
    n_audit = len(session.exec(select(AuditLog)).all())
    assert svc.reset_demo(session, "finance_manager") == 20
    assert svc.posted_settlement_ids(session) == set()
    assert len(session.exec(select(AuditLog)).all()) == n_audit + 1
    assert svc.verify_audit_chain(session)[0]


# --- Straight-through processing and blocked-row actions --------------------
def test_auto_matched_rows_are_final_without_a_click(session, stub_judge, seed_cases):
    _ingest(session, stub_judge, seed_cases)
    rec = _rec(session, "AV-01")
    assert rec.triage_status == "auto_matched"
    assert (rec.resolved_action, rec.resolved_by_role) == ("approve_settlement", "system_ai")
    assert not svc.can_approve(rec)
    with pytest.raises(svc.ActionDenied) as e:
        svc.approve(session, rec.id, "junior_analyst")
    assert e.value.code == "ALREADY_RESOLVED"
    # A human can still reverse it, with a reason, and it lands in the audit log.
    rec = svc.override(session, rec.id, "finance_manager", "dispute_shortage",
                       "retailer short-shipped two cartons, see BOL")
    assert rec.triage_status == "overridden"
    log = session.exec(select(AuditLog).where(AuditLog.action == "OVERRIDE_RECLASSIFIED")).one()
    assert json.loads(log.detail)["reversed_auto"] is True


def test_blocked_duplicate_proposal_can_be_approved(session, stub_judge, seed_cases):
    _ingest(session, stub_judge, seed_cases)
    rec = _rec(session, "AV-04")
    assert rec.triage_status == "blocked_invariant" and rec.ai_proposed_action == "reject_duplicate"
    assert svc.can_approve(rec)
    rec = svc.approve(session, rec.id, "junior_analyst")
    assert (rec.triage_status, rec.resolved_action) == ("approved", "reject_duplicate")


def test_override_menu_never_offers_a_blocked_payout(session, stub_judge, seed_cases):
    _ingest(session, stub_judge, seed_cases)
    for cid in ("AV-04", "AV-08"):  # duplicate, currency mismatch
        rec = _rec(session, cid)
        allowed = svc.allowed_override_actions(rec)
        assert not set(allowed) & svc.PAYING_ACTIONS
        assert svc.default_override_action(rec) in allowed
    # Every blocked row's default override goes through for a Finance Manager.
    for rec in session.exec(select(VarianceRecord).where(
            VarianceRecord.triage_status == "blocked_invariant")).all():
        action = svc.default_override_action(rec)
        out = svc.override(session, rec.id, "finance_manager", action,
                           "reviewed with the retailer AR team")
        assert out.triage_status in ("overridden", "rejected")


def _judged(seed_cases, case_id, *, mode="live", confidence=0.95, action="dispute_deduction",
            verified=True):
    from engine.pipeline import reconcile
    from engine.schemas import JudgeResult, JudgeVerdict

    class FixedJudge:
        def judge(self, case, t1):
            v = JudgeVerdict(proposed_action=action, confidence=confidence, issue_codes=[],
                             rationale="fixed", evidence_citations=[])
            return JudgeResult(verdict=v, mode=mode, model="m", citations_verified=verified)

    case = next(c for c in seed_cases if c.case_id == case_id)
    return reconcile(case, FixedJudge())


@pytest.mark.parametrize("kw,ok", [
    ({}, True),                                        # confident, no payout
    ({"confidence": 0.89}, False),                     # below the bar
    ({"verified": False}, False),                      # citation didn't check out
    ({"mode": "stub"}, False),                         # never without a real model
    ({"action": "approve_settlement"}, False),         # AV-18 pays out $2,400 > $500
])
def test_auto_resolve_guardrails(seed_cases, kw, ok):
    out = _judged(seed_cases, "AV-18", **kw)
    assert (svc.auto_resolve_refusal(out) is None) is ok


def test_small_confident_payout_auto_resolves(seed_cases):
    out = _judged(seed_cases, "AV-20", action="approve_settlement")  # $600 exposure
    assert svc.auto_resolve_refusal(out) == "pays out more than $500"
    out.tier1.exposure_usd = 450.0
    assert svc.auto_resolve_refusal(out) is None


def test_auto_resolved_row_is_persisted_and_audited(session, seed_cases, monkeypatch):
    case = next(c for c in seed_cases if c.case_id == "AV-18")
    monkeypatch.setattr(svc, "reconcile", lambda *a, **k: _judged(seed_cases, "AV-18"))
    monkeypatch.setattr(svc, "prefetch_judgements", lambda cases, judge, **k: judge)
    from engine.llm_judge import LLMJudge
    batch = svc.ingest_cases(session, "stp", [case], LLMJudge(mode="stub"))
    rec = _rec(session, "AV-18")
    assert rec.triage_status == "auto_resolved" and rec.resolved_by_role == "system_ai"
    assert batch.auto_approved_count == 1 and batch.flagged_count == 0
    assert session.exec(select(AuditLog).where(AuditLog.action == "AUTO_RESOLVED")).one()
    assert svc.verify_audit_chain(session)[0]
