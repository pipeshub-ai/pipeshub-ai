"""The ``full``-mode knowledge-graph tools with and without ``search_by_entities``
offered, and with named-entity extraction off (``entity_search_surface``).
``test_knowledge_graph_modes`` covers the ``off`` and ``taxonomy`` modes."""

from __future__ import annotations

from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from app.agent_loop_lib.tools.decorators import TOOL_META_ATTR
from app.agent_loop_lib.tools.errors import ToolValidationError
from app.agent_loop_lib.tools.toolset import ToolsetBuilder
from app.agents.actions.knowledge_graph import entity_search_surface as surface
from app.agents.actions.knowledge_graph.knowledge_graph import KnowledgeGraph
from app.agents.actions.knowledge_graph.ops.summarize import SUMMARIZE_TOOL_NAME
from app.agents.actions.knowledge_graph.ops.timeline import TIMELINE_TOOL_NAME
from app.agents.agent_loop.knowledge_graph_policy import (
    KNOWLEDGE_GRAPH_POLICY_STATE_KEY,
    SEARCH_BY_ENTITIES_TOOL_NAME,
    KnowledgeGraphMode,
    KnowledgeGraphPolicy,
)

_VARIED = {
    "knowledgegraph__search", "knowledgegraph__search_entities",
    "knowledgegraph__find_records_by_entity",
    "knowledgegraph__find_co_mentioned_entities",
}


# Served only with the record-query flag (docs/record-query.md).
_FIND_RECORDS = "knowledgegraph__find_records"

def _tools(offered: bool, *, named: bool = True) -> tuple[list[Any], list[Any]]:
    policy = KnowledgeGraphPolicy(mode=KnowledgeGraphMode.FULL, named_entities=named, search_by_entities=offered)
    instance = KnowledgeGraph(state={KNOWLEDGE_GRAPH_POLICY_STATE_KEY: policy})
    built = ToolsetBuilder(instance, name="knowledgegraph", description="", path_prefix="/tools/knowledgegraph").tools
    # The timeline tool and the quarantined summary have their own switches (test_timeline.py,
    # test_ga28_knowledge_summarize.py); these are about entity search.
    declared = [t for t in built if t.name not in {TIMELINE_TOOL_NAME, SUMMARIZE_TOOL_NAME}]
    return declared, instance.tools_for_request(list(declared))


def _schema(tool: Any) -> tuple[str, str, list[Any]]:  # noqa: ANN401
    return tool.name, tool.description, tool.parameters


def test_not_offered_is_the_declared_toolset_without_the_tool() -> None:
    declared, served = _tools(False)
    withdrawn = {SEARCH_BY_ENTITIES_TOOL_NAME, _FIND_RECORDS}
    assert [t.name for t in served] == [t.name for t in declared if t.name not in withdrawn]
    by_name = {t.name: t for t in declared}
    assert all(t is by_name[t.name] for t in served), "the declared tools themselves, unchanged"
    assert not any("search_by_entities" in t.description or "named_entity'" in t.description for t in served)
    assert not any(
        "search_by_entities" in p.description for t in served for p in t.parameters
    )


def test_extraction_off_leaves_out_the_named_entity_tool_and_parameter() -> None:
    """Shown with the flag off, they made the model call tools that could only fail."""
    declared, served = _tools(False, named=False)
    left_out = {
        SEARCH_BY_ENTITIES_TOOL_NAME, "knowledgegraph__find_records_by_value",
        "knowledgegraph__find_co_mentioned_entities", _FIND_RECORDS,
    }
    assert [t.name for t in served] == [t.name for t in declared if t.name not in left_out]
    by_name = {t.name: t for t in declared}
    for tool in served:
        if tool.name != "knowledgegraph__search_entities":
            assert tool is by_name[tool.name], tool.name
    (search_entities,) = [t for t in served if t.name == "knowledgegraph__search_entities"]
    declared_params = [p.name for p in by_name["knowledgegraph__search_entities"].parameters]
    assert [p.name for p in search_entities.parameters] == [n for n in declared_params if n != "named_entity_kinds"]
    assert search_entities.description == by_name["knowledgegraph__search_entities"].description


@pytest.mark.asyncio
async def test_search_entities_without_the_kinds_parameter_still_runs_the_op() -> None:
    _, served = _tools(False, named=False)
    (tool,) = [t for t in served if t.name == "knowledgegraph__search_entities"]
    tool.validate({"query": "Priya Nair"})
    with patch(
        "app.agents.actions.knowledge_graph.ops.entity_discovery.execute_search_entities",
        AsyncMock(return_value=(True, "{}")),
    ) as op:
        await tool.execute(query="Priya Nair")
    assert op.await_args.kwargs["query"] == "Priya Nair"
    assert op.await_args.kwargs["named_entity_kinds"] is None


def test_offered_adds_the_tool_and_the_named_entity_descriptions() -> None:
    declared, served = _tools(True)
    assert [t.name for t in served] == [t.name for t in declared if t.name != _FIND_RECORDS]
    by_name = {t.name: t for t in served}
    declared_by_name = {t.name: t for t in declared}
    for name, tool in by_name.items():
        if name in _VARIED:
            assert _schema(tool) != _schema(declared_by_name[name]), name
        else:
            assert tool is declared_by_name[name], name

    search_entities = by_name["knowledgegraph__search_entities"]
    params = {p.name: p for p in search_entities.parameters}
    assert "queries" in params and not params["query"].required
    assert "'named_entity'" in params["entity_types"].description
    assert "knowledgegraph__search_by_entities" in params["named_entity_kinds"].description
    assert "entityType 'named_entity'" in search_entities.description
    assert "named entities" in {p.name: p for p in by_name["knowledgegraph__search"].parameters}["entity_ids"].description
    assert "mentions a named entity" in by_name["knowledgegraph__find_records_by_entity"].description
    assert "rather than words" in by_name["knowledgegraph__find_records_by_value"].description


def test_the_named_kinds_listed_are_the_kinds_the_search_can_filter_on() -> None:
    from app.modules.named_entities.domain.kinds import VECTOR_KINDS

    _, served = _tools(True)
    (tool,) = [t for t in served if t.name == "knowledgegraph__search_entities"]
    text = {p.name: p for p in tool.parameters}["named_entity_kinds"].description
    listed = text.split(":", 1)[1].split(".", 1)[0]
    assert {kind.strip() for kind in listed.split(",")} == {kind.value for kind in VECTOR_KINDS}


@pytest.mark.asyncio
async def test_the_offered_search_entities_takes_queries_and_says_so_to_the_op() -> None:
    _, served = _tools(True)
    (tool,) = [t for t in served if t.name == "knowledgegraph__search_entities"]
    tool.validate({"queries": ["Contoso"]})
    with patch(
        "app.agents.actions.knowledge_graph.ops.entity_discovery.execute_search_entities",
        AsyncMock(return_value=(True, "{}")),
    ) as op:
        await tool.execute(queries=["Contoso"])
    assert op.await_args.kwargs["queries"] == ["Contoso"]
    assert op.await_args.kwargs["entity_search_offered"] is True


def test_the_declared_search_entities_still_refuses_queries() -> None:
    _, served = _tools(False)
    (tool,) = [t for t in served if t.name == "knowledgegraph__search_entities"]
    with pytest.raises(ToolValidationError):
        tool.validate({"queries": ["Contoso"]})


def test_an_edit_whose_anchor_is_gone_fails_loudly() -> None:
    declared = getattr(KnowledgeGraph.find_records_by_entity, TOOL_META_ATTR)
    reworded = replace(declared, description="Find records by an entity.")
    with pytest.raises(ValueError, match="no longer reads"):
        surface.variant_meta("knowledgegraph__find_records_by_entity", reworded)


def _declared_toolset() -> dict[str, Any]:
    instance = KnowledgeGraph(state={})
    built = ToolsetBuilder(instance, name="knowledgegraph", description="", path_prefix="/tools/knowledgegraph").tools
    return {t.name: getattr(getattr(KnowledgeGraph, t.name.split("__", 1)[-1]), TOOL_META_ATTR) for t in built}


@pytest.mark.parametrize("variants", [
    surface._VARIANTS, surface._TAXONOMY_VARIANTS, surface._OFF_VARIANTS, surface._NO_NAMED_ENTITY_VARIANTS,
], ids=["named", "taxonomy", "off", "no_named"])
def test_every_declared_variant_still_applies_to_the_declared_toolset(variants: dict[str, Any]) -> None:
    """Text drift in a tool (a merge, a rewording) fails here, in CI, and not as a
    ValueError that stops the whole toolset loading on a request."""
    declared = _declared_toolset()
    for name, variant in variants.items():
        assert name in declared, f"{name} is no longer a declared tool"
        surface._edited_meta(name, declared[name], variant)


_ALL_POLICIES = [
    KnowledgeGraphPolicy(mode=mode, named_entities=named, search_by_entities=named and offered, record_query=query)
    for mode in KnowledgeGraphMode
    for named in (False, True)
    for offered in (False, True)
    for query in (False, True)
    if not (named and mode is not KnowledgeGraphMode.FULL)
]


@pytest.mark.parametrize("policy", _ALL_POLICIES, ids=lambda p: f"{p.label}-ner{int(p.named_entities)}-sbe{int(p.search_by_entities)}")
def test_every_policy_serves_the_toolset_without_a_stale_anchor(policy: KnowledgeGraphPolicy) -> None:
    """Variants compose (named, then off or taxonomy, then record query): every
    combination a request can decide must load."""
    instance = KnowledgeGraph(state={KNOWLEDGE_GRAPH_POLICY_STATE_KEY: policy})
    built = ToolsetBuilder(instance, name="knowledgegraph", description="", path_prefix="/tools/knowledgegraph").tools
    served = instance.tools_for_request(list(built))
    assert {t.name for t in served}, "the toolset loads"


def test_off_keeps_entity_ids_for_the_selection_and_navigate_without_search_entities_wording() -> None:
    """Main lets search and search_timeline scope by a record group the conversation
    is limited to or navigate showed, so entity_ids stays with the entity tools off."""
    policy = KnowledgeGraphPolicy(mode=KnowledgeGraphMode.OFF)
    instance = KnowledgeGraph(state={KNOWLEDGE_GRAPH_POLICY_STATE_KEY: policy})
    built = ToolsetBuilder(instance, name="knowledgegraph", description="", path_prefix="/tools/knowledgegraph").tools
    served = {t.name: t for t in instance.tools_for_request(list(built))}
    for name in ("knowledgegraph__search", TIMELINE_TOOL_NAME):
        tool = served[name]
        parameters = {p.name: p for p in tool.parameters}
        assert "entity_ids" in parameters, f"{name} keeps entity_ids"
        text = " ".join([tool.description, *(p.description for p in tool.parameters)])
        assert "search_entities" not in text, f"{name} names a tool the request does not have"
        assert "navigate" in parameters["entity_ids"].description
    assert "department" not in {p.name: p for p in served["knowledgegraph__search"].parameters}["entity_ids"].description


def test_the_value_tool_says_when_to_use_it_without_the_switch() -> None:
    """The guidance used to ship only with ENTITY_SEARCH_TOOL on."""
    _, served = _tools(False)
    (tool,) = [t for t in served if t.name == "knowledgegraph__find_records_by_value"]
    assert "rather than words" in tool.description
    params = {p.name: p for p in tool.parameters}
    assert params["date_from"].type.value == params["date_to"].type.value == "string"
    assert "whole day" in params["date_to"].description


def test_the_offered_search_entities_names_every_query_in_its_activity_line() -> None:
    _, served = _tools(True)
    (tool,) = [t for t in served if t.name == "knowledgegraph__search_entities"]
    assert tool.summarize_args({"queries": ["Contoso", "Initech"]}) == 'Searched entities for "Contoso", "Initech"'
    assert tool.summarize_args({"query": "Acme"}) == 'Searched entities for "Acme"'
    assert tool.summarize_args({}) is None


@pytest.mark.parametrize(("payload", "expected"), [
    (
        {"status": "success", "queries": [
            {"query": "Contoso", "results": [{"name": "Contoso"}, {"name": "Contoso Ltd"}]},
            {"query": "Nobody", "message": "No accessible entities matched", "results": []},
            {"query": "Down", "error": "Entity search failed"},
        ]},
        "Found 2 entities across 3 queries",
    ),
    ({"status": "success", "queries": [{"query": "A", "results": [{"name": "A"}]}]}, "Found 1 entity across 1 query"),
])
def test_a_grouped_result_is_summarized_across_its_queries(payload: dict[str, Any], expected: str) -> None:
    import json
    from types import SimpleNamespace

    from app.agents.actions.knowledge_graph.knowledge_graph import (
        _search_entities_result_summary,
    )

    result = SimpleNamespace(content=json.dumps(payload), is_error=False)
    assert _search_entities_result_summary({}, result) == expected
