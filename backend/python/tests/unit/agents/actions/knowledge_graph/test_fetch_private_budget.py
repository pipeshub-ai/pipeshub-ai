"""`knowledgegraph__fetch_record` in a Private mode: the most relevant parts of a record within the turn's fetch
reserve (its own, apart from the prefetched evidence), what was cut said in one fixed line, through the same access
path as today."""

from __future__ import annotations

import re
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agents.actions.knowledge_graph.ops.fetch import execute_fetch_record
from app.agents.agent_loop.private_turn import (
    FETCH_SPENT_STATE_KEY,
    PROFILE_STATE_KEY,
    SHOWN_STATE_KEY,
)
from app.agents.chat_modes.evidence import ShownPassage
from app.agents.chat_modes.private_mode import CLOUD_PROFILE, ChatProfile
from app.ai_mode.budget import STARTING_BUDGETS
from app.ai_mode.tokens import estimate_tokens
from app.modules.agents.privacy.ledger import bind_ledger
from app.utils.chat_helpers import build_block_web_url
from app.utils.fetch_full_record import NO_OWN_CONTENT, NOT_INDEXED_YET
from app.utils.not_indexed import FIELDS_ONLY
from tests.support.hit_choice import Notes
from tests.support.knowledge_fetch import fetch as _fetch
from tests.support.knowledge_fetch import fetch_context as _context
from tests.support.knowledge_fetch import hits as _hits
from tests.support.knowledge_fetch import private_context as _private_context
from tests.support.knowledge_fetch import shown as _shown
from tests.support.knowledge_fetch import text_record as _text_record

CPU = STARTING_BUDGETS["cpu"]
_SHOWING = re.compile(r"\[showing (\d+) of (\d+) sections\]")


def _with_headings(record: dict[str, Any], *indices: int) -> dict[str, Any]:
    for block in record["block_containers"]["blocks"]:
        if block["index"] in indices:
            # As parsers store a heading: a text block written as a markdown heading.
            block["data"] = f"## Section {block['index']}"
    return record


class TestWithinTheTurnsBudget:
    async def test_a_large_record_is_cut_to_the_fetch_size(self) -> None:
        context = _private_context(retrieval_service=_hits("b", [350, 360, 370]))
        text = await _fetch(context, [_text_record("b", 400, 400)])
        assert estimate_tokens(text) <= CPU.fetch_tokens
        assert {350, 360, 370} & _shown(text, "b")

    async def test_a_prefetch_that_filled_the_evidence_budget_leaves_the_fetch_its_own_reserve(self) -> None:
        context = _private_context(retrieval_service=_hits("b", [350, 360, 370]))
        context.tool_state[SHOWN_STATE_KEY] = [ShownPassage("ref1", "Doc", "x", CPU.evidence_tokens)]
        text = await _fetch(context, [_text_record("b", 400, 400)])
        assert "No room is left in this turn" not in text
        assert CPU.fetch_tokens * 0.6 <= estimate_tokens(text) <= CPU.fetch_tokens
        assert {350, 360, 370} & _shown(text, "b")

    async def test_with_the_reserve_spent_nothing_of_the_record_is_sent(self) -> None:
        context = _private_context(retrieval_service=_hits("b", [350]))
        context.tool_state[FETCH_SPENT_STATE_KEY] = CPU.fetch_tokens
        text = await _fetch(context, [_text_record("b", 400, 400)])
        assert _shown(text, "b") == set()
        assert "No room is left in this turn" in text

    async def test_each_fetch_counts_against_the_next(self) -> None:
        context = _private_context(retrieval_service=_hits("b", [350]))
        await _fetch(context, [_text_record("b", 400, 400)])
        spent = context.tool_state[FETCH_SPENT_STATE_KEY]
        assert 0 < spent <= CPU.fetch_tokens
        context.tool_state[FETCH_SPENT_STATE_KEY] = CPU.fetch_tokens - 50
        assert "No room is left in this turn" in await _fetch(context, [_text_record("c", 400, 400)])


    async def test_two_fetches_in_one_response_share_the_reserve(self) -> None:
        """The agent runs a response's tool calls together: both reads await their records before charging, and
        together they must still fit the turn's fetch reserve."""
        import asyncio

        from app.agents.actions.knowledge_graph.ops.fetch import execute_fetch_record

        context = _private_context(retrieval_service=_hits("b", [350]))
        by_id = {r["id"]: r for r in (_text_record("b", 400, 400), _text_record("c", 400, 400))}
        texts: list[str] = []

        async def slow(*, record_ids: list[str], **_: object) -> dict[str, Any]:
            await asyncio.sleep(0)  # the other fetch runs here
            return {"ok": True, "records": [by_id[i] for i in record_ids], "not_available_ids": []}

        async def read(record_id: str) -> None:
            output, _ = await execute_fetch_record(
                context=context, virtual_records={}, citation_ref_mapper=None, record_ids=[record_id], reason="read it",
            )
            texts.append(str(output.data))

        structured = MagicMock()
        structured.coroutine = slow
        # One patch around both reads: a patch per task, exited in another order than entered, leaves a mock behind.
        with patch("app.utils.fetch_full_record.create_fetch_full_record_tool", return_value=structured):
            await asyncio.gather(*(read(record_id) for record_id in by_id))
        assert context.tool_state[FETCH_SPENT_STATE_KEY] <= CPU.fetch_tokens
        assert sum(estimate_tokens(text) for text in texts) <= CPU.fetch_tokens

    async def test_denser_text_than_the_sample_still_fits_the_reserve_in_tokens(self) -> None:
        # Sized from its first blocks (plain ASCII), the read reaches CJK blocks that cost far more tokens a character.
        record = _text_record("b", 260, 300)
        for block in record["block_containers"]["blocks"][200:]:
            block["data"] = f"b para {block['index']} " + "潮汐表由港务长保存每月更新一次" * 20
        context = _private_context(retrieval_service=_hits("b", [210, 220, 230, 240]))
        text = await _fetch(context, [record])
        assert estimate_tokens(text) <= CPU.fetch_tokens
        assert _shown(text, "b")


    async def test_a_read_the_token_cut_shortened_is_not_recorded_as_read_to_its_end(self) -> None:
        from app.agents.agent_loop import private_turn

        real = private_turn.fetch_text_within
        context = _private_context()
        await _fetch(context, [_text_record("s", 3, 40)])
        assert "rec-s" in context.full_records_fetched, "read whole when nothing is cut"

        # The render reached the record's end by characters; the token cut then takes its tail.
        context = _private_context()
        with patch.object(private_turn, "fetch_text_within", lambda text, tokens, tail="": real(text, 60, tail)):
            text = await _fetch(context, [_text_record("s", 3, 40)])
        assert "cut to fit" in text
        assert "rec-s" not in context.full_records_fetched
        assert "rec-s" not in context.tool_state.get("full_records_fetched", set())

    async def test_many_unavailable_records_keep_the_result_within_the_reserve(self) -> None:
        from app.agents.actions.knowledge_graph.ops.fetch import execute_fetch_record

        context = _private_context()
        missing = [f"{i:08d}-aaaa-bbbb-cccc-{i:012d}" for i in range(200)]
        structured = MagicMock()
        structured.coroutine = AsyncMock(return_value={
            "ok": True, "records": [_text_record("s", 3, 40)], "not_available_ids": missing,
        })
        with patch("app.utils.fetch_full_record.create_fetch_full_record_tool", return_value=structured):
            output, _ = await execute_fetch_record(
                context=context, virtual_records={}, citation_ref_mapper=None,
                record_ids=["rec-s", *missing], reason="read it",
            )
        text = str(output.data)
        assert estimate_tokens(text) <= CPU.fetch_tokens
        assert "200 of the records asked for are not available" in text and _shown(text, "s")

    @pytest.mark.parametrize(("count", "described"), [(1, True), (200, False)])
    async def test_a_record_being_indexed_is_named_only_when_the_note_describes_it(self, count: int, described: bool) -> None:
        from app.agents.actions.knowledge_graph.ops.fetch import execute_fetch_record

        context = _private_context()
        pending = {
            f"rec-p{i}": {
                "status": "QUEUED", "name": f"Plan {i}",
                "context": f"Record ID: rec-p{i}\nName: Plan {i}\nLocation: Handbook (Record Group ID: g-{i})",
            }
            for i in range(count)
        }
        structured = MagicMock()
        structured.coroutine = AsyncMock(return_value={
            "ok": True, "records": [_text_record("s", 3, 40)], "not_available_ids": list(pending),
            "unavailable_reasons": dict.fromkeys(pending, NOT_INDEXED_YET), "not_indexed_records": pending,
        })
        notes = Notes()
        with patch("app.utils.fetch_full_record.create_fetch_full_record_tool", return_value=structured), bind_ledger(notes):
            output, _ = await execute_fetch_record(
                context=context, virtual_records={}, citation_ref_mapper=None,
                record_ids=["rec-s", *pending], reason="read it",
            )
        assert ("Name: Plan 0" in str(output.data)) is described
        assert ("rec-p0" in context.tool_state["known_record_ids"]) is described
        assert ("rec-p0" in notes.records, "g-0" in notes.records | notes.nodes) == (described, described)

    async def test_a_whole_read_the_token_cut_shortened_reports_only_the_blocks_kept(self) -> None:
        from app.agents.agent_loop import private_turn
        from app.agents.agent_loop.private_turn import PARTIAL_READ_STATE_KEY

        real = private_turn.fetch_text_within
        context = _private_context()
        context.include_retrieval_context = True
        with patch.object(private_turn, "fetch_text_within", lambda text, tokens, tail="": real(text, 200, "")):
            await _fetch(context, [_text_record("s", 30, 40)], whole_record=True)
        [entry] = context.tool_state["fetch_render_outcomes"]["rec-s"]
        assert 0 < len(entry["shownBlocks"]) < 30 and entry["complete"] is False
        assert context.tool_state.get(PARTIAL_READ_STATE_KEY) is True

class TestWhatComesFirst:
    async def test_passages_shown_this_turn_and_query_hits_then_neighbours_then_headings(self) -> None:
        record = _with_headings(_text_record("b", 400, 60), 0, 200, 399)
        context = _private_context(retrieval_service=_hits("b", [350]))
        # The record's block 100 was in this turn's evidence.
        context.tool_state["final_results"] = [{
            "virtual_record_id": "vr-b", "block_web_url": build_block_web_url("https://app.test", "rec-b", 100),
            "metadata": {"recordId": "rec-b"},
        }]
        text = await _fetch(context, [record])
        shown = _shown(text, "b")
        assert {100, 350} <= shown and {99, 101, 349, 351} <= shown
        assert not shown & set(range(1, 60)), "no opening slice in place of what matched"
        assert "Section 200" in text or "Section 0" in text

    async def test_every_block_of_a_shown_passage_comes_before_new_hits(self) -> None:
        from app.agents.agent_loop.private_turn import SHOWN_STATE_KEY
        from app.agents.chat_modes.evidence import ShownPassage

        record = _text_record("b", 400, 60)
        context = _private_context(retrieval_service=_hits("b", list(range(300, 400, 4))))
        url = lambda i: build_block_web_url("https://app.test", "rec-b", i)  # noqa: E731
        # The evidence showed one passage of three blocks, stored under its first block.
        context.tool_state["final_results"] = [
            {"virtual_record_id": "vr-b", "block_web_url": url(100), "metadata": {"recordId": "rec-b"}},
        ]
        context.tool_state[SHOWN_STATE_KEY] = [ShownPassage(
            "ref1", "Doc b", "…", 30, blocks=((url(100), "a"), (url(150), "b"), (url(200), "c")),
        )]
        shown = _shown(await _fetch(context, [record]), "b")
        assert {100, 150, 200} <= shown
        assert not shown >= set(range(300, 400, 4)), "the hits fill what is left: the shown blocks took their place"

    async def test_the_cut_is_said_in_one_fixed_line(self) -> None:
        context = _private_context(retrieval_service=_hits("b", [350]))
        text = await _fetch(context, [_text_record("b", 400, 400)])
        [(shown, total)] = _SHOWING.findall(text)
        assert int(total) == 400 and int(shown) == len(_shown(text, "b"))

    async def test_a_record_read_whole_says_nothing_was_cut(self) -> None:
        context = _private_context()
        text = await _fetch(context, [_text_record("s", 3, 40)])
        assert _shown(text, "s") == {0, 1, 2}
        assert not _SHOWING.search(text)


class TestAccessAndCloud:
    async def test_the_record_goes_through_the_same_access_check(self) -> None:
        context = _private_context()
        structured = MagicMock()
        structured.coroutine = AsyncMock(return_value={
            "ok": False, "not_available_ids": ["rec-hr"], "unavailable_reasons": {},
        })
        with patch("app.utils.fetch_full_record.create_fetch_full_record_tool", return_value=structured) as made:
            from app.agents.actions.knowledge_graph.ops.fetch import (
                execute_fetch_record,
            )

            output, _ = await execute_fetch_record(
                context=context, virtual_records={}, citation_ref_mapper=None, record_ids=["rec-hr"], reason="r",
            )
        assert made.call_args.kwargs["user_id"] == "user-1"
        structured.coroutine.assert_awaited_once_with(record_ids=["rec-hr"], reason="r")
        assert "Salary" not in str(output.data or output.error)

    @pytest.mark.parametrize("profile", [None, CLOUD_PROFILE])
    async def test_cloud_reads_as_today(self, profile: ChatProfile | None) -> None:
        today = await _fetch(_context(retrieval_service=_hits("b", [350])), [_text_record("b", 400, 400)])
        context = _context(retrieval_service=_hits("b", [350]))
        if profile is not None:
            context.tool_state[PROFILE_STATE_KEY] = profile
        assert await _fetch(context, [_text_record("b", 400, 400)]) == today
        assert not _SHOWING.search(today)


class TestRecordsReadAsTheirFields:
    """A release, iteration or folder has no text: its fields are the read, and count against the same reserve."""

    @staticmethod
    def _result(count: int, words: int = 60) -> dict[str, Any]:
        ids = [f"00000000-0000-4000-8000-{n:012d}" for n in range(count)]
        return {
            "ok": False, "records": [], "error": "none", "not_available_ids": ids,
            "unavailable_reasons": dict.fromkeys(ids, NO_OWN_CONTENT),
            "not_indexed_records": {
                rid: {"status": FIELDS_ONLY, "name": f"M{n}", "context": f"Record ID: {rid}\nName: M{n}\n" + "goal " * words}
                for n, rid in enumerate(ids)
            },
        }

    async def _read(self, context: Any, result: dict[str, Any]) -> str:  # noqa: ANN401
        structured = MagicMock()
        structured.coroutine = AsyncMock(return_value=result)
        with patch("app.utils.fetch_full_record.create_fetch_full_record_tool", return_value=structured):
            output, _ = await execute_fetch_record(
                context=context, virtual_records={}, citation_ref_mapper=None, record_ids=result["not_available_ids"],
            )
        assert output.success is True
        return str(output.data)

    async def test_what_does_not_fit_is_named_as_not_read(self) -> None:
        context = _private_context()
        result = self._result(12)

        text = await self._read(context, result)

        read = [rid for rid in result["not_available_ids"] if f"Record ID: {rid}" in text]
        assert 1 <= len(read) < 12
        assert estimate_tokens(text) <= CPU.fetch_tokens
        assert text.count("all it holds") == len(read)
        assert all(rid in text for rid in result["not_available_ids"])
        assert "did not fit in this read" in text and "not available" not in text
        assert context.tool_state[FETCH_SPENT_STATE_KEY] >= estimate_tokens(text) * 0.9

    async def test_one_too_large_is_cut_and_not_called_whole(self) -> None:
        text = await self._read(_private_context(), self._result(1, words=4_000))
        assert estimate_tokens(text) <= CPU.fetch_tokens
        assert "Name: M0" in text and "all it holds" not in text

    async def test_outside_a_private_mode_all_are_given(self) -> None:
        text = await self._read(_context(), self._result(12))
        assert text.count("all it holds") == 12
