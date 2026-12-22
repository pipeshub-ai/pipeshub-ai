"""A deleted knowledge base leaves no limit naming it in any agent's knowledge sources."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.services.graph_db.conditions import EQ, Cond

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

KNOWLEDGE = CollectionNames.AGENT_KNOWLEDGE.value
PAGE = 500
_ATTEMPTS = 5


def _key(doc: dict[str, Any]) -> str:
    return str(doc.get("id") or doc.get("_key") or "")


async def drop_from_agent_knowledge(graph: IGraphDBProvider, source_id: str) -> dict[str, int]:
    """Takes ``source_id`` out of every knowledge source's limit. A source left with no limit is removed, never kept:
    no limit means the whole source, and the agent could only search what it named. A limit that cannot be read is
    left as it is (it already limits the source to nothing).

    shortcut: reads every knowledge node, as no store indexes the ids inside ``filters``; fine while agents number in
    the thousands, index the ids when they do not."""
    # Imported here: the agents module reaches the query path, which the connectors service does not load.
    from app.modules.agents.knowledge_scope import (
        UnreadableSourceLimitError,
        read_source_limit,
    )

    edited = removed = 0
    after: str | None = None
    while True:
        page = await graph.get_documents_paginated(
            KNOWLEDGE, limit=PAGE, sort_field="_key", after_key=after, raise_on_error=True,
        )
        for doc in page:
            outcome = await _drop_one(graph, _key(doc), doc.get("filters"), source_id, read_source_limit,
                                      UnreadableSourceLimitError)
            edited += outcome == "edited"
            removed += outcome == "removed"
        if len(page) < PAGE:
            return {"edited": edited, "removed": removed}
        after = _key(page[-1])


async def _drop_one(
    graph: IGraphDBProvider, key: str, stored: Any, source_id: str, read_source_limit: Any, unreadable: type,  # noqa: ANN401
) -> str | None:
    """One knowledge node: the write applies only while ``filters`` is still what was read, so an agent edit saved
    meanwhile is read again and kept, not overwritten."""
    for _ in range(_ATTEMPTS):
        if not key or not isinstance(stored, str) or source_id not in stored:
            return None
        try:
            limit = read_source_limit(stored)
        except unreadable:
            return None
        if not any(source_id in ids for ids in limit.values()):
            return None
        kept = {name: [i for i in ids if i != source_id] for name, ids in limit.items()}
        if any(kept.values()):
            if await graph.update_node_fields_if_match(
                key, KNOWLEDGE, {"filters": json.dumps({**json.loads(stored), **kept})}, {"filters": stored},
            ):
                return "edited"
        elif await graph.delete_nodes_if(KNOWLEDGE, [key], conditions=[Cond("filters", EQ, stored)]):
            return "removed"
        doc = await graph.get_document(key, KNOWLEDGE, raise_on_error=True)
        if doc is None:
            return None
        stored = doc.get("filters")
    raise RuntimeError(f"knowledge source {key} kept changing while {source_id} was taken out of it")
