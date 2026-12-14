"""`knowledgegraph__fetch_record` in a Private mode takes the citation ids (``refN``) of this turn's evidence, so a
small model can read a document it was shown without a search first; it can read a record whole, in order, and says
when the record continues. Cloud reads as before."""

from __future__ import annotations

import re
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agents.actions.knowledge_graph.ops.fetch import execute_fetch_record
from app.agents.agent_loop.private_turn import (
    FETCH_SPENT_STATE_KEY,
    PARTIAL_ANSWER_NOTE,
    PARTIAL_EVIDENCE_STATE_KEY,
    PARTIAL_READ_STATE_KEY,
    PROFILE_STATE_KEY,
    record_ids_for_refs,
    with_partial_note,
)
from app.agents.chat_modes.private_mode import CLOUD_PROFILE
from app.ai_mode.budget import STARTING_BUDGETS
from app.utils.chat_helpers import CitationRefMapper, build_block_web_url
from harness_core.knowledge.publications import ReadGrant
from tests.support.knowledge_fetch import cpu_profile as _cpu
from tests.support.knowledge_fetch import fetch as _fetch
from tests.support.knowledge_fetch import fetch_context as _context
from tests.support.knowledge_fetch import hits as _hits
from tests.support.knowledge_fetch import private_context as _private_context
from tests.support.knowledge_fetch import shown as _shown
from tests.support.knowledge_fetch import text_record as _text_record

_FRONTEND = "https://app.test"
CPU_FETCH = STARTING_BUDGETS["cpu"].fetch_tokens
_CONTINUES = re.compile(r"\[record continues; (\d+) of (\d+) sections shown\]")
_SHOWING = re.compile(r"\[showing (\d+) of (\d+) sections\]")


def _with_evidence(context: Any, *record_ids: str) -> CitationRefMapper:  # noqa: ANN401
    """This turn's evidence as the prefetch leaves it: one passage of each record, under the turn's mapper."""
    mapper = context.tool_state.get("citation_ref_mapper") or CitationRefMapper()
    for record_id in record_ids:
        url = build_block_web_url(_FRONTEND, record_id, 1)
        mapper.get_or_create_ref(url)
        context.tool_state.setdefault("final_results", []).append(
            {"virtual_record_id": f"vr-{record_id}", "block_web_url": url, "metadata": {"recordId": record_id}},
        )
    context.tool_state["citation_ref_mapper"] = mapper
    return mapper


async def _fetch_ids(context: Any, ids: list[str], **kwargs: object) -> tuple[Any, MagicMock]:  # noqa: ANN401
    """Runs a fetch of ``ids`` and returns its output and the read tool, to see which record ids it was asked for."""
    structured = MagicMock()
    structured.coroutine = AsyncMock(return_value={
        "ok": True, "records": [_text_record("a", 3, 40)], "not_available_ids": [],
    })
    with patch("app.utils.fetch_full_record.create_fetch_full_record_tool", return_value=structured):
        output, _ = await execute_fetch_record(
            context=context, virtual_records={}, citation_ref_mapper=context.tool_state.get("citation_ref_mapper"),
            record_ids=ids, reason="read it", **kwargs,
        )
    return output, structured


class TestARefNamesARecordOfThisTurn:
    async def test_a_ref_of_the_evidence_reads_its_record(self) -> None:
        context = _private_context()
        _with_evidence(context, "rec-x", "rec-a")
        _, structured = await _fetch_ids(context, ["ref2"])
        structured.coroutine.assert_awaited_once_with(record_ids=["rec-a"], reason="read it")

    async def test_refs_and_record_ids_mix_and_a_ref_to_an_id_already_named_reads_it_once(self) -> None:
        context = _private_context()
        _with_evidence(context, "rec-a")
        _, structured = await _fetch_ids(context, ["ref1", "rec-a", "rec-b"])
        structured.coroutine.assert_awaited_once_with(record_ids=["rec-a", "rec-b"], reason="read it")

    async def test_a_ref_this_turn_did_not_show_is_refused_and_nothing_is_read(self) -> None:
        context = _private_context()
        _with_evidence(context, "rec-a")
        output, structured = await _fetch_ids(context, ["ref7"])
        assert not output.success and output.error_code == "not_found"
        assert "ref7 is not a document shown in this turn" in output.error
        structured.coroutine.assert_not_awaited()

    async def test_a_ref_of_another_turn_is_refused(self) -> None:
        # The mapper still knows an earlier turn's ref; this turn's evidence does not hold its passage.
        context = _private_context()
        mapper = CitationRefMapper()
        mapper.restore([(build_block_web_url(_FRONTEND, "rec-old", 4), "ref1")])
        context.tool_state["citation_ref_mapper"] = mapper
        _with_evidence(context, "rec-a")
        assert record_ids_for_refs(context, ["ref1", "ref2"]) == (["rec-a"], ["ref1"])
        output, structured = await _fetch_ids(context, ["ref1"])
        assert not output.success
        structured.coroutine.assert_not_awaited()

    async def test_a_refused_ref_beside_a_good_one_is_reported_not_available(self) -> None:
        context = _private_context()
        _with_evidence(context, "rec-a")
        output, structured = await _fetch_ids(context, ["ref1", "ref9"])
        structured.coroutine.assert_awaited_once_with(record_ids=["rec-a"], reason="read it")
        assert output.success and "'ref9': not available" in output.data


class TestARefIsCheckedLikeAnId:
    async def test_the_asker_who_lost_access_reads_nothing_through_a_ref(self) -> None:
        # The record is in this turn's map (cached) and in its evidence; the read gate still decides.
        asked: list[list[str]] = []

        class _DeniedGate:
            def __init__(self, *args: object, **kwargs: object) -> None:
                pass

            async def decide_grants(self, ids: list[str]) -> dict[str, ReadGrant]:
                asked.append(list(ids))
                return {rid: ReadGrant("denied") for rid in ids}

        graph = AsyncMock()
        graph.config_service = None
        context = _private_context(graph_provider=graph)
        _with_evidence(context, "rec-hr")
        record = {**_text_record("hr", 3, 40), "id": "rec-hr"}
        record["block_containers"]["blocks"][0]["data"] = "Salary band 7 for every engineer"
        with patch("app.utils.fetch_full_record.RecordReadGate", _DeniedGate):
            output, _ = await execute_fetch_record(
                context=context, virtual_records={"vr-hr": record},
                citation_ref_mapper=context.tool_state["citation_ref_mapper"], record_ids=["ref1"], reason="r",
            )
        assert asked == [["rec-hr"]]
        assert not output.success and "Salary" not in str(output.data or output.error)


class TestAWholeRecordRead:
    """A whole read is in reading order for a record up to about twice the mode's whole-read size, and ranked by the
    request beyond it; both say the record continues. The two records differ only in length (blocks of 120
    characters), one on each side of 2 x the cpu whole-read size."""

    @staticmethod
    def _sizes() -> tuple[int, int]:
        from app.agents.actions.knowledge_graph.ops.fetch import WHOLE_IN_ORDER_FACTOR
        from app.agents.agent_loop.private_turn import (
            fetch_chars_within,
            whole_fetch_tokens,
        )
        from app.utils.record_block_selection import estimate_render_chars

        def chars(blocks: int) -> int:
            return estimate_render_chars(_text_record("b", blocks, 120))

        read = fetch_chars_within(whole_fetch_tokens(STARTING_BUDGETS["cpu"]), [_text_record("b", 10, 120)])
        threshold = WHOLE_IN_ORDER_FACTOR * read
        near = next(n for n in range(10, 1_000) if chars(n) > read * 1.2)
        far = next(n for n in range(near, 2_000) if chars(n) > threshold * 1.1)
        assert read < chars(near) <= threshold < chars(far)
        return near, far

    async def test_up_to_twice_the_fetch_size_mode_full_reads_in_order_and_says_the_record_continues(self) -> None:
        near, _ = self._sizes()
        context = _private_context(retrieval_service=_hits("b", [near - 3, near - 2]))
        text = await _fetch(context, [_text_record("b", near, 120)], whole_record=True)
        shown = _shown(text, "b")
        assert shown == set(range(len(shown))) and 0 < len(shown) < near, "the opening blocks, in reading order"
        [(count, total)] = _CONTINUES.findall(text)
        assert int(count) == len(shown) and int(total) == near
        assert not _SHOWING.search(text)
        assert context.tool_state[PARTIAL_READ_STATE_KEY] is True

    async def test_past_twice_the_fetch_size_mode_full_reads_what_matches_and_says_the_record_continues(self) -> None:
        _, far = self._sizes()
        context = _private_context(retrieval_service=_hits("b", [far - 5, far - 4]))
        text = await _fetch(context, [_text_record("b", far, 120)], whole_record=True)
        shown = _shown(text, "b")
        assert {far - 5, far - 4} <= shown and 0 not in shown, "the request's hits, not the opening"
        [(count, total)] = _CONTINUES.findall(text)
        assert int(count) == len(shown) and int(total) == far
        assert context.tool_state[PARTIAL_READ_STATE_KEY] is True

    async def test_a_request_judged_whole_document_reads_the_same_way(self) -> None:
        near, far = self._sizes()
        context = _private_context(retrieval_service=_hits("b", [near - 3]), needs_whole_document=True)
        text = await _fetch(context, [_text_record("b", near, 120)])
        assert _CONTINUES.search(text) and 0 in _shown(text, "b")
        context = _private_context(retrieval_service=_hits("b", [far - 5]), needs_whole_document=True)
        text = await _fetch(context, [_text_record("b", far, 120)])
        assert _CONTINUES.search(text) and far - 5 in _shown(text, "b") and 0 not in _shown(text, "b")

    async def test_cloud_reads_a_whole_document_request_in_order_at_any_size(self) -> None:
        context = _context(retrieval_service=_hits("b", [350]), needs_whole_document=True)
        context.tool_state[PROFILE_STATE_KEY] = CLOUD_PROFILE
        text = await _fetch(context, [_text_record("b", 400, 400)])
        shown = _shown(text, "b")
        assert 0 in shown and shown == set(range(len(shown)))

    async def test_a_whole_record_that_fits_says_nothing_was_cut(self) -> None:
        context = _private_context()
        text = await _fetch(context, [_text_record("s", 3, 40)], whole_record=True)
        assert _shown(text, "s") == {0, 1, 2}
        assert not _CONTINUES.search(text) and PARTIAL_READ_STATE_KEY not in context.tool_state

    async def test_the_default_read_is_still_ranked_by_the_question(self) -> None:
        context = _private_context(retrieval_service=_hits("b", [350]))
        text = await _fetch(context, [_text_record("b", 400, 400)])
        assert 350 in _shown(text, "b") and _SHOWING.search(text) and not _CONTINUES.search(text)
        assert PARTIAL_READ_STATE_KEY not in context.tool_state

    async def test_no_room_left_for_a_whole_read_marks_the_answer_partial(self) -> None:
        from app.agents.actions.knowledge_graph.ops.fetch import NO_ROOM_NOTE
        from app.agents.agent_loop.private_turn import (
            FETCH_SPENT_STATE_KEY,
            answered_from_part,
            whole_fetch_tokens,
        )
        from app.ai_mode.budget import STARTING_BUDGETS

        context = _private_context()
        # The whole read's own size spent: nothing of the record can be shown.
        context.tool_state[FETCH_SPENT_STATE_KEY] = whole_fetch_tokens(STARTING_BUDGETS["cpu"])
        text = await _fetch(context, [_text_record("b", 400, 400)], whole_record=True)
        assert text == NO_ROOM_NOTE and _shown(text, "b") == set()
        assert context.tool_state[PARTIAL_READ_STATE_KEY] is True and answered_from_part(context)


class TestTheAnswerSaysItIsPartial:
    """A compact-profile answer resting on part of a document it needed whole ends with one fixed sentence: the parts
    read (N of M sections when known) and what a full-document answer needs (a GPU mode on cpu, a larger model on
    gpu_small). No model call, no record content; cloud and the standard profile never get it."""

    GPU = "A full-document answer for a long file needs a GPU AI mode._"

    def _context(self, *, partial: bool = True, profile: Any = None, coverage: tuple[int, int] | None = None) -> Any:  # noqa: ANN401
        from app.agents.agent_loop.private_turn import PARTIAL_COVERAGE_STATE_KEY

        context = _context()
        context.tool_state[PROFILE_STATE_KEY] = profile or _cpu()
        if partial:
            context.tool_state[PARTIAL_READ_STATE_KEY] = True
        if coverage:
            context.tool_state[PARTIAL_COVERAGE_STATE_KEY] = coverage
        return context

    def test_the_note_says_what_was_read_and_that_a_full_answer_needs_a_gpu_mode(self) -> None:
        answer = "1. Rotate certificates [source](ref1)\n2. Patch firmware [source](ref1)"
        noted = with_partial_note(self._context(coverage=(12, 40)), answer)
        assert noted == (
            f"{answer}\n\n_This answer covers only the parts of the document that were read (12 of 40 sections). "
            "A full-document answer for a long file needs a GPU AI mode._"
        )

    def test_without_counts_it_still_says_both(self) -> None:
        noted = with_partial_note(self._context(), "A, B.")
        assert noted == f"A, B.\n\n{PARTIAL_ANSWER_NOTE}. {self.GPU}"

    def test_gpu_small_needs_a_larger_model(self) -> None:
        from dataclasses import replace

        from app.agents.chat_modes.private_mode import ChatProfile
        from app.ai_mode.contract import load_contract
        from app.ai_mode.resolver import ResolvedMode

        contract = load_contract()
        small = ChatProfile(
            ResolvedMode("gpu_small", contract.policy("gpu_small"), "stored", False, None, contract.version, {}),
            replace(STARTING_BUDGETS["gpu_small"]),
        )
        noted = with_partial_note(self._context(profile=small, coverage=(3, 9)), "A, B.")
        assert noted.endswith("(3 of 9 sections). A full-document answer for a long file needs a larger model._")

    @pytest.mark.parametrize("answer", [
        "These are only part of the list: A, B.",
        "A partial list: A, B.",
    ])
    def test_the_note_is_added_even_when_the_model_says_it_is_partial(self, answer: str) -> None:
        # Only the note says what a full answer needs.
        assert with_partial_note(self._context(), answer).endswith(self.GPU)

    def test_a_whole_document_request_answered_from_parts_without_a_fetch_gets_the_note(self) -> None:
        context = self._context(partial=False)
        context.tool_state[PARTIAL_EVIDENCE_STATE_KEY] = {"rec-a"}
        assert with_partial_note(context, "A, B.").endswith(self.GPU)
        # A read of the record to its end decides instead: no note (cut short, PARTIAL_READ_STATE_KEY says so).
        context.tool_state["full_records_fetched"] = {"rec-a"}
        assert with_partial_note(context, "A, B.") == "A, B."

    def test_a_read_of_another_record_leaves_the_partly_shown_one_partial(self) -> None:
        # Two documents asked for: A shown in part, then B read whole. The answer still rests on part of A.
        context = self._context(partial=False)
        context.tool_state[PARTIAL_EVIDENCE_STATE_KEY] = {"rec-a", "rec-b"}
        context.tool_state[FETCH_SPENT_STATE_KEY] = 400
        context.tool_state["full_records_fetched"] = {"rec-b"}
        assert with_partial_note(context, "A, B.").endswith(self.GPU)

    def test_nothing_is_added_without_a_cut_read_or_off_the_compact_profiles(self) -> None:
        from app.agents.chat_modes.private_mode import ChatProfile
        from app.ai_mode.contract import load_contract
        from app.ai_mode.resolver import ResolvedMode

        assert with_partial_note(self._context(partial=False), "A, B.") == "A, B."
        assert with_partial_note(self._context(profile=CLOUD_PROFILE), "A, B.") == "A, B."
        contract = load_contract()
        large = ChatProfile(
            ResolvedMode("gpu_large", contract.policy("gpu_large"), "stored", False, None, contract.version, {}),
            STARTING_BUDGETS["gpu_large"],
        )
        assert with_partial_note(self._context(profile=large), "A, B.") == "A, B."
        assert with_partial_note(self._context(), "") == ""


class TestCloud:
    async def test_cloud_does_not_read_refs(self) -> None:
        context = _context()
        context.tool_state[PROFILE_STATE_KEY] = CLOUD_PROFILE
        _with_evidence(context, "rec-a")
        assert record_ids_for_refs(context, ["ref1"]) == (["ref1"], [])
        _, structured = await _fetch_ids(context, ["ref1"])
        structured.coroutine.assert_awaited_once_with(record_ids=["ref1"], reason="read it")


class TestTheToolsModeArgument:
    @staticmethod
    def _tool(profile: Any) -> Any:  # noqa: ANN401
        from types import SimpleNamespace

        from app.agents.agent_loop.hooks.citations import (
            CitationCollector,
            _FetchFullRecordTool,
        )

        state: dict[str, Any] = {} if profile is None else {PROFILE_STATE_KEY: profile}
        context = SimpleNamespace(tool_state=state, full_records_fetched=set())
        return _FetchFullRecordTool(CitationCollector(context), context)  # type: ignore[arg-type]

    async def _requests(self, tool: Any, **kwargs: object) -> tuple[Any, list[Any]]:  # noqa: ANN401
        from app.agent_loop_lib.tools.base import ToolOutput
        from app.harness.knowledge import knowledge_service as ks

        sent: list[Any] = []

        async def fetch(_self: object, _call: object, request: Any) -> ToolOutput:  # noqa: ANN401
            sent.append(request)
            return ToolOutput(success=True, data="ok")

        with (
            patch.object(ks.KnowledgeService, "fetch", fetch),
            patch.object(ks.KnowledgeCall, "from_context", MagicMock()),
            patch.object(ks, "backends_of", MagicMock()),
        ):
            output = await tool.execute(**kwargs)
        return output, sent

    async def test_a_private_turn_asks_for_the_whole_record(self) -> None:
        output, [request] = await self._requests(self._tool(_cpu()), record_ids=["ref1"], mode="full")
        assert output.success and request.whole_record is True and request.record_ids == ["ref1"]
        _, [default] = await self._requests(self._tool(_cpu()), record_ids=["ref1"])
        assert default.whole_record is False

    async def test_a_mode_it_does_not_know_is_a_correctable_error(self) -> None:
        output, sent = await self._requests(self._tool(_cpu()), record_ids=["ref1"], mode="ranked")
        assert not output.success and 'mode must be "full"' in output.error and not sent

    @pytest.mark.parametrize("profile", [None, CLOUD_PROFILE])
    async def test_cloud_refuses_mode_as_before(self, profile: Any) -> None:  # noqa: ANN401
        output, sent = await self._requests(self._tool(profile), record_ids=["r1"], mode="full")
        assert not output.success and "Unexpected argument(s): mode" in output.error and not sent


class TestAWholeReadsRoom:
    """A whole-record read may use up to `full_fetch_tokens`, within what the prompt cap leaves after the system
    prompt and tools (the message budget), the history and the request and evidence placed; an ordinary read keeps
    `fetch_tokens`. A turn that needs whole documents shrinks its evidence for it, never its history."""

    @staticmethod
    def _context(full: int, *, room: int | None = 3_200, history: int = 0, placed: int = 0, whole: bool = False) -> Any:  # noqa: ANN401
        from dataclasses import replace

        from app.agents.agent_loop.private_turn import (
            HISTORY_TOKENS_STATE_KEY,
            MESSAGE_BUDGET_STATE_KEY,
            PLACED_TOKENS_STATE_KEY,
        )
        from app.agents.chat_modes.private_mode import ChatProfile

        cpu = _cpu()
        context = _context(needs_whole_document=whole)
        context.tool_state[PROFILE_STATE_KEY] = ChatProfile(cpu.resolved, replace(cpu.budget, full_fetch_tokens=full))
        context.tool_state[MESSAGE_BUDGET_STATE_KEY] = room
        context.tool_state[HISTORY_TOKENS_STATE_KEY] = history
        context.tool_state[PLACED_TOKENS_STATE_KEY] = placed
        return context

    def test_a_whole_read_gets_its_own_size_and_an_ordinary_read_keeps_the_fetch_size(self) -> None:
        from app.agents.agent_loop.private_turn import fetch_tokens_left

        context = self._context(2_400, room=4_000, placed=300)
        # 70 % of 4,000 (the low-water mark a tool result must fit under) - 300 placed - 64 framing > 2,400.
        assert fetch_tokens_left(context, whole=True) == 2_400
        assert fetch_tokens_left(context) == CPU_FETCH

    def test_a_whole_read_takes_only_what_the_prompt_leaves(self) -> None:
        from app.agents.agent_loop.private_turn import (
            FETCH_SPENT_STATE_KEY,
            fetch_tokens_left,
        )

        context = self._context(2_400, history=500, placed=500)
        # 70 % of 3,200 (the low-water mark) - 500 history - 500 placed - 64 framing.
        assert fetch_tokens_left(context, whole=True) == 1_176
        context.tool_state[FETCH_SPENT_STATE_KEY] = 100
        assert fetch_tokens_left(context, whole=True) == 1_076

    def test_it_never_drops_below_the_ordinary_reserve(self) -> None:
        from app.agents.agent_loop.private_turn import fetch_tokens_left

        context = self._context(2_400, history=1_200, placed=2_000)
        assert fetch_tokens_left(context, whole=True) == CPU_FETCH

    def test_a_server_read_shrinks_the_evidence_and_never_the_history(self) -> None:
        from app.agents.agent_loop.private_turn import (
            WHOLE_TURN_EVIDENCE_FLOOR_TOKENS,
            evidence_share,
        )

        request = "List every obligation in the register."
        ordinary = evidence_share(self._context(2_400, history=1_200, whole=True), request)
        read = evidence_share(self._context(2_400, history=1_200, whole=True), request, whole_read=True)
        assert ordinary == 1_200, "a whole-document turn without a server read keeps the ordinary share"
        # 3,200 x 0.7 - 1,200 history - the request - 64 framing - 2,400 leaves nothing: the share is the floor.
        assert read == WHOLE_TURN_EVIDENCE_FLOOR_TOKENS
        # 70 % of 3,200 - the request - 64 framing - a 1,200 read.
        assert WHOLE_TURN_EVIDENCE_FLOOR_TOKENS < evidence_share(
            self._context(1_200, whole=True), request, whole_read=True) < ordinary
        # Never more than an ordinary turn's share, floor or not.
        assert evidence_share(self._context(2_400, history=2_400, whole=True), request, whole_read=True) == (
            evidence_share(self._context(2_400, history=2_400), request))
        # Off a fixed-tool profile nothing is reserved for a read.
        cloud = self._context(2_400, history=1_200, whole=True)
        cloud.tool_state[PROFILE_STATE_KEY] = CLOUD_PROFILE
        assert evidence_share(cloud, request, whole_read=True) is None or evidence_share(
            cloud, request, whole_read=True) >= ordinary

    def test_without_a_message_budget_the_whole_size_alone_bounds_it(self) -> None:
        from app.agents.agent_loop.private_turn import fetch_tokens_left

        assert fetch_tokens_left(self._context(1_800, room=None), whole=True) == 1_800

    async def test_the_fetch_renders_within_the_whole_size(self) -> None:
        from app.ai_mode.tokens import estimate_tokens

        context = self._context(1_800, placed=200)
        context.retrieval_service = _hits("b", [5])
        text = await _fetch(context, [_text_record("b", 400, 400)], whole_record=True)
        assert CPU_FETCH < estimate_tokens(text) <= 1_800
        ordinary = await _fetch(self._context(1_800, placed=200), [_text_record("b", 400, 400)])
        assert estimate_tokens(ordinary) <= CPU_FETCH


class TestARepeatedWholeRead:
    """A second whole read of a record in the same turn is answered with one fixed line and reads nothing: a small
    model repeated the call after the record was already read (by the server or by its own fetch)."""

    @staticmethod
    async def _read(context: Any, records: list[dict[str, Any]], ids: list[str], **kwargs: object) -> tuple[str, MagicMock]:  # noqa: ANN401
        structured = MagicMock()
        structured.coroutine = AsyncMock(side_effect=lambda record_ids, reason: {
            "ok": True, "records": [r for r in records if r["id"] in record_ids], "not_available_ids": [],
        })
        with patch("app.utils.fetch_full_record.create_fetch_full_record_tool", return_value=structured):
            output, _ = await execute_fetch_record(
                context=context, virtual_records={}, citation_ref_mapper=None, record_ids=ids, reason="r", **kwargs,
            )
        return str(output.data), structured

    async def test_the_second_whole_read_of_a_record_is_refused_and_costs_nothing(self) -> None:
        from app.agents.actions.knowledge_graph.ops.fetch import REPEAT_WHOLE_READ_NOTE
        from app.agents.agent_loop.private_turn import FETCH_SPENT_STATE_KEY

        context = _private_context(retrieval_service=_hits("b", [5]))
        record = _text_record("b", 400, 400)
        first, _ = await self._read(context, [record], ["rec-b"], whole_record=True)
        spent = context.tool_state[FETCH_SPENT_STATE_KEY]
        second, structured = await self._read(context, [record], ["rec-b"], whole_record=True)
        assert _shown(first, "b") and second == REPEAT_WHOLE_READ_NOTE
        # The first read stopped before the end (400 sections): the repeat line must not say it was read in full.
        assert "record continues" in first and "in full" not in second
        structured.coroutine.assert_not_awaited()
        assert context.tool_state[FETCH_SPENT_STATE_KEY] == spent

    @pytest.mark.parametrize("start_block", [200, 9_999])  # a continuation, and an offset past the end
    async def test_a_continuation_does_not_turn_away_the_read_from_the_start(self, start_block: int) -> None:
        from app.agents.actions.knowledge_graph.ops.fetch import REPEAT_WHOLE_READ_NOTE

        context = _private_context(retrieval_service=_hits("b", [5]))
        record = _text_record("b", 400, 400)
        from app.agents.agent_loop.private_turn import FETCH_SPENT_STATE_KEY

        await self._read(context, [record], ["rec-b"], whole_record=True, start_block=start_block, start_block_sent=True)
        # What is tested is the repeat guard, not the turn's reserve the continuation spent.
        context.tool_state.pop(FETCH_SPENT_STATE_KEY, None)
        first, structured = await self._read(context, [record], ["rec-b"], whole_record=True)
        assert first != REPEAT_WHOLE_READ_NOTE and 0 in _shown(first, "b")
        structured.coroutine.assert_awaited_once()

    async def test_only_a_read_from_the_first_section_to_the_last_is_a_whole_read(self) -> None:
        # A continuation that reaches the end finishes the record, but it skipped what came before its offset.
        from app.agents.agent_loop.private_turn import WHOLE_RECORD_READS_STATE_KEY

        context = _private_context(retrieval_service=_hits("c", [0]))
        record = _text_record("c", 3, 40)
        await self._read(context, [record], ["rec-c"], whole_record=True, start_block=2, start_block_sent=True)
        assert "rec-c" in context.tool_state["full_records_fetched"]
        assert "rec-c" not in context.tool_state.get(WHOLE_RECORD_READS_STATE_KEY, set())
        await self._read(context, [record], ["rec-c"], whole_record=True, start_block=0, start_block_sent=True)
        assert "rec-c" in context.tool_state[WHOLE_RECORD_READS_STATE_KEY]

    async def test_a_record_not_read_whole_yet_is_still_read(self) -> None:
        context = _private_context(retrieval_service=_hits("b", [5]))
        records = [_text_record("b", 400, 400), _text_record("c", 3, 40)]
        await self._read(context, records, ["rec-b"], whole_record=True)
        text, structured = await self._read(context, records, ["rec-b", "rec-c"], whole_record=True)
        structured.coroutine.assert_awaited_once_with(record_ids=["rec-c"], reason="r")
        assert _shown(text, "c") == {0, 1, 2} and not _shown(text, "b")

    async def test_an_ordinary_read_after_a_whole_one_is_not_refused(self) -> None:
        from app.agents.actions.knowledge_graph.ops.fetch import REPEAT_WHOLE_READ_NOTE

        context = _private_context(retrieval_service=_hits("b", [350]))
        record = _text_record("b", 400, 400)
        await self._read(context, [record], ["rec-b"], whole_record=True)
        text, _ = await self._read(context, [record], ["rec-b"])
        assert text != REPEAT_WHOLE_READ_NOTE

    async def test_cloud_reads_again_as_before(self) -> None:
        from app.agents.actions.knowledge_graph.ops.fetch import REPEAT_WHOLE_READ_NOTE

        context = _context(retrieval_service=_hits("b", [5]))
        context.tool_state[PROFILE_STATE_KEY] = CLOUD_PROFILE
        record = _text_record("b", 40, 40)
        await self._read(context, [record], ["rec-b"], whole_record=True)
        text, structured = await self._read(context, [record], ["rec-b"], whole_record=True)
        assert text != REPEAT_WHOLE_READ_NOTE
        structured.coroutine.assert_awaited_once()


class TestRecordIdsAsRefs:
    """On a fixed-tool turn a fetch result names each record the evidence showed by its ref: whole ids only, never
    one inside a longer id, and never inside a link or code, which keep their bytes."""

    @staticmethod
    def _rewrite(text: str, refs: dict[str, str]) -> str:
        from app.agents.actions.knowledge_graph.ops.fetch import _ids_as_refs

        return _ids_as_refs(text, refs)

    def test_a_short_id_is_not_replaced_inside_a_longer_one(self) -> None:
        refs = {"rec-1": "ref1", "rec-2": "ref2"}
        assert self._rewrite("the salary file is rec-12; see rec-1 and rec-2.", refs) == (
            "the salary file is rec-12; see ref1 and ref2."
        )
        assert self._rewrite("rec-1x rec-1-b xrec-1 (rec-1)", refs) == "rec-1x rec-1-b xrec-1 (ref1)"

    def test_both_ids_when_both_are_known(self) -> None:
        refs = {"rec-1": "ref1", "rec-12": "ref5"}
        assert self._rewrite("rec-12 and rec-1", refs) == "ref5 and ref1"

    def test_links_and_code_keep_their_bytes(self) -> None:
        refs = {"rec-1": "ref1"}
        text = ("Record ID: rec-1. https://app.test/record/rec-1/preview#blockIndex=3 and `fetch('rec-1')` and\n"
                "```\nload(\"rec-1\")\n```\nthen rec-1.")
        assert self._rewrite(text, refs) == (
            "Record ID: ref1. https://app.test/record/rec-1/preview#blockIndex=3 and `fetch('rec-1')` and\n"
            "```\nload(\"rec-1\")\n```\nthen ref1."
        )

    def test_uuid_ids(self) -> None:
        a, c = "0b1f9c1e-1111-4a2b-8c3d-000000000001", "0b1f9c1e-1111-4a2b-8c3d-000000000009"
        assert self._rewrite(f"Record ID: {a}; see also {c}.", {a: "ref3"}) == f"Record ID: ref3; see also {c}."


class TestAFetchWrittenAsTextNamesARef:
    """The compact prompt has the model fetch a passage by its citation id; a small model sometimes writes that call
    as text, which runs only for what this turn showed (`shown_record_ids`)."""

    def test_this_turns_refs_are_admitted(self) -> None:
        from app.agents.agent_loop.private_turn import shown_record_ids

        context = _private_context()
        mapper = _with_evidence(context, "rec-a")
        [ref] = list(mapper.ref_to_url)
        assert {ref, "rec-a"} <= shown_record_ids(context)

    def test_a_ref_this_turn_did_not_show_is_not(self) -> None:
        from app.agents.agent_loop.private_turn import shown_record_ids

        context = _private_context()
        mapper = _with_evidence(context, "rec-a")
        mapper.get_or_create_ref(build_block_web_url(_FRONTEND, "rec-old", 1))  # an earlier turn's passage
        assert "ref2" not in shown_record_ids(context) and "ref1" in shown_record_ids(context)

    def test_cloud_admits_record_ids_only(self) -> None:
        from app.agents.agent_loop.private_turn import shown_record_ids

        context = _context()
        _with_evidence(context, "rec-a")
        assert shown_record_ids(context) == frozenset({"rec-a"})


class TestARefOfThisTurnsAttachment:
    """An attached file shows its blocks under citation ids too; the model may fetch it by one, as it may a
    retrieved passage, but never by an earlier turn's attachment."""

    def _context(self, *, current: bool) -> tuple[Any, str]:
        from app.agents.agent_loop.hooks.attachment_resolver import (
            CURRENT_ATTACHMENT_RECORDS_KEY,
        )

        context = _private_context()
        mapper = CitationRefMapper()
        ref = mapper.get_or_create_ref(build_block_web_url(_FRONTEND, "rec-att", 0))
        context.tool_state["citation_ref_mapper"] = mapper
        if current:
            context.tool_state[CURRENT_ATTACHMENT_RECORDS_KEY] = {"rec-att"}
        return context, ref

    def test_its_ref_resolves_and_is_admitted(self) -> None:
        from app.agents.agent_loop.private_turn import (
            record_ids_for_refs,
            shown_record_ids,
        )

        context, ref = self._context(current=True)
        assert record_ids_for_refs(context, [ref]) == (["rec-att"], [])
        assert ref in shown_record_ids(context)

    def test_an_earlier_turns_attachment_ref_is_refused(self) -> None:
        from app.agents.agent_loop.private_turn import (
            record_ids_for_refs,
            shown_record_ids,
        )

        context, ref = self._context(current=False)
        assert record_ids_for_refs(context, [ref]) == ([], [ref])
        assert ref not in shown_record_ids(context)


def test_the_partial_note_names_the_document_it_counts_and_escapes_its_title() -> None:
    from types import SimpleNamespace

    from app.agents.agent_loop.private_turn import (
        note_partial_coverage,
        partial_answer_note,
    )

    context = SimpleNamespace(tool_state={})
    note_partial_coverage(context, 4, 245, "Asana - SOC 3 Report_v2 [final].pdf")
    note = partial_answer_note(context)
    assert note.startswith(PARTIAL_ANSWER_NOTE)
    assert "(4 of 245 sections of “Asana - SOC 3 Report\\_v2 \\[final\\].pdf”)" in note
    note_partial_coverage(context, 4, 245)
    assert "(4 of 245 sections)." in partial_answer_note(context)  # no title known: the counted note as before


def test_the_partial_note_keeps_a_title_with_line_breaks_on_one_line() -> None:
    from types import SimpleNamespace

    from app.agents.agent_loop.private_turn import (
        note_partial_coverage,
        partial_answer_note,
    )

    context = SimpleNamespace(tool_state={})
    note_partial_coverage(context, 2, 4, "Plan\n\n# heading")
    note = partial_answer_note(context)
    assert "\n" not in note
    assert "(2 of 4 sections of “Plan # heading”)" in note


def test_the_partial_note_drops_a_count_whose_record_was_read_whole_since() -> None:
    # Prefetch counted Plan at 2 of 40; the model then read Plan whole while Report stays partial: the note is still
    # due, but it must not say Plan was read in part.
    from types import SimpleNamespace

    from app.agents.agent_loop.private_turn import (
        WHOLE_RECORD_READS_STATE_KEY,
        note_partial_coverage,
        partial_answer_note,
    )

    context = SimpleNamespace(tool_state={})
    note_partial_coverage(context, 2, 40, "Plan", "plan-id")
    assert "(2 of 40 sections of “Plan”)" in partial_answer_note(context)
    # A continuation that reached the end (sections 39 to 40) is not a whole read: the count stays.
    context.tool_state["full_records_fetched"] = {"plan-id"}
    assert "(2 of 40 sections of “Plan”)" in partial_answer_note(context)
    context.tool_state[WHOLE_RECORD_READS_STATE_KEY] = {"plan-id"}
    note = partial_answer_note(context)
    assert note.startswith(PARTIAL_ANSWER_NOTE)
    assert "sections" not in note and "Plan" not in note
