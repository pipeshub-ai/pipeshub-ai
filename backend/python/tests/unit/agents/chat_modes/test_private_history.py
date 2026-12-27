"""Earlier turns as a Private mode replays them: questions and answers only, exactly as Node sends them, compacted
with a low-water mark so the sent prefix breaks rarely."""

from __future__ import annotations

from typing import Any

import pytest

from app.agent_loop_lib.core.messages import AssistantMessage, UserMessage
from app.agent_loop_lib.core.types import Goal
from app.agents.chat_modes.evidence import replayable_answer
from app.agents.chat_modes.private_history import (
    kept_from,
    private_history_messages,
    turn_message,
)
from app.ai_mode.tokens import estimate_tokens
from app.modules.agents.qna.turn_outcome import (
    SOURCE_REMOVED,
    SOURCE_REMOVED_ANSWER,
    replayed_answer,
)
from harness_core.kernel.core.tokens import extract_text

_LINK = "https://app.example.com/record/rec-1/preview#blockIndex=3"


def _texts(messages: list[Any]) -> list[tuple[str, str]]:
    return [(type(m).__name__, extract_text(m)) for m in messages]


def _turn(question: str, answer: str, **extra: Any) -> list[dict[str, Any]]:  # noqa: ANN401
    return [{"role": "user_query", "content": question}, {"role": "bot_response", "content": answer, **extra}]


class TestOnlyQuestionsAndAnswers:
    def test_evidence_tool_calls_results_and_attachment_text_are_never_replayed(self) -> None:
        rows = [
            {"role": "user_query", "content": "Read the HR file",
             "attachments": [{"recordId": "rec-hr", "recordName": "HR bands", "virtualRecordId": "vr-hr"}]},
            {
                "role": "bot_response", "content": f"Done [1]({_LINK}).",
                "tool_results": [{"tool_name": "knowledgegraph__fetch_record", "tool_id": "t1",
                                  "args": {"record_ids": ["rec-hr"]}, "result": "Salary bands for 2027 ..."}],
                "referenceData": [{"id": "rec-hr", "name": "HR bands"}],
            },
            {"role": "room_note", "content": "Quoting the HR file: salary bands ..."},
        ]
        messages = private_history_messages(rows, history_tokens=None, history_low_tokens=None)
        assert _texts(messages) == [("UserMessage", "Read the HR file"), ("AssistantMessage", "Done.")]
        assert "Salary" not in str(_texts(messages)) and "HR bands" not in str(_texts(messages))

    def test_an_answer_nodes_filter_emptied_stays_empty_of_content(self) -> None:
        # Three people share a chat; C cannot read R. Node sends A's answer that used R emptied for C.
        rows = [*_turn("What are the 2027 bands?", ""), *_turn("And the review date?", "March 3.")]
        messages = private_history_messages(rows, history_tokens=None, history_low_tokens=None)
        assert "bands are" not in str(_texts(messages))
        assert _texts(messages)[2:] == [("UserMessage", "And the review date?"), ("AssistantMessage", "March 3.")]
        assert extract_text(messages[1]) and extract_text(messages[1]) != ""

    def test_a_failed_turn_and_an_unanswered_question_keep_their_markers(self) -> None:
        rows = [*_turn("One?", "", status="failed"), {"role": "user_query", "content": "Two?"}]
        messages = private_history_messages(rows, history_tokens=None, history_low_tokens=None)
        assert [type(m) for m in messages] == [UserMessage, AssistantMessage, UserMessage, AssistantMessage]
        assert all(extract_text(m) for m in messages)


    def test_an_answer_removed_with_its_deleted_file_is_replayed_as_the_removed_marker_only(self) -> None:
        # Text that still reached here is never replayed: the marker stands for the whole answer.
        rows = [*_turn("What do the bands say?", "Band 3 starts at", status="source_removed")]
        messages = private_history_messages(rows, history_tokens=None, history_low_tokens=None)
        assert _texts(messages) == [("UserMessage", "What do the bands say?"), ("AssistantMessage", SOURCE_REMOVED_ANSWER)]


class TestReplayedAnswer:
    """`replayed_answer`: how an earlier turn that is not a whole answer reads to a model."""

    def test_a_removed_answer_is_the_marker_alone_whatever_content_reached_it(self) -> None:
        assert replayed_answer("", SOURCE_REMOVED) == SOURCE_REMOVED_ANSWER
        assert replayed_answer("Band 3 starts at", SOURCE_REMOVED) == SOURCE_REMOVED_ANSWER
        assert "deleted" in SOURCE_REMOVED_ANSWER and "do not rely on it" in SOURCE_REMOVED_ANSWER

    def test_stopped_and_failed_turns_keep_their_text_then_the_marker(self) -> None:
        assert replayed_answer("Partial", "stopped") == "Partial\n\n(Stopped by the user.)"
        assert replayed_answer("", "failed") == "(This turn failed before an answer.)"
        assert replayed_answer("Whole answer", None) == "Whole answer"


class TestLayout:
    def test_the_next_turn_begins_with_this_turns_history_then_its_question_and_answer(self) -> None:
        turns = [*_turn("How often?", "Every 14 days."), *_turn("Kept how long?", "90 days.")]
        at_turn_2 = private_history_messages(turns[:2], history_tokens=1200, history_low_tokens=400)
        at_turn_3 = private_history_messages(turns, history_tokens=1200, history_low_tokens=400)
        assert _texts(at_turn_3[: len(at_turn_2)]) == _texts(at_turn_2)
        assert _texts(at_turn_3[len(at_turn_2):]) == [("UserMessage", "Kept how long?"), ("AssistantMessage", "90 days.")]

    def test_the_current_message_is_the_question_then_its_evidence(self) -> None:
        evidence = '<doc id="ref1" title="Guide">\nSnapshots run every 14 days.\n</doc>'
        goal = Goal(description="q", user_message="How often?", attachment_text=evidence)
        assert goal.request_text() == turn_message("How often?", evidence) == f"How often?\n\n{evidence}"


class TestCompactionWithLowWater:
    def _rows(self, n: int, words: int = 60) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for i in range(n):
            rows += _turn(f"Question {i}?", f"Answer {i}. " + "detail " * words)
        return rows

    def test_within_the_budget_nothing_is_dropped(self) -> None:
        rows = self._rows(3)
        assert len(private_history_messages(rows, history_tokens=10_000, history_low_tokens=400)) == 6

    def test_over_the_budget_oldest_whole_turns_go_down_to_the_low_water_mark(self) -> None:
        rows = self._rows(8)
        messages = private_history_messages(rows, history_tokens=1200, history_low_tokens=400)
        assert sum(estimate_tokens(extract_text(m)) for m in messages) <= 1200
        assert extract_text(messages[-2]) == "Question 7?"
        assert extract_text(messages[0]).startswith("Question ")

    def test_between_cuts_the_history_only_grows(self) -> None:
        rows = self._rows(12)
        starts = []
        for n in range(1, 13):
            from app.agents.chat_modes.private_history import _turns
            starts.append(kept_from(_turns(rows[: 2 * n]), 1200, 400))
        cuts = [i for i in range(1, len(starts)) if starts[i] != starts[i - 1]]
        # A cut drops to the low-water mark, so the next several turns append without one.
        assert cuts and all(b - a >= 2 for a, b in zip(cuts, cuts[1:], strict=False))
        for i in range(1, len(starts)):
            if starts[i] == starts[i - 1]:
                before = private_history_messages(rows[: 2 * i], history_tokens=1200, history_low_tokens=400)
                after = private_history_messages(rows[: 2 * (i + 1)], history_tokens=1200, history_low_tokens=400)
                assert _texts(after[: len(before)]) == _texts(before)

    def test_the_same_conversation_gives_the_same_bytes(self) -> None:
        rows = self._rows(9)
        first = private_history_messages(rows, history_tokens=1200, history_low_tokens=400)
        assert _texts(first) == _texts(private_history_messages(rows, history_tokens=1200, history_low_tokens=400))


    def test_exactly_at_the_cap_nothing_is_dropped_and_one_token_over_the_cut_fires(self) -> None:
        from app.agents.chat_modes.private_history import _turns

        turns = _turns(self._rows(4))
        total = sum(t.tokens for t in turns)
        assert kept_from(turns, total, 400) == 0
        assert kept_from(turns, total - 1, 400) > 0

    def test_the_replayed_turns_are_pinned_so_no_context_layer_drops_or_shortens_them(self) -> None:
        messages = private_history_messages(self._rows(3), history_tokens=10_000, history_low_tokens=400)
        assert messages and all(m.pinned for m in messages)


class TestCacheGateShape:
    def test_at_most_one_turn_in_three_is_a_compaction_turn(self) -> None:
        from app.agents.chat_modes.private_history import _turns

        budget_high, budget_low = 1200, 400
        for words in (20, 60, 120, 240):
            rows: list[dict[str, Any]] = []
            for i in range(30):
                rows += _turn(f"Question {i}?", f"Answer {i}. " + "detail " * words)
            starts = [kept_from(_turns(rows[: 2 * n]), budget_high, budget_low) for n in range(1, 31)]
            cuts = sum(1 for a, b in zip(starts, starts[1:], strict=False) if a != b)
            assert cuts <= 30 // 3, (words, cuts)


class TestCitationsOfEarlierTurns:
    """An earlier answer is replayed without its citations: Node stores them as numbered links to blocks, and a small
    model copied that form into the new answer, where no link of an earlier turn is a valid citation, so the answer
    ended with none. Only this turn's evidence ids are shown."""

    def test_numbered_links_labels_runs_and_old_ids_are_removed_and_other_link_words_stay(self) -> None:
        answer = (
            f"It is EUR 145 each [1]({_LINK}). See [the price list]({_LINK}) and the runbook [2]({_LINK}), "
            f"[3]({_LINK}). Battery [source]({_LINK}) and [ref4] or ref5 too."
        )
        [_, replayed] = private_history_messages(_turn("Cost?", answer), history_tokens=None, history_low_tokens=None)
        assert extract_text(replayed) == (
            "It is EUR 145 each. See the price list and the runbook. Battery and or too."
        )

    def test_the_replayed_answer_is_the_same_bytes_on_every_later_turn(self) -> None:
        rows = [*_turn("Q1?", f"A1 [1]({_LINK})."), *_turn("Q2?", f"A2 [1]({_LINK}), [2]({_LINK}).")]
        at_turn_2 = private_history_messages(rows[:2], history_tokens=1200, history_low_tokens=400)
        at_turn_3 = private_history_messages(rows, history_tokens=1200, history_low_tokens=400)
        assert _texts(at_turn_3[:2]) == _texts(at_turn_2) == [("UserMessage", "Q1?"), ("AssistantMessage", "A1.")]
        assert extract_text(at_turn_3[3]) == "A2."

    def test_a_failed_turns_marker_follows_the_cleaned_answer(self) -> None:
        [_, replayed] = private_history_messages(
            _turn("One?", f"Partial [1]({_LINK})", status="failed"), history_tokens=None, history_low_tokens=None,
        )
        assert extract_text(replayed).startswith("Partial\n\n") and _LINK not in extract_text(replayed)


class TestOnlyCitationsChange:
    """Only citation links and id markers leave a replayed answer, with the blanks and separators that only stood
    between them; code, other links and prose punctuation stay byte for byte."""

    @pytest.mark.parametrize("answer", [
        "```python\nvals = arr[1](x)\nm = a[1, :]\nref1 = load()\n```",
        "```csv\nName,,Age\nBob,,42\n```",
        "```\nNAME     STATUS   AGE\npod-a    Running  3d\n```",
        "Run `curl https://status.example.com/health` to check.",
        f"Inline `a[1]({_LINK})` stays.",
        "Values: 1, 2, 3, ... and so on; ; done.",
        "Let S = {a, b, }; f(x, ) and t = (1, ).",
        "See [the onboarding guide](https://docs.example.com/onboarding) for details.",
        "Contact [support](mailto:help@example.com) or www.example.com.",
        f"![diagram]({_LINK}) shows it.",
        "Two  spaces and a tab\there stay.",
        "~~~\n[1](https://x.example/record/r/preview#blockIndex=1) in a tilde fence\n~~~",
        "",
    ])
    def test_what_is_not_a_citation_is_untouched(self, answer: str) -> None:
        assert replayable_answer(answer) == answer

    @pytest.mark.parametrize(("answer", "replayed"), [
        (f"The cap is 10% [1]({_LINK}), [2]({_LINK}).", "The cap is 10%."),
        (f"हार्बरलाइन अनुबंध में अपटाइम 99.7% है [1]({_LINK})। क्रेडिट 10% तक सीमित है [2]({_LINK}), [3]({_LINK})।",
         "हार्बरलाइन अनुबंध में अपटाइम 99.7% है। क्रेडिट 10% तक सीमित है।"),
        (f"状态 ✅ ok [1]({_LINK}); naïve café — done [2]({_LINK}).", "状态 ✅ ok; naïve café — done."),
        (f"| OC-12B | 2,400 [1]({_LINK}) |\n| BP-9 | 12 [2]({_LINK}) |", "| OC-12B | 2,400 |\n| BP-9 | 12 |"),
        (f"[1]({_LINK}) Opening citation.", "Opening citation."),
        (f"See [the SLA]({_LINK}) and [the guide](ref2).", "See the SLA and the guide."),
        ("The refund ref2 policy and prefix_ref3 and [ref4].", "The refund policy and prefix_ref3 and."),
        (f"Code `x[1]` then text [1]({_LINK}) and ```inline``` end.", "Code `x[1]` then text and ```inline``` end."),
        (f"Before\n```\n[1]({_LINK})\n```\nafter [1]({_LINK}).", f"Before\n```\n[1]({_LINK})\n```\nafter."),
        ("x [ ref3 ] y and [\tref4\t] z.", "x y and z."),
        (f"价格是10欧元[1]({_LINK})，[2]({_LINK})。数量为2400[3]({_LINK})、[4]({_LINK})；完。", "价格是10欧元。数量为2400；完。"),
        # A full stop between two citations ends a sentence: it stays, as an ASCII one does.
        (f"句子一[1]({_LINK})。[2]({_LINK})句子二。", "句子一。句子二。"),
    ])
    def test_citations_go_with_only_the_blanks_and_separators_between_them(self, answer: str, replayed: str) -> None:
        assert replayable_answer(answer) == replayed
        assert replayable_answer(replayed) == replayed

    @pytest.mark.parametrize("target", ["REF1", "#ref1", "ref_1", "ref 1", "Citation ID: ref1"])
    def test_a_link_to_a_loosely_written_id_of_an_earlier_turn_keeps_only_its_words(self, target: str) -> None:
        # Left as it was, this turn's filter would read the target as this turn's ref1, another source.
        assert replayable_answer(f"See [the guide]({target}) for the cap.") == "See the guide for the cap."
        assert replayable_answer(f"They closed [527]({target}) tickets.") == "They closed 527 tickets."

    @pytest.mark.parametrize("target", ["ref124,ref125", "ref125, ref124", "[ref125, ref124]"])
    def test_a_link_to_a_group_of_ids_keeps_its_words_and_not_the_number_of_one(self, target: str) -> None:
        assert replayable_answer(f"Fact [124]({target}).") == "Fact."
        assert replayable_answer(f"They closed [527]({target}) tickets.") == "They closed 527 tickets."

    @pytest.mark.parametrize("target", ["/record/abc/preview#:~:text=start,end", "/record/abc#a;b"])
    def test_a_record_link_with_a_comma_or_semicolon_of_its_own_keeps_only_its_words(self, target: str) -> None:
        assert replayable_answer(f"See [the plan]({target}) today.") == "See the plan today."

    def test_numbers_in_code_or_on_images_make_no_figure_a_badge(self) -> None:
        links = " ".join(f"[{n}](https://example.com/{n})" for n in range(1, 100))
        images = " ".join(f"![{n}](https://example.com/{n}.png)" for n in range(1, 100))
        for shown in (f"```\n{links}\n```\n", f"{images}\n"):
            answer = f"{shown}They closed [100](https://example.com/count) tickets."
            assert replayable_answer(answer) == answer

    def test_several_short_numbers_are_a_citation_and_a_spaced_figure_is_not(self) -> None:
        page = "https://app.test/record/r-1/preview"
        assert replayable_answer(f"Fact [1 2]({page}).") == "Fact."
        assert replayable_answer(f"They sold [10 000]({page}) units.") == "They sold 10 000 units."
        hours = "Support is open [24 7](https://acme.example/support)."
        assert replayable_answer(hours) == hours

    def test_a_badge_numbered_over_99_goes_and_a_figure_stays(self) -> None:
        for page in ("https://example.com/page", "https://app.test/record/r-1/preview"):
            badges = " ".join(f"[{n}]({page}?{n})" for n in range(1, 102))
            assert replayable_answer(f"Sources {badges}.") == "Sources."
            kept = replayable_answer(f"They closed [527]({page}) tickets [1]({page}).")
            assert "527" in kept and "[1]" not in kept

    def test_an_unclosed_fence_keeps_the_rest_as_code(self) -> None:
        answer = f"Text [1]({_LINK}).\n```\ncode [1]({_LINK})"
        assert replayable_answer(answer) == f"Text.\n```\ncode [1]({_LINK})"
