"""Tests for ``app.agents.actions.knowledge_graph.ops.search``."""
from __future__ import annotations

import asyncio
import contextlib
import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agent_loop_lib.core.exceptions import RunAborted
from app.agents.actions.knowledge_graph.ops.entity_records import EntitySearchScope
from app.agents.actions.knowledge_graph.ops.search import (
    ENTITY_SCOPE_INCOMPLETE_MESSAGE,
    NARROWED_SEARCH_EMPTY_MESSAGE,
    execute_search,
    normalize_source_ids,
    resolve_entity_filter_groups,
    resolve_record_scoped_entities,
    unresolved_entity_ids,
)
from app.config.configuration_service import ConfigStoreUnavailable
from app.modules.agents.privacy.sources_read import sources_read_of_state
from app.modules.retrieval.entity_permissions import EntityAccessError
from app.utils.encryption.encryption_service import SecretUnavailable

if TYPE_CHECKING:
    from app.utils.pattern_match import PatternMatchCoverage

# ---------------------------------------------------------------------------
# normalize_source_ids
# ---------------------------------------------------------------------------

def _flatten_into(records: dict[str, Any], units: list[dict[str, Any]]) -> Any:  # noqa: ANN401
    """A `get_flattened_results` stand-in that loads `records` and returns `units`."""
    async def flatten(_results, _blob, _org, _mm, vr_map, *_args, **_kwargs) -> list[dict[str, Any]]:
        vr_map.update(records)
        return units
    return flatten


class TestNormalizeSourceIds:
    def test_none(self) -> None:
        assert normalize_source_ids(None) is None

    def test_non_empty_string(self) -> None:
        assert normalize_source_ids("abc") == ["abc"]

    def test_whitespace_string(self) -> None:
        assert normalize_source_ids("   ") is None

    def test_empty_string(self) -> None:
        assert normalize_source_ids("") is None

    def test_non_empty_list(self) -> None:
        assert normalize_source_ids(["a", "b"]) == ["a", "b"]

    def test_list_filters_falsy(self) -> None:
        assert normalize_source_ids(["a", "", None, "b"]) == ["a", "b"]

    def test_all_falsy_list(self) -> None:
        assert normalize_source_ids(["", None]) is None

    def test_non_string_non_list(self) -> None:
        assert normalize_source_ids(42) is None

    def test_list_coerces_ints(self) -> None:
        assert normalize_source_ids([1, 2]) == ["1", "2"]


# ---------------------------------------------------------------------------
# execute_search guards
# ---------------------------------------------------------------------------

def _make_scope(app_ids=(), kb_ids=()):
    s = SimpleNamespace(app_ids=app_ids, kb_ids=kb_ids)
    s.is_empty = lambda: not app_ids and not kb_ids
    s.narrow_to = lambda ids: s
    s.to_filter_groups = lambda: {}
    return s


class TestExecuteSearchGuards:
    @pytest.mark.asyncio
    async def test_no_query(self) -> None:
        result = await execute_search({}, None)
        parsed = json.loads(result)
        assert parsed["status"] == "error"
        assert "No search query" in parsed["message"]

    @pytest.mark.asyncio
    async def test_no_state(self) -> None:
        result = await execute_search(None, "test query")
        parsed = json.loads(result)
        assert parsed["status"] == "error"
        assert "not initialized" in parsed["message"]

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range")
    async def test_time_error(self, mock_parse) -> None:
        mock_parse.return_value = (None, '{"status":"error","message":"bad date"}')
        state = {"logger": MagicMock()}
        result = await execute_search(state, "test query")
        assert "bad date" in result

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_no_retrieval_service(self, mock_parse) -> None:
        state = {
            "logger": MagicMock(),
            "retrieval_service": None,
            "graph_provider": AsyncMock(),
        }
        result = await execute_search(state, "test query")
        parsed = json.loads(result)
        assert parsed["status"] == "error"
        assert "Retrieval services" in parsed["message"]


class TestExecuteSearchSingleSource:
    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_no_results_returns_success(self, mock_parse) -> None:
        retrieval = AsyncMock()
        retrieval.search_with_filters.return_value = {
            "status_code": 200,
            "searchResults": [],
            "virtual_to_record_map": {},
        }
        state = {
            "logger": MagicMock(),
            "retrieval_service": retrieval,
            "graph_provider": AsyncMock(),
            "config_service": MagicMock(),
            "org_id": "o1",
            "user_id": "u1",
            "filters": {"apps": ["app-1"], "kb": []},
        }
        result = await execute_search(state, "test query")
        parsed = json.loads(result)
        assert parsed["status"] == "success"
        assert parsed["result_count"] == 0

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_placeholder_agent_scope(self, mock_parse) -> None:
        retrieval = AsyncMock()
        retrieval.search_with_filters.return_value = {
            "status_code": 200,
            "searchResults": [],
            "virtual_to_record_map": {},
        }
        state = {
            "logger": MagicMock(),
            "retrieval_service": retrieval,
            "graph_provider": AsyncMock(),
            "config_service": MagicMock(),
            "org_id": "o1",
            "user_id": "u1",
            "is_placeholder_agent": True,
            "apps": ["app-p1", "app-p2"],
            "kb": ["kb-p1"],
            "filters": {},
        }
        result = await execute_search(state, "test query")
        parsed = json.loads(result)
        assert parsed["status"] == "success"

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_source_ids_narrowing(self, mock_parse) -> None:
        retrieval = AsyncMock()
        retrieval.search_with_filters.return_value = {
            "status_code": 200,
            "searchResults": [],
            "virtual_to_record_map": {},
        }
        state = {
            "logger": MagicMock(),
            "retrieval_service": retrieval,
            "graph_provider": AsyncMock(),
            "config_service": MagicMock(),
            "org_id": "o1",
            "user_id": "u1",
            "filters": {"apps": ["app-1", "app-2"], "kb": ["kb-1"]},
        }
        result = await execute_search(state, "test query", source_ids=["app-1"])
        parsed = json.loads(result)
        assert parsed["status"] == "success"

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_retrieval_returns_none(self, mock_parse) -> None:
        retrieval = AsyncMock()
        retrieval.search_with_filters.return_value = None
        state = {
            "logger": MagicMock(),
            "retrieval_service": retrieval,
            "graph_provider": AsyncMock(),
            "config_service": MagicMock(),
            "org_id": "o1",
            "user_id": "u1",
            "filters": {"apps": ["app-1"], "kb": []},
        }
        result = await execute_search(state, "test query")
        parsed = json.loads(result)
        assert parsed["status"] == "error"
        assert "no results" in parsed["message"].lower()

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_retrieval_error_status(self, mock_parse) -> None:
        retrieval = AsyncMock()
        retrieval.search_with_filters.return_value = {
            "status_code": 500,
            "message": "Internal error",
        }
        state = {
            "logger": MagicMock(),
            "retrieval_service": retrieval,
            "graph_provider": AsyncMock(),
            "config_service": MagicMock(),
            "org_id": "o1",
            "user_id": "u1",
            "filters": {"apps": ["app-1"], "kb": []},
        }
        result = await execute_search(state, "test query")
        parsed = json.loads(result)
        assert parsed["status"] == "error"
        assert parsed["status_code"] == 500


class TestExecuteSearchFanOut:
    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_fan_out_no_results(self, mock_parse) -> None:
        retrieval = AsyncMock()
        retrieval.search_with_filters.return_value = {
            "status_code": 200,
            "searchResults": [],
            "virtual_to_record_map": {},
        }
        state = {
            "logger": MagicMock(),
            "retrieval_service": retrieval,
            "graph_provider": AsyncMock(),
            "config_service": MagicMock(),
            "org_id": "o1",
            "user_id": "u1",
            "filters": {"apps": ["app-1", "app-2"], "kb": []},
        }
        result = await execute_search(state, "test query", source_ids=["app-1", "app-2"])
        parsed = json.loads(result)
        assert parsed["status"] == "success"
        assert parsed["result_count"] == 0

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_fan_out_all_errors(self, mock_parse) -> None:
        retrieval = AsyncMock()
        retrieval.search_with_filters.return_value = {
            "status_code": 500,
            "message": "service down",
        }
        state = {
            "logger": MagicMock(),
            "retrieval_service": retrieval,
            "graph_provider": AsyncMock(),
            "config_service": MagicMock(),
            "org_id": "o1",
            "user_id": "u1",
            "filters": {"apps": ["app-1", "app-2"], "kb": []},
        }
        result = await execute_search(state, "test query", source_ids=["app-1", "app-2"])
        parsed = json.loads(result)
        assert parsed["status"] == "error"
        assert parsed["status_code"] == 500

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_fan_out_exception_in_gather(self, mock_parse) -> None:
        retrieval = AsyncMock()
        retrieval.search_with_filters.side_effect = RuntimeError("partial fail")
        state = {
            "logger": MagicMock(),
            "retrieval_service": retrieval,
            "graph_provider": AsyncMock(),
            "config_service": MagicMock(),
            "org_id": "o1",
            "user_id": "u1",
            "filters": {"apps": ["app-1", "app-2"], "kb": []},
        }
        result = await execute_search(state, "test query", source_ids=["app-1", "app-2"])
        parsed = json.loads(result)
        # No source was searched, so this is not an empty result.
        assert parsed["status"] == "error"
        assert "result_count" not in parsed

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_fan_out_returns_none(self, mock_parse) -> None:
        retrieval = AsyncMock()
        retrieval.search_with_filters.return_value = None
        state = {
            "logger": MagicMock(),
            "retrieval_service": retrieval,
            "graph_provider": AsyncMock(),
            "config_service": MagicMock(),
            "org_id": "o1",
            "user_id": "u1",
            "filters": {"apps": ["app-1", "app-2"], "kb": []},
        }
        result = await execute_search(state, "test query", source_ids=["app-1", "app-2"])
        parsed = json.loads(result)
        # No source was searched, so this is not an empty result.
        assert parsed["status"] == "error"
        assert "result_count" not in parsed

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_fan_out_kb_sources(self, mock_parse) -> None:
        retrieval = AsyncMock()
        retrieval.search_with_filters.return_value = {
            "status_code": 200,
            "searchResults": [],
            "virtual_to_record_map": {},
        }
        state = {
            "logger": MagicMock(),
            "retrieval_service": retrieval,
            "graph_provider": AsyncMock(),
            "config_service": MagicMock(),
            "org_id": "o1",
            "user_id": "u1",
            "filters": {"apps": [], "kb": ["kb-1", "kb-2"]},
        }
        result = await execute_search(state, "test query", source_ids=["kb-1", "kb-2"])
        parsed = json.loads(result)
        assert parsed["status"] == "success"

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_fan_out_interleaves_sources_by_rank(self, mock_parse) -> None:
        """Each source's scores are ranks within its own search, so appending
        the lists would put every hit of the first source ahead of the next."""
        def response(vrid: str, scores: list[float]) -> dict:
            return {
                "status_code": 200,
                "searchResults": [
                    {"score": score, "metadata": {"virtualRecordId": vrid, "blockId": f"{vrid}{i}"}}
                    for i, score in enumerate(scores)
                ],
                "virtual_to_record_map": {vrid: {"id": vrid}},
            }

        retrieval = AsyncMock()
        retrieval.search_with_filters.side_effect = [
            response("a", [0.9, 0.8, 0.7]),
            response("b", [0.02, 0.01]),
        ]
        state = {
            "logger": MagicMock(),
            "retrieval_service": retrieval,
            "graph_provider": AsyncMock(),
            "config_service": MagicMock(),
            "org_id": "o1",
            "user_id": "u1",
            "filters": {"apps": [], "kb": ["kb-1", "kb-2"]},
        }
        seen: list[list[dict]] = []

        async def capture(search_results, *_a, **_kw) -> list[dict]:
            seen.append(search_results)
            raise RuntimeError("stop after the fan-out")

        with patch("app.agents.actions.knowledge_graph.ops.search.BlobStorage"), patch(
            "app.modules.retrieval.context.builder.get_flattened_results",
            side_effect=capture,
        ):
            await execute_search(state, "test query", source_ids=["kb-1", "kb-2"])

        hits = seen[0]
        assert [h["metadata"]["blockId"] for h in hits] == ["a0", "b0", "a1", "b1", "a2"]
        assert [h["score"] for h in hits] == sorted((h["score"] for h in hits), reverse=True)

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_fan_out_asks_each_source_for_no_hosted_rerank_plan(self, mock_parse) -> None:
        """The standard mode's rerank plan keeps one search's count and a fan-out has one per source, so each source's
        search is told to make no such plan: it fetches what it was asked for and the merged list is built as before."""
        from app.modules.retrieval.context.builder import KnowledgeContextBuilder

        def response(vrid: str) -> dict:
            return {
                "status_code": 200,
                "searchResults": [
                    {"score": 1 - i / 100, "metadata": {"virtualRecordId": vrid, "blockId": f"{vrid}{i}"}}
                    for i in range(50)
                ],
                "virtual_to_record_map": {vrid: {"id": vrid}},
            }

        retrieval = AsyncMock()
        retrieval.search_with_filters.side_effect = [response("a"), response("b")]
        state = {
            "logger": MagicMock(),
            "retrieval_service": retrieval,
            "graph_provider": AsyncMock(),
            "config_service": MagicMock(),
            "org_id": "o1",
            "user_id": "u1",
            "filters": {"apps": [], "kb": ["kb-1", "kb-2"]},
        }
        built: dict = {}

        async def build(self, search_results, virtual_to_record_map, **kwargs) -> None:
            built.update(hits=search_results, **kwargs)
            raise RuntimeError("stop after the fan-out")

        with patch("app.agents.actions.knowledge_graph.ops.search.BlobStorage"), patch.object(
            KnowledgeContextBuilder, "build", build,
        ):
            await execute_search(state, "test query", source_ids=["kb-1", "kb-2"])

        calls = retrieval.search_with_filters.await_args_list
        assert len(calls) == 2
        assert all(c.kwargs["hosted_rerank"] is False and c.kwargs["limit"] == 50 for c in calls)
        assert len(built["hits"]) == 100
        assert built["evidence"] is None and built["max_units"] is None

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_retrieval_status_202_treated_as_error(self, mock_parse) -> None:
        retrieval = AsyncMock()
        retrieval.search_with_filters.return_value = {
            "status_code": 202,
            "message": "Indexing in progress",
        }
        state = {
            "logger": MagicMock(),
            "retrieval_service": retrieval,
            "graph_provider": AsyncMock(),
            "config_service": MagicMock(),
            "org_id": "o1",
            "user_id": "u1",
            "filters": {"apps": ["app-1"], "kb": []},
        }
        result = await execute_search(state, "test query")
        parsed = json.loads(result)
        assert parsed["status"] == "error"
        assert parsed["status_code"] == 202


class TestExecuteSearchFullPath:
    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.search.compose_result_tail", return_value="\n---\n")
    @patch("app.agents.actions.knowledge_graph.ops.search.dedupe_append_final_results", side_effect=lambda old, new: old + new)
    @patch("app.modules.agents.record_escalation.render_coverage_note", return_value="")
    @patch("app.modules.agents.record_escalation.render_candidate_table", return_value="")
    @patch("app.modules.agents.record_escalation.build_candidates")
    @patch("app.modules.agents.record_escalation.analyze_coverage", return_value={})
    @patch("app.modules.retrieval.context.renderer.build_message_content_array")
    @patch("app.modules.retrieval.context.builder.enrich_records_with_address_links", new_callable=AsyncMock)
    @patch("app.modules.retrieval.context.builder.enrich_records_with_graph_context", new_callable=AsyncMock)
    @patch("app.modules.retrieval.context.builder.get_flattened_results", new_callable=AsyncMock)
    @patch("app.agents.actions.knowledge_graph.ops.search.BlobStorage")
    @patch("app.agents.actions.knowledge_graph.ops.search.get_record_id_shortener_if_enabled", return_value=None)
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_with_results(self, mock_parse, mock_shortener, mock_blob,
                                 mock_flatten, mock_enrich, mock_address_links, mock_build_content,
                                 mock_analyze, mock_build_cands, mock_render_cand,
                                 mock_render_note, mock_dedupe, mock_compose) -> None:
        search_result = {
            "virtual_record_id": "vr1", "block_index": 0, "metadata": {"recordId": "r1"},
            "parent_node_relation": {"record_id": "r-parent", "record_name": "Epic"},
        }
        record = {"id": "r1", "address_links": {"links_to": [{"record_id": "r-linked", "record_name": "PR 7"}]}}
        retrieval = AsyncMock()
        retrieval.search_with_filters.return_value = {
            "status_code": 200,
            "searchResults": [search_result],
            "virtual_to_record_map": {"vr1": {"id": "r1"}},
        }
        mock_flatten.side_effect = _flatten_into({"vr1": record}, [search_result])
        mock_build_content.return_value = (
            [[{"type": "text", "text": "Block content"}]],
            MagicMock(),
        )
        plan = MagicMock()
        plan.has_candidates = False
        mock_build_cands.return_value = plan

        state = {
            "logger": MagicMock(),
            "retrieval_service": retrieval,
            "graph_provider": AsyncMock(),
            "config_service": MagicMock(),
            "org_id": "o1",
            "user_id": "u1",
            "filters": {"apps": ["app-1"], "kb": []},
            "final_results": [],
        }
        result = await execute_search(state, "test query")
        assert "Top 1 block" in result
        assert "Block content" in result
        mock_flatten.assert_called_once()
        assert "final_results" in state
        assert sources_read_of_state(state) == {"recordIds": ["r-linked", "r-parent", "r1"], "complete": True}

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.search.compose_result_tail", return_value="\n---\n")
    @patch("app.agents.actions.knowledge_graph.ops.search.dedupe_append_final_results", side_effect=lambda old, new: old + new)
    @patch("app.modules.agents.record_escalation.render_coverage_note", return_value="")
    @patch("app.modules.agents.record_escalation.render_candidate_table", return_value="table")
    @patch("app.modules.agents.record_escalation.build_candidates")
    @patch("app.modules.agents.record_escalation.analyze_coverage", return_value={"r1": (1, 3)})
    @patch("app.modules.retrieval.context.renderer.build_message_content_array")
    @patch("app.modules.retrieval.context.builder.enrich_records_with_graph_context", new_callable=AsyncMock)
    @patch("app.modules.retrieval.context.builder.get_flattened_results", new_callable=AsyncMock)
    @patch("app.agents.actions.knowledge_graph.ops.search.BlobStorage")
    @patch("app.agents.actions.knowledge_graph.ops.search.get_record_id_shortener_if_enabled", return_value=None)
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_with_candidates(self, mock_parse, mock_shortener, mock_blob,
                                    mock_flatten, mock_enrich, mock_build_content,
                                    mock_analyze, mock_build_cands, mock_render_cand,
                                    mock_render_note, mock_dedupe, mock_compose) -> None:
        search_result = {"virtual_record_id": "vr1", "block_index": 0}
        retrieval = AsyncMock()
        retrieval.search_with_filters.return_value = {
            "status_code": 200,
            "searchResults": [search_result],
            "virtual_to_record_map": {"vr1": {"id": "r1"}},
        }
        mock_flatten.side_effect = _flatten_into({"vr1": {"id": "r1"}}, [search_result])
        mock_build_content.return_value = (
            [[{"type": "text", "text": "Content"}]],
            MagicMock(),
        )
        plan = MagicMock()
        plan.has_candidates = True
        mock_build_cands.return_value = plan

        state = {
            "logger": MagicMock(),
            "retrieval_service": retrieval,
            "graph_provider": AsyncMock(),
            "config_service": MagicMock(),
            "org_id": "o1",
            "user_id": "u1",
            "filters": {"apps": ["app-1"], "kb": []},
            "final_results": [],
        }
        result = await execute_search(state, "test query")
        assert "Top 1 block" in result
        mock_render_cand.assert_called()
        assert state["fetch_plan"] is plan

    @pytest.mark.asyncio
    @pytest.mark.parametrize("read_in_full", [False, True])
    @patch("app.agents.actions.knowledge_graph.ops.search.compose_result_tail", return_value="\n---\n")
    @patch("app.agents.actions.knowledge_graph.ops.search.dedupe_append_final_results", side_effect=lambda old, new: old + new)
    @patch("app.modules.agents.record_escalation.render_coverage_note", return_value="")
    @patch("app.modules.agents.record_escalation.render_candidate_table", return_value="table")
    @patch("app.modules.agents.record_escalation.build_candidates")
    @patch("app.modules.agents.record_escalation.analyze_coverage", return_value={"r1": (1, 3)})
    @patch("app.modules.retrieval.context.renderer.build_message_content_array")
    @patch("app.modules.retrieval.context.builder.enrich_records_with_graph_context", new_callable=AsyncMock)
    @patch("app.modules.retrieval.context.builder.get_flattened_results", new_callable=AsyncMock)
    @patch("app.agents.actions.knowledge_graph.ops.search.BlobStorage")
    @patch("app.agents.actions.knowledge_graph.ops.search.get_record_id_shortener_if_enabled", return_value=None)
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_candidate_list_follows_the_chats_full_read_policy(
        self, mock_parse, mock_shortener, mock_blob, mock_flatten, mock_enrich, mock_build_content,
        mock_analyze, mock_build_cands, mock_render_cand, mock_render_note, mock_dedupe, mock_compose,
        read_in_full: bool,
    ) -> None:
        from app.agents.agent_loop.answer_rules import READ_RECORDS_IN_FULL_STATE_KEY

        search_result = {"virtual_record_id": "vr1", "block_index": 0}
        retrieval = AsyncMock()
        retrieval.search_with_filters.return_value = {
            "status_code": 200,
            "searchResults": [search_result],
            "virtual_to_record_map": {"vr1": {"id": "r1"}},
        }
        mock_flatten.side_effect = _flatten_into({"vr1": {"id": "r1"}}, [search_result])
        mock_build_content.return_value = ([[{"type": "text", "text": "Content"}]], MagicMock())
        plan = MagicMock()
        plan.has_candidates = True
        mock_build_cands.return_value = plan
        state = {
            "logger": MagicMock(), "retrieval_service": retrieval, "graph_provider": AsyncMock(),
            "config_service": MagicMock(), "org_id": "o1", "user_id": "u1",
            "filters": {"apps": ["app-1"], "kb": []}, "final_results": [],
        }
        if read_in_full:
            state[READ_RECORDS_IN_FULL_STATE_KEY] = True

        await execute_search(state, "test query")

        assert mock_render_cand.call_args.kwargs["read_in_full"] is read_in_full
        assert mock_render_note.call_args.kwargs["read_in_full"] is read_in_full

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.search.compose_result_tail", return_value="")
    @patch("app.agents.actions.knowledge_graph.ops.search.dedupe_append_final_results", side_effect=lambda old, new: old + new)
    @patch("app.modules.agents.record_escalation.render_coverage_note", return_value="")
    @patch("app.modules.agents.record_escalation.render_candidate_table", return_value="")
    @patch("app.modules.agents.record_escalation.build_candidates")
    @patch("app.modules.agents.record_escalation.analyze_coverage", return_value={})
    @patch("app.modules.retrieval.context.renderer.build_message_content_array")
    @patch("app.modules.retrieval.context.builder.enrich_records_with_graph_context", new_callable=AsyncMock)
    @patch("app.modules.retrieval.context.builder.get_flattened_results", new_callable=AsyncMock)
    @patch("app.agents.actions.knowledge_graph.ops.search.BlobStorage")
    @patch("app.agents.actions.knowledge_graph.ops.search.get_record_id_shortener_if_enabled", return_value=None)
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_multimodal_detection(self, mock_parse, mock_shortener, mock_blob,
                                         mock_flatten, mock_enrich, mock_build_content,
                                         mock_analyze, mock_build_cands, mock_render_cand,
                                         mock_render_note, mock_dedupe, mock_compose) -> None:
        search_result = {"virtual_record_id": "vr1", "block_index": 0}
        retrieval = AsyncMock()
        retrieval.search_with_filters.return_value = {
            "status_code": 200,
            "searchResults": [search_result],
            "virtual_to_record_map": {"vr1": {"id": "r1"}},
        }
        mock_flatten.side_effect = _flatten_into({"vr1": {"id": "r1"}}, [search_result])
        mock_build_content.return_value = (
            [[{"type": "text", "text": "V"}]],
            MagicMock(),
        )
        plan = MagicMock()
        plan.has_candidates = False
        mock_build_cands.return_value = plan

        llm_config = SimpleNamespace(model_name="gpt-4o-mini")
        state = {
            "logger": MagicMock(),
            "retrieval_service": retrieval,
            "graph_provider": AsyncMock(),
            "config_service": MagicMock(),
            "org_id": "o1",
            "user_id": "u1",
            "filters": {"apps": ["app-1"], "kb": []},
            "final_results": [],
            "llm": llm_config,
        }
        result = await execute_search(state, "test query")
        assert "Top 1 block" in result
        # The model name says nothing; only the state's flag makes a search multimodal.
        assert mock_flatten.call_args.args[3] is False

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.search.compose_result_tail", return_value="")
    @patch("app.agents.actions.knowledge_graph.ops.search.dedupe_append_final_results", side_effect=lambda old, new: old + new)
    @patch("app.modules.agents.record_escalation.render_coverage_note", return_value="")
    @patch("app.modules.agents.record_escalation.render_candidate_table", return_value="")
    @patch("app.modules.agents.record_escalation.build_candidates")
    @patch("app.modules.agents.record_escalation.analyze_coverage", return_value={})
    @patch("app.modules.retrieval.context.renderer.build_message_content_array")
    @patch("app.modules.retrieval.context.builder.enrich_records_with_graph_context", new_callable=AsyncMock)
    @patch("app.modules.retrieval.context.builder.get_flattened_results", new_callable=AsyncMock)
    @patch("app.agents.actions.knowledge_graph.ops.search.BlobStorage")
    @patch("app.agents.actions.knowledge_graph.ops.search.get_record_id_shortener_if_enabled", return_value=None)
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_a_record_written_by_a_parallel_fetch_survives(
        self, mock_parse, mock_shortener, mock_blob, mock_flatten, mock_enrich,
        mock_build_content, mock_analyze, mock_build_cands, mock_render_cand,
        mock_render_note, mock_dedupe, mock_compose,
    ) -> None:
        """fetch_record writes into the records map it was handed; a search in
        the same turn must add to that dict, not swap in a new one."""
        search_result = {"virtual_record_id": "vr1", "block_index": 0}
        retrieval = AsyncMock()
        retrieval.search_with_filters.return_value = {
            "status_code": 200,
            "searchResults": [search_result],
            "virtual_to_record_map": {"vr1": {"id": "r1"}},
        }

        async def flatten(_results, _blob, _org, _mm, vr_map, *_a, **_kw) -> list[dict]:
            vr_map["vr1"] = {"id": "r1"}
            await asyncio.sleep(0)
            return [search_result]

        mock_flatten.side_effect = flatten
        mock_build_content.return_value = ([[{"type": "text", "text": "B"}]], MagicMock())
        plan = MagicMock()
        plan.has_candidates = False
        mock_build_cands.return_value = plan

        live = {"vr-old": {"id": "r-old"}}
        state = {
            "logger": MagicMock(),
            "retrieval_service": retrieval,
            "graph_provider": AsyncMock(),
            "config_service": MagicMock(),
            "org_id": "o1",
            "user_id": "u1",
            "filters": {"apps": ["app-1"], "kb": []},
            "final_results": [],
            "virtual_record_id_to_result": live,
        }

        async def parallel_fetch() -> None:
            await asyncio.sleep(0)
            live["vr-fetched"] = {"id": "r-fetched"}

        await asyncio.gather(execute_search(state, "test query"), parallel_fetch())

        assert state["virtual_record_id_to_result"] is live
        assert {"vr-old", "vr1", "vr-fetched"} <= live.keys()


class TestExecuteSearchException:
    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_generic_exception(self, mock_parse) -> None:
        retrieval = AsyncMock()
        retrieval.search_with_filters.side_effect = RuntimeError("boom")
        state = {
            "logger": MagicMock(),
            "retrieval_service": retrieval,
            "graph_provider": AsyncMock(),
            "config_service": MagicMock(),
            "org_id": "o1",
            "user_id": "u1",
            "filters": {"apps": ["app-1"], "kb": []},
        }
        result = await execute_search(state, "test query")
        parsed = json.loads(result)
        assert parsed["status"] == "error"
        assert "boom" in parsed["message"]


# ---------------------------------------------------------------------------
# An empty narrowed search tells the model to look everywhere before concluding
# ---------------------------------------------------------------------------


_RENDER_PATCHES = (
    patch("app.agents.actions.knowledge_graph.ops.search.compose_result_tail", return_value="\n---\n"),
    patch("app.agents.actions.knowledge_graph.ops.search.dedupe_append_final_results", side_effect=lambda old, new: old + new),
    patch("app.modules.agents.record_escalation.render_coverage_note", return_value=""),
    patch("app.modules.agents.record_escalation.render_candidate_table", return_value=""),
    patch("app.modules.agents.record_escalation.build_candidates", return_value=SimpleNamespace(has_candidates=False)),
    patch("app.modules.agents.record_escalation.analyze_coverage", return_value={}),
    patch(
        "app.modules.retrieval.context.renderer.build_message_content_array",
        return_value=([[{"type": "text", "text": "Enterprise pricing strategy 2026"}]], MagicMock()),
    ),
    patch("app.modules.retrieval.context.builder.enrich_records_with_graph_context", new_callable=AsyncMock),
    patch(
        "app.modules.retrieval.context.builder.get_flattened_results",
        side_effect=_flatten_into({"vr1": {"id": "r1"}}, [{"virtual_record_id": "vr1", "block_index": 0}]),
    ),
    patch("app.agents.actions.knowledge_graph.ops.search.BlobStorage"),
    patch("app.agents.actions.knowledge_graph.ops.search.get_record_id_shortener_if_enabled", return_value=None),
)


def _found() -> dict[str, Any]:
    return {
        "status_code": 200,
        "searchResults": [{"virtual_record_id": "vr1", "block_index": 0}],
        "virtual_to_record_map": {"vr1": {"id": "r1"}},
    }


def _empty() -> dict[str, Any]:
    return {"status_code": 200, "searchResults": [], "virtual_to_record_map": {}}


def _state(retrieval: AsyncMock) -> dict[str, Any]:
    # A user's private collection, the connector that actually holds the answer, and one more.
    return {
        "logger": MagicMock(),
        "retrieval_service": retrieval,
        "graph_provider": AsyncMock(),
        "config_service": MagicMock(),
        "org_id": "o1",
        "user_id": "u1",
        "filters": {"apps": ["private-kb-app", "demo-connector", "wiki"], "kb": []},
        "final_results": [],
    }


class TestEmptyNarrowedSearch:
    """The model picks sources by name, and a name rarely says what a source holds.

    Asked for a pricing strategy, it may search only the user's private
    collection, find nothing, and report that nothing exists while the answer
    sits in another connector. source_ids stays a hard filter; an empty
    narrowed search instead tells the model to search again without it, the
    same way the date filters already do.
    """

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_an_empty_narrowed_search_says_to_search_everywhere(self, mock_parse) -> None:
        retrieval = AsyncMock()
        retrieval.search_with_filters.side_effect = [_empty()]

        parsed = json.loads(await execute_search(_state(retrieval), "pricing", source_ids=["private-kb-app"]))

        assert parsed["result_count"] == 0
        assert parsed["message"] == NARROWED_SEARCH_EMPTY_MESSAGE
        assert "source_ids omitted" in parsed["message"]
        assert retrieval.search_with_filters.await_count == 1

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_parallel_per_source_searches_stay_in_their_sources(self, mock_parse) -> None:
        from app.agents.actions.knowledge_graph.ops.scope import KnowledgeScope

        retrieval = AsyncMock()
        retrieval.search_with_filters.side_effect = [_empty(), _empty()]
        state = _state(retrieval)

        first = json.loads(await execute_search(state, "pricing", source_ids=["private-kb-app"]))
        second = json.loads(await execute_search(state, "pricing", source_ids=["wiki"]))

        assert retrieval.search_with_filters.await_count == 2
        sent = [c.kwargs["filter_groups"] for c in retrieval.search_with_filters.await_args_list]
        assert sent == [
            KnowledgeScope(app_ids=("private-kb-app",), kb_ids=()).to_filter_groups(),
            KnowledgeScope(app_ids=("wiki",), kb_ids=()).to_filter_groups(),
        ]
        assert first["message"] == second["message"] == NARROWED_SEARCH_EMPTY_MESSAGE

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "failure",
        [RuntimeError("vector store down"), {"status_code": 503, "message": "Retrieval service unavailable"}],
    )
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_a_source_that_failed_is_not_reported_as_empty(self, mock_parse, failure) -> None:
        retrieval = AsyncMock()
        retrieval.search_with_filters.side_effect = [_empty(), failure]

        parsed = json.loads(await execute_search(_state(retrieval), "pricing", source_ids=["private-kb-app", "wiki"]))

        assert retrieval.search_with_filters.await_count == 2
        assert parsed["status"] == "error"
        assert parsed["message"] != NARROWED_SEARCH_EMPTY_MESSAGE
        assert "could not be searched" in parsed["message"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failure", ["store", "unreadable"])
    @pytest.mark.parametrize("source_ids", [["private-kb-app", "wiki"], ["wiki"]])
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_settings_that_cannot_be_had_end_the_run(self, mock_parse, source_ids, failure) -> None:
        """Not an error result the model retries, each retry waiting for the store again."""
        error = (
            ConfigStoreUnavailable("/services/aiModels/embedding", read=True) if failure == "store"
            else SecretUnavailable("/services/aiModels/embedding", "tag_failure")
        )
        retrieval = AsyncMock()
        retrieval.search_with_filters.side_effect = error
        with pytest.raises(RunAborted) as raised:
            await execute_search(_state(retrieval), "pricing", source_ids=source_ids)
        assert raised.value.__cause__ is error

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_sources_that_all_failed_are_not_reported_as_empty(self, mock_parse) -> None:
        retrieval = AsyncMock()
        retrieval.search_with_filters.side_effect = [RuntimeError("vector store down"), None]

        parsed = json.loads(await execute_search(_state(retrieval), "pricing", source_ids=["private-kb-app", "wiki"]))

        assert parsed["status"] == "error"
        assert "No results found" not in parsed["message"]

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_a_search_that_was_not_narrowed_just_reports_nothing(self, mock_parse) -> None:
        retrieval = AsyncMock()
        retrieval.search_with_filters.side_effect = [_empty()]

        parsed = json.loads(await execute_search(_state(retrieval), "pricing"))

        assert parsed["message"] == "No results found"

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_naming_every_source_is_not_a_narrowed_search(self, mock_parse) -> None:
        retrieval = AsyncMock()
        retrieval.search_with_filters.side_effect = [_empty(), _empty(), _empty()]

        parsed = json.loads(
            await execute_search(_state(retrieval), "pricing", source_ids=["private-kb-app", "demo-connector", "wiki"])
        )

        assert parsed["message"] == "No results found"

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_a_narrowed_search_that_found_something_is_unchanged(self, mock_parse) -> None:
        retrieval = AsyncMock()
        retrieval.search_with_filters.side_effect = [_found()]
        with _RENDER_PATCHES[0], _RENDER_PATCHES[1], _RENDER_PATCHES[2], _RENDER_PATCHES[3], \
                _RENDER_PATCHES[4], _RENDER_PATCHES[5], _RENDER_PATCHES[6], _RENDER_PATCHES[7], \
                _RENDER_PATCHES[8], _RENDER_PATCHES[9], _RENDER_PATCHES[10]:
            result = await execute_search(_state(retrieval), "pricing", source_ids=["demo-connector"])

        assert retrieval.search_with_filters.await_count == 1
        assert result.startswith("Top 1 block")
        assert "source_ids omitted" not in result

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failure", [RuntimeError("grep blew up"), asyncio.CancelledError()])
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_a_failing_pattern_match_never_costs_the_semantic_answer(self, mock_parse, failure) -> None:
        retrieval = AsyncMock()
        retrieval.search_with_filters.side_effect = [_found()]
        search_mod = "app.agents.actions.knowledge_graph.ops.search"
        with patch(f"{search_mod}.run_pattern_match_with_llm_grep", AsyncMock(side_effect=failure)), \
                _RENDER_PATCHES[0], _RENDER_PATCHES[1], _RENDER_PATCHES[2], _RENDER_PATCHES[3], \
                _RENDER_PATCHES[4], _RENDER_PATCHES[5], _RENDER_PATCHES[6], _RENDER_PATCHES[7], \
                _RENDER_PATCHES[8], _RENDER_PATCHES[9], _RENDER_PATCHES[10]:
            result = await execute_search(_state(retrieval), "pricing", source_ids=["demo-connector"])

        assert result.startswith("Top 1 block")

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_a_failing_pattern_match_hint_never_costs_the_semantic_answer(self, mock_parse) -> None:
        retrieval = AsyncMock()
        retrieval.search_with_filters.side_effect = [_found()]
        search_mod = "app.agents.actions.knowledge_graph.ops.search"
        with patch(f"{search_mod}.render_pattern_match_hint", side_effect=KeyError("bad entry")), \
                _RENDER_PATCHES[0], _RENDER_PATCHES[1], _RENDER_PATCHES[2], _RENDER_PATCHES[3], \
                _RENDER_PATCHES[4], _RENDER_PATCHES[5], _RENDER_PATCHES[6], _RENDER_PATCHES[7], \
                _RENDER_PATCHES[8], _RENDER_PATCHES[9], _RENDER_PATCHES[10]:
            result = await execute_search(_state(retrieval), "pricing", source_ids=["demo-connector"])

        assert result.startswith("Top 1 block")

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_grep_hits_all_dropped_by_the_merge_still_report_an_empty_narrowed_search(
        self, mock_parse,
    ) -> None:
        retrieval = AsyncMock()
        retrieval.search_with_filters.side_effect = [_empty()]
        search_mod = "app.agents.actions.knowledge_graph.ops.search"
        with patch(f"{search_mod}.run_pattern_match_with_llm_grep", AsyncMock(return_value=[{"_key": "r9"}])), \
                patch(f"{search_mod}.merge_pattern_match_results", AsyncMock(return_value=[])), \
                patch("app.modules.retrieval.context.builder.get_flattened_results", AsyncMock(return_value=[])):
            parsed = json.loads(
                await execute_search(_state(retrieval), "pricing", source_ids=["private-kb-app"])
            )

        assert parsed["result_count"] == 0
        assert parsed["message"] == NARROWED_SEARCH_EMPTY_MESSAGE


class TestSearchThatDidNotCoverEverything:
    """A search that ran on only part of what was asked says so, and an empty
    one is not reported as "nothing found"."""

    _INCOMPLETE = "1 of 2 parts of the search index could not be searched, so this search may have missed documents."

    @staticmethod
    async def _render(state: dict[str, Any], **kwargs: Any) -> str:  # noqa: ANN401
        with _RENDER_PATCHES[0], _RENDER_PATCHES[1], _RENDER_PATCHES[2], _RENDER_PATCHES[3], \
                _RENDER_PATCHES[4], _RENDER_PATCHES[5], _RENDER_PATCHES[6], _RENDER_PATCHES[7], \
                _RENDER_PATCHES[8], _RENDER_PATCHES[9], _RENDER_PATCHES[10]:
            return await execute_search(state, "pricing", **kwargs)

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_results_from_some_sources_name_the_ones_that_failed(self, mock_parse) -> None:
        retrieval = AsyncMock()
        retrieval.search_with_filters.side_effect = [_found(), RuntimeError("vector store down")]

        result = await self._render(_state(retrieval), source_ids=["private-kb-app", "wiki"])

        assert "Top 1 block" in result
        assert "Note: 1 of the sources you named could not be searched; these results come from the rest." in result

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_results_from_part_of_the_index_say_what_is_missing(self, mock_parse) -> None:
        retrieval = AsyncMock()
        retrieval.search_with_filters.side_effect = [{**_found(), "searchIncomplete": self._INCOMPLETE}]

        result = await self._render(_state(retrieval))

        assert f"Note: {self._INCOMPLETE}" in result
        assert "search again before saying it does not" in result

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("source_ids", "answers"),
        [
            (None, [{**_found(), "searchIncomplete": _INCOMPLETE, "storageIncomplete": True}]),
            (["private-kb-app", "wiki"], [{**_found(), "searchIncomplete": _INCOMPLETE, "storageIncomplete": True}, _empty()]),
        ],
        ids=["one-search", "per-source"],
    )
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_storage_loss_is_said_from_its_flag_when_another_gap_holds_the_notice(
        self, mock_parse, source_ids, answers,
    ) -> None:
        """An answer keeps one searchIncomplete: storage that could not read some matches is read from the flag, so the
        model is told even when the notice names another gap."""
        from app.modules.retrieval.degraded_notice import STORAGE_INCOMPLETE_MESSAGE

        retrieval = AsyncMock()
        retrieval.search_with_filters.side_effect = answers

        result = await self._render(_state(retrieval), source_ids=source_ids)

        assert "Top 1 block" in result
        assert f"Note: {STORAGE_INCOMPLETE_MESSAGE} {self._INCOMPLETE}" in result

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_a_record_storage_could_not_read_while_the_context_was_built_reaches_the_model(self, mock_parse) -> None:
        """The search page was complete, but storage failed while its records were read for the answer: the model's
        tool result says the results are incomplete, so the answer cannot claim completeness."""
        from app.modules.retrieval import degraded_notice
        from app.modules.retrieval.retrieval_service import (
            SEARCH_STORAGE_UNAVAILABLE_MESSAGE,
        )

        loaded = _flatten_into({"vr1": {"id": "r1"}}, [{"virtual_record_id": "vr1", "block_index": 0}])

        async def flatten_with_a_failed_read(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:  # noqa: ANN401
            degraded_notice.note("storage_unavailable")
            return await loaded(*args, **kwargs)

        retrieval = AsyncMock()
        retrieval.search_with_filters.side_effect = [_found()]
        patches = [*_RENDER_PATCHES[:8], patch("app.modules.retrieval.context.builder.get_flattened_results",
                                               side_effect=flatten_with_a_failed_read), *_RENDER_PATCHES[9:]]
        with contextlib.ExitStack() as stack:
            for patcher in patches:
                stack.enter_context(patcher)
            result = await execute_search(_state(retrieval), "pricing")

        assert f"Note: {SEARCH_STORAGE_UNAVAILABLE_MESSAGE}" in result

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_a_full_search_carries_no_gap_note(self, mock_parse) -> None:
        retrieval = AsyncMock()
        retrieval.search_with_filters.side_effect = [_found()]

        result = await self._render(_state(retrieval))

        assert "could not be searched" not in result

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_nothing_found_in_part_of_the_index_is_not_no_results(self, mock_parse) -> None:
        retrieval = AsyncMock()
        retrieval.search_with_filters.side_effect = [{**_empty(), "searchIncomplete": self._INCOMPLETE}]

        parsed = json.loads(await execute_search(_state(retrieval), "pricing"))

        assert parsed["status"] == "error"
        assert parsed["message"].startswith(self._INCOMPLETE)
        assert "No results found" not in parsed["message"]

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_a_store_that_did_not_answer_is_an_error_with_its_reason(self, mock_parse) -> None:
        message = "The search index took too long to respond, so no results are shown. Please try again in a minute."
        retrieval = AsyncMock()
        retrieval.search_with_filters.side_effect = [{
            "status": "search_index_unavailable", "status_code": 503, "message": message,
            "searchResults": [], "records": [],
        }]

        parsed = json.loads(await execute_search(_state(retrieval), "pricing"))

        assert parsed == {"status": "error", "status_code": 503, "message": message}


class TestGrepHitsDoNotDisplaceLoadedRecords:
    """A grep hit enters the records map as its graph record, with no blocks.
    It once replaced the record prefetch had loaded for the same content, so a
    citation of one of that record's blocks no longer resolved."""

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_a_loaded_record_survives_a_grep_hit_on_it(self, mock_parse) -> None:
        loaded = {
            "id": "rec-1", "virtual_record_id": "vr-1", "record_name": "msa.pdf",
            "block_containers": {"blocks": [{"index": 0}], "block_groups": []},
        }

        def graph_record(n: int, name: str) -> dict[str, Any]:
            return {
                "_key": f"rec-{n}", "id": f"rec-{n}", "virtualRecordId": f"vr-{n}",
                "recordName": name, "recordType": "FILE",
            }

        async def merge(**kwargs) -> list[dict]:
            kwargs["virtual_record_id_to_result"].update({
                "vr-1": graph_record(1, "msa.pdf"),
                "vr-2": graph_record(2, "sow.pdf"),
            })
            return [
                {"virtual_record_id": "vr-1", "source": "pattern_match"},
                {"virtual_record_id": "vr-2", "source": "pattern_match"},
            ]

        retrieval = AsyncMock()
        retrieval.search_with_filters.return_value = _empty()
        state = {**_state(retrieval), "virtual_record_id_to_result": {"vr-1": loaded}}
        search_mod = "app.agents.actions.knowledge_graph.ops.search"
        with patch(f"{search_mod}.run_pattern_match_with_llm_grep", AsyncMock(return_value=[{"_key": "r"}])), \
                patch(f"{search_mod}.merge_pattern_match_results", side_effect=merge), \
                patch("app.modules.retrieval.context.builder.get_flattened_results", AsyncMock(return_value=[])), \
                patch(f"{search_mod}.BlobStorage"):
            await execute_search(state, "annual fee")

        records = state["virtual_record_id_to_result"]
        assert records["vr-1"] is loaded
        # A record only grep found stays in the map: fetch and record-page citations resolve it.
        assert records["vr-2"]["recordName"] == "sow.pdf"


class TestRetrievalLayerProvenance:
    """With the opt-in trace on, each record a search shows is noted with the
    layer that found it: the semantic search, grep, or both."""

    @staticmethod
    async def _search(**extra: Any) -> dict[str, Any]:  # noqa: ANN401
        loaded = {"id": "rec-1", "virtual_record_id": "vr-1", "record_name": "msa.pdf"}

        async def flatten(
            search_results, blob_store, org_id, is_multimodal_llm, vr_map, *args, **kwargs,
        ) -> list[dict[str, Any]]:
            vr_map["vr-1"] = loaded
            return [{"virtual_record_id": "vr-1", "block_index": 0}]

        async def merge(**kwargs) -> list[dict]:
            graph_record = {"_key": "rec-2", "virtualRecordId": "vr-2", "recordName": "sow.pdf"}
            kwargs["virtual_record_id_to_result"]["vr-2"] = graph_record
            return [{"virtual_record_id": "vr-2", "source": "pattern_match"}]

        retrieval = AsyncMock()
        retrieval.search_with_filters.return_value = {
            "status_code": 200,
            "searchResults": [{"virtual_record_id": "vr-1", "block_index": 0}],
            "virtual_to_record_map": {},
        }
        state = {**_state(retrieval), **extra}
        search_mod = "app.agents.actions.knowledge_graph.ops.search"
        grep_hits = [{"virtual_record_id": "vr-1"}, {"virtual_record_id": "vr-2"}]
        with patch(f"{search_mod}.run_pattern_match_with_llm_grep", AsyncMock(return_value=grep_hits)), \
                patch(f"{search_mod}.merge_pattern_match_results", side_effect=merge), \
                patch("app.modules.retrieval.context.builder.get_flattened_results", side_effect=flatten), \
                patch(f"{search_mod}.BlobStorage"):
            await execute_search(state, "annual fee")
        return state

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_each_record_lists_every_layer_that_found_it(self, mock_parse) -> None:
        state = await self._search(include_retrieval_context=True)

        provenance = state["retrieved_by"]
        assert provenance["vr-1"].layers == ["vector", "pattern_match"]
        assert provenance["vr-2"].layers == ["pattern_match"], "found only by grep"
        assert (provenance["vr-2"].record_id, provenance["vr-2"].record_name) == ("rec-2", "sow.pdf")

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_nothing_is_kept_unless_the_trace_was_asked_for(self, mock_parse) -> None:
        state = await self._search()

        assert "retrieved_by" not in state


# ---------------------------------------------------------------------------
# resolve_entity_filter_groups + execute_search entity-filter wiring
# ---------------------------------------------------------------------------

def _entity_search_state(retrieval, **extra):
    state = {
        "logger": MagicMock(),
        "retrieval_service": retrieval,
        "graph_provider": AsyncMock(),
        "config_service": MagicMock(),
        "org_id": "o1",
        "user_id": "u1",
        "filters": {"apps": ["app-1"], "kb": []},
    }
    state.update(extra)
    return state


def _empty_retrieval():
    retrieval = AsyncMock()
    retrieval.search_with_filters.return_value = {
        "status_code": 200, "searchResults": [], "virtual_to_record_map": {},
    }
    return retrieval


class TestResolveEntityFilterGroups:
    def test_no_entity_ids_returns_empty(self) -> None:
        assert resolve_entity_filter_groups({}, None) == {}

    def test_resolves_entity_ids_to_names_via_cache(self) -> None:
        state = {
            "_kg_entity_id_filter_key": {
                "d1": ("departments", "Legal"),
                "t1": ("topics", "Roadmap"),
            }
        }
        result = resolve_entity_filter_groups(state, ["d1", "t1"])
        assert result == {"departments": ["Legal"], "topics": ["Roadmap"]}

    def test_unresolvable_entity_id_is_dropped_not_errored(self) -> None:
        state = {"_kg_entity_id_filter_key": {"d1": ("departments", "Legal")}}
        assert resolve_entity_filter_groups(state, ["d1", "unknown-id"]) == {"departments": ["Legal"]}

    def test_query_text_is_never_auto_resolved(self) -> None:
        """The automatic query-text entity filter was removed; a stale cache
        entry keyed by query must not leak into a search."""
        state = {"_kg_query_entity_filters": {"legal docs": {"departments": ["Legal"]}}}
        assert resolve_entity_filter_groups(state, None) == {}


class TestStrictScope:
    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_strict_scope_reaches_retrieval_as_a_control_flag(self, mock_parse) -> None:
        """Without it an agent whose sources were all removed searched
        everything the user can reach, while the entity tools searched nothing."""
        retrieval = _empty_retrieval()
        state = _entity_search_state(retrieval)
        state["filters"] = {"apps": [], "kb": [], "strictScope": True}

        await execute_search(state, "roadmap")

        _, kwargs = retrieval.search_with_filters.call_args
        assert kwargs["filter_groups"]["strictScope"] is True

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_strict_scope_reaches_the_grep_layer(self, mock_parse) -> None:
        """Grep read an empty strict scope as unscoped and searched every app in the org."""
        retrieval = _empty_retrieval()
        state = _entity_search_state(retrieval)
        state["filters"] = {"apps": [], "kb": [], "strictScope": True}
        grep = AsyncMock(return_value=[])

        with patch("app.agents.actions.knowledge_graph.ops.search.run_pattern_match_with_llm_grep", grep):
            await execute_search(state, "roadmap")

        assert grep.await_args.kwargs["filters"]["strictScope"] is True

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_no_strict_scope_adds_no_flag(self, mock_parse) -> None:
        retrieval = _empty_retrieval()
        await execute_search(_entity_search_state(retrieval), "roadmap")
        _, kwargs = retrieval.search_with_filters.call_args
        assert "strictScope" not in kwargs["filter_groups"]


class TestGrepQuery:
    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_grep_is_written_from_the_agent_query_with_the_question_as_context(self, mock_parse) -> None:
        state = _entity_search_state(_empty_retrieval(), query="Which safeguard was added?", llm=MagicMock())
        grep = AsyncMock(return_value=[])

        with patch("app.agents.actions.knowledge_graph.ops.search.run_pattern_match_with_llm_grep", grep):
            await execute_search(state, "min cache TTL cold-start deploy")

        assert grep.await_args.kwargs["query"] == "min cache TTL cold-start deploy"
        assert grep.await_args.kwargs["user_query"] == "Which safeguard was added?"


class TestKeywordSearchBudget:
    """`keywordSearchBudget: "short"` on the chat request caps how long a
    search waits for grep after its semantic results; nothing else does."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("requested", "high_accuracy", "expected"), [
        ("short", None, 5.0),
        (None, None, None),
        ("full", None, None),
        ("short", "true", None),
    ], ids=["short", "absent-waits-as-before", "full", "high-accuracy-mode-keeps-full"])
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_the_request_sets_the_wait(
        self, mock_parse, monkeypatch, requested, high_accuracy, expected,
    ) -> None:
        if high_accuracy is None:
            monkeypatch.delenv("HIGH_ACCURACY_MODE", raising=False)
        else:
            monkeypatch.setenv("HIGH_ACCURACY_MODE", high_accuracy)
        state = _entity_search_state(_empty_retrieval(), keyword_search_budget=requested)
        grep = AsyncMock(return_value=[])
        waited = AsyncMock(return_value=[])

        search_mod = "app.agents.actions.knowledge_graph.ops.search"
        with patch(f"{search_mod}.run_pattern_match_with_llm_grep", grep), \
                patch(f"{search_mod}.await_pattern_match", waited):
            await execute_search(state, "roadmap")

        assert waited.await_args.kwargs["wait_budget"] == expected
        # What grep finds lands in the dict the wait keeps on a cut-off.
        assert waited.await_args.kwargs["found_so_far"] is grep.call_args.kwargs["found"]


class TestUnknownEntityIds:
    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_all_unknown_ids_fail_without_searching(self, mock_parse) -> None:
        """Ids from an earlier turn are not in this turn's cache; an unscoped
        search would be presented as the entity's results."""
        retrieval = _empty_retrieval()
        state = _entity_search_state(retrieval)

        result = await execute_search(state, "nda renewal", entity_ids=["dept-123", "dept-123"])

        parsed = json.loads(result)
        assert parsed["status"] == "error"
        assert "dept-123" in parsed["message"]
        retrieval.search_with_filters.assert_not_awaited()

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_partly_unknown_ids_search_and_name_the_dropped_ones(self, mock_parse) -> None:
        retrieval = _empty_retrieval()
        state = _entity_search_state(
            retrieval, _kg_entity_id_filter_key={"t1": ("topics", "Roadmap")},
        )

        result = await execute_search(state, "roadmap", entity_ids=["t1", "stale-9"])

        first_kwargs = retrieval.search_with_filters.call_args_list[0].kwargs
        assert first_kwargs["filter_groups"]["topics"] == ["Roadmap"]
        assert "stale-9" in json.loads(result)["message"]

    def test_record_ids_are_unresolved(self) -> None:
        state = {
            "_kg_entity_id_filter_key": {"t1": ("topics", "Roadmap")},
            "_kg_record_scoped_entities": {"rg1": "record_group"},
            "_kg_entity_index": {"rec-1": {"type": "record", "name": "Doc"}},
        }
        assert unresolved_entity_ids(state, ["t1", "rg1", "rec-1", "", "x"]) == ["rec-1", "x"]


class TestExecuteSearchEntityFilters:
    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_entity_ids_merged_into_search_with_filters(self, mock_parse) -> None:
        retrieval = _empty_retrieval()
        state = _entity_search_state(
            retrieval, _kg_entity_id_filter_key={"t1": ("topics", "Roadmap")},
        )
        await execute_search(state, "roadmap", entity_ids=["t1"])
        _, kwargs = retrieval.search_with_filters.call_args_list[0]
        assert kwargs["filter_groups"]["topics"] == ["Roadmap"]
        assert kwargs["filter_groups"]["apps"] == ["app-1"]

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_no_entity_ids_leaves_filter_groups_unchanged(self, mock_parse) -> None:
        retrieval = _empty_retrieval()
        state = _entity_search_state(
            retrieval, _kg_query_entity_filters={"test query": {"departments": ["d1"]}},
        )
        await execute_search(state, "test query")
        _, kwargs = retrieval.search_with_filters.call_args
        assert kwargs["filter_groups"] == {"apps": ["app-1"], "kb": []}
        assert retrieval.search_with_filters.call_count == 1

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_zero_results_retry_without_entity_filter_says_so(self, mock_parse) -> None:
        retrieval = AsyncMock()
        retrieval.search_with_filters.side_effect = [
            {"status_code": 200, "searchResults": [], "virtual_to_record_map": {}},
            {
                "status_code": 200,
                "searchResults": [{"virtual_record_id": "vr1", "block_index": 0}],
                "virtual_to_record_map": {"vr1": {"id": "r1"}},
            },
        ]
        state = _entity_search_state(
            retrieval, _kg_entity_id_filter_key={"t1": ("topics", "Context graph governance")},
        )
        with patch(
            "app.modules.retrieval.context.builder.get_flattened_results",
            new_callable=AsyncMock,
        ) as mock_flatten, patch(
            "app.modules.retrieval.context.builder.enrich_records_with_graph_context",
            new_callable=AsyncMock,
        ), patch(
            "app.modules.retrieval.context.renderer.build_message_content_array",
        ) as mock_build_content, patch(
            "app.agents.actions.knowledge_graph.ops.search.get_record_id_shortener_if_enabled",
            return_value=None,
        ), patch("app.agents.actions.knowledge_graph.ops.search.BlobStorage"), patch(
            "app.modules.agents.record_escalation.build_candidates",
        ) as mock_build_cands, patch(
            "app.agents.actions.knowledge_graph.ops.search.dedupe_append_final_results",
            side_effect=lambda old, new: old + new,
        ):
            mock_flatten.side_effect = _flatten_into(
                {"vr1": {"id": "r1"}}, [{"virtual_record_id": "vr1", "block_index": 0}],
            )
            mock_build_content.return_value = (
                [[{"type": "text", "text": "Fallback content"}]], MagicMock(),
            )
            plan = MagicMock()
            plan.has_candidates = False
            mock_build_cands.return_value = plan

            result = await execute_search(state, "context graph", entity_ids=["t1"])

        assert retrieval.search_with_filters.call_count == 2
        first_kwargs = retrieval.search_with_filters.call_args_list[0].kwargs
        second_kwargs = retrieval.search_with_filters.call_args_list[1].kwargs
        assert first_kwargs["filter_groups"].get("topics") == ["Context graph governance"]
        assert "topics" not in second_kwargs["filter_groups"]
        assert "Fallback content" in result
        assert "NOT limited to it" in result
        assert "record group/subcategory/person/organization scope still applies" not in result

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_zero_results_persist_after_fallback_reports_no_results(self, mock_parse) -> None:
        retrieval = _empty_retrieval()
        state = _entity_search_state(
            retrieval, _kg_entity_id_filter_key={"t1": ("topics", "Context graph governance")},
        )
        result = await execute_search(state, "context graph", entity_ids=["t1"])
        assert retrieval.search_with_filters.call_count == 2
        parsed = json.loads(result)
        assert parsed["status"] == "success"
        assert parsed["result_count"] == 0


    _INCOMPLETE = "1 of 2 parts of the search index could not be searched, so this search may have missed documents."
    _TOPIC = {"t1": ("topics", "Context graph governance")}
    _TWO_SOURCES = {"apps": ["private-kb-app", "wiki"], "kb": []}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("source_ids", "first_attempt", "said"),
        [
            (["private-kb-app", "wiki"], [_empty(), {"status_code": 503, "message": "Retrieval service unavailable"}],
             "1 of the sources you named could not be searched"),
            (None, [{**_empty(), "searchIncomplete": _INCOMPLETE}], _INCOMPLETE),
        ],
        ids=["a-source-answered-503", "part-of-the-index-was-not-searched"],
    )
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_an_empty_retry_keeps_the_first_searchs_incomplete_notice(
        self, mock_parse, source_ids, first_attempt, said,
    ) -> None:
        """The empty answer reported is the entity-filtered one, which did not search everything: a retry without the
        filter that found nothing and missed nothing does not turn it into "No results found"."""
        retrieval = AsyncMock()
        retrieval.search_with_filters.side_effect = [*first_attempt, *([_empty()] * len(first_attempt))]
        state = _entity_search_state(retrieval, filters=self._TWO_SOURCES, _kg_entity_id_filter_key=self._TOPIC)
        parsed = json.loads(await execute_search(state, "context graph", entity_ids=["t1"], source_ids=source_ids))
        assert retrieval.search_with_filters.call_count == 2 * len(first_attempt)
        assert parsed["status"] == "error" and said in parsed["message"]
        assert parsed["message"] != "No results found"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("source_ids", "first_attempt", "said"),
        [
            (["private-kb-app", "wiki"], [_empty(), {"status_code": 503, "message": "Retrieval service unavailable"}],
             "1 of the sources you named could not be searched"),
            (None, [{**_empty(), "searchIncomplete": _INCOMPLETE}], _INCOMPLETE.rstrip(".")),
        ],
        ids=["a-source-answered-503", "part-of-the-index-was-not-searched"],
    )
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_a_retry_with_results_does_not_say_nothing_matched_inside_an_incomplete_entity_search(
        self, mock_parse, source_ids, first_attempt, said,
    ) -> None:
        """A 503 from a source inside the entity filter is not "nothing matched there": the retry's results are shown
        with a note that the entity search was incomplete."""
        retrieval = AsyncMock()
        retry = [_found(), *([_empty()] * (len(first_attempt) - 1))]
        retrieval.search_with_filters.side_effect = [*first_attempt, *retry]
        state = _entity_search_state(
            retrieval, filters=self._TWO_SOURCES, _kg_entity_id_filter_key=self._TOPIC, final_results=[],
        )
        with contextlib.ExitStack() as stack:
            for patcher in _RENDER_PATCHES:
                stack.enter_context(patcher)
            result = await execute_search(state, "context graph", entity_ids=["t1"], source_ids=source_ids)

        assert "Enterprise pricing strategy 2026" in result and "NOT limited to it" in result
        assert "nothing matched inside" not in result
        assert "found nothing, but it was incomplete" in result and said in result

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_a_503_inside_the_entity_filter_is_reported_and_never_retried_without_it(self, mock_parse) -> None:
        retrieval = AsyncMock()
        retrieval.search_with_filters.return_value = {"status_code": 503, "message": "Retrieval service unavailable"}
        state = _entity_search_state(retrieval, _kg_entity_id_filter_key=self._TOPIC)
        parsed = json.loads(await execute_search(state, "context graph", entity_ids=["t1"]))
        assert retrieval.search_with_filters.call_count == 1
        assert parsed["status"] == "error" and parsed.get("status_code") == 503


# ---------------------------------------------------------------------------
# resolve_record_scoped_entities + execute_search record-scoped entities
# ---------------------------------------------------------------------------

class TestResolveRecordScopedEntities:
    def test_no_entity_ids_returns_empty(self) -> None:
        assert resolve_record_scoped_entities({}, None) == []

    def test_filters_to_known_ids_with_their_types(self) -> None:
        state = {"_kg_record_scoped_entities": {"rg1": "record_group", "s1": "subcategory"}}
        result = resolve_record_scoped_entities(state, ["rg1", "unknown-id", "s1"])
        assert result == [("rg1", "record_group"), ("s1", "subcategory")]

    def test_no_cache_drops_all_ids(self) -> None:
        assert resolve_record_scoped_entities({}, ["rg1"]) == []


class TestExecuteSearchRecordScopedEntities:
    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_scopes_via_virtual_record_ids_from_tool(self, mock_parse) -> None:
        retrieval = _empty_retrieval()
        state = _entity_search_state(
            retrieval, _kg_record_scoped_entities={"rg1": "record_group"},
        )
        with patch(
            "app.agents.actions.knowledge_graph.ops.search.resolve_entity_virtual_ids",
            new_callable=AsyncMock,
            return_value=EntitySearchScope(virtual_ids=["vr-rg-1"], truncated=False),
        ) as resolver:
            await execute_search(state, "roadmap", entity_ids=["rg1"])
        resolver.assert_awaited_once_with(state, [("rg1", "record_group")])
        _, kwargs = retrieval.search_with_filters.call_args_list[0]
        assert kwargs["virtual_record_ids_from_tool"] == ["vr-rg-1"]

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_zero_accessible_records_reports_no_results(self, mock_parse) -> None:
        retrieval = AsyncMock()
        state = _entity_search_state(
            retrieval, _kg_record_scoped_entities={"rg1": "record_group"},
        )
        with patch(
            "app.agents.actions.knowledge_graph.ops.search.resolve_entity_virtual_ids",
            new_callable=AsyncMock,
            return_value=EntitySearchScope(virtual_ids=[], truncated=False),
        ):
            result = await execute_search(state, "roadmap", entity_ids=["rg1"])
        parsed = json.loads(result)
        assert parsed["status"] == "success"
        assert parsed["result_count"] == 0
        assert parsed["message"] == "No accessible records found for the requested entities."
        retrieval.search_with_filters.assert_not_awaited()

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_empty_truncated_scope_is_reported_as_inconclusive(self, mock_parse) -> None:
        retrieval = AsyncMock()
        state = _entity_search_state(
            retrieval, _kg_record_scoped_entities={"rg1": "record_group"},
        )
        with patch(
            "app.agents.actions.knowledge_graph.ops.search.resolve_entity_virtual_ids",
            new_callable=AsyncMock,
            return_value=EntitySearchScope(virtual_ids=[], truncated=True),
        ):
            result = await execute_search(state, "roadmap", entity_ids=["rg1"])
        parsed = json.loads(result)
        assert parsed["message"] == ENTITY_SCOPE_INCOMPLETE_MESSAGE
        retrieval.search_with_filters.assert_not_awaited()

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_truncated_scope_with_no_hits_says_so(self, mock_parse) -> None:
        retrieval = _empty_retrieval()
        state = _entity_search_state(
            retrieval, _kg_record_scoped_entities={"rg1": "record_group"},
        )
        with patch(
            "app.agents.actions.knowledge_graph.ops.search.resolve_entity_virtual_ids",
            new_callable=AsyncMock,
            return_value=EntitySearchScope(virtual_ids=["vr-1"], truncated=True),
        ):
            result = await execute_search(state, "roadmap", entity_ids=["rg1"])
        message = json.loads(result)["message"]
        assert "only part of its accessible records were searched" in message
        assert "newest" not in message

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_retrieval_error_in_a_scoped_search_is_an_error(self, mock_parse) -> None:
        """A failed retrieval must not read as "the folder has nothing on this"."""
        retrieval = AsyncMock()
        retrieval.search_with_filters.return_value = {
            "searchResults": [], "status": "error", "status_code": 500,
            "message": "Unexpected server error during search.",
        }
        state = _entity_search_state(
            retrieval, _kg_record_scoped_entities={"rg1": "record_group"},
        )
        with patch(
            "app.agents.actions.knowledge_graph.ops.search.resolve_entity_virtual_ids",
            new_callable=AsyncMock,
            return_value=EntitySearchScope(virtual_ids=["vr-1"], truncated=False),
        ):
            result = await execute_search(state, "roadmap", entity_ids=["rg1"])
        assert json.loads(result)["status"] == "error"

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_scoping_failure_is_an_error_not_an_unscoped_search(self, mock_parse) -> None:
        retrieval = AsyncMock()
        state = _entity_search_state(
            retrieval, _kg_record_scoped_entities={"s1": "subcategory"},
        )
        with patch(
            "app.agents.actions.knowledge_graph.ops.search.resolve_entity_virtual_ids",
            new_callable=AsyncMock, side_effect=EntityAccessError("db down"),
        ):
            result = await execute_search(state, "roadmap", entity_ids=["s1"])
        assert json.loads(result)["status"] == "error"
        retrieval.search_with_filters.assert_not_awaited()

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_no_record_scoped_entity_ids_passes_none(self, mock_parse) -> None:
        """Without a record-scoped entity_id, virtual_record_ids_from_tool
        must stay None (no restriction) — not an empty list, which would
        wrongly restrict to nothing."""
        retrieval = _empty_retrieval()
        state = _entity_search_state(retrieval)
        await execute_search(state, "test query")
        _, kwargs = retrieval.search_with_filters.call_args
        assert kwargs["virtual_record_ids_from_tool"] is None


class TestQueryTextStaysOutOfLogs:
    """KG-19: a user's query is content; logs carry its length, not its text."""

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_search_logs_no_query_text(self, mock_parse) -> None:
        retrieval = AsyncMock()
        retrieval.search_with_filters.return_value = {
            "status_code": 200, "searchResults": [], "virtual_to_record_map": {},
        }
        log = MagicMock()
        state = {
            "logger": log, "retrieval_service": retrieval, "graph_provider": AsyncMock(),
            "config_service": MagicMock(), "org_id": "o1", "user_id": "u1",
            "filters": {"apps": ["app-1"], "kb": []},
        }
        await execute_search(state, "salary of jane doe")
        logged = " ".join(
            str(arg) for method in (log.info, log.debug, log.warning, log.error)
            for call in method.call_args_list for arg in call.args
        )
        assert "jane" not in logged


class TestRequestEntityFilter:
    """The user's entity filter scopes the knowledge-graph content search too."""

    def _state(self, retrieval) -> dict:
        return {
            "logger": MagicMock(),
            "retrieval_service": retrieval,
            "graph_provider": AsyncMock(),
            "config_service": MagicMock(),
            "org_id": "o1",
            "user_id": "u1",
            "filters": {"apps": ["app-1"], "kb": [], "entityFilters": {"amount": {"min": -800, "max": -700}}},
        }

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_the_request_entity_filter_reaches_retrieval(self, mock_parse) -> None:
        retrieval = AsyncMock()
        retrieval.search_with_filters.return_value = {"status_code": 200, "searchResults": [], "virtual_to_record_map": {}}
        await execute_search(self._state(retrieval), "refunds")
        groups = retrieval.search_with_filters.await_args.kwargs["filter_groups"]
        assert groups["entityFilters"] == {"amount": {"min": -800, "max": -700}}

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_a_refused_entity_filter_is_relayed_to_the_model(self, mock_parse) -> None:
        retrieval = AsyncMock()
        retrieval.search_with_filters.return_value = {"status_code": 422, "message": "Narrow it."}
        parsed = json.loads(await execute_search(self._state(retrieval), "refunds"))
        assert (parsed["status"], parsed["status_code"], parsed["message"]) == ("error", 422, "Narrow it.")

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_grep_does_not_widen_a_search_under_the_request_entity_filter(self, mock_parse) -> None:
        retrieval = AsyncMock()
        retrieval.search_with_filters.return_value = {"status_code": 200, "searchResults": [], "virtual_to_record_map": {}}
        grep = AsyncMock(return_value=[{"_key": "r9"}])
        with patch("app.agents.actions.knowledge_graph.ops.search.run_pattern_match_with_llm_grep", grep):
            await execute_search(self._state(retrieval), "refunds")
        grep.assert_not_called()


def _grep_that_covers(*, timed_out: set[str], sources: set[str]) -> AsyncMock:
    """A pattern match that ran over *sources* and reached none of *timed_out*."""
    async def _run(*, coverage: PatternMatchCoverage, **_kwargs: object) -> list[dict[str, Any]]:
        coverage.sources.update(sources)
        coverage.timed_out.update(timed_out)
        return []

    return AsyncMock(side_effect=_run)


class TestIncompleteExactTextSearch:
    """A keyword search cut short by its time limit used to return what it had
    with no word about the rest, so the model read "no keyword match" as "the
    text is not in the corpus"."""

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_a_result_with_semantic_hits_says_the_keyword_search_was_cut_short(self, mock_parse) -> None:
        retrieval = AsyncMock()
        retrieval.search_with_filters.side_effect = [_found()]
        search_mod = "app.agents.actions.knowledge_graph.ops.search"
        grep = _grep_that_covers(timed_out={"wiki"}, sources={"wiki", "tickets"})
        with patch(f"{search_mod}.run_pattern_match_with_llm_grep", grep), \
                _RENDER_PATCHES[0], _RENDER_PATCHES[1], _RENDER_PATCHES[2], _RENDER_PATCHES[3], \
                _RENDER_PATCHES[4], _RENDER_PATCHES[5], _RENDER_PATCHES[6], _RENDER_PATCHES[7], \
                _RENDER_PATCHES[8], _RENDER_PATCHES[9], _RENDER_PATCHES[10]:
            result = await execute_search(_state(retrieval), "p99 latency regression")

        assert result.startswith("Top 1 block")
        assert "Exact-text search incomplete: searched 1 of 2 sources in full" in result
        assert "not evidence that the text is absent" in result

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_an_empty_result_says_the_keyword_search_was_cut_short(self, mock_parse) -> None:
        retrieval = AsyncMock()
        retrieval.search_with_filters.side_effect = [_empty()]
        search_mod = "app.agents.actions.knowledge_graph.ops.search"
        grep = _grep_that_covers(timed_out={"wiki"}, sources={"wiki"})
        with patch(f"{search_mod}.run_pattern_match_with_llm_grep", grep):
            parsed = json.loads(await execute_search(_state(retrieval), "p99 latency regression"))

        assert parsed["result_count"] == 0
        assert parsed["message"].startswith("No results found")
        assert "Exact-text search incomplete: searched 0 of 1 sources in full" in parsed["message"]

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_a_complete_keyword_search_adds_no_note(self, mock_parse) -> None:
        retrieval = AsyncMock()
        retrieval.search_with_filters.side_effect = [_empty()]
        search_mod = "app.agents.actions.knowledge_graph.ops.search"
        grep = _grep_that_covers(timed_out=set(), sources={"wiki"})
        with patch(f"{search_mod}.run_pattern_match_with_llm_grep", grep):
            parsed = json.loads(await execute_search(_state(retrieval), "p99 latency regression"))

        assert parsed["message"] == "No results found"

    @pytest.mark.asyncio
    @patch("app.agents.actions.knowledge_graph.ops.time_range.parse_time_range", return_value=({}, None))
    async def test_records_the_merge_drops_are_said(self, mock_parse) -> None:
        retrieval = AsyncMock()
        retrieval.search_with_filters.side_effect = [_found()]
        search_mod = "app.agents.actions.knowledge_graph.ops.search"

        async def _merge(*, coverage: PatternMatchCoverage, **_kwargs: object) -> list:
            coverage.records_truncated = True
            return []

        with patch(f"{search_mod}.run_pattern_match_with_llm_grep", AsyncMock(return_value=[{"virtual_record_id": "vr9"}])), \
                patch(f"{search_mod}.merge_pattern_match_results", side_effect=_merge), \
                _RENDER_PATCHES[0], _RENDER_PATCHES[1], _RENDER_PATCHES[2], _RENDER_PATCHES[3], \
                _RENDER_PATCHES[4], _RENDER_PATCHES[5], _RENDER_PATCHES[6], _RENDER_PATCHES[7], \
                _RENDER_PATCHES[8], _RENDER_PATCHES[9], _RENDER_PATCHES[10]:
            result = await execute_search(_state(retrieval), "p99 latency regression")

        assert "more records matched than are listed" in result
