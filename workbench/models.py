"""Persistence layer: SQLModel tables.

``rx.Model`` is deprecated as of Reflex 0.9.2 in favour of using SQLModel directly,
so the tables are plain SQLModel; ``rx.session()`` still provides the session.

JSON-shaped columns are stored as TEXT holding canonical JSON so the schema is
portable between SQLite (local) and Postgres (``DATABASE_URL``) without dialect
specific column types.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

import sqlalchemy as sa
from sqlmodel import Field, SQLModel


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class ReconciliationBatch(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    batch_name: str
    created_at: datetime = Field(default_factory=utcnow)
    status: str = "pending"  # pending | processing | completed | failed
    source: str = "seed"
    acting_role: str = "junior_analyst"
    judge_mode: str = ""
    total_records: int = 0
    flagged_count: int = 0
    blocked_count: int = 0
    auto_approved_count: int = 0
    llm_calls: int = 0
    llm_cost_usd: float = 0.0
    archived: bool = False


class VarianceRecord(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    batch_id: int = Field(foreign_key="reconciliationbatch.id", index=True)
    case_id: str = Field(index=True)
    category: str = ""
    title: str = ""
    sku_code: str = ""
    retailer_name: str = ""
    po_number: str = ""
    pos_settlement_id: str = Field(default="", index=True)
    erp_shipped_qty: int = 0
    erp_unit_price: float = 0.0
    erp_total_usd: float = 0.0
    pos_settled_qty: int = 0
    pos_settled_usd: float = 0.0
    promo_deduction_usd: float = 0.0
    net_variance_usd: float = 0.0
    exposure_usd: float = 0.0
    triage_status: str = Field(default="needs_review", index=True)
    tier1_status: str = ""
    invariant_violations: str = "[]"   # JSON list[str]
    review_flags: str = "[]"           # JSON list[str]
    tier1_notes: str = "[]"            # JSON list[str]
    ai_proposed_action: Optional[str] = None
    action_source: str = "none"        # tier1 | tier2 | none
    ai_confidence: Optional[float] = None
    ai_adjustment_usd: Optional[float] = None
    ai_rationale: str = ""
    ai_evidence_citations: str = "[]"  # JSON list[CitationCheck]
    judge_mode: str = ""
    judge_cost_usd: float = 0.0
    judge_latency_ms: float = 0.0
    resolved_action: Optional[str] = None
    resolved_by_role: Optional[str] = None
    exported_to_golden: bool = False
    archived: bool = Field(default=False, index=True)
    payload_json: str = "{}"           # sanitized source feeds for this row
    updated_at: datetime = Field(default_factory=utcnow)


class AuditLog(SQLModel, table=True):
    """Append-only. Updates and deletes are refused at the ORM layer (see
    ``services.install_audit_guards``) and every entry is hash-chained to the
    previous one, so tampering in the database itself is detectable."""

    id: Optional[int] = Field(default=None, primary_key=True)
    variance_record_id: Optional[int] = Field(default=None, foreign_key="variancerecord.id",
                                              index=True)
    batch_id: Optional[int] = Field(default=None, index=True)
    actor_role: str  # system_ai | junior_analyst | finance_manager
    action: str
    previous_state: str = ""
    new_state: str = ""
    override_reason: Optional[str] = Field(default=None, sa_column=sa.Column(sa.Text))
    detail: str = Field(default="", sa_column=sa.Column(sa.Text))
    timestamp: datetime = Field(default_factory=utcnow, index=True)
    prev_hash: str = ""
    entry_hash: str = ""


class AuditChainHead(SQLModel, table=True):
    """Single-row lock for the audit chain.

    ``write_audit`` UPDATEs this row before it reads the previous entry's hash.
    The UPDATE takes the database write lock (SQLite) or a row lock (Postgres)
    and holds it until the caller commits, so two writers can never both
    chain onto the same previous entry and fork the log.
    """

    id: Optional[int] = Field(default=None, primary_key=True)
    seq: int = 0


sa.event.listen(
    AuditChainHead.__table__, "after_create",
    sa.DDL("INSERT INTO auditchainhead (id, seq) VALUES (1, 0)"),
)
