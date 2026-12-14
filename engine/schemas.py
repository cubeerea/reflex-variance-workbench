"""Typed contracts shared by the deterministic gate, the LLM judge and the app.

Pure Pydantic: no Reflex import, so the engine is testable in isolation and the
CI eval suite never needs a browser, a websocket or a database.
"""

from __future__ import annotations

from datetime import date
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

TriageStatus = Literal[
    "auto_matched", "auto_resolved", "needs_review", "blocked_invariant", "approved",
    "overridden", "rejected",
]
ProposedAction = Literal[
    "approve_settlement", "dispute_shortage", "dispute_deduction",
    "apply_promo_credit", "reject_duplicate",
]
PROPOSED_ACTIONS: tuple[str, ...] = ProposedAction.__args__  # type: ignore[attr-defined]
Role = Literal["system_ai", "junior_analyst", "finance_manager"]

ROLE_LIMITS_USD: dict[str, float | None] = {
    "junior_analyst": 5_000.00,
    "finance_manager": None,  # unlimited
    "system_ai": 0.00,        # the AI may propose, never approve
}
ROLE_LABELS = {
    "junior_analyst": "Junior Analyst",
    "finance_manager": "Finance Manager",
    "system_ai": "System AI",
}


# ---------------------------------------------------------------------------
# Input feeds
# ---------------------------------------------------------------------------
class _Loose(BaseModel):
    model_config = ConfigDict(extra="allow")


def _iso_date(v: Optional[str]) -> Optional[str]:
    """Reject dates Tier 1 can't parse, at the schema boundary, but keep the
    original string so payloads (and judge cassette keys) are unchanged."""
    if v is not None:
        date.fromisoformat(str(v)[:10])  # ValueError -> ValidationError
    return v


class Shipment(_Loose):
    truck: str
    qty: int
    status: str
    delivered_at: Optional[str] = None
    eta: Optional[str] = None


class ErpRecord(_Loose):
    po_number: str
    sku_code: str
    shipped_qty: int
    uom: Literal["EA", "CS"] = "EA"
    units_per_case: int = 1
    unit_price: float
    invoice_total: float
    currency: str = "USD"
    ship_date: str
    bol_signed_at: Optional[str] = None
    bol_received_qty: Optional[int] = None
    shipments: list[Shipment] = Field(default_factory=list)

    _dates = field_validator("ship_date")(_iso_date)


class PosRecord(_Loose):
    pos_settlement_id: str
    po_number: str
    retailer_name: str
    sku_code: str
    settled_qty: int
    uom: Literal["EA", "CS"] = "EA"
    unit_price: float
    settled_amount: float
    currency: str = "USD"
    settlement_date: str
    memo: str = ""
    sku_note: str = ""

    _dates = field_validator("settlement_date")(_iso_date)


class Deduction(_Loose):
    deduction_id: str
    type: str
    amount_usd: float
    claimed_at: str
    promo_id: Optional[str] = None
    rma_number: Optional[str] = None
    qty: Optional[int] = None
    memo: str = ""

    _dates = field_validator("claimed_at")(_iso_date)


class PromoContract(_Loose):
    promo_id: str
    type: str
    rate: float
    start_date: str
    end_date: str
    sku_codes: list[str] = Field(default_factory=list)

    _dates = field_validator("start_date", "end_date")(_iso_date)


class PriceTier(_Loose):
    effective_date: str
    unit_price: float

    _dates = field_validator("effective_date")(_iso_date)


class Contracts(_Loose):
    promos: list[PromoContract] = Field(default_factory=list)
    freight_cap_pct: float = 0.08
    price_schedule: list[PriceTier] = Field(default_factory=list)
    sku_aliases: dict[str, str] = Field(default_factory=dict)


class ApprovalAttempt(_Loose):
    role: Role
    action: ProposedAction


class CaseContext(_Loose):
    ledger_settlement_ids: list[str] = Field(default_factory=list)
    approval_attempt: Optional[ApprovalAttempt] = None
    catalog_notes: str = ""


class ExpectedOutcome(_Loose):
    triage_status: TriageStatus
    invariant_violations: list[str] = Field(default_factory=list)
    proposed_action: Optional[ProposedAction] = None
    review_flags: list[str] = Field(default_factory=list)
    adjustment_usd: Optional[float] = None


class ReconCase(_Loose):
    case_id: str
    category: str = ""
    title: str = ""
    description: str = ""
    erp: Optional[ErpRecord] = None
    pos: PosRecord
    deductions: list[Deduction] = Field(default_factory=list)
    contracts: Contracts = Field(default_factory=Contracts)
    context: CaseContext = Field(default_factory=CaseContext)
    expected: Optional[ExpectedOutcome] = None


# ---------------------------------------------------------------------------
# Tier 1 output
# ---------------------------------------------------------------------------
class Tier1Result(BaseModel):
    status: Literal["auto_matched", "needs_review", "blocked_invariant"]
    violations: list[str] = Field(default_factory=list)
    review_flags: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    deterministic_action: Optional[ProposedAction] = None
    erp_qty_each: int = 0
    erp_unit_price_each: float = 0.0
    erp_total_usd: float = 0.0
    pos_qty_each: int = 0
    pos_settled_usd: float = 0.0
    deductions_usd: float = 0.0
    validated_deductions_usd: float = 0.0
    net_variance_usd: float = 0.0
    exposure_usd: float = 0.0
    sanitized_fields: dict[str, str] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# Tier 2 (LLM judge) contract. Kept constraint-free so it maps 1:1 onto a
# structured-output JSON schema; ranges are validated after parsing.
# ---------------------------------------------------------------------------
class Citation(BaseModel):
    source: Literal["erp", "pos", "deductions", "contracts", "context", "tier1"]
    field: str = Field(description="Dotted path into the source payload, e.g. 'erp.bol_signed_at' "
                                   "or 'deductions[0].claimed_at'.")
    quoted_value: str = Field(description="The value at that path, copied verbatim.")


class JudgeVerdict(BaseModel):
    proposed_action: ProposedAction
    confidence: float = Field(description="Calibrated probability (0.0-1.0) that a finance "
                                          "manager would agree with proposed_action.")
    issue_codes: list[str]
    adjustment_usd: Optional[float] = Field(
        default=None, description="Dollar amount to dispute/recover, if any.")
    rationale: str
    evidence_citations: list[Citation]


class CitationCheck(BaseModel):
    citation: Citation
    verified: bool
    actual_value: Optional[str] = None


class JudgeResult(BaseModel):
    verdict: Optional[JudgeVerdict] = None
    mode: Literal["live", "replay", "stub", "skipped", "error"]
    model: str = ""
    citation_checks: list[CitationCheck] = Field(default_factory=list)
    citations_verified: bool = True
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    latency_ms: float = 0.0
    error: Optional[str] = None


# ---------------------------------------------------------------------------
# Pipeline output
# ---------------------------------------------------------------------------
class Outcome(BaseModel):
    case_id: str
    triage_status: Literal["auto_matched", "needs_review", "blocked_invariant"]
    invariant_violations: list[str]
    review_flags: list[str]
    proposed_action: Optional[ProposedAction]
    action_source: Literal["tier1", "tier2", "none"]
    confidence: Optional[float]
    adjustment_usd: Optional[float]
    llm_called: bool
    tier1: Tier1Result
    judge: Optional[JudgeResult] = None
