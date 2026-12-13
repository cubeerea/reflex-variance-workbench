import json

from engine.feeds import cases_from_feeds, load_feed_dir
from engine.pipeline import load_seed_cases, run_batch
from engine.llm_judge import LLMJudge
from engine.schemas import ReconCase


def test_feed_files_join_back_to_seed_cases():
    seed = [c.model_dump() for c in load_seed_cases()]
    joined = [ReconCase.model_validate(c).model_dump() for c in load_feed_dir()]
    assert joined == seed


def test_orphan_pos_row_has_no_erp():
    cases = cases_from_feeds("po_number,sku_code\n",
                             "pos_settlement_id,po_number,retailer_name,sku_code,settled_qty,"
                             "uom,unit_price,settled_amount,currency,settlement_date,memo,sku_note\n"
                             "STL-90001,PO-99999,R,SKU-1,1,EA,1,1,USD,2026-11-01,,\n",
                             json.dumps({"settlements": {}}))
    assert cases[0]["erp"] is None and cases[0]["case_id"] == "ROW-0001"


def test_replaying_same_batch_blocks_every_row_as_duplicate():
    seed = load_seed_cases()
    prior = {c.pos.pos_settlement_id for c in seed}
    outs = run_batch(seed, LLMJudge(mode="stub"), prior_settlement_ids=prior)
    assert all("DUPLICATE_IDEMPOTENCY_KEY" in o.invariant_violations for o in outs)
