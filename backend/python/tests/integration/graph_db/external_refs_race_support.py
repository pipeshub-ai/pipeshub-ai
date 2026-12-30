"""A lapsed build owner's write of a block's ``externalRefs`` against a newer owner's, on a real store.

``edge_builder._write_external_refs`` stamps each list with the build's generation and writes it only over a block whose stamp is
absent or not newer, in the statement that writes. Two owners race to write the same blocks (the lapsed one in the window between its last
lease check and its write): whichever order they land in, the newer owner's lists are what the blocks hold. Used by the Neo4j and ArangoDB
case (``test_code_graph_external_refs_real_backends.py``) and the PostgreSQL one (``postgres/test_code_graph_external_refs.py``).
"""
from __future__ import annotations

import asyncio
import random
from types import SimpleNamespace
from typing import TYPE_CHECKING

from app.config.constants.arangodb import CollectionNames
from app.modules.code_graph import edge_builder as eb

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

BLOCKS = CollectionNames.BLOCKS.value


async def _no_fence() -> None:
    return None


async def _stored(provider: IGraphDBProvider, record_ids: list[str]) -> dict[str, tuple[list, object]]:
    out: dict[str, tuple[list, object]] = {}
    for record_id in record_ids:
        for row in await provider.get_documents_paginated(
                collection=BLOCKS, limit=1000, filters={"recordId": record_id}, raise_on_error=True):
            out[row.get("_key") or row.get("id")] = (list(row.get("externalRefs") or []), row.get("externalRefsGeneration"))
    return out


async def assert_a_lapsed_owners_external_refs_never_replace_a_newer_builds(
        provider: IGraphDBProvider, record_ids: list[str], trials: int = 20) -> None:
    """Call inside the org's context, over records whose blocks are in the store."""
    blocks_by_record: dict[str, list[str]] = {}
    for record_id in record_ids:
        rows = await provider.get_documents_paginated(
            collection=BLOCKS, limit=1000, filters={"recordId": record_id}, raise_on_error=True)
        blocks_by_record[record_id] = [row.get("_key") or row.get("id") for row in rows]
    keys = [key for blocks in blocks_by_record.values() for key in blocks]
    assert keys, "the records have no blocks"
    # What the scan read: no list stored, so every block whose build has refs to give is written.
    index = SimpleNamespace(blocks_by_record=blocks_by_record, rows={key: SimpleNamespace(external_refs=()) for key in keys})

    async def write(generation: int, tag: str, delay: float) -> int:
        builder = SimpleNamespace(
            generation=generation, external_refs_by_block={key: {f"{tag}:{generation}"} for key in keys}, result=eb.EdgeBuildResult())
        await asyncio.sleep(delay)
        await eb._write_external_refs(provider, builder, index, set(blocks_by_record), _no_fence)
        return builder.result.external_refs_written

    for trial in range(trials):
        newer = 10 + 2 * trial
        older = newer - 1
        rnd = random.Random(69800 + trial)
        await asyncio.gather(write(newer, "newer", rnd.random() * 0.02), write(older, "older", rnd.random() * 0.02))
        stored = await _stored(provider, record_ids)
        assert stored == {key: ([f"newer:{newer}"], newer) for key in keys}, f"trial {trial}: {stored}"
    # A later write of the same generation (a retry of the newer owner's build) still rewrites.
    assert await write(newer, "retry", 0) == len(keys)
    assert (await _stored(provider, record_ids)) == {key: ([f"retry:{newer}"], newer) for key in keys}
