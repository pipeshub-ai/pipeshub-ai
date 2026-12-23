"""`AnswerFinalizer` (`app/agents/agent_loop/respond.py`) — deterministic,
no-LLM post-processing of the agent's OWN final-turn answer. Validates that
it: never calls an LLM (all post-processing is pure Python), emits a single
full-text fallback `answer_chunk` only when nothing (or the wrong thing) was
already streamed live by `TerminalAnswerStreamer`, and correctly handles
completion_data shape and the empty-answer / agent-failure fallback paths."""

from __future__ import annotations

import asyncio

from app.agents.agent_loop.error_classification import _USER_MESSAGES
from app.agents.agent_loop.hooks.citations import CitationCollector
from app.agents.agent_loop.respond import AnswerFinalizer
from app.utils.conversation_tasks import pop_tasks, register_task
from tests.unit.agents.adapter.conftest import make_context


class _RecordingSink:
    def __init__(self) -> None:
        self.events: list[dict] = []

    async def write(self, event: dict) -> bool:
        self.events.append(event)
        return True


class TestErrorPath:
    async def test_agent_failure_emits_error_and_returns_error_response(self) -> None:
        context = make_context()
        finalizer = AnswerFinalizer(context, CitationCollector(context))
        sink = _RecordingSink()

        result = await finalizer.run(agent_success=False, agent_error="tool exploded", event_sink=sink)

        assert result["answer"] == _USER_MESSAGES["unknown"]
        assert result["answerMatchType"] == "Error"
        assert result["errorCode"] == "unknown"
        event_types = [e["event"] for e in sink.events]
        assert event_types == ["complete"]
        assert context.tool_state["response"] == result["answer"]

    async def test_agent_failure_with_no_error_message_uses_generic_text(self) -> None:
        context = make_context()
        finalizer = AnswerFinalizer(context, CitationCollector(context))
        sink = _RecordingSink()

        result = await finalizer.run(agent_success=False, agent_error=None, event_sink=sink)

        assert result["errorCode"] == "unknown"
        assert result["answer"] == _USER_MESSAGES["unknown"]

    async def test_agent_failure_classifies_rate_limit_error(self) -> None:
        """LLM 429s (see `error_classification.py`) must surface as a
        distinct `errorCode` with a friendly, non-technical message —
        regression guard for the raw `LLM call failed: ... 429 ...` dump
        this classification replaced."""
        context = make_context()
        finalizer = AnswerFinalizer(context, CitationCollector(context))
        sink = _RecordingSink()

        result = await finalizer.run(
            agent_success=False,
            agent_error="LLM call failed: LangChain transport error (complete): Error code: 429 - rate limit exceeded",
            event_sink=sink,
        )

        assert result["errorCode"] == "rate_limit"
        assert result["answer"] == _USER_MESSAGES["rate_limit"]

    async def test_agent_failure_surfaces_invalid_request_provider_message(self) -> None:
        context = make_context()
        finalizer = AnswerFinalizer(context, CitationCollector(context))
        sink = _RecordingSink()

        result = await finalizer.run(
            agent_success=False,
            agent_error=(
                "LangChain transport error (stream): Error code: 400 - "
                "{'error': {'message': 'invalid Qwen3.8 reasoning_effort', "
                "'type': 'invalid_request_error'}}"
            ),
            event_sink=sink,
        )

        assert result["errorCode"] == "invalid_request"
        assert result["answer"] == (
            "The AI model rejected this request: invalid Qwen3.8 reasoning_effort"
        )
        assert result["errorDetail"] == "invalid Qwen3.8 reasoning_effort"

    async def test_a_used_up_budget_answers_with_the_providers_reason_beside_its_code(self) -> None:
        """The web app words the code itself; `errorDetail` is what it shows after those words, so the person sees
        what the provider said was wrong (here, which limit), with links and account ids removed."""
        context = make_context()
        finalizer = AnswerFinalizer(context, CitationCollector(context))
        sink = _RecordingSink()

        result = await finalizer.run(
            agent_success=False,
            agent_error=(
                "LLM call failed: OpenAI API error (complete): Error code: 429 - {'error': {'message': "
                "'You exceeded your current quota for organization org-AbC123xyz, please check your plan and billing "
                "details. See https://platform.openai.com/docs/guides/error-codes.', 'type': 'insufficient_quota'}}"
            ),
            event_sink=sink,
        )

        assert result["errorCode"] == "quota_exceeded"
        assert result["answer"] == _USER_MESSAGES["quota_exceeded"]
        assert result["errorDetail"].startswith("You exceeded your current quota")
        assert "org-AbC123xyz" not in result["errorDetail"]
        assert "platform.openai.com" not in result["errorDetail"]
        completion = next(e["data"] for e in sink.events if e["event"] == "complete")
        assert completion["errorDetail"] == result["errorDetail"]

    async def test_a_rejected_key_answers_with_its_codes_words_alone(self) -> None:
        """A provider can quote the rejected key back, in a shape no mask knows: the answer carries no detail."""
        context = make_context()
        finalizer = AnswerFinalizer(context, CitationCollector(context))
        sink = _RecordingSink()

        result = await finalizer.run(
            agent_success=False,
            agent_error=(
                "LLM call failed: Error code: 401 - {'error': {'message': 'Incorrect API key provided: abc.def.ghi.', "
                "'code': 'invalid_api_key'}}"
            ),
            event_sink=sink,
        )

        assert result["errorCode"] == "auth_error"
        assert result["answer"] == _USER_MESSAGES["auth_error"]
        assert "errorDetail" not in result

    async def test_a_rejected_key_that_reads_as_too_large_keeps_the_canned_words(self) -> None:
        """A key named like a too-large hint makes a 401 read as request_too_large, whose answer otherwise quotes the
        provider: here neither the answer nor its detail carries the provider's text."""
        context = make_context()
        finalizer = AnswerFinalizer(context, CitationCollector(context))
        sink = _RecordingSink()

        result = await finalizer.run(
            agent_success=False,
            agent_error=(
                "LLM call failed: Error code: 401 - {'error': {'message': 'Incorrect API key provided: "
                "context_length_exceeded.', 'code': 'invalid_api_key'}}"
            ),
            event_sink=sink,
        )

        assert result["errorCode"] == "request_too_large"
        assert result["answer"] == _USER_MESSAGES["request_too_large"]
        assert "errorDetail" not in result

    async def test_a_passing_failure_carries_no_detail(self) -> None:
        context = make_context()
        finalizer = AnswerFinalizer(context, CitationCollector(context))
        sink = _RecordingSink()

        result = await finalizer.run(
            agent_success=False,
            agent_error=(
                "LLM call failed: Error code: 429 - {'error': {'message': 'Your requests to gpt-5.4 have "
                "exceeded rate limit.'}}"
            ),
            event_sink=sink,
        )

        assert result["errorCode"] == "rate_limit"
        assert "errorDetail" not in result

    async def test_a_model_call_that_never_connected_carries_no_detail(self) -> None:
        """A timeout, cut-off or unreachable model is answered from the run's code: waiting fixes it, so no provider
        text rides along even when the error text holds a body that would otherwise give one."""
        context = make_context()
        finalizer = AnswerFinalizer(context, CitationCollector(context))
        sink = _RecordingSink()

        result = await finalizer.run(
            agent_success=False,
            agent_error=(
                "LLM call failed: Error code: 429 - {'error': {'message': 'You exceeded your current quota, please "
                "check your plan and billing details.', 'type': 'insufficient_quota'}}"
            ),
            agent_error_code="model_unreachable",
            event_sink=sink,
        )

        assert result["errorCode"] == "model_unreachable"
        assert "errorDetail" not in result


def _failure_line(context: object) -> tuple:
    """The finalizer's own failure line: DEBUG, since `agent_turn.end` says why at INFO."""
    calls = [
        c.args for c in context.logger.debug.call_args_list
        if c.args and str(c.args[0]).startswith("AnswerFinalizer: agent run failed")
    ]
    assert len(calls) == 1, calls
    context.logger.error.assert_not_called()
    return calls[0]


class TestModelCallFailure:
    async def test_unclassified_model_call_failure_is_logged_and_named(self) -> None:
        context = make_context(conversation_id="conv-1", run_id="run-1")
        finalizer = AnswerFinalizer(context, CitationCollector(context))
        sink = _RecordingSink()

        result = await finalizer.run(
            agent_success=False,
            agent_error="LLM call failed: LangChain transport error (stream): APIError: upstream hiccup",
            event_sink=sink,
        )

        assert result["errorCode"] == "unknown"
        assert result["answer"] != _USER_MESSAGES["unknown"]
        assert "AI model" in result["answer"]
        assert [e["event"] for e in sink.events] == ["complete"]
        logged = _failure_line(context)
        assert "unknown" in logged
        assert "conv-1" in logged and "run-1" in logged and "org-1" in logged
        assert "APIError: upstream hiccup" in logged[-1]

    async def test_logged_error_masks_urls_and_account_ids(self) -> None:
        context = make_context()
        finalizer = AnswerFinalizer(context, CitationCollector(context))

        await finalizer.run(
            agent_success=False,
            agent_error=(
                "LLM call failed: LangChain transport error (stream): APIError: 403 for "
                "https://generativelanguage.googleapis.com/v1/models?key=AIzaSECRET in org-abc12345"
            ),
            event_sink=_RecordingSink(),
        )

        logged = _failure_line(context)[-1]
        assert "AIzaSECRET" not in logged
        assert "org-abc12345" not in logged
        assert "APIError: 403 for [url]" in logged

    async def test_content_filter_refusal_is_logged_and_explained(self) -> None:
        context = make_context()
        finalizer = AnswerFinalizer(context, CitationCollector(context))
        sink = _RecordingSink()

        result = await finalizer.run(
            agent_success=False,
            agent_error=(
                "LLM call failed: LangChain transport error (stream): "
                "ContentFilterFinishReasonError: Could not parse response content as "
                "the request was rejected by the content filter"
            ),
            event_sink=sink,
        )

        assert result["errorCode"] == "content_filter"
        assert result["answer"] == _USER_MESSAGES["content_filter"]
        assert "content_filter" in _failure_line(context)


class TestSuccessPath:
    async def test_streamed_answer_matches_agent_output_emits_authoritative_chunk_then_complete(self) -> None:
        """When `TerminalAnswerStreamer` already streamed the text live, the
        finalizer still emits one authoritative `answer_chunk` (confidence-
        stripped, task-marker-appended) so the streaming state is fully
        corrected before `complete`. The `chunk` field is empty (content was
        already streamed), `accumulated` carries the finalized text."""
        context = make_context()
        finalizer = AnswerFinalizer(context, CitationCollector(context))
        sink = _RecordingSink()

        result = await finalizer.run(
            agent_success=True, agent_error=None, agent_output="The answer is 42.",
            event_sink=sink, streamed_answer="The answer is 42.",
        )

        assert result["answer"] == "The answer is 42."
        assert result["citations"] == []
        assert context.tool_state["completion_data"] == result
        event_types = [e["event"] for e in sink.events]
        assert event_types == ["answer_chunk", "complete"]
        assert sink.events[0]["data"]["chunk"] == ""
        assert sink.events[0]["data"]["accumulated"] == "The answer is 42."

    async def test_mismatched_streamed_answer_emits_single_fallback_chunk(self) -> None:
        """Nothing was live-streamed for the terminal turn (streaming
        disabled, or produced no text) — the final text must still reach
        the client, as ONE full-text chunk rather than a per-word replay."""
        context = make_context()
        finalizer = AnswerFinalizer(context, CitationCollector(context))
        sink = _RecordingSink()

        result = await finalizer.run(
            agent_success=True, agent_error=None, agent_output="final answer",
            event_sink=sink, streamed_answer="",
        )

        assert result["answer"] == "final answer"
        event_types = [e["event"] for e in sink.events]
        assert event_types == ["answer_chunk", "complete"]
        assert sink.events[0]["data"]["accumulated"] == "final answer"

    async def test_none_agent_output_falls_back_to_default_response(self) -> None:
        context = make_context()
        finalizer = AnswerFinalizer(context, CitationCollector(context))
        sink = _RecordingSink()

        result = await finalizer.run(agent_success=True, agent_error=None, agent_output=None, event_sink=sink)

        assert result["answerMatchType"] == "Fallback Response"

    async def test_empty_answer_falls_back_to_default_response(self) -> None:
        context = make_context()
        finalizer = AnswerFinalizer(context, CitationCollector(context))
        sink = _RecordingSink()

        result = await finalizer.run(
            agent_success=True, agent_error=None, agent_output="", event_sink=sink,
        )

        assert result["answerMatchType"] == "Fallback Response"
        event_types = [e["event"] for e in sink.events]
        assert event_types == ["answer_chunk", "complete"]

    async def test_empty_answer_still_counts_as_an_answer_in_telemetry(self) -> None:
        """The user received something, sourceless. Leaving the fallback out
        would make the answers-with-sources ratio look better than it is."""
        from app.plugins.telemetry.event_buffer import event_buffer

        event_buffer.drain()
        context = make_context()
        finalizer = AnswerFinalizer(context, CitationCollector(context))

        await finalizer.run(
            agent_success=True, agent_error=None, agent_output="", event_sink=_RecordingSink(),
        )

        recorded = [e for e in event_buffer.drain() if e["event"] == "answer_generated"]
        assert len(recorded) == 1
        assert recorded[0]["props"]["citation_count"] == 0

    async def test_confidence_trailer_only_answer_falls_back_to_default_response(self) -> None:
        """The model's whole answer is the confidence trailer it was told to
        append — non-empty raw, but nothing survives the strip. Node rejects an
        empty answer outright, so `answer: ""` turned a finished run into
        RUN_ERROR and a `Failed` conversation."""
        context = make_context()
        finalizer = AnswerFinalizer(context, CitationCollector(context))
        sink = _RecordingSink()

        result = await finalizer.run(
            agent_success=True, agent_error=None, agent_output="---\nConfidence: Low",
            event_sink=sink,
        )

        assert result["answer"] == "I wasn't able to generate a response. Please try rephrasing."
        assert sink.events[0]["data"]["accumulated"] == result["answer"]

    async def test_needs_input_empty_output_skips_fallback(self) -> None:
        context = make_context()
        finalizer = AnswerFinalizer(context, CitationCollector(context))
        sink = _RecordingSink()

        result = await finalizer.run(
            agent_success=True,
            agent_error=None,
            agent_output="",
            event_sink=sink,
            agent_needs_input="Waiting for user answers",
        )

        assert result["answer"] == ""
        assert result["status"] == "waiting_input"
        assert "I wasn't able" not in (result.get("answer") or "")
        assert all(e["event"] != "answer_chunk" or not (e.get("data") or {}).get("accumulated") for e in sink.events)

    async def test_needs_input_delivers_the_files_the_run_made(self) -> None:
        """Left behind, they would land in the next answer in this chat."""
        async def _file() -> dict:
            return {"type": "artifacts", "artifacts": [{"fileName": "report.csv", "mimeType": "text/csv", "recordId": "rec-1"}]}

        context = make_context(conversation_id="conv-1")
        register_task("conv-1", asyncio.create_task(_file()))
        finalizer = AnswerFinalizer(context, CitationCollector(context))

        result = await finalizer.run(
            agent_success=True, agent_error=None, agent_output="", event_sink=_RecordingSink(),
            agent_needs_input="Waiting for user answers",
        )

        assert result["status"] == "waiting_input"
        assert "::artifact[report.csv](record:rec-1)" in result["answer"]
        assert context.tool_state["response"] == result["answer"]
        assert pop_tasks("conv-1") == []

    async def test_empty_output_keeps_streamed_follow_up(self) -> None:
        context = make_context()
        finalizer = AnswerFinalizer(context, CitationCollector(context))
        sink = _RecordingSink()

        result = await finalizer.run(
            agent_success=True,
            agent_error=None,
            agent_output="",
            event_sink=sink,
            streamed_answer="Busy but manageable — try batching the next three tasks.",
        )

        assert result["answer"] == "Busy but manageable — try batching the next three tasks."
        assert "wasn't able" not in result["answer"]

    async def test_needs_input_does_not_drop_streamed_follow_up(self) -> None:
        context = make_context()
        context.tool_state["ask_user_question_resume"] = True
        finalizer = AnswerFinalizer(context, CitationCollector(context))
        sink = _RecordingSink()

        result = await finalizer.run(
            agent_success=True,
            agent_error=None,
            agent_output="",
            event_sink=sink,
            streamed_answer="Here is the follow-up after your selection.",
            agent_needs_input="Waiting for user answers",
        )

        assert result["answer"] == "Here is the follow-up after your selection."
        assert result.get("status") != "waiting_input"

    async def test_first_ask_needs_input_ignores_streamed_narration(self) -> None:
        context = make_context()
        finalizer = AnswerFinalizer(context, CitationCollector(context))
        sink = _RecordingSink()

        result = await finalizer.run(
            agent_success=True,
            agent_error=None,
            agent_output="",
            event_sink=sink,
            streamed_answer="Let me ask you a quick question.",
            agent_needs_input="Waiting for user answers",
        )

        assert result["answer"] == ""
        assert result["status"] == "waiting_input"

    async def test_post_normalization_fallback_resets_answer_metadata(self) -> None:
        """Same strip-to-nothing path, but with a confidence the fallback has
        to overwrite: the parsed `High` described the answer just discarded, so
        shipping it (or its citations) alongside the fallback text advertises
        a confident, sourced answer the user never sees."""
        context = make_context()
        finalizer = AnswerFinalizer(context, CitationCollector(context))
        sink = _RecordingSink()

        result = await finalizer.run(
            agent_success=True, agent_error=None, agent_output="---\nConfidence: High",
            event_sink=sink,
        )

        assert result["answerMatchType"] == "Fallback Response"
        assert result["confidence"] == "Low"
        assert result["citations"] == []
        assert sink.events[0]["data"]["confidence"] == "Low"
        assert sink.events[0]["data"]["citations"] == []

    async def test_exception_during_finalization_yields_error_response(self) -> None:
        context = make_context()
        finalizer = AnswerFinalizer(context, CitationCollector(context))
        sink = _RecordingSink()

        # `CitationCollector.citation_ref_mapper` normally returns `None` or
        # a `CitationRefMapper`; force a broken shape (no `.ref_to_url`) to
        # exercise the class's own exception -> error-response fallback.
        context.tool_state["citation_ref_mapper"] = object()

        result = await finalizer.run(
            agent_success=True, agent_error=None, agent_output="hi", event_sink=sink,
            streamed_answer="",
        )

        assert result["answerMatchType"] == "Error"
        assert result["answer"] == _USER_MESSAGES["unknown"]

    async def test_citations_and_confidence_normalized_from_agent_output(self) -> None:
        context = make_context()
        finalizer = AnswerFinalizer(context, CitationCollector(context))
        sink = _RecordingSink()

        result = await finalizer.run(
            agent_success=True, agent_error=None,
            agent_output="The answer is 42.\n---\nConfidence: High",
            event_sink=sink, streamed_answer="",
        )

        assert result["answer"] == "The answer is 42."
        assert result["confidence"] == "High"
        assert result["citations"] == []
        # The old structured-JSON-only fields no longer appear on the
        # success path (see respond.py's module docstring).
        assert "referenceData" not in result

    async def test_answer_chunk_carries_citations_and_confidence(self) -> None:
        context = make_context()
        finalizer = AnswerFinalizer(context, CitationCollector(context))
        sink = _RecordingSink()

        await finalizer.run(
            agent_success=True, agent_error=None,
            agent_output="42.\n---\nConfidence: Medium",
            event_sink=sink, streamed_answer="",
        )

        chunk_event = next(e for e in sink.events if e["event"] == "answer_chunk")
        assert chunk_event["data"]["confidence"] == "Medium"
        assert chunk_event["data"]["citations"] == []


class TestWebCitationsFromToolState:
    """`web_records` now lives directly on `tool_state` (populated by
    `WebToolAdapter.execute()` — see `web_tool_adapter.py`), and
    `CitationCollector.web_records` exposes it to `_run_success_path` as
    `prior_web_records`. A `[title](url)` markdown link pointing at a
    web_record's URL must resolve into a numbered citation."""

    async def test_markdown_link_to_web_record_url_resolves_to_citation(self) -> None:
        context = make_context()
        context.tool_state["web_records"] = [
            {
                "url": "https://example.com/report",
                "title": "Example Report",
                "content": "Report body text.",
            }
        ]
        finalizer = AnswerFinalizer(context, CitationCollector(context))
        sink = _RecordingSink()

        result = await finalizer.run(
            agent_success=True, agent_error=None,
            agent_output="See [the report](https://example.com/report) for details.",
            event_sink=sink, streamed_answer="",
        )

        assert len(result["citations"]) == 1
        assert "[1]" in result["answer"]


class TestAskUserQuestionFallback:
    async def test_emits_ask_user_question_when_ui_client_and_not_already_emitted(self) -> None:
        context = make_context(has_ui_client=True)
        context.tool_state["all_tool_results"] = [
            {
                "tool_name": "internaltools_ask_user_question",
                "status": "success",
                "result": '{"question": "which one?"}',
            }
        ]
        finalizer = AnswerFinalizer(context, CitationCollector(context))
        sink = _RecordingSink()

        await finalizer.run(
            agent_success=True, agent_error=None, agent_output="42",
            event_sink=sink, streamed_answer="42",
        )

        ask_events = [e for e in sink.events if e["event"] == "ask_user_question"]
        assert len(ask_events) == 1
        tool_data = dict(ask_events[0]["data"]["toolData"])
        assert tool_data.pop("expiresAt").endswith("Z")
        assert tool_data == {"question": "which one?"}
        assert context.tool_state["ask_user_question_emitted"] is True

    async def test_skips_when_already_emitted(self) -> None:
        context = make_context(has_ui_client=True)
        context.tool_state["ask_user_question_emitted"] = True
        context.tool_state["all_tool_results"] = [
            {
                "tool_name": "internaltools_ask_user_question",
                "status": "success",
                "result": "{}",
            }
        ]
        finalizer = AnswerFinalizer(context, CitationCollector(context))
        sink = _RecordingSink()

        await finalizer.run(
            agent_success=True, agent_error=None, agent_output="42",
            event_sink=sink, streamed_answer="42",
        )

        assert not [e for e in sink.events if e["event"] == "ask_user_question"]

    async def test_a_refused_question_sends_no_card(self) -> None:
        """Seen live: a call refused by validation came back as a card event carrying the error text,
        and the web app drops the answer it is streaming when a card event arrives."""
        context = make_context(has_ui_client=True)
        context.tool_state["all_tool_results"] = [{
            "tool_name": "internaltools__ask_user_question", "status": "error",
            "result": "ask_user_question was not shown: give at least 2 concrete options.",
        }]
        finalizer = AnswerFinalizer(context, CitationCollector(context))
        sink = _RecordingSink()

        result = await finalizer.run(
            agent_success=True, agent_error=None, agent_output="Atlas ships on 15 December 2026.",
            event_sink=sink, streamed_answer="Atlas ships on 15 December 2026.",
        )

        assert not [e for e in sink.events if e["event"] == "ask_user_question"]
        assert result["answer"] == "Atlas ships on 15 December 2026."
        assert not context.tool_state.get("ask_user_question_emitted")


class TestFailureAnswerIsNotStreamed:
    """A failure's text is written for the person who asked (A2-22). Streamed as answer text it would reach the chat's
    other readers, who get every frame of the transcript live, before the saved row is projected for them."""

    async def test_a_refusal_mid_run_comes_whole_in_the_final_frame_and_never_as_text(self) -> None:
        context = make_context()
        finalizer = AnswerFinalizer(context, CitationCollector(context))
        sink = _RecordingSink()

        result = await finalizer.run(
            agent_success=False, agent_error="Something failed inside the model call", agent_output=None,
            event_sink=sink, streamed_answer="",
        )

        assert result["answerMatchType"] == "Error"
        assert result["answer"]
        assert [e["event"] for e in sink.events] == ["complete"]
        assert sink.events[0]["data"]["answer"] == result["answer"]


class TestCancelledPath:
    """`agent_cancelled=True` (Stop Generation, Phase 3b) — must persist
    whatever text was already streamed as a first-class `status: "stopped"`
    answer, never the generic error/apology text `_emit_error_response`/
    `_run_success_path`'s empty-answer fallback would otherwise produce."""

    async def test_cancelled_with_partial_text_persists_it_with_stopped_status(self) -> None:
        context = make_context()
        finalizer = AnswerFinalizer(context, CitationCollector(context))
        sink = _RecordingSink()

        result = await finalizer.run(
            agent_success=False, agent_error="Cancelled", agent_output=None,
            event_sink=sink, streamed_answer="Here is the partial answer",
            agent_cancelled=True,
        )

        assert result["status"] == "stopped"
        assert result["answer"] == "Here is the partial answer"
        assert result["citations"] == []
        assert context.tool_state["completion_data"] == result
        event_types = [e["event"] for e in sink.events]
        assert event_types == ["answer_chunk", "complete"]
        assert sink.events[0]["data"]["accumulated"] == "Here is the partial answer"

    async def test_stopped_answer_saves_a_closed_diff_with_recounted_headers(self) -> None:
        # The live display repairs a closed diff block; the saved stopped answer must not bring the miscount back.
        context = make_context()
        finalizer = AnswerFinalizer(context, CitationCollector(context))
        streamed = "Fix:\n\n```diff\n--- a/f.py\n+++ b/f.py\n@@ -1,9 +1,9 @@\n a\n-b\n+c\n```\n\nNext I"

        result = await finalizer.run(
            agent_success=False, agent_error="Cancelled", agent_output=None,
            event_sink=_RecordingSink(), streamed_answer=streamed, agent_cancelled=True,
        )

        assert result["status"] == "stopped"
        assert "@@ -1,2 +1,2 @@" in result["answer"] and "@@ -1,9 +1,9 @@" not in result["answer"]

    async def test_cancelled_before_any_text_streamed_persists_an_empty_answer_not_a_fallback(
        self,
    ) -> None:
        """Cancelled during "Thinking", before the first token — this must
        NOT fall through to `_EMPTY_ANSWER_FALLBACK`'s apologetic text (the
        branch an empty `agent_output` takes on the success path): Node's
        save path already treats an empty answer as valid exactly when
        `status == "stopped"` (see `_run_cancelled_path`'s docstring)."""
        context = make_context()
        finalizer = AnswerFinalizer(context, CitationCollector(context))
        sink = _RecordingSink()

        result = await finalizer.run(
            agent_success=False, agent_error="Cancelled", agent_output=None,
            event_sink=sink, streamed_answer="",
            agent_cancelled=True,
        )

        assert result["status"] == "stopped"
        assert result["answer"] == ""

    async def test_stopped_answer_with_text_counts_as_a_stopped_answer_in_telemetry(self) -> None:
        from app.plugins.telemetry.event_buffer import event_buffer

        event_buffer.drain()
        context = make_context()
        finalizer = AnswerFinalizer(context, CitationCollector(context))

        result = await finalizer.run(
            agent_success=False, agent_error="Cancelled", agent_output=None,
            event_sink=_RecordingSink(), streamed_answer="Here is the partial answer",
            agent_cancelled=True,
        )

        recorded = [e for e in event_buffer.drain() if e["event"] == "answer_generated"]
        assert len(recorded) == 1
        assert recorded[0]["props"]["stopped"] is True
        assert recorded[0]["props"]["citation_count"] == len(result["citations"])

    async def test_stop_before_any_text_is_not_counted_as_an_answer(self) -> None:
        from app.plugins.telemetry.event_buffer import event_buffer

        event_buffer.drain()
        context = make_context()
        finalizer = AnswerFinalizer(context, CitationCollector(context))

        await finalizer.run(
            agent_success=False, agent_error="Cancelled", agent_output=None,
            event_sink=_RecordingSink(), streamed_answer="",
            agent_cancelled=True,
        )

        assert [e for e in event_buffer.drain() if e["event"] == "answer_generated"] == []

    async def test_agent_cancelled_takes_precedence_over_agent_success_false(self) -> None:
        """`Agent.fail(..., status="cancelled")` sets `success=False` with a
        generic `error="Cancelled"` — indistinguishable from a real failure
        by those two fields alone. `agent_cancelled` must still route to the
        cancelled branch, never `_emit_error_response`'s generic error text."""
        context = make_context()
        finalizer = AnswerFinalizer(context, CitationCollector(context))
        sink = _RecordingSink()

        result = await finalizer.run(
            agent_success=False, agent_error="Cancelled", agent_output=None,
            event_sink=sink, streamed_answer="partial",
            agent_cancelled=True,
        )

        assert result["status"] == "stopped"
        assert "errorCode" not in result
        assert result["answer"] == "partial"

    async def test_reasoning_turns_are_still_attached_when_cancelled(self) -> None:
        context = make_context()
        finalizer = AnswerFinalizer(context, CitationCollector(context))
        sink = _RecordingSink()

        result = await finalizer.run(
            agent_success=False, agent_error="Cancelled", agent_output=None,
            event_sink=sink, streamed_answer="partial",
            reasoning_turns=[{"turn": 1, "content": "thinking..."}],
            agent_cancelled=True,
        )

        assert result["status"] == "stopped"
        assert "reasoning" in result


class TestBudgetRefusal:
    async def test_a_gateway_402_budget_refusal_answers_with_the_usage_limit_not_a_generic_failure(self) -> None:
        """The Gemini SDK flattens the gateway's top-level body into ``402 None. {...}`` (no ``Error code:``)."""
        context = make_context()
        finalizer = AnswerFinalizer(context, CitationCollector(context))
        sink = _RecordingSink()

        result = await finalizer.run(
            agent_success=False,
            agent_error=(
                "LLM call failed: LangChain transport error (complete): 402 None. {'type': 'budget_exceeded', "
                "'message': 'model_config * on gemini budget exceeded: 100.0048 >= 100.0000 dollars'}"
            ),
            event_sink=sink,
        )

        assert result["errorCode"] == "budget_exceeded"
        assert "usage limit" in result["answer"]
        assert result["answer"] != _USER_MESSAGES["unknown"]


_MISCOUNTED_DIFF = "```diff\n--- a/f.py\n+++ b/f.py\n@@ -1,7 +1,9 @@\n a\n-b\n+c\n d\n```"
_RECOUNTED_DIFF = "```diff\n--- a/f.py\n+++ b/f.py\n@@ -1,3 +1,3 @@\n a\n-b\n+c\n d\n```"


class TestDiffBlocksInTheAnswer:
    async def test_miscounted_hunk_header_is_recounted_in_answer_parts_and_complete_event(self) -> None:
        """The answer a person copies (complete event, saved parts) carries a diff git can apply, even when the model
        miscounted its hunk header: only the counts change."""
        context = make_context()
        finalizer = AnswerFinalizer(context, CitationCollector(context))
        sink = _RecordingSink()
        answer = f"Fix:\n\n{_MISCOUNTED_DIFF}"

        result = await finalizer.run(
            agent_success=True, agent_error=None, agent_output=answer, event_sink=sink, streamed_answer=answer,
        )

        assert result["answer"] == f"Fix:\n\n{_RECOUNTED_DIFF}"
        complete = next(e for e in sink.events if e["event"] == "complete")
        assert complete["data"]["answer"] == result["answer"]
        final_parts = [p for p in result.get("parts") or [] if p.get("type") == "text" and p.get("isFinal")]
        assert all(_RECOUNTED_DIFF in p["content"] for p in final_parts)
