"""End to end on a scratch Qdrant: synthetic records, the offline hash embedder, both policies.

Needs a throwaway Qdrant (never a deployment's): QDRANT_HOST names it, QDRANT_PORT its gRPC port (6334),
QDRANT_REST_PORT its REST port (6333). Skipped when QDRANT_HOST is unset.
"""
import asyncio
import os

import pytest

from tests.evals.point_policy import run as eval_run

pytestmark = [pytest.mark.integration,
              pytest.mark.skipif(not os.getenv("QDRANT_HOST"), reason="QDRANT_HOST names no scratch Qdrant")]


@pytest.mark.timeout(600)
def test_both_policies_index_search_score_and_clean_up() -> None:
    args = eval_run._args(["--synthetic", "12", "--embedder", "hash", "--max-embed-calls", "400"])
    report = asyncio.run(eval_run.run(args))

    a, c = report["policies"]["A"], report["policies"]["C"]
    assert a["points_stored"] == report["plan"]["policies"]["A"]["points"]
    assert c["points_stored"] == report["plan"]["policies"]["C"]["points"]
    assert c["points_stored"] < a["points_stored"]
    assert c["memory_extrapolated"]["indexBytes"] < a["memory_extrapolated"]["indexBytes"]
    for policy in (a, c):
        scores = policy["scores"]
        assert scores["all"]["n"] == len(report["queries"])
        # A unique cell value is a strong lexical match for the hash embedder and BM25 alike.
        assert scores["row_cell"]["hit@10"] >= 0.8
    assert report["provider_calls"]["embed_calls"] == report["plan"]["embed_calls_documents"] + len(report["queries"])
    assert set(report["verdict"]["C"]) == {"kinds_judged", "kinds_with_too_few_queries", "required_kinds_missing",
                                         "failing", "switch_ok"}

    async def leftovers() -> list[str]:
        service = await eval_run._qdrant(args)
        try:
            listing = await service.get_collections()
            return [x.name for x in listing.collections if x.name.startswith(eval_run.COLLECTION_PREFIX + report["run_id"])]
        finally:
            await service.disconnect()

    assert asyncio.run(leftovers()) == []
