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
    assert e.value.code == "HARD_INVARIANT"


def test_override_requires_reason(session, stub_judge, seed_cases):
    _ingest(session, stub_judge, seed_cases)
    with pytest.raises(svc.ActionDenied) as e:
        svc.override(session, _rec(session, "AV-06").id, "finance_manager",
                     "approve_settlement", "ok")
    assert e.value.code == "REASON_REQUIRED"


def test_double_resolution_refused(session, stub_judge, seed_cases):
    _ingest(session, stub_judge, seed_cases)
    rid = _rec(session, "AV-01").id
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
