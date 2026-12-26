"""Tests for ``app.agents.actions.knowledge_graph.ops.fetch``."""
from __future__ import annotations

import os
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agents.actions.knowledge_graph.ops.fetch import (
    FETCH_RECORD_TOOL_NAME,
    execute_fetch_record,
    resolve_block_cap,
)
from app.modules.agents.privacy.sources_read import sources_read_of_state
from app.utils.chat_helpers import CitationRefMapper
from app.utils.render_budget import MAX_RENDER_CHARS


class TestResolveBlockCap:
    def test_default_when_env_unset(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PIPESHUB_FULL_RECORD_MAX_BLOCKS", None)
            assert resolve_block_cap(None) == 200

    def test_env_override(self) -> None:
        with patch.dict(os.environ, {"PIPESHUB_FULL_RECORD_MAX_BLOCKS": "50"}):
            assert resolve_block_cap(None) == 50

    def test_requested_max_lower_than_env(self) -> None:
        with patch.dict(os.environ, {"PIPESHUB_FULL_RECORD_MAX_BLOCKS": "100"}):
            assert resolve_block_cap(30) == 30

    def test_requested_max_higher_than_env(self) -> None:
        with patch.dict(os.environ, {"PIPESHUB_FULL_RECORD_MAX_BLOCKS": "50"}):
            assert resolve_block_cap(200) == 50

    def test_zero_env_uses_default(self) -> None:
        with patch.dict(os.environ, {"PIPESHUB_FULL_RECORD_MAX_BLOCKS": "0"}):
            assert resolve_block_cap(None) == 200

    def test_negative_env_uses_default(self) -> None:
        with patch.dict(os.environ, {"PIPESHUB_FULL_RECORD_MAX_BLOCKS": "-5"}):
            assert resolve_block_cap(None) == 200

    def test_invalid_env_uses_default(self) -> None:
        with patch.dict(os.environ, {"PIPESHUB_FULL_RECORD_MAX_BLOCKS": "abc"}):
            assert resolve_block_cap(None) == 200

    def test_whitespace_env_uses_default(self) -> None:
        with patch.dict(os.environ, {"PIPESHUB_FULL_RECORD_MAX_BLOCKS": "  "}):
            assert resolve_block_cap(None) == 200

    def test_requested_max_zero_ignored(self) -> None:
        with patch.dict(os.environ, {"PIPESHUB_FULL_RECORD_MAX_BLOCKS": "100"}):
            assert resolve_block_cap(0) == 100

    def test_requested_max_negative_ignored(self) -> None:
        with patch.dict(os.environ, {"PIPESHUB_FULL_RECORD_MAX_BLOCKS": "100"}):
            assert resolve_block_cap(-1) == 100


def _make_context(**overrides: Any) -> SimpleNamespace:  # noqa: ANN401
    defaults: dict[str, Any] = {
        "model_name": "gpt-4",
        "org_id": "org-1",
        "user_id": "user-1",
        "graph_provider": AsyncMock(),
        "full_records_fetched": set(),
        "tool_state": {},
        "is_multimodal_llm": False,
        # Sizes the render budget; `None` falls back to the platform default.
        "context_length": 128_000,
        # Ranks an over-budget record's blocks — see `record_block_selection`.
        "query": "",
        "retrieval_service": None,
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


class TestThePeopleScopeReachesTheFetchTool:
    @pytest.mark.asyncio
    async def test_the_tool_is_built_with_a_check_over_the_turns_state(self) -> None:
        fake_tool = MagicMock()
        fake_tool.coroutine = AsyncMock(return_value={"ok": False, "not_available_ids": []})
        ctx = _make_context(tool_state={"filters": {"people": [{"ids": ["u"]}]}})
        gate = AsyncMock(return_value={"rec-1"})

        with patch("app.utils.fetch_full_record.create_fetch_full_record_tool", return_value=fake_tool) as build, \
             patch("app.agents.actions.knowledge_graph.ops.fetch.ids_by_turn_filters", gate), \
             patch("app.utils.chat_helpers.get_record_id_shortener_if_enabled", return_value=None):
            await execute_fetch_record(
                context=ctx, virtual_records={}, citation_ref_mapper=MagicMock(), record_ids=["rec-1"],
            )
            admit = build.call_args.kwargs["admit_ids"]
            assert await admit({"rec-1", "rec-2"}) == {"rec-1"}

        gate.assert_awaited_with(ctx.tool_state, ctx.graph_provider, "org-1", {"rec-1", "rec-2"})


class TestExecuteFetchRecord:
    @pytest.mark.asyncio
    async def test_happy_path_single_record(self) -> None:
        fake_tool = MagicMock()
        fake_tool.coroutine = AsyncMock(return_value={
            "ok": True,
            "records": [{"id": "rec-1", "blocks": []}],
            "not_available_ids": [],
        })

        ref_mapper = MagicMock()
        content_item = [{"type": "text", "text": "Hello world"}]

        with patch.dict(os.environ, {}, clear=False), \
             patch(
                 "app.utils.fetch_full_record.create_fetch_full_record_tool",
                 return_value=fake_tool,
             ), \
             patch(
                 "app.utils.chat_helpers.record_to_message_content",
                 return_value=(content_item, ref_mapper),
             ), \
             patch(
                 "app.utils.chat_helpers.get_record_id_shortener_if_enabled",
                 return_value=None,
             ):
            os.environ.pop("PIPESHUB_FULL_RECORD_MAX_BLOCKS", None)
            ctx = _make_context()
            output, _ = await execute_fetch_record(
                context=ctx,
                virtual_records={"vr-1": {"id": "rec-1"}},
                citation_ref_mapper=ref_mapper,
                record_ids="rec-1",
            )

        assert output.success is True
        assert "Hello world" in output.data
        assert "rec-1" in ctx.full_records_fetched

    @pytest.mark.asyncio
    async def test_the_records_named_beside_a_read_one_are_among_what_was_read(self) -> None:
        record = {
            "id": "rec-1", "virtual_record_id": "vr-1", "record_name": "Orders", "context_metadata": "Record ID: rec-1",
            "block_containers": {"blocks": [{"index": 0, "type": "text", "data": "Body"}], "block_groups": []},
            "address_links": {"mentioned_in": [{"record_id": "rec-linked", "record_name": "Ticket 7"}]},
            "fk_parent_record_ids": [{"record_id": "rec-table", "parentTable": "customers"}],
        }
        ctx = _make_context()
        with patch(
            "app.utils.fetch_full_record.create_fetch_full_record_tool", return_value=_fake_tool_returning([record]),
        ):
            output, _ = await execute_fetch_record(
                context=ctx, virtual_records={}, citation_ref_mapper=CitationRefMapper(), record_ids=["rec-1"],
            )
        assert "Ticket 7" in output.data and "customers" in output.data
        assert sources_read_of_state(ctx.tool_state) == {
            "recordIds": ["rec-1", "rec-linked", "rec-table"], "complete": True,
        }

    @pytest.mark.asyncio
    async def test_string_record_id_converted_to_list(self) -> None:
        fake_tool = MagicMock()
        fake_tool.coroutine = AsyncMock(return_value={
            "ok": True,
            "records": [{"id": "rec-1"}],
            "not_available_ids": [],
        })
        ref_mapper = MagicMock()

        with patch(
            "app.utils.fetch_full_record.create_fetch_full_record_tool",
            return_value=fake_tool,
        ), patch(
            "app.utils.chat_helpers.record_to_message_content",
            return_value=([{"type": "text", "text": "x"}], ref_mapper),
        ), patch(
            "app.utils.chat_helpers.get_record_id_shortener_if_enabled",
            return_value=None,
        ):
            ctx = _make_context()
            output, _ = await execute_fetch_record(
                context=ctx,
                virtual_records={},
                citation_ref_mapper=ref_mapper,
                record_ids="single-id",
            )
        assert output.success is True
        call_kwargs = fake_tool.coroutine.call_args[1]
        assert call_kwargs["record_ids"] == ["single-id"]

    @pytest.mark.parametrize(("user_info", "caller"), [({"callerUserId": "caller-1"}, "caller-1"), (None, None)])
    @pytest.mark.asyncio
    async def test_h1_fr9_the_read_is_checked_for_a_service_account_agents_caller(self, user_info, caller) -> None:
        fake_tool = MagicMock()
        fake_tool.coroutine = AsyncMock(return_value={"ok": False, "error": "x", "not_available_ids": []})
        with patch(
            "app.utils.fetch_full_record.create_fetch_full_record_tool",
            return_value=fake_tool,
        ) as created, patch(
            "app.utils.chat_helpers.get_record_id_shortener_if_enabled",
            return_value=None,
        ):
            ctx = _make_context(user_info=user_info)
            _ = await execute_fetch_record(
                context=ctx, virtual_records={}, citation_ref_mapper=MagicMock(), record_ids="r1",
            )
        assert created.call_args.kwargs["caller_user_id"] == caller
        assert created.call_args.kwargs["user_id"] == "user-1"

    @pytest.mark.asyncio
    async def test_exception_returns_error(self) -> None:
        fake_tool = MagicMock()
        fake_tool.coroutine = AsyncMock(side_effect=RuntimeError("db down"))

        ref_mapper = MagicMock()

        with patch(
            "app.utils.fetch_full_record.create_fetch_full_record_tool",
            return_value=fake_tool,
        ), patch(
            "app.utils.chat_helpers.get_record_id_shortener_if_enabled",
            return_value=None,
        ):
            output, _ = await execute_fetch_record(
                context=_make_context(),
                virtual_records={},
                citation_ref_mapper=ref_mapper,
                record_ids=["rec-1"],
            )
        assert output.success is False
        assert "db down" in output.error

    @pytest.mark.asyncio
    async def test_not_available_ids_appended(self) -> None:
        fake_tool = MagicMock()
        fake_tool.coroutine = AsyncMock(return_value={
            "ok": True,
            "records": [{"id": "rec-1"}],
            "not_available_ids": ["rec-2"],
        })
        ref_mapper = MagicMock()

        with patch(
            "app.utils.fetch_full_record.create_fetch_full_record_tool",
            return_value=fake_tool,
        ), patch(
            "app.utils.chat_helpers.record_to_message_content",
            return_value=([{"type": "text", "text": "content"}], ref_mapper),
        ), patch(
            "app.utils.chat_helpers.get_record_id_shortener_if_enabled",
            return_value=None,
        ):
            output, _ = await execute_fetch_record(
                context=_make_context(),
                virtual_records={},
                citation_ref_mapper=ref_mapper,
                record_ids=["rec-1", "rec-2"],
            )
        assert output.success is True
        assert "not available" in output.data
        assert "rec-2" in output.data

    @pytest.mark.asyncio
    async def test_non_ok_result_returns_tool_output(self) -> None:
        fake_tool = MagicMock()
        fake_tool.coroutine = AsyncMock(return_value={
            "ok": False,
            "error": "record not found",
        })
        ref_mapper = MagicMock()

        with patch(
            "app.utils.fetch_full_record.create_fetch_full_record_tool",
            return_value=fake_tool,
        ), patch(
            "app.utils.chat_helpers.get_record_id_shortener_if_enabled",
            return_value=None,
        ), patch(
            "app.agents.agent_loop.tool_adapter._to_tool_output",
            return_value=SimpleNamespace(success=False, data=None, error="record not found"),
        ):
            output, _ = await execute_fetch_record(
                context=_make_context(),
                virtual_records={},
                citation_ref_mapper=ref_mapper,
                record_ids=["rec-1"],
            )
        assert output.success is False
        assert output.error == "record not found"

    @pytest.mark.asyncio
    async def test_record_id_shortener_resolves_and_shortens(self) -> None:
        fake_tool = MagicMock()
        fake_tool.coroutine = AsyncMock(return_value={
            "ok": True,
            "records": [{"id": "full-rec-id"}],
            "not_available_ids": [],
        })
        ref_mapper = MagicMock()
        shortener = MagicMock()
        shortener.resolve = MagicMock(side_effect=lambda x: "full-rec-id" if x == "R1" else x)
        shortener.shorten_record_ids_in_text = MagicMock(side_effect=lambda t: t.replace("full-rec-id", "R1"))

        with patch(
            "app.utils.fetch_full_record.create_fetch_full_record_tool",
            return_value=fake_tool,
        ), patch(
            "app.utils.chat_helpers.record_to_message_content",
            return_value=([{"type": "text", "text": "Record ID: full-rec-id"}], ref_mapper),
        ), patch(
            "app.utils.chat_helpers.get_record_id_shortener_if_enabled",
            return_value=shortener,
        ):
            ctx = _make_context()
            output, _ = await execute_fetch_record(
                context=ctx,
                virtual_records={},
                citation_ref_mapper=ref_mapper,
                record_ids=["R1"],
            )
        shortener.resolve.assert_called_once_with("R1")
        assert output.success is True
        assert "R1" in output.data

    @pytest.mark.asyncio
    async def test_not_available_ids_shortened(self) -> None:
        fake_tool = MagicMock()
        fake_tool.coroutine = AsyncMock(return_value={
            "ok": True,
            "records": [{"id": "rec-1"}],
            "not_available_ids": ["rec-2"],
        })
        ref_mapper = MagicMock()
        shortener = MagicMock()
        shortener.resolve = MagicMock(side_effect=lambda x: x)
        shortener.shorten_record_ids_in_text = MagicMock(side_effect=lambda t: t)
        shortener.shorten_if_known = MagicMock(return_value="R2")

        with patch(
            "app.utils.fetch_full_record.create_fetch_full_record_tool",
            return_value=fake_tool,
        ), patch(
            "app.utils.chat_helpers.record_to_message_content",
            return_value=([{"type": "text", "text": "content"}], ref_mapper),
        ), patch(
            "app.utils.chat_helpers.get_record_id_shortener_if_enabled",
            return_value=shortener,
        ):
            output, _ = await execute_fetch_record(
                context=_make_context(),
                virtual_records={},
                citation_ref_mapper=ref_mapper,
                record_ids=["rec-1", "rec-2"],
            )
        shortener.shorten_if_known.assert_called_once_with("rec-2")
        assert "'R2'" in output.data


class TestFetchRecordToolName:
    def test_constant_value(self) -> None:
        assert FETCH_RECORD_TOOL_NAME == "knowledgegraph__fetch_record"


_MIN_PNG_DATA_URI = (
    "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
    "+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def _image_record() -> dict[str, Any]:
    from app.models.blocks import BlockType

    return {
        "id": "rec-1",
        "virtual_record_id": "vr-1",
        "frontend_url": "https://a.com",
        "context_metadata": "ctx",
        "block_containers": {
            "blocks": [
                {
                    "index": 0,
                    "type": BlockType.IMAGE.value,
                    "parent_index": None,
                    "data": {"uri": _MIN_PNG_DATA_URI},
                },
            ],
            "block_groups": [],
        },
    }


def _fake_tool_returning(records: list[dict[str, Any]]) -> MagicMock:
    tool = MagicMock()
    tool.coroutine = AsyncMock(
        return_value={"ok": True, "records": records, "not_available_ids": []}
    )
    return tool


class TestExecuteFetchRecordImageDelivery:
    """Regression: `record_to_message_content` was called without
    `is_multimodal_llm`, so a record whose only block is an IMAGE rendered to
    an empty string and the image never reached the model."""

    @pytest.mark.asyncio
    async def test_multimodal_returns_multipart_with_image_part(self) -> None:
        from app.agent_loop_lib.core.messages import ImagePart, TextPart
        from app.utils.chat_helpers import CitationRefMapper

        ctx = _make_context(is_multimodal_llm=True)
        with patch(
            "app.utils.fetch_full_record.create_fetch_full_record_tool",
            return_value=_fake_tool_returning([_image_record()]),
        ):
            output, _ = await execute_fetch_record(
                context=ctx,
                virtual_records={"vr-1": _image_record()},
                citation_ref_mapper=CitationRefMapper(),
                record_ids=["rec-1"],
            )

        assert output.success is True
        assert isinstance(output.data, list)
        images = [p for p in output.data if isinstance(p, ImagePart)]
        assert len(images) == 1
        from app.agent_loop_lib.core.messages import image_data_url

        assert images[0].source.type == "base64"
        assert image_data_url(images[0].source) == _MIN_PNG_DATA_URI
        assert any(isinstance(p, TextPart) for p in output.data)
        # Native multipart support is the default, so no fallback stash.
        assert "pending_tool_images" not in ctx.tool_state

    @pytest.mark.asyncio
    async def test_non_multimodal_returns_plain_text(self) -> None:
        from app.utils.chat_helpers import CitationRefMapper

        ctx = _make_context(is_multimodal_llm=False)
        with patch(
            "app.utils.fetch_full_record.create_fetch_full_record_tool",
            return_value=_fake_tool_returning([_image_record()]),
        ):
            output, _ = await execute_fetch_record(
                context=ctx,
                virtual_records={"vr-1": _image_record()},
                citation_ref_mapper=CitationRefMapper(),
                record_ids=["rec-1"],
            )

        assert isinstance(output.data, str)

    @pytest.mark.asyncio
    async def test_shared_image_budget_is_debited(self) -> None:
        """The fetch must draw on the same conversation-wide budget as
        retrieval/attachments, not a private one."""
        from app.utils.chat_helpers import CitationRefMapper, ImageBudget

        budget = ImageBudget(max_images=1)
        ctx = _make_context(is_multimodal_llm=True)
        ctx.tool_state["image_budget"] = budget
        with patch(
            "app.utils.fetch_full_record.create_fetch_full_record_tool",
            return_value=_fake_tool_returning([_image_record()]),
        ):
            await execute_fetch_record(
                context=ctx,
                virtual_records={"vr-1": _image_record()},
                citation_ref_mapper=CitationRefMapper(),
                record_ids=["rec-1"],
            )

        assert budget.used == 1


class TestWholeDocumentRequests:
    """A summary, an overview, "does it mention X anywhere" — the answer is a
    property of the whole document, and the parts relevance would drop are the
    ones whose absence changes it. The router already classifies the request."""

    @staticmethod
    def _record(blocks: int = 400) -> dict:
        return {
            "id": "rec-1",
            "virtual_record_id": "vr-1",
            "frontend_url": "",
            "context_metadata": "Record ID: rec-1",
            "block_containers": {
                "blocks": [
                    {"index": i, "type": "text", "parent_index": None,
                     "parent_block_index": None, "data": f"section {i} " + "x" * 400}
                    for i in range(blocks)
                ],
                "block_groups": [],
            },
        }

    @staticmethod
    def _retrieval() -> MagicMock:
        service = MagicMock()
        service.search_with_filters = AsyncMock(return_value={"searchResults": [
            {"metadata": {"virtualRecordId": "vr-1", "blockIndex": 200}},
        ]})
        return service

    async def _run(self, *, needs_whole_document: bool) -> tuple[str, MagicMock]:
        retrieval = self._retrieval()
        context = _make_context(
            context_length=128_000,
            query="explain this report",
            retrieval_service=retrieval,
            needs_whole_document=needs_whole_document,
            tool_state={"needs_whole_document": needs_whole_document},
        )
        structured = MagicMock()
        structured.coroutine = AsyncMock(return_value={
            "ok": True, "records": [self._record()], "not_available_ids": [],
        })
        with patch(
            "app.utils.fetch_full_record.create_fetch_full_record_tool",
            return_value=structured,
        ):
            output, _ = await execute_fetch_record(
                context=context, virtual_records={}, citation_ref_mapper=None,
                record_ids=["rec-1"], reason="the full document is needed to summarize it",
            )
        return output.data, retrieval

    @pytest.mark.asyncio
    async def test_a_summary_request_reads_in_order_without_ranking(self) -> None:
        text, retrieval = await self._run(needs_whole_document=True)

        retrieval.search_with_filters.assert_not_awaited()
        assert "section 0 " in text
        assert "section 1 " in text, "contiguous, not a relevance sample"

    @pytest.mark.asyncio
    async def test_a_targeted_request_still_ranks(self) -> None:
        _text, retrieval = await self._run(needs_whole_document=False)

        retrieval.search_with_filters.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_either_way_the_allowance_is_filled(self) -> None:
        """The complaint that started this: far fewer blocks than the window
        could hold."""
        whole, _ = await self._run(needs_whole_document=True)
        targeted, _ = await self._run(needs_whole_document=False)

        for text in (whole, targeted):
            assert len(text) > 0.8 * MAX_RENDER_CHARS, "the allowance was left unused"


class TestFetchTraceForTheOptInFrame:
    """With the opt-in trace on, a fetch records which blocks the model read."""

    @staticmethod
    def _text_record() -> dict[str, Any]:
        return {
            "id": "rec-1",
            "virtual_record_id": "vr-1",
            "record_name": "notes.txt",
            "block_containers": {
                "blocks": [
                    {"index": i, "type": "text", "parent_index": None, "data": f"line {i}"}
                    for i in range(3)
                ],
                "block_groups": [],
            },
        }

    async def _fetch(self, **overrides: Any) -> SimpleNamespace:  # noqa: ANN401
        from app.utils.chat_helpers import CitationRefMapper

        ctx = _make_context(**overrides)
        with patch(
            "app.utils.fetch_full_record.create_fetch_full_record_tool",
            return_value=_fake_tool_returning([self._text_record()]),
        ):
            await execute_fetch_record(
                context=ctx,
                virtual_records={"vr-1": self._text_record()},
                citation_ref_mapper=CitationRefMapper(),
                record_ids=["rec-1"],
            )
        return ctx

    @pytest.mark.asyncio
    async def test_the_outcome_names_the_blocks_read(self) -> None:
        ctx = await self._fetch(include_retrieval_context=True)

        [outcome] = ctx.tool_state["fetch_render_outcomes"]["rec-1"]
        assert outcome["shownBlocks"] == [0, 1, 2]
        assert outcome["complete"] is True
        assert outcome["tableTruncation"] is None

    @pytest.mark.asyncio
    async def test_nothing_is_recorded_unless_the_trace_was_asked_for(self) -> None:
        ctx = await self._fetch()

        assert "fetch_render_outcomes" not in ctx.tool_state


def _text_record(rid: str, title: str) -> dict[str, Any]:
    return {
        "id": rid,
        "virtual_record_id": f"vr-{rid}",
        "record_name": title,
        "frontend_url": "https://app.example",
        "block_containers": {
            "blocks": [{"index": 0, "type": "text", "parent_index": None, "data": f"{title} body"}],
            "block_groups": [],
        },
    }


class TestAReadJoinsTheShownRecords:
    """`tool_records` holds the records the run showed the model; a read shows a record's own text, as a search does."""

    @pytest.mark.asyncio
    async def test_a_read_record_is_held_as_a_content_row_beside_the_listing_row(self) -> None:
        from app.utils.chat_helpers import CitationRefMapper
        from app.utils.citations import LISTED_FACTS_KEY

        listing_row = {"id": "rec-1", "virtual_record_id": "vr-rec-1", "record_name": "Plan", LISTED_FACTS_KEY: "listed"}
        record = _text_record("rec-1", "Plan")
        ctx = _make_context(tool_state={"tool_records": [listing_row]})
        with patch(
            "app.utils.fetch_full_record.create_fetch_full_record_tool",
            return_value=_fake_tool_returning([record]),
        ):
            output, _ = await execute_fetch_record(
                context=ctx, virtual_records={"vr-rec-1": record},
                citation_ref_mapper=CitationRefMapper(), record_ids=["rec-1"],
            )

        assert output.success is True
        assert ctx.tool_state["tool_records"] == [listing_row, record]

    @pytest.mark.asyncio
    async def test_a_read_that_found_nothing_adds_no_row(self) -> None:
        from app.utils.chat_helpers import CitationRefMapper

        tool = MagicMock()
        tool.coroutine = AsyncMock(return_value={"ok": False, "not_available_ids": ["rec-1"], "error": "x"})
        ctx = _make_context(tool_state={"tool_records": []})
        with patch("app.utils.fetch_full_record.create_fetch_full_record_tool", return_value=tool):
            await execute_fetch_record(
                context=ctx, virtual_records={}, citation_ref_mapper=CitationRefMapper(), record_ids=["rec-1"],
            )

        assert ctx.tool_state["tool_records"] == []

    def test_a_record_left_unread_or_cut_away_whole_is_not_shown(self) -> None:
        from app.agents.actions.knowledge_graph.ops.fetch import records_shown

        a, b, c, d = (_text_record(r, r) for r in ("a", "b", "c", "d"))
        assert records_shown([a, b, c, d], unread={"b"}, kept_text={"c": "", "d": "part of d"}) == [a, d]

    @pytest.mark.asyncio
    async def test_a_run_that_only_read_a_record_has_a_grounding_hit_for_it(self) -> None:
        from app.harness.grounding import hits_from_state
        from app.utils.chat_helpers import CitationRefMapper

        record = _text_record("rec-1", "Quarterly Plan")
        ctx = _make_context(tool_state={"tool_records": []})
        with patch(
            "app.utils.fetch_full_record.create_fetch_full_record_tool",
            return_value=_fake_tool_returning([record]),
        ):
            await execute_fetch_record(
                context=ctx, virtual_records={"vr-rec-1": record},
                citation_ref_mapper=CitationRefMapper(), record_ids=["rec-1"],
            )

        hits = hits_from_state(ctx.tool_state)
        assert [(h.name, h.record_id) for h in hits] == [("Quarterly Plan", "rec-1")]

    @pytest.mark.asyncio
    async def test_a_record_whose_text_the_cut_took_but_whose_image_was_returned_is_shown(self) -> None:
        from app.utils.chat_helpers import CitationRefMapper

        record = _image_record() | {"record_name": "Floor plan"}
        ctx = _make_context(is_multimodal_llm=True, tool_state={"tool_records": []})
        with (
            patch(
                "app.utils.fetch_full_record.create_fetch_full_record_tool",
                return_value=_fake_tool_returning([record]),
            ),
            patch("app.agents.agent_loop.private_turn.fetch_tokens_left", return_value=10_000),
            patch("app.agents.agent_loop.private_turn.fetch_text_within", side_effect=lambda text, *_: ""),
            patch("app.agents.agent_loop.private_turn.note_fetch_spent"),
        ):
            output, _ = await execute_fetch_record(
                context=ctx, virtual_records={"vr-1": record},
                citation_ref_mapper=CitationRefMapper(), record_ids=["rec-1"],
            )

        from app.agent_loop_lib.core.messages import ImagePart

        assert any(isinstance(part, ImagePart) for part in output.data), "the image still reached the model"
        assert [r.get("id") for r in ctx.tool_state["tool_records"]] == ["rec-1"]
