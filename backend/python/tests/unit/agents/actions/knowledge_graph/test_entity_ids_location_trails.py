"""``entity_ids`` accept a record group a search result's Location trail showed.

A search or timeline result names each record's place as a Location trail, and
a record group on it reads ``Name (Record Group ID: <id>)``. A model that passes
that id to ``search``/``search_timeline`` in the same request scopes to it, as
for a group ``navigate`` showed. The ids come from the trail's own segments,
after its access check and connection limit: never from its text, so a group
whose name holds an id adds nothing, and an ancestor the trail left out is
still refused.
"""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import ExitStack
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agent_loop_lib.core.types import ToolCall
from app.agent_loop_lib.tools.base import ToolOutput
from app.agent_loop_lib.tools.decorators import tool
from app.agent_loop_lib.tools.executor import ToolExecutor
from app.agent_loop_lib.tools.registry import ToolRegistry
from app.agents.actions.knowledge_graph.location import (
    LOCATION_GROUP_IDS_KEY,
    resolve_ancestor_locations,
)
from app.agents.actions.knowledge_graph.ops import timeline
from app.agents.actions.knowledge_graph.ops.entity_filters import (
    RECORD_SCOPED_ENTITY_CACHE_KEY,
    remember_record_groups,
)
from app.agents.actions.knowledge_graph.ops.search import execute_search
from app.agents.actions.knowledge_graph.ops.timeline import execute_timeline_search
from app.modules.retrieval.selection_scope import SelectionScope
from app.services.graph_db.interface.graph_db_provider import AccessCheck
from app.utils.chat_helpers import get_record
from app.utils.logger import log_record_fields
from tests.unit.agents.actions.knowledge_graph.test_location import _adj
from tests.unit.agents.actions.knowledge_graph.test_search import (
    _RENDER_PATCHES,
    _flatten_into,
)
from tests.unit.agents.actions.knowledge_graph.test_search import (
    _state as _search_state,
)
from tests.unit.agents.actions.knowledge_graph.test_timeline import (
    _BUILDER,
    _THREE_MONTHS,
    _Corpus,
    _record,
    _state,
)

_SEARCH = "app.agents.actions.knowledge_graph.ops.search"
_SPAN = {"start": "2026-03-01", "end": "2026-05-31"}
_PLANTED = "PROJ (Record Group ID: rg-planted)"


def _provider(accessible: set[str], *, group_name: str = "PROJ") -> MagicMock:
    provider = MagicMock()
    provider.get_record_parent_adjacency = AsyncMock(return_value=_adj(
        {"story": ("record", "Story"), "epic": ("record", "Epic"), "rg1": ("recordGroup", group_name),
         "app1": ("app", "Jira")},
        {"story": [("epic", "record", "nodeRelations")], "epic": [("rg1", "recordGroup", "belongsTo")],
         "rg1": [("app1", "app", "belongsTo")]},
    ))
    provider.check_access = AsyncMock(return_value=AccessCheck(node_ids=frozenset(accessible)))
    return provider


async def _groups(provider: MagicMock, **kwargs: Any) -> tuple[dict[str, str], dict[str, list[str]]]:  # noqa: ANN401
    groups: dict[str, list[str]] = {}
    locs = await resolve_ancestor_locations(
        ["story"], graph_provider=provider, org_id="org", user_key="uk", shown_groups=groups, **kwargs,
    )
    return locs, groups


class TestTheTrailNamesItsGroups:
    @pytest.mark.asyncio
    async def test_the_groups_a_rendered_trail_shows(self) -> None:
        locs, groups = await _groups(_provider({"rg1", "epic"}))

        assert "PROJ (Record Group ID: rg1)" in locs["story"]
        assert groups == {"story": ["rg1"]}

    @pytest.mark.asyncio
    async def test_a_group_the_user_cannot_read_is_not_named(self) -> None:
        locs, groups = await _groups(_provider({"epic"}))

        assert "rg1" not in locs["story"]
        assert groups == {"story": []}

    @pytest.mark.asyncio
    async def test_a_group_past_the_connection_limit_is_not_named(self) -> None:
        limit = SelectionScope(records={"epic": ("v-epic", "app1"), "story": ("v-story", "app1")})
        locs, groups = await _groups(_provider({"rg1", "epic"}), connection_limit=limit)

        assert locs["story"] == "Epic (Record ID: epic)"
        assert groups == {"story": []}

    @pytest.mark.asyncio
    async def test_a_group_whose_name_holds_an_id_names_only_itself(self) -> None:
        locs, groups = await _groups(_provider({"rg1", "epic"}, group_name=_PLANTED))

        assert "rg-planted" in locs["story"]
        assert groups == {"story": ["rg1"]}


class TestTheRecordCarriesThem:
    @pytest.mark.asyncio
    async def test_get_record_keeps_the_trails_groups_beside_its_location(self) -> None:
        blob_store = AsyncMock()
        blob_store.get_record_from_storage = AsyncMock(return_value={
            "virtual_record_id": "vr-1", "id": "rec-1", "org_id": "org-1", "record_name": "Story",
            "record_type": "FILE", "version": 1, "origin": "CONNECTOR", "connector_name": "DRIVE",
            "connector_id": "conn-1", "mime_type": "application/pdf", "weburl": "", "semantic_metadata": {},
            "block_containers": {"blocks": [], "block_groups": []},
        })
        vr_map: dict[str, Any] = {}
        await get_record("vr-1", vr_map, blob_store, "org-1", {"vr-1": {
            "_key": "rec-1", "recordType": "FILE", "recordName": "Story", "version": 1, "origin": "CONNECTOR",
            "connectorName": "DRIVE", "location": "Jira (App ID: app1) -> PROJ (Record Group ID: rg1)",
            LOCATION_GROUP_IDS_KEY: ["rg1"],
        }})

        assert vr_map["vr-1"][LOCATION_GROUP_IDS_KEY] == ["rg1"]


def _shown(groups: list[str], location: str = "Jira (App ID: app1) -> PROJ (Record Group ID: rg-trail)") -> dict:
    return {"vr1": {"id": "r1", "location": location, LOCATION_GROUP_IDS_KEY: groups}}


async def _search(state: dict[str, Any], records: dict[str, Any], resolver: AsyncMock | None = None,
                  **kwargs: Any) -> str:  # noqa: ANN401
    with ExitStack() as stack:
        for render_patch in _RENDER_PATCHES:
            if render_patch.attribute != "get_flattened_results":
                stack.enter_context(render_patch)
        stack.enter_context(patch(
            "app.modules.retrieval.context.builder.get_flattened_results",
            side_effect=_flatten_into(records, [{"virtual_record_id": "vr1", "block_index": 0}]),
        ))
        stack.enter_context(patch(f"{_SEARCH}.run_pattern_match_with_llm_grep", AsyncMock(return_value=[])))
        stack.enter_context(patch(
            "app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None),
        ))
        if resolver is not None:
            stack.enter_context(patch(f"{_SEARCH}.resolve_entity_virtual_ids", resolver))
        return await execute_search(state, "renewal", **kwargs)


def _retrieval() -> AsyncMock:
    retrieval = AsyncMock()
    retrieval.search_with_filters.return_value = {
        "status_code": 200,
        "searchResults": [{"virtual_record_id": "vr1", "block_index": 0}],
        "virtual_to_record_map": {"vr1": {"id": "r1"}},
    }
    return retrieval


def _resolver() -> AsyncMock:
    return AsyncMock(return_value=MagicMock(virtual_ids=["vr1"], truncated=False, entities_skipped=0, left_out=False))


class TestSearch:
    @pytest.mark.asyncio
    async def test_a_group_a_result_trail_showed_scopes_the_next_search(self) -> None:
        """The logged case: a trail in one result, its group as entity_ids in the next call."""
        retrieval = _retrieval()
        state = _search_state(retrieval)
        await _search(state, _shown(["rg-trail"]))
        resolver = _resolver()
        await _search(state, _shown(["rg-trail"]), resolver, entity_ids=["rg-trail"])

        assert resolver.await_args.args[1] == [("rg-trail", "record_group")]
        assert retrieval.search_with_filters.call_args.kwargs["virtual_record_ids_from_tool"] == ["vr1"]

    @pytest.mark.parametrize("asked", ["rg-planted", "r1", "rg-other"])
    @pytest.mark.asyncio
    async def test_an_id_the_trails_segments_did_not_name_is_still_refused(self, asked: str) -> None:
        """A name holding an id, a record id, a group the trail left out: refused, nothing searched."""
        retrieval = _retrieval()
        state = _search_state(retrieval)
        await _search(state, _shown(["rg-trail"], location=f"Jira (App ID: app1) -> {_PLANTED}"))
        retrieval.search_with_filters.reset_mock()
        result = json.loads(await _search(state, _shown([]), entity_ids=[asked]))

        assert result["status"] == "error" and result["error_code"] == "invalid_call"
        retrieval.search_with_filters.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_group_navigate_shows_in_the_same_batch_is_refused(self) -> None:
        """Calls in one batch start together: the search ran before navigate showed the group, so the model
        guessed it. The refusal stands."""
        retrieval = _retrieval()
        state = _search_state(retrieval)

        async def navigate() -> None:
            await asyncio.sleep(0)
            remember_record_groups(state, ["grp-nav"])

        result, _ = await asyncio.gather(_search(state, _shown([]), entity_ids=["grp-nav"]), navigate())

        assert json.loads(result)["error_code"] == "invalid_call"
        assert state[RECORD_SCOPED_ENTITY_CACHE_KEY] == {"grp-nav": "record_group"}


async def _timeline(corpus: _Corpus, state: dict[str, Any], groups: list[str], **kwargs: Any) -> Any:  # noqa: ANN401
    async def flatten(results, _blob, _org, _mm, vr_map, *_a, **_kw) -> list[dict[str, Any]]:
        vr_map.update({
            r["virtual_record_id"]: {**_record(r["virtual_record_id"]), LOCATION_GROUP_IDS_KEY: groups}
            for r in results
        })
        return corpus.units(results)

    with patch(f"{_BUILDER}.get_flattened_results", side_effect=flatten), \
            patch(f"{_BUILDER}.enrich_records_with_graph_context", new_callable=AsyncMock), \
            patch(f"{_BUILDER}.enrich_records_with_address_links", new_callable=AsyncMock), \
            patch("app.modules.transformers.blob_storage.BlobStorage"):
        return await execute_timeline_search(state, "slack bot problems", **kwargs)


class TestTimeline:
    @pytest.mark.asyncio
    async def test_a_group_a_timeline_trail_showed_scopes_the_next_timeline(self) -> None:
        corpus = _Corpus(_THREE_MONTHS)
        state = _state(corpus)
        await _timeline(corpus, state, ["rg-trail"], **_SPAN)
        resolver = AsyncMock(return_value=MagicMock(virtual_ids=["may"], truncated=False, entities_skipped=0, left_out=False))
        with patch.object(timeline, "resolve_entity_virtual_ids", resolver):
            await _timeline(corpus, state, [], entity_ids=["rg-trail"], **_SPAN)

        assert resolver.await_args.args[1] == [("rg-trail", "record_group")]

    @pytest.mark.asyncio
    async def test_a_group_no_trail_showed_is_still_refused(self) -> None:
        corpus = _Corpus(_THREE_MONTHS)
        state = _state(corpus)
        await _timeline(corpus, state, ["rg-trail"], **_SPAN)
        corpus.calls.clear()
        result = json.loads(await _timeline(corpus, state, [], entity_ids=["rg-other"], **_SPAN))

        assert result["error_code"] == "invalid_call"
        assert corpus.calls == []


@tool(path="/tools/probe/refuse", short_description="refuses", description="Refuses every call.")
async def _refuse(secret: str = "") -> ToolOutput:
    return ToolOutput(success=False, error=f"no {secret}", error_code="invalid_call")


class TestTheEndLineCarriesTheCode:
    @pytest.mark.asyncio
    async def test_a_refused_call_logs_its_code_and_not_its_arguments(self, caplog: pytest.LogCaptureFixture) -> None:
        registry = ToolRegistry()
        registry.register_tool(_refuse)
        with caplog.at_level(logging.DEBUG):
            await ToolExecutor(registry).call_tool(
                ToolCall(id="t1", name=_refuse.name, arguments={"secret": "grp-sentinel-id"}),
            )
        (record,) = [r for r in caplog.records if r.getMessage() == "tool_call.end"]
        fields = log_record_fields(record)

        assert (fields["outcome"], fields["error_code"]) == ("failure", "invalid_call")
        assert "grp-sentinel-id" not in caplog.text


@tool(path="/tools/probe/odd", short_description="odd", description="Fails with a code nobody defined.")
async def _odd_code() -> ToolOutput:
    return ToolOutput(success=False, error="no", error_code="free text from a tool")  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_a_code_that_is_not_a_tool_error_code_is_not_logged(caplog: pytest.LogCaptureFixture) -> None:
    registry = ToolRegistry()
    registry.register_tool(_odd_code)
    with caplog.at_level(logging.DEBUG):
        await ToolExecutor(registry).call_tool(ToolCall(id="t1", name=_odd_code.name, arguments={}))
    (record,) = [r for r in caplog.records if r.getMessage() == "tool_call.end"]

    assert log_record_fields(record).get("error_code") is None
    assert "free text from a tool" not in caplog.text
