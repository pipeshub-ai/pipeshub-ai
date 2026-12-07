"""A Private-mode turn over two multi-block passages, rebuilt from stored records: a scanned purchase order (one
form of 20 OCR blocks) and an inventory CSV (one table of 13 rows). The records are the evaluation corpus's, with
their ids replaced; the hits make the units retrieval made for "Tell me about purchase order record.. summarize it".
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from app.modules.retrieval.context.ranking import rank_units
from app.modules.retrieval.context.renderer import render_knowledge
from app.utils.chat_helpers import CitationRefMapper, get_flattened_results

FRONTEND = "https://app.example.com"
PO, INVENTORY = "rec-po-55810", "rec-inventory"
QUESTION = "Tell me about purchase order record.. summarize it"
_RECORDS = Path(__file__).parents[1] / "fixtures" / "private_cite_blocks" / "records.json"
_HITS = [
    {"metadata": {"virtualRecordId": "vr-po-55810", "blockIndex": 3, "isBlockGroup": False}, "score": 0.9},
    {"metadata": {"virtualRecordId": "vr-inventory", "blockIndex": 0, "isBlockGroup": True}, "score": 0.8},
]

# The answer the model gave, with {po} and {inventory} for the ids it was shown; per line, the block holding the fact.
ANSWER = """Purchase Order PO-55810 has the following details:

*   **Order Date:** 2026-09-24 [1]({po})
*   **Supplier:** Ostrava Photonics s.r.0. [1]({po})
*   **Description:** Optical measurement cell (OC-12B) [1]({po})
*   **Order Total (excluding VAT):** EUR 92,400.00 [1]({po})
*   **Delivery Address:** VBI Warehouse, Tromso [1]({po})
*   **Required Delivery Date:** 2026-12-15 [1]({po})
*   **Incoterms:** DAP Tromso [1]({po})
*   **Payment Terms:** 45 days from invoice [1]({po})
*   **Note:** The CFO approved this bridging order due to a 22-week lead time, and partial deliveries are accepted in lots of at least 600 cells [1]({po}).

The inventory snapshot shows that the Optical measurement cell (OC-12B) has a quantity on hand of 310 in the Tromso warehouse, a reorder point of 800, and a unit cost of EUR 37.9 [2]({inventory}).
"""
# Block 12 is one OCR line holding the total, the address, the dates, the Incoterms and the terms.
ANSWER_BLOCKS = [(PO, 3), (PO, 4), (PO, 11), (PO, 12), (PO, 12), (PO, 12), (PO, 12), (PO, 12), (PO, 13), (INVENTORY, 4)]


def records() -> dict[str, dict[str, Any]]:
    return {vrid: {**record, "frontend_url": FRONTEND} for vrid, record in json.loads(_RECORDS.read_text()).items()}


def block(records_by_vrid: dict[str, dict[str, Any]], record_id: str, index: int) -> dict[str, Any]:
    record = next(r for r in records_by_vrid.values() if r["id"] == record_id)
    return record["block_containers"]["blocks"][index]


async def rendered_units() -> tuple[Any, dict[str, dict[str, Any]]]:
    """The units as the Private prefetch renders them (a throwaway mapper), and their records."""
    blob_store = MagicMock()
    blob_store.config_service.get_config = AsyncMock(return_value={})
    by_vrid = records()
    hits = [{**hit, "metadata": dict(hit["metadata"]), "content": ""} for hit in _HITS]
    units = await get_flattened_results(hits, blob_store, "org", False, by_vrid, dict.fromkeys(by_vrid, {}))
    rendered = render_knowledge(
        rank_units(units, None), by_vrid, ref_mapper=CitationRefMapper(), is_multimodal_llm=False, by_relevance=True,
    )
    return rendered, by_vrid
