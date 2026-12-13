"""Multi-source feed adapters: ERP CSV + POS CSV + Promo/terms JSON -> ReconCase.

The three files are what a customer's systems actually hand over. They are
joined on ``pos.po_number -> erp.po_number``; deductions, contract terms and
context are keyed by ``pos_settlement_id``. A POS row whose PO is missing from
the ERP file becomes a case with ``erp=None`` (Tier 1 blocks it as an orphan).
"""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path
from typing import Any

from .schemas import ReconCase

FEEDS_DIR = Path(__file__).resolve().parent.parent / "seed_data" / "feeds"
ERP_FILE, POS_FILE, PROMO_FILE = "erp_shipments.csv", "pos_settlements.csv", "promo_terms.json"

ERP_COLS = ["po_number", "sku_code", "shipped_qty", "uom", "units_per_case", "unit_price",
            "invoice_total", "currency", "ship_date", "bol_signed_at", "bol_received_qty",
            "shipments_json"]
POS_COLS = ["pos_settlement_id", "po_number", "retailer_name", "sku_code", "settled_qty", "uom",
            "unit_price", "settled_amount", "currency", "settlement_date", "memo", "sku_note"]
INT_FIELDS = {"shipped_qty", "units_per_case", "bol_received_qty", "settled_qty"}
FLOAT_FIELDS = {"unit_price", "invoice_total", "settled_amount"}


def _coerce(row: dict[str, str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in row.items():
        if k is None:
            continue
        v = "" if v is None else v
        if k in INT_FIELDS:
            out[k] = int(v) if v.strip() else None
        elif k in FLOAT_FIELDS:
            out[k] = float(v) if v.strip() else 0.0
        elif k == "shipments_json":
            out["shipments"] = json.loads(v) if v.strip() else []
        else:
            out[k] = v
    return {k: v for k, v in out.items() if v is not None}


def write_feeds(cases: list[dict[str, Any]], out_dir: Path = FEEDS_DIR) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    with open(out_dir / ERP_FILE, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=ERP_COLS)
        w.writeheader()
        for c in cases:
            if c["erp"]:
                e = dict(c["erp"])
                e["shipments_json"] = json.dumps(e.pop("shipments", [])) if "shipments" in e else ""
                w.writerow({k: e.get(k, "") for k in ERP_COLS})
    with open(out_dir / POS_FILE, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=POS_COLS)
        w.writeheader()
        for c in cases:
            w.writerow({k: c["pos"].get(k, "") for k in POS_COLS})
    terms = {
        c["pos"]["pos_settlement_id"]: {
            "case_id": c["case_id"], "category": c["category"], "title": c["title"],
            "description": c["description"], "deductions": c["deductions"],
            "contracts": c["contracts"], "context": c["context"], "expected": c["expected"],
        } for c in cases
    }
    (out_dir / PROMO_FILE).write_text(json.dumps({"version": 1, "settlements": terms}, indent=2)
                                      + "\n")


def cases_from_feeds(erp_csv: str, pos_csv: str, promo_json: str) -> list[dict[str, Any]]:
    """Join three raw feed texts into case dicts (validated later by Tier 1)."""
    erp_rows = {r["po_number"]: _coerce(r) for r in csv.DictReader(io.StringIO(erp_csv))}
    terms = json.loads(promo_json or "{}").get("settlements", {})
    cases = []
    for i, raw in enumerate(csv.DictReader(io.StringIO(pos_csv)), start=1):
        pos = _coerce(raw)
        t = terms.get(pos.get("pos_settlement_id", ""), {})
        cases.append({
            "case_id": t.get("case_id") or f"ROW-{i:04d}",
            "category": t.get("category", ""), "title": t.get("title", ""),
            "description": t.get("description", ""),
            "erp": erp_rows.get(pos.get("po_number", "")),
            "pos": pos,
            "deductions": t.get("deductions", []),
            "contracts": t.get("contracts", {}),
            "context": t.get("context", {}),
            "expected": t.get("expected"),
        })
    return cases


def load_feed_dir(d: Path = FEEDS_DIR) -> list[dict[str, Any]]:
    return cases_from_feeds((d / ERP_FILE).read_text(), (d / POS_FILE).read_text(),
                            (d / PROMO_FILE).read_text())


def roundtrip_ok(cases: list[dict[str, Any]]) -> bool:
    a = [ReconCase.model_validate(c).model_dump() for c in cases]
    b = [ReconCase.model_validate(c).model_dump() for c in load_feed_dir()]
    return a == b
