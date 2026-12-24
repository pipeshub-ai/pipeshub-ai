"""The block references of answer citations stored before the answer path emitted them (MEM-V2-CIT-5, design 3.15).

Such a citation names its block only by position (`blockNum`, the block's `index` + 1) and keeps the block's text
(`blockText`). Where the record's indexed block at that position still has that text, the citation gets the block's
`blockId` and `blockHash`; every other citation is left as it is. Nothing else is written: no span and no quote, and
no verification row (a citation reads `unverified` until the verifier checks it).
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from typing import Any

from app.modules.citation_verifier.verifier import (
    READY,
    ContentUnavailable,
    RecordSource,
    names_graph_record,
)
from app.utils.text_fragments.normalize import TextNormalizer

#: The route's bound (`citation_verification.MAX_CITATIONS_PER_REQUEST`), kept equal by a test.
MAX_CITATIONS_PER_REQUEST = 100
# Only these blocks' text is the source's own words, as the answer path quotes them (`citation_fields`).
_TEXT_BLOCK_TYPES = frozenset({"text", "code"})
_normalizer = TextNormalizer()


def _wanted(citation: object) -> tuple[str, str, int, str] | None:
    """(citation id, record id, block index, normalised text) of a citation the backfill may fill; None otherwise."""
    if not isinstance(citation, Mapping):
        return None
    c: Mapping[str, Any] = citation
    citation_id, text, position = c.get("citationId"), c.get("blockText"), c.get("blockNum")
    if (
        not isinstance(citation_id, str) or not citation_id
        or "blockId" in c or c.get("recordDeleted") is True or not names_graph_record(c)
        or c.get("blockType") not in _TEXT_BLOCK_TYPES or not isinstance(text, str)
        or not isinstance(position, list) or not position
    ):
        return None
    first = position[0]
    # 0 is the indexer's default for an unknown position, never a block.
    if type(first) is not int or first < 1:
        return None
    normalised = _normalizer.normalize(text)
    return (citation_id, c["recordId"], first - 1, normalised) if normalised else None


async def locate_blocks(citations: list[Any], source: RecordSource) -> list[dict[str, str]]:
    """`{citationId, blockId[, blockHash]}` for each citation whose block was found; one read of each record.

    A record that is not there, not indexed now, deleted or stored in another shape fills nothing. A read that fails
    raises: an outage is never taken for a block that is not found, so the caller keeps its place and tries again.
    """
    by_record: dict[str, list[tuple[str, int, str]]] = defaultdict(list)
    for citation in citations[:MAX_CITATIONS_PER_REQUEST]:
        wanted = _wanted(citation)
        if wanted is not None:
            citation_id, record_id, index, text = wanted
            by_record[record_id].append((citation_id, index, text))
    found: list[dict[str, str]] = []
    for record_id, cited in by_record.items():
        state = await source.state(record_id)
        if state is None or state.deleted or state.indexing_status not in READY:
            continue
        try:
            blocks = await source.blocks(record_id)
        except ContentUnavailable:
            continue
        at = {b.index: b for b in blocks if b.index is not None and b.type in _TEXT_BLOCK_TYPES}
        for citation_id, index, text in cited:
            block = at.get(index)
            if block is None or block.text is None or _normalizer.normalize(block.text) != text:
                continue
            fill = {"citationId": citation_id, "blockId": block.id}
            if block.hash is not None:
                fill["blockHash"] = block.hash
            found.append(fill)
    return found
