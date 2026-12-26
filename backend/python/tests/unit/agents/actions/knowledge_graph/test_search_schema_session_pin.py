"""A chat started before a build that only reworded a search parameter keeps calling search (F42).

The two schemas are the live ``knowledgegraph__search`` and the same tool with the ``entity_ids`` text it had before
that rewording, so the test follows the tool as it changes."""

from __future__ import annotations

import dataclasses
from typing import TYPE_CHECKING, Any

from app.agents.actions.knowledge_graph.knowledge_graph import KnowledgeGraph
from harness_core.kernel.session_tools import changed_since_pinned
from harness_core.tools.decorators import TOOL_META_ATTR, FunctionTool, ToolMeta

if TYPE_CHECKING:
    from harness_core.kernel.core.tool_schema import ToolSchema

_OLD_ENTITY_IDS = (
    "Optional entityIds returned by search_entities in this turn — "
    "restricts the search to content connected to those entities. Accepts "
    "department/category/subcategory/topic/language entities and record_group "
    "entities (a Drive folder, Jira project, Slack channel, ...; restricts to "
    "that group's records). Nothing is detected from the query text "
    "automatically. If nothing matches inside the entity, the result says the "
    "entity filter was dropped."
)


async def _noop(**_: Any) -> None:  # noqa: ANN401
    return None


def _search(meta: ToolMeta, entity_ids_text: str | None = None) -> ToolSchema:
    params = [
        dataclasses.replace(p, description=entity_ids_text) if p.name == "entity_ids" and entity_ids_text else p
        for p in meta.parameters
    ]
    return FunctionTool(
        _noop, path=meta.path, short_description=meta.short_description, description=meta.description,
        parameters=params,
    ).to_schema()


def test_search_reworded_entity_ids_is_not_refused_in_an_open_chat() -> None:
    meta: ToolMeta = getattr(KnowledgeGraph.search, TOOL_META_ATTR)
    old, new = _search(meta, _OLD_ENTITY_IDS), _search(meta)
    assert old.name == new.name == "knowledgegraph__search"
    assert old.input_schema != new.input_schema
    assert changed_since_pinned(new.name, {old.name: old}, new, available=True) is None


def test_search_with_entity_ids_retyped_is_still_refused() -> None:
    meta: ToolMeta = getattr(KnowledgeGraph.search, TOOL_META_ATTR)
    old = _search(meta)
    schema = dict(old.input_schema)
    schema["properties"] = {**schema["properties"], "entity_ids": {"type": "string", "description": "One id."}}
    new = old.model_copy(update={"input_schema": schema})
    assert changed_since_pinned(new.name, {old.name: old}, new, available=True) is not None
