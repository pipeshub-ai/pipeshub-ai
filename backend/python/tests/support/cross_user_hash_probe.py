"""The search response, first-turn prefetch, the agent search tool and citation normalisation, with the real flatten step.

Only the blob read is stubbed (records with two text blocks each); the search, the flatten step, the renderer and the citation mapping are the
real ones. Two uses: the tests call ``prefetch``/``tool``/``search`` in process, and ``python -m tests.support.cross_user_hash_probe <user>...``
(from backend/python) prints all three for each user as one JSON line, so a test can run it under different ``PYTHONHASHSEED`` values.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import sys
from contextlib import ExitStack
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import app.modules.retrieval.retrieval_service as mod
from app.models.blocks import BlockType
from app.services.vector_db.models import CollectionConfig
from tests.support import cross_user_world as world
from tests.support.in_memory_vector_db import InMemoryVectorDBService


def latency(vrid: str) -> float:
    """How long a record's blob read takes. It depends on the hash seed, as real I/O varies, so the reads finish in a seed-dependent order
    and a result that keeps the order of completion differs between seeds. A test can replace it (e.g. to finish the reads in reverse)."""
    return (hash(vrid) % 7) / 1000


class _Reader:
    async def for_batch(self) -> _Reader:
        return self

    async def lookup_many(self, vrids: list) -> dict:
        return {}

    async def read_record(self, vrid: str, org_id: str, lookup: object = None) -> dict:
        await asyncio.sleep(latency(vrid))
        return {
            "id": f"rec-{vrid}", "virtual_record_id": vrid, "record_name": f"Doc {vrid}", "org_id": org_id,
            "record_type": "FILE", "mime_type": "text/plain",
            "block_containers": {"blocks": [{"index": i, "type": BlockType.TEXT.value, "data": f"{vrid} block {i} quarterly planning notes"} for i in range(2)], "block_groups": []},
        }


def _blob() -> MagicMock:
    b = MagicMock()
    async def get_config(key: object, default: object = None, **_: object) -> object:
        return {"frontend": {"publicEndpoint": "https://app.example"}} if "endpoint" in str(key).lower() else default

    b.config_service.get_config = AsyncMock(side_effect=get_config)
    return b


async def _store() -> InMemoryVectorDBService:
    s = InMemoryVectorDBService()
    await s.create_collection("records", CollectionConfig(embedding_size=world.DIM))
    pts = world.points()
    for p in pts:
        p.payload["metadata"]["isBlockGroup"] = False
    await s.upsert_points("records", pts)
    return s


def _patches(stack: ExitStack) -> None:
    stack.enter_context(patch("app.agents.actions.knowledge_graph.location.resolve_ancestor_locations", AsyncMock(return_value={})))
    stack.enter_context(patch.object(mod, "describe_search_records", AsyncMock()))
    stack.enter_context(patch("app.utils.chat_helpers.record_artifact_reader", lambda _b: _Reader()))
    # When a record was read (a citation's `fetchedAt`) is the wall clock's: one fixed time, so runs differ only by what is compared.
    stack.enter_context(patch("app.utils.citation_fields.read_time", lambda: "2026-12-17T10:00:00.000Z"))
    stack.enter_context(patch("app.modules.retrieval.context.builder.enrich_virtual_record_id_to_result_with_fk_children", new=AsyncMock()))
    stack.enter_context(patch("app.modules.retrieval.context.builder.enrich_records_with_graph_context", new=AsyncMock()))


async def prefetch(user: str, *, limit: int = 10) -> dict[str, Any]:
    from app.agents.chat_modes.prefetch import prefetch_retrieval
    from app.utils.citations import normalize_citations_and_chunks
    svc = world.service(await _store(), "records")
    gp = AsyncMock()
    gp.get_document = AsyncMock(return_value=None)
    with ExitStack() as stack:
        _patches(stack)
        mod._user_cache.clear()
        r = await prefetch_retrieval(query=world.QUERY, org_id=world.ORG, user_id=user, retrieval_service=svc, graph_provider=gp,
                                     blob_store=_blob(), filters=None, limit=limit, is_multimodal_llm=False, previous_conversations=None,
                                     logger=logging.getLogger("hash-probe"))
    refs = re.findall(r"\[?(ref\d+)\]?", r.formatted_context)
    cited = list(dict.fromkeys(refs))[:5]
    answer = "Answer " + " ".join(f"[{c}]" for c in reversed(cited))  # a fixed model: cites in reverse order
    text, chunks = normalize_citations_and_chunks(answer, r.final_results, r.tool_records,
                                                  ref_to_url=r.citation_ref_mapper.ref_to_url,
                                                  virtual_record_id_to_result=r.virtual_record_id_to_result)
    return {
        "context": r.formatted_context,
        "tool_records": [t.get("id") if isinstance(t, dict) else None for t in r.tool_records],
        "vr_map_order": list(r.virtual_record_id_to_result),
        "refs": dict(r.citation_ref_mapper.ref_to_url),
        "answer": text,
        "chunks": [(c.get("metadata", {}).get("recordId"), c.get("metadata", {}).get("blockIndex"), c.get("content")) for c in chunks],
    }


async def tool(user: str) -> dict[str, Any]:
    from app.agents.actions.knowledge_graph.ops.search import execute_search
    svc = world.service(await _store(), "records")
    gp = AsyncMock()
    gp.get_document = AsyncMock(return_value=None)
    state: dict[str, Any] = {"logger": logging.getLogger("hash-probe"), "retrieval_service": svc, "graph_provider": gp, "config_service": None,
                             "org_id": world.ORG, "user_id": user, "filters": {"apps": ["app-drive"], "kb": []}}
    with ExitStack() as stack:
        _patches(stack)
        stack.enter_context(patch("app.agents.actions.knowledge_graph.ops.search.BlobStorage", lambda *a, **k: _blob()))
        mod._user_cache.clear()
        result = await execute_search(state, world.QUERY)
    text = result if isinstance(result, str) else "".join(getattr(p, "text", "") for p in result)
    m = state.get("citation_ref_mapper")
    return {"text": text, "refs": dict(m.ref_to_url) if m else None,
            "vr_map_order": list((state.get("virtual_record_id_to_result") or {}).keys()),
            "tool_records": [t.get("id") for t in (state.get("tool_records") or []) if isinstance(t, dict)]}


async def search(user: str) -> dict[str, Any]:
    svc = world.service(await _store(), "records")
    gp = AsyncMock()
    gp.get_document = AsyncMock(return_value=None)
    svc.graph_provider.get_document = gp.get_document
    with ExitStack() as stack:
        _patches(stack)
        mod._user_cache.clear()
        response = await svc.search_with_filters([world.QUERY], user, world.ORG, limit=10, knowledge_search=True)
    return json.loads(json.dumps(response, default=str))


async def main(users: list[str]) -> str:
    return json.dumps({u: {"search": await search(u), "prefetch": await prefetch(u), "tool": await tool(u)} for u in users}, default=str)


if __name__ == "__main__":
    print(asyncio.run(main(sys.argv[1:])))
