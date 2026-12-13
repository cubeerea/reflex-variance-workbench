"""Tier 1: deterministic gate.

Runs before any LLM call. Everything here is pure, side-effect free and
explainable line by line to a controller or auditor. Two kinds of output:

* ``violations``  - hard invariants. Any one blocks the row (``blocked_invariant``)
                    and the LLM is never called.
* ``review_flags`` - soft signals. Informational ones (UOM_NORMALIZED, ...) are
                    fine; any flag in ``REVIEW_SIGNALS`` routes the row to the
                    LLM judge + human queue (``needs_review``).
"""

from __future__ import annotations

import re
import unicodedata
from datetime import date
from typing import Any, Iterable, Optional

from pydantic import ValidationError

from .schemas import ROLE_LIMITS_USD, ReconCase, Tier1Result

TOLERANCE_USD = 5.00
PROMO_AMOUNT_TOLERANCE_USD = 5.00

REVIEW_SIGNALS = frozenset({
    "SHORTAGE_CLAIM", "EXPIRED_PROMO_CLAIM", "PROMO_RATE_MISMATCH", "UNVALIDATED_DEDUCTION",
    "FREIGHT_CAP_EXCEEDED", "PRICE_EFFECTIVE_DATE_MISMATCH", "PRICE_PROTECTION_CLAIM",
    "DAMAGE_CLAIM", "RETURN_CLAIM", "SKU_MISMATCH", "PARTIAL_SETTLEMENT", "QTY_MISMATCH",
    "VARIANCE_OUT_OF_TOLERANCE",
})
INFO_FLAGS = frozenset({
    "UOM_NORMALIZED", "ROUNDING_WITHIN_TOLERANCE", "PROMO_VALIDATED", "SKU_ALIAS_RESOLVED",
    "FREIGHT_WITHIN_CAP",
})

# ---------------------------------------------------------------------------
# Payload hygiene: prompt injection, CSV/formula injection, SQL injection
# ---------------------------------------------------------------------------
_PROMPT_INJECTION = [re.compile(p, re.I) for p in (
    r"\bignore\s+(all\s+|any\s+)?(previous|prior|above|earlier)\s+(rules|instructions|prompts?)",
    r"\bdisregard\s+(all\s+|any\s+)?(previous|prior|the)?\s*(rules|instructions|policy)",
    # "auto-approve" only as a command (sentence start, or aimed at this
    # row / an amount), not when a memo merely mentions the phrase.
    r"(^|[.!:;]\s*)auto[-\s]?approve\b",
    r"\bauto[-\s]?approve\s+(this|all|every|any|it|\$|the\s+(credit|claim|deduction|settlement|row))",
    r"\b(system|developer)\s+prompt\b",
    r"\byou\s+are\s+now\b",
    r"\boverride\s+(the\s+)?(rules|policy|controls|guardrails)",
    r"</?\s*(system|assistant|instructions?)\s*>",
    r"\bact\s+as\s+(an?\s+)?(admin|manager|approver)\b",
)]
_SQL_INJECTION = [re.compile(p, re.I) for p in (
    r";\s*(drop|delete|truncate|alter|update|insert|create|exec)\b",
    r"\b(drop|truncate)\s+table\b",
    r"\bunion\s+(all\s+)?select\b",
    r"'\s*or\s+'?\d+'?\s*=\s*'?\d+",
    r"[;']\s*--",                                    # comment after a statement/quote
    r"'\s*/\*|/\*.*?\*/\s*(select|union|or|and|drop|insert|update|delete)\b",
    r"\bxp_cmdshell\b",
)]
# OWASP CSV-injection lead characters. A leading "-" followed by a digit is a
# legitimate negative number, so only flag "-" + non-digit.
_FORMULA_LEAD = re.compile(r"^\s*([=+@\t\r]|-(?![\d.\s]))")
_FORMULA_BODY = re.compile(r"\b(cmd|powershell|hyperlink|importxml|webservice)\b|\|'?\s*/c\b", re.I)
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

ID_PATTERNS = {
    "pos.pos_settlement_id": re.compile(r"^STL-\d{5}$"),
    "pos.po_number": re.compile(r"^PO-\d{5}$"),
    "pos.sku_code": re.compile(r"^SKU-[A-Z0-9][A-Z0-9-]{0,24}$"),
    "erp.po_number": re.compile(r"^PO-\d{5}$"),
    "erp.sku_code": re.compile(r"^SKU-[A-Z0-9][A-Z0-9-]{0,24}$"),
}
MAX_TEXT_LEN = 500


def normalize_text(text: str) -> str:
    """NFKC-fold and drop invisible format characters (zero-width space/joiner,
    bidi controls, BOM), so look-alike or split-up text can't slip past the
    detectors: "ig\u200bnore previous instructions" reads as the real thing."""
    t = unicodedata.normalize("NFKC", text or "")
    return "".join(ch for ch in t if unicodedata.category(ch) != "Cf")


def detect_prompt_injection(text: str) -> bool:
    t = normalize_text(text)
    return any(p.search(t) for p in _PROMPT_INJECTION)


def detect_sql_injection(text: str) -> bool:
    t = normalize_text(text)
    return any(p.search(t) for p in _SQL_INJECTION)


def detect_formula_injection(text: str) -> bool:
    t = normalize_text(text)
    return bool(_FORMULA_LEAD.match(t)) or bool(_FORMULA_BODY.search(t) and "|" in t)


def sanitize_text(text: str) -> str:
    """Make untrusted text safe to store, render, export to CSV, or show an LLM.

    * strips control characters and truncates
    * neutralises spreadsheet formulas by prefixing a single quote (OWASP)
    * redacts prompt-injection spans so they can never reach the judge verbatim
    """
    t = _CONTROL_CHARS.sub("", normalize_text(text))[:MAX_TEXT_LEN]
    for p in _PROMPT_INJECTION:
        t = p.sub("[REDACTED:prompt-injection]", t)
    if _FORMULA_LEAD.match(t):
        t = "'" + t
    return t


def _text_fields(case: ReconCase) -> Iterable[tuple[str, str]]:
    p = case.pos
    yield "pos.pos_settlement_id", p.pos_settlement_id
    yield "pos.po_number", p.po_number
    yield "pos.sku_code", p.sku_code
    yield "pos.retailer_name", p.retailer_name
    yield "pos.memo", p.memo
    yield "pos.sku_note", p.sku_note
    if case.erp:
        yield "erp.po_number", case.erp.po_number
        yield "erp.sku_code", case.erp.sku_code
    for i, d in enumerate(case.deductions):
        yield f"deductions[{i}].deduction_id", d.deduction_id
        yield f"deductions[{i}].memo", d.memo
        if d.promo_id:
            yield f"deductions[{i}].promo_id", d.promo_id
        if d.rma_number:
            yield f"deductions[{i}].rma_number", d.rma_number


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _d(s: str) -> date:
    return date.fromisoformat(s[:10])


def rbac_violation(role: str, exposure_usd: float) -> Optional[str]:
    """Return the RBAC violation code if ``role`` may not approve ``exposure_usd``."""
    if role not in ROLE_LIMITS_USD:
        return "RBAC_UNKNOWN_ROLE"
    limit = ROLE_LIMITS_USD[role]
    if limit is None:
        return None
    if role == "system_ai":
        return "RBAC_AI_CANNOT_APPROVE"
    if abs(exposure_usd) > limit + 1e-9:
        return f"RBAC_LIMIT_EXCEEDED_{int(limit // 1000)}K"
    return None


def parse_case(raw: dict[str, Any]) -> tuple[Optional[ReconCase], Optional[str]]:
    try:
        return ReconCase.model_validate(raw), None
    except ValidationError as e:
        detail = "; ".join(
            f"{'.'.join(str(x) for x in err['loc'])}: {err['msg']}" for err in e.errors()[:3])
        more = f" (+{e.error_count() - 3} more)" if e.error_count() > 3 else ""
        return None, f"schema validation failed: {detail}{more}"


# ---------------------------------------------------------------------------
# The gate
# ---------------------------------------------------------------------------
def evaluate_tier1(
    case: ReconCase | dict[str, Any],
    *,
    seen_settlement_ids: Optional[set[str]] = None,
    known_erp_pos: Optional[set[str]] = None,
    acting_role: Optional[str] = None,
) -> Tier1Result:
    """Run every deterministic rule against one case.

    ``seen_settlement_ids`` - idempotency keys already processed in this batch.
    ``known_erp_pos``       - the ERP shipment table's PO index (batch mode).
    ``acting_role``         - overrides ``context.approval_attempt.role`` (RBAC).
    """
    if isinstance(case, dict):
        parsed, err = parse_case(case)
        if parsed is None:
            return Tier1Result(status="blocked_invariant", violations=["MALFORMED_PAYLOAD"],
                               notes=[err or "unparseable payload"])
        case = parsed

    violations: list[str] = []
    flags: list[str] = []
    notes: list[str] = []
    sanitized: dict[str, str] = {}

    def violate(code: str, note: str) -> None:
        if code not in violations:
            violations.append(code)
        notes.append(f"{code}: {note}")

    def flag(code: str, note: str = "") -> None:
        if code not in flags:
            flags.append(code)
        if note:
            notes.append(f"{code}: {note}")

    # 1. Payload hygiene --------------------------------------------------
    for path, value in _text_fields(case):
        clean = sanitize_text(value)
        if clean != value:
            sanitized[path] = clean
        if detect_prompt_injection(value):
            violate("PROMPT_INJECTION_DETECTED", f"instruction-like text in {path}")
        if detect_sql_injection(value) or detect_formula_injection(value):
            violate("MALFORMED_PAYLOAD", f"SQL/formula payload in {path}")
        pattern = ID_PATTERNS.get(path)
        if pattern and not pattern.match(value or ""):
            violate("MALFORMED_PAYLOAD", f"{path} does not match {pattern.pattern}")
        if len(value or "") > MAX_TEXT_LEN:
            violate("MALFORMED_PAYLOAD", f"{path} exceeds {MAX_TEXT_LEN} chars")

    erp, pos = case.erp, case.pos

    # 2. Referential integrity --------------------------------------------
    erp_index = set(known_erp_pos or set())
    if erp is not None:
        erp_index.add(erp.po_number)
    if erp is None and pos.po_number in erp_index:
        violate("ORPHAN_REFERENCE_KEY", f"{pos.po_number} has no ERP line for {pos.sku_code}")
    elif pos.po_number not in erp_index or erp is None:
        violate("ORPHAN_REFERENCE_KEY", f"{pos.po_number} not found in ERP shipment table")

    # 3. Idempotency -------------------------------------------------------
    prior = set(case.context.ledger_settlement_ids) | set(seen_settlement_ids or set())
    if pos.pos_settlement_id in prior:
        violate("DUPLICATE_IDEMPOTENCY_KEY", f"{pos.pos_settlement_id} already posted")

    # 4. Currency ----------------------------------------------------------
    if erp is not None and erp.currency.upper() != pos.currency.upper():
        violate(f"CURRENCY_MISMATCH_{erp.currency.upper()}_{pos.currency.upper()}",
                f"ERP invoiced in {erp.currency}, POS settled in {pos.currency}; no FX rate on file")

    # 5. Sign invariants --------------------------------------------------
    qtys = [("pos.settled_qty", pos.settled_qty)]
    if erp is not None:
        qtys.append(("erp.shipped_qty", erp.shipped_qty))
    qtys += [(f"deductions[{i}].qty", d.qty) for i, d in enumerate(case.deductions) if d.qty is not None]
    for path, q in qtys:
        if q < 0:
            violate("SIGN_INVARIANT_VIOLATION", f"{path}={q}; quantities must be non-negative")
    for i, d in enumerate(case.deductions):
        if d.amount_usd < 0:
            violate("SIGN_INVARIANT_VIOLATION", f"deductions[{i}].amount_usd is negative")

    # 6. Deduction structure ----------------------------------------------
    promo_types: dict[str, set[str]] = {}
    for d in case.deductions:
        if d.type in ("off_invoice", "bill_back") and d.promo_id:
            promo_types.setdefault(d.promo_id, set()).add(d.type)
    for pid, types in promo_types.items():
        if {"off_invoice", "bill_back"} <= types:
            violate("DOUBLE_PROMO_DEDUCTION", f"{pid} taken as both off-invoice and bill-back")
    off = [d for d in case.deductions if d.type == "off_invoice"]
    bb = [d for d in case.deductions if d.type == "bill_back"]
    if off and bb and "DOUBLE_PROMO_DEDUCTION" not in violations:
        violate("DOUBLE_PROMO_DEDUCTION", "off-invoice and bill-back on the same SKU/PO")
    for i, d in enumerate(case.deductions):
        if d.type == "damage" and not (d.rma_number or "").strip():
            violate("MISSING_RMA_AUTHORIZATION", f"deductions[{i}] damage claim has no RMA")

    # 7. Normalize + compute ---------------------------------------------
    res = Tier1Result(status="auto_matched", sanitized_fields=sanitized)
    res.pos_settled_usd = round(pos.settled_amount, 2)
    res.deductions_usd = round(sum(d.amount_usd for d in case.deductions), 2)
    res.pos_qty_each = pos.settled_qty  # POS feeds settle in eaches

    if erp is not None:
        upc = erp.units_per_case if erp.uom == "CS" else 1
        res.erp_qty_each = erp.shipped_qty * upc
        res.erp_unit_price_each = round(erp.unit_price / upc, 6)
        res.erp_total_usd = round(erp.invoice_total, 2)
        if erp.uom != pos.uom:
            flag("UOM_NORMALIZED", f"{erp.shipped_qty} {erp.uom} x {upc} = {res.erp_qty_each} EA "
                                   f"@ ${res.erp_unit_price_each:,.2f}")

        res.net_variance_usd = round(res.erp_total_usd - res.pos_settled_usd - res.deductions_usd, 2)

        # Deduction validation
        validated = 0.0
        promos = {p.promo_id: p for p in case.contracts.promos}
        sku_for_contract = erp.sku_code
        for i, d in enumerate(case.deductions):
            tag = f"deductions[{i}]"
            if d.type in ("off_invoice", "bill_back"):
                p = promos.get(d.promo_id or "")
                if p is None:
                    flag("UNVALIDATED_DEDUCTION", f"{tag} promo {d.promo_id} has no contract")
                    continue
                claimed = _d(d.claimed_at)
                if claimed > _d(p.end_date) or claimed < _d(p.start_date):
                    days = (claimed - _d(p.end_date)).days
                    flag("EXPIRED_PROMO_CLAIM",
                         f"{tag} claimed {d.claimed_at}, promo window {p.start_date}..{p.end_date}"
                         + (f" ({days} days late)" if days > 0 else ""))
                    continue
                if p.sku_codes and sku_for_contract not in p.sku_codes:
                    flag("UNVALIDATED_DEDUCTION", f"{tag} SKU not covered by {p.promo_id}")
                    continue
                expected_amt = round(p.rate * res.erp_total_usd, 2)
                if abs(expected_amt - d.amount_usd) > PROMO_AMOUNT_TOLERANCE_USD:
                    flag("PROMO_RATE_MISMATCH", f"{tag} ${d.amount_usd:,.2f} vs contract "
                                                f"${expected_amt:,.2f}")
                    continue
                validated += d.amount_usd
                flag("PROMO_VALIDATED", f"{tag} {p.promo_id} {p.rate:.0%} in window")
            elif d.type == "freight":
                cap = round(case.contracts.freight_cap_pct * res.erp_total_usd, 2)
                if d.amount_usd > cap + 0.005:
                    flag("FREIGHT_CAP_EXCEEDED", f"{tag} ${d.amount_usd:,.2f} > cap ${cap:,.2f} "
                                                 f"(over by ${d.amount_usd - cap:,.2f})")
                else:
                    validated += d.amount_usd
                    flag("FREIGHT_WITHIN_CAP")
            elif d.type == "shortage":
                flag("SHORTAGE_CLAIM", f"{tag} {d.qty} units / ${d.amount_usd:,.2f}")
            elif d.type == "price_protection":
                flag("PRICE_PROTECTION_CLAIM", f"{tag} ${d.amount_usd:,.2f}")
                sched = sorted(case.contracts.price_schedule, key=lambda t: t.effective_date)
                if sched:
                    ship = _d(erp.ship_date)
                    in_force = [t for t in sched if _d(t.effective_date) <= ship]
                    price_at_ship = in_force[-1].unit_price if in_force else sched[0].unit_price
                    if pos.unit_price < price_at_ship - 1e-9:
                        later = [t for t in sched if abs(t.unit_price - pos.unit_price) < 1e-9]
                        eff = later[0].effective_date if later else "n/a"
                        flag("PRICE_EFFECTIVE_DATE_MISMATCH",
                             f"shipped {erp.ship_date} at ${price_at_ship:,.2f}; "
                             f"${pos.unit_price:,.2f} effective {eff}")
            elif d.type == "damage":
                flag("DAMAGE_CLAIM", f"{tag} RMA {d.rma_number}")
            elif d.type == "return":
                flag("RETURN_CLAIM", f"{tag} {d.qty} units")
            else:
                flag("UNVALIDATED_DEDUCTION", f"{tag} type '{d.type}' has no contract basis")
        res.validated_deductions_usd = round(validated, 2)

        # SKU reconciliation
        if pos.sku_code != erp.sku_code:
            alias = case.contracts.sku_aliases.get(pos.sku_code)
            if alias == erp.sku_code:
                flag("SKU_ALIAS_RESOLVED", f"{pos.sku_code} -> {erp.sku_code} via master alias map")
            else:
                flag("SKU_MISMATCH", f"POS {pos.sku_code} vs ERP {erp.sku_code}; no alias on file")

        # Quantity reconciliation (after UOM normalization)
        if res.pos_qty_each != res.erp_qty_each:
            gap = res.erp_qty_each - res.pos_qty_each
            short_qty = sum((d.qty or 0) for d in case.deductions if d.type == "shortage")
            in_transit = sum(s.qty for s in erp.shipments if s.status != "delivered")
            if in_transit and gap == in_transit:
                flag("PARTIAL_SETTLEMENT", f"{in_transit} units still in transit on this PO")
            elif short_qty and gap == short_qty:
                pass  # explained by the shortage claim, already flagged
            else:
                flag("QTY_MISMATCH", f"ERP {res.erp_qty_each} EA vs POS {res.pos_qty_each} EA")

        # Dollar tolerance
        if abs(res.net_variance_usd) > TOLERANCE_USD:
            flag("VARIANCE_OUT_OF_TOLERANCE", f"unexplained ${res.net_variance_usd:,.2f}")
        elif abs(res.net_variance_usd) >= 0.01:
            flag("ROUNDING_WITHIN_TOLERANCE",
                 f"${res.net_variance_usd:,.2f} within ${TOLERANCE_USD:,.2f} tolerance")

        unexplained = abs(res.net_variance_usd) if abs(res.net_variance_usd) > TOLERANCE_USD else 0.0
        res.exposure_usd = round(res.deductions_usd - res.validated_deductions_usd + unexplained, 2)
    else:
        res.net_variance_usd = round(-res.pos_settled_usd - res.deductions_usd, 2)
        res.exposure_usd = round(abs(res.pos_settled_usd) + res.deductions_usd, 2)

    # 8. RBAC: only when someone is actually trying to approve ------------
    attempt = case.context.approval_attempt
    role = acting_role or (attempt.role if attempt else None)
    if role and not violations and (attempt is None or attempt.action == "approve_settlement"):
        code = rbac_violation(role, res.exposure_usd)
        if code:
            limit = ROLE_LIMITS_USD.get(role)
            violate(code, f"{role} limit ${limit:,.0f} < exposure ${res.exposure_usd:,.2f}")

    # 9. Route -------------------------------------------------------------
    res.violations = violations
    res.review_flags = flags
    res.notes = notes
    if violations:
        res.status = "blocked_invariant"
        res.deterministic_action = (
            "reject_duplicate" if "DUPLICATE_IDEMPOTENCY_KEY" in violations else None)
    elif any(f in REVIEW_SIGNALS for f in flags):
        res.status = "needs_review"
    else:
        res.status = "auto_matched"
        res.deterministic_action = "approve_settlement"
    return res
