"""`AnswerFinalizer`: deterministic, no-LLM post-processing of the agent's
own final-turn answer for the agent-loop path (originally Phase 6 of the
migration, as `RespondPipeline`; shrunk in the "no separate responder"
fix below).

Originally (`RespondPipeline`, pre-migration) this ran a SECOND LLM call
after `agent.run()` returned, rebuilding a separate text-only conversation
from `tool_state["all_tool_results"]` (`create_response_messages`/
`build_response_prompt`) so a fresh model call could produce the
citation-aware JSON answer. That lost the ReAct loop's own multi-turn
tool-calling context and its own reasoning about the tool results it had
just gathered, and paid for a whole extra model round-trip to re-derive an
answer the agent had, in effect, already written.

Fix #1 (see the "RespondPipeline separate conversation" item in the Opik
tracing/agent-loop-fixes plan — Scoped Option A): `agent.run()`'s ReAct loop
produces the user-facing answer directly — its terminal turn's plain text
(`AgentResult.output`) — using the SAME tool-calling conversation and the
SAME citation-formatting instructions (`prompt_builder.py`'s
`_CITATION_RULES`) this module used to reproduce from scratch.

Fix #2 (live streaming): that terminal turn's text is now streamed to the
client AS IT GENERATES by `answer_streamer.py::TerminalAnswerStreamer`,
consuming `Agent.stream(goal)`'s real per-token events — see
`stream_bridge.py`. This class no longer streams anything itself; its only
remaining job is the deterministic, non-LLM part every path still needs
once the run is over: normalizing `[source](refN)`/URL markers in the
already-produced text into structured `citations` (via
`utils/citations.py::normalize_citations_and_chunks`), emitting the terminal
`complete` event, and the error/empty-answer/`ask_user_question` fallback
shapes. `streamed_answer` (what `TerminalAnswerStreamer` actually put on
screen) is compared against `AgentResult.output` so the one edge case where
they can diverge — nothing streamed for the terminal turn, or a "degraded"
max_turns answer pulled from an earlier turn (see
`agent_loop_lib/agent/loops.py::_finish_after_max_turns`) — still reaches
the client, as a single full-text `answer_chunk` fallback instead of a
second per-token replay.

Trade-off accepted with this design: no more structured
`answerMatchType`/`referenceData` JSON contract on the success path (the
frontend response shape changes accordingly — see the plan), and current-turn
attachments are no longer resolved into multimodal blocks here (they used to
be injected right before the old second LLM call via `_ensure_attachment_
blocks`/`_inject_attachment_blocks`). Attachment handling is now in
``hooks/attachment_resolver.py``: ``resolve_attachments_for_goal``
reads the already-uploaded record from blob and populates citation maps
on the first turn, and ``attachment_rehydration`` (PRE_TURN hook)
re-populates citation maps on follow-up turns.
``shape_image_injection`` (PRE_MODEL hook) injects ``ImagePart`` objects
into the initial ``UserMessage`` when the LLM supports vision.

Deliberately NOT ported: `respond_node`'s `execution_plan.can_answer_directly`
direct-answer fast path, its `reflection_decision == "respond_clarify"`
branch, and its sub-agent-analysis fast path. All three are driven by state
fields only the LangGraph planner/reflect nodes ever populate
(`execution_plan`, `reflection`, `sub_agent_analyses`) — agent-loop's ReAct
loop has no planner or reflection node, so those fields are never set on
this path and the branches would be dead code here.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from typing import TYPE_CHECKING, Any

from app import platform_events
from app.agent_loop_lib.transport.opik_tracing import (
    is_opik_configured,
    maybe_start_named_span,
    record_named_span_output,
)
from app.agents.agent_loop.answer_choices import offer_answer_choices
from app.agents.agent_loop.artifact_provenance import answer_sources_read
from app.agents.agent_loop.error_classification import _USER_MESSAGES, classify_error, error_detail, model_failure_answer
from app.agents.agent_loop import parked_turn
from app.agents.agent_loop.hooks.ask_user_question import _ASK_USER_QUESTION_TOOL_NAMES
from app.agents.agent_loop.hooks.flow_guard import request_label
from app.agents.agent_loop.mcp_sign_in import sign_in_part
from app.agents.agent_loop.not_connected_tools import NEEDED_TOOLS_STATE_KEY
from app.agents.agent_loop.reasoning_persistence import (
    build_reasoning_payload,
    filter_reasoning_parts,
)
from app.agents.agent_loop.tool_approvals import PENDING_MESSAGE, RESUMING
from app.models.citation_source import count_live_citations
from app.modules.agents.qna.helpers import _tool_names_and_results_from_state
from app.modules.retrieval.chosen_records import (
    chosen_records_unavailable,
    with_chosen_records_notice,
)
from app.modules.retrieval.retrieved_review import review_notice_due, with_review_notice
from app.utils.email_domain import domain_from_email
from app.utils.citations import normalize_citations_and_chunks
from app.utils.diff_blocks import repair_diff_blocks
from app.utils.error_class import failure_reason
from app.utils.log_redaction import redact_error_for_log
from app.utils.streaming import parse_confidence_from_answer
from app.utils.text_fragments import split_fragment_directive
from harness_core.contracts.generated.enums import CUT_SHORT_REASONS
from app.utils.error_class import error_text

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from app.agents.agent_loop.context import AgentContext
    from app.agents.agent_loop.hooks.citations import CitationCollector
    from app.modules.agents.event_sink import EventSink

logger = logging.getLogger(__name__)

_EMPTY_ANSWER_FALLBACK = "I wasn't able to generate a response. Please try rephrasing."


def _log_live_citations(log: logging.Logger, citations: list[dict[str, Any]]) -> None:
    live = count_live_citations(citations)
    if live:
        log.info("citations.live_resolved live=%d citations=%d", live, len(citations))


def _tool_names_from_state(state: dict[str, Any]) -> dict[str, Any]:
    """`_tool_names_and_results_from_state` minus the full `tool_results`
    dump — the agent-loop path's own `completion_data` now carries the SAME
    tool activity as bounded `tool_call` parts (see `TranscriptCollector`),
    so resending untruncated external tool payloads over the wire (and,
    from there, into Mongo — nothing downstream persists this key today,
    but shipping it at all defeats "don't store full external tool
    results") is no longer needed. `succeeded_tool_names`/
    `failed_tool_names` are kept — cheap, and still useful without the
    full payload."""
    data = _tool_names_and_results_from_state(state)
    data.pop("tool_results", None)
    return data


class AnswerFinalizer:
    """Normalizes citations on the agent's own final-turn answer, fills in
    the one live-streaming gap (see module docstring), and emits the
    terminal `complete` event. One instance per request, constructed
    BEFORE `agent.run()`/`agent.stream()` starts (its `CitationCollector`
    is a live view `TerminalAnswerStreamer` reads from during the run too
    — see `stream_bridge.py`)."""

    def __init__(self, context: AgentContext, collector: CitationCollector) -> None:
        self._context = context
        self._collector = collector

    def _sources_read(self) -> dict[str, Any]:
        """What the run's tools read, cited or not, for the answer to carry (`sourcesRead`): Node shows another person's
        answer to a reader only when each record is readable to them. An empty list says that they read none; an answer
        without the list is one nobody can say it of. Nothing here reaches the model."""
        return {"sourcesRead": answer_sources_read(self._context.tool_state)}

    def _attach_parts(self, completion_data: dict[str, Any], *, final_text: str | None = None, append: bool = False) -> None:
        """Fills `completion_data["parts"]` from `context.transcript_
        collector` — a no-op for `protocol == "legacy"` (`transcript_
        collector` is `None` there), keeping this additive. `final_text`,
        when given, replaces the collector's last streamed `text` part
        with the citation-normalized/fallback/error text actually being
        sent, so the persisted transcript's final segment always matches
        `completion_data["answer"]` (see `TranscriptCollector.
        replace_final_text`)."""
        # Every way a turn ends passes here; the saved answer keeps the tools it called but couldn't use.
        if needed := self._context.tool_state.get(NEEDED_TOOLS_STATE_KEY):
            completion_data["unavailableTools"] = list(needed)
        collector = self._context.transcript_collector
        if collector is None:
            return
        if final_text is not None:
            if append:
                collector.append_final_text(final_text)
            else:
                collector.replace_final_text(final_text)
        parts = filter_reasoning_parts(collector.parts)
        if (sign_in := sign_in_part(self._context)) is not None:
            parts = [*parts, sign_in]
        # A turn stopped before it showed anything stays empty: the chat drops that row.
        if parts:
            parts = [*parts, *self._context.mcp_unused_notices]
        completion_data["parts"] = parts

    async def run(
        self,
        *,
        agent_success: bool,
        agent_error: str | None,
        event_sink: EventSink,
        agent_output: Any = None,
        streamed_answer: str = "",
        agent_error_code: str | None = None,
        cut_off_answer: str = "",
        reasoning_turns: list[dict[str, Any]] | None = None,
        agent_confidence: str | None = None,
        agent_cancelled: bool = False,
        agent_needs_input: str | None = None,
        truncated_by: str | None = None,
    ) -> dict[str, Any]:
        """Produce `completion_data` from the completed agent run.

        `truncated_by` is `AgentResult.truncated_by` (BUDGETEND): a limit cut
        the run's work short and the answer is what it gathered. It rides on
        the answer as `truncatedBy`, so the chat shows the notice.

        `agent_success`/`agent_error`/`agent_output` come straight off
        `AgentResult.success`/`.error`/`.output` — an agent-loop run failure
        (e.g. hit `max_turns`, transport error) maps to the same
        error-response shape `respond_node` produces for `state.get("error")`.
        `agent_error_code` is `AgentResult.error_code` and `cut_off_answer`
        `TerminalAnswerStreamer.cut_off_answer`: a run that failed because
        its model call timed out keeps the text that call had shown
        (`model_failure_answer`).
        `streamed_answer` is `TerminalAnswerStreamer.streamed_answer` — what,
        if anything, was already shown to the client live during the run.
        `reasoning_turns` is `TerminalAnswerStreamer.reasoning_turns` — see
        `reasoning_persistence.py` for why this only sometimes reaches
        `completion_data`.
        `agent_confidence` is the normalized confidence level from
        `AgentResult.confidence` (populated by `final_answer` when the tool is
        enabled). Takes precedence over the legacy text-trailer parser.

        `agent_cancelled` (Stop Generation, Phase 3b) is `AgentResult.
        cancelled` — an immutable snapshot `Agent.fail(..., status=
        "cancelled")` took the moment the agent loop itself observed
        cancellation, NOT a live re-check of `context.cancellation_token.
        is_cancelled` (a late cancel() arriving after the run already
        finished, successfully or with an unrelated failure, must not
        relabel that outcome "stopped" — see `AgentResult.cancelled`'s
        docstring). Also not derived from `agent_success`/`agent_error`
        directly: `Agent.fail(..., status="cancelled")` still sets
        `success=False` with a generic `error="Cancelled"` string
        `AgentResult` has no OTHER way to distinguish from any other
        failure. Checked BEFORE `agent_success` below: a cancelled run is
        always `agent_success=False` too, but must route to
        `_run_cancelled_path`, never `_emit_error_response` — the run was
        stopped on purpose, not because it failed.
        """
        state = self._context.tool_state
        log = self._context.logger or logger

        if agent_cancelled:
            return await self._run_cancelled_path(
                state, log, event_sink, streamed_answer, reasoning_turns or [],
            )

        if not agent_success:
            error_msg = agent_error or "An error occurred"
            # The turn's `agent_turn.end` (and `llm_call.failed`) already say why, once.
            log.debug(
                "AnswerFinalizer: agent run failed, answering with an error message "
                "(error_code=%s org_id=%s conversation_id=%s run_id=%s): %s",
                classify_error(error_msg)[0], self._context.org_id,
                self._context.conversation_id, self._context.run_id,
                redact_error_for_log(error_msg),
            )
            return await self._emit_error_response(
                error_msg, event_sink=event_sink, error_code=agent_error_code, cut_off_text=cut_off_answer,
            )

        with maybe_start_named_span(
            enabled=is_opik_configured(),
            name="answer_finalizer.finalize",
            span_input={
                "query": state.get("query", ""),
                "agent_output": "" if agent_output is None else str(agent_output),
                "agent_success": agent_success,
            },
        ) as span:
            try:
                result = await self._run_success_path(
                    state, log, event_sink,
                    "" if agent_output is None else str(agent_output),
                    streamed_answer, reasoning_turns or [],
                    agent_confidence=agent_confidence,
                    agent_needs_input=agent_needs_input,
                    truncated_by=truncated_by,
                )
            except Exception as exc:
                log.error("AnswerFinalizer failed: %s", error_text(exc), exc_info=True)
                record_named_span_output(span, {"error": failure_reason(exc)})
                return await self._emit_error_response(
                    "I encountered an issue. Please try again.", event_sink=event_sink
                )
            record_named_span_output(span, result)
            return result

    def _normalize_all_parts_citations(
        self,
        parts: list[dict[str, Any]],
        final_results: list[dict[str, Any]],
        records: list[dict[str, Any]],
        ref_to_url: dict[str, str] | None,
        virtual_record_id_to_result: dict[str, dict[str, Any]],
        web_records: list[dict[str, Any]],
        dropped_before: int = 0,
    ) -> tuple[str, list[dict[str, Any]]]:
        """Normalize citations across ALL text parts for consistent numbering.

        When the model produces multiple text turns (e.g. analysis → tool call
        → summary), citation refs like ``[source](ref2)`` can appear in any
        text part.  Normalizing only the final part would miss citations in
        earlier parts; normalizing each part independently would produce
        inconsistent numbering.  This method combines all text parts, runs
        one ``normalize_citations_and_chunks`` pass, then distributes back,
        returning the final part's text and the unified citation list.
        """
        # A sub-agent's text is drawn with this answer's citations, so its numbers come from the same pass.
        text_entries = list(_text_parts(parts))

        if not text_entries:
            if dropped_before:  # every text part was a citation the turn removed: still one warning for the answer
                normalize_citations_and_chunks(
                    "", final_results, records, ref_to_url=ref_to_url, report_unresolved=True,
                    dropped_before=dropped_before,
                )
            return "", []

        if len(text_entries) == 1 and not text_entries[0][1]:
            part, _ = text_entries[0]
            normalized, citations = normalize_citations_and_chunks(
                part["content"], final_results, records,
                ref_to_url=ref_to_url,
                virtual_record_id_to_result=virtual_record_id_to_result,
                web_records=web_records,
                report_unresolved=True,
                dropped_before=dropped_before,
            )
            part["content"] = normalized
            return normalized, citations

        _rejoin_split_links(text_entries)
        # A boundary no model text can hold: text holding it would shift every later part onto the wrong part.
        delimiter = f"\n\n\u00a7\u00a7PART_BOUNDARY_{uuid.uuid4().hex}\u00a7\u00a7\n\n"
        combined = delimiter.join(part["content"] for part, _ in text_entries)

        normalized_combined, citations = normalize_citations_and_chunks(
            combined, final_results, records,
            ref_to_url=ref_to_url,
            virtual_record_id_to_result=virtual_record_id_to_result,
            web_records=web_records,
            report_unresolved=True,
            dropped_before=dropped_before,
        )

        segments = normalized_combined.split(delimiter)
        if len(segments) != len(text_entries):
            # The one pass joined two parts' text: every part on its own instead, numbered as one answer.
            return _number_each_part(text_entries, lambda text: normalize_citations_and_chunks(
                text, final_results, records,
                ref_to_url=ref_to_url,
                virtual_record_id_to_result=virtual_record_id_to_result,
                web_records=web_records,
            ))
        all_segments: list[str] = []
        for seg_idx, (part, nested) in enumerate(text_entries):
            part["content"] = segments[seg_idx]
            if not nested:
                all_segments.append(segments[seg_idx])

        return "\n\n".join(all_segments), citations

    def _cite_parts(self, parts: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
        """The citations of an ending that has no answer of its own: those of the texts written before it. They stay
        in the saved message, and its citations decide who may still read them."""
        # The final part holds our own words, and the file cards of the run: nothing here may rewrite it.
        parts = [p for p in parts or [] if not p.get("isFinal")]
        if not parts:
            return []
        from app.utils.streaming import strip_llm_authored_markers_in_parts

        strip_llm_authored_markers_in_parts(parts)
        ref_mapper = self._collector.citation_ref_mapper
        removed = _keep_turn_citations_in_parts(parts, ref_mapper, self._context)
        _, citations = self._normalize_all_parts_citations(
            parts, self._collector.final_results, self._collector.tool_records,
            ref_mapper.ref_to_url if ref_mapper is not None else None,
            self._collector.virtual_records, self._collector.web_records, dropped_before=removed,
        )
        return citations

    async def _run_success_path(
        self,
        state: dict[str, Any],
        log: logging.Logger,
        event_sink: EventSink,
        agent_output: str,
        streamed_answer: str,
        reasoning_turns: list[dict[str, Any]],
        agent_confidence: str | None = None,
        agent_needs_input: str | None = None,
        truncated_by: str | None = None,
    ) -> dict[str, Any]:
        streamed = (streamed_answer or "").strip()
        is_resume = bool(state.get("ask_user_question_resume") or state.get(RESUMING))
        if (
            not (agent_output or "").strip()
            and streamed
            and streamed != _EMPTY_ANSWER_FALLBACK
            and (is_resume or not agent_needs_input)
        ):
            # Resume can stream a follow-up while result.output stays empty.
            agent_output = streamed

        if (not agent_output or not agent_output.strip()) and agent_needs_input:
            answer = ""
            if self._context.conversation_id:
                from app.utils.conversation_tasks import await_and_collect_results
                from app.utils.streaming import _append_task_markers

                # The files this run made come with its question; no later run collects them.
                answer = _append_task_markers(answer, await await_and_collect_results(self._context.conversation_id))
            waiting_response: dict[str, Any] = {"answer": answer, "citations": [], "status": "waiting_input"}
            waiting_response.update(_tool_names_from_state(state))
            waiting_response.update(self._sources_read())
            self._attach_parts(waiting_response, final_text=answer)
            waiting_response["citations"] = self._cite_parts(waiting_response.get("parts"))
            await self._emit_ask_user_question_fallback(state, event_sink)
            for evt in self._context.formatter.answer_final(
                self._context, completion_data=waiting_response,
            ):
                await event_sink.write(evt)
            state["response"] = answer
            state["completion_data"] = waiting_response
            return waiting_response

        if not agent_output or not agent_output.strip():
            log.warning("AnswerFinalizer: empty response, using fallback")
            # A strict request whose review failed says so here too: the model wrote nothing to carry it.
            answer_text = with_review_notice(_EMPTY_ANSWER_FALLBACK, state)
            fallback_response = {
                "answer": answer_text,
                "citations": [],
                "confidence": "Low",
                "answerMatchType": "Fallback Response",
            }
            fallback_response.update(_tool_names_from_state(state))
            fallback_response.update(self._sources_read())
            self._attach_parts(fallback_response, final_text=answer_text)
            fallback_response["citations"] = self._cite_parts(fallback_response.get("parts"))
            for evt in self._context.formatter.answer_delta(
                self._context, chunk=answer_text, accumulated=answer_text, citations=fallback_response["citations"],
                raw_length=len(answer_text),
            ):
                await event_sink.write(evt)
            await self._emit_ask_user_question_fallback(state, event_sink)
            for evt in self._context.formatter.answer_final(self._context, completion_data=fallback_response):
                await event_sink.write(evt)
            state["response"] = answer_text
            state["completion_data"] = fallback_response
            # The user received an answer, sourceless. Leaving it out would
            # make the "answers with sources" ratio look better than it is.
            _record_answer_generated(self._context, state, [])
            return fallback_response

        final_results = self._collector.final_results
        virtual_record_map = self._collector.virtual_records
        ref_mapper = self._collector.citation_ref_mapper
        ref_to_url = ref_mapper.ref_to_url if ref_mapper is not None else None
        prior_web_records = self._collector.web_records

        clean_output, trailer_confidence = parse_confidence_from_answer(agent_output)
        # Every text part, the saved message and the complete event are built from clean_output.
        clean_output = repair_diff_blocks(clean_output)
        from app.agents.agent_loop.private_turn import with_partial_note

        # A whole-record read cut by the mode's budget: the answer says it covers part, whatever the model wrote.
        clean_output = with_partial_note(self._context, clean_output)
        # `agent_confidence` (from final_answer.confidence, normalized via the
        # Confidence enum → display label) takes precedence over the legacy
        # text-trailer parser when both are present.
        confidence = agent_confidence if agent_confidence is not None else trailer_confidence

        # Populate parts with confidence-stripped (not yet citation-normalized)
        # text so ALL text parts still have their raw `[source](refN)` refs
        # available for the unified normalization pass below.
        completion_data: dict[str, Any] = {}
        # A call is waiting for the person's approval: the answer says so, after what the model
        # wrote first. Usually the run ended on it; a sub-agent run outside the parent's scope can
        # ask while the parent answers, and then the answer is followed by the waiting message.
        pending_message = state.get(PENDING_MESSAGE)
        awaiting_approval = bool(pending_message)
        ended_on_it = awaiting_approval and clean_output.strip() == str(pending_message).strip()
        if awaiting_approval and not ended_on_it:
            clean_output = f"{clean_output.rstrip()}\n\n{pending_message}"
        # Chosen records that could not be loaded: nothing was filtered by them, and the answer says so.
        notice_added = chosen_records_unavailable(state)
        if notice_added:
            clean_output = with_chosen_records_notice(clean_output, state)
        # A strict request whose review or pre-run question check failed: the answer says so, once.
        if review_notice_due(state):
            clean_output = with_review_notice(clean_output, state)
            notice_added = True
        self._attach_parts(completion_data, final_text=clean_output, append=ended_on_it)

        parts = completion_data.get("parts")
        if parts:
            from app.utils.streaming import (  # noqa: PLC0415
                strip_llm_authored_markers_in_parts,
            )

            strip_llm_authored_markers_in_parts(parts)
            removed = _keep_turn_citations_in_parts(parts, ref_mapper, self._context)
            normalized, citations = self._normalize_all_parts_citations(
                parts,
                final_results,
                self._collector.tool_records,
                ref_to_url,
                virtual_record_map,
                prior_web_records,
                dropped_before=removed,
            )
            # _normalize_all_parts_citations returns ALL text parts joined —
            # use only the isFinal part's content as the answer; narration
            # parts are rendered separately in the activity timeline.
            for part in reversed(parts):
                if part.get("isFinal") and part.get("type") == "text":
                    normalized = part["content"]
                    break
        else:
            kept_output, removed = _kept_turn_citations(clean_output, ref_mapper, self._context)
            normalized, citations = normalize_citations_and_chunks(
                kept_output, final_results, self._collector.tool_records,
                ref_to_url=ref_to_url,
                virtual_record_id_to_result=virtual_record_map,
                web_records=prior_web_records,
                report_unresolved=True,
                dropped_before=removed,
            )

        if self._context.conversation_id:
            from app.utils.conversation_tasks import (
                await_and_collect_results,  # noqa: PLC0415
            )
            from app.utils.streaming import _append_task_markers  # noqa: PLC0415

            task_results = await await_and_collect_results(self._context.conversation_id)
            # Called even with nothing to deliver: it also strips the markers
            # a model writes itself, and a run with no task results is exactly
            # when a hand-written one would otherwise survive to the frontend.
            normalized = _append_task_markers(normalized, task_results)
            if parts:
                # Only the `isFinal` part may carry markers — it is the one
                # `AnswerContent` renders (and the timeline hides). Writing
                # them into any other text part puts them on the timeline's
                # raw-markdown surface instead of into a download card.
                for part in reversed(parts):
                    if part.get("isFinal") and part.get("type") == "text":
                        part["content"] = normalized
                        break

        # A model whose whole answer is the confidence trailer it was told to
        # append clears the raw check above, then strips to nothing here — and
        # Node rejects an empty answer outright (`buildAIResponseMessage`),
        # failing the conversation instead of finishing the run.
        if not normalized.strip():
            log.warning("AnswerFinalizer: answer empty after normalization, using fallback")
            # `citations` stay: what the earlier text parts cite, which decides who may still read them.
            normalized = _EMPTY_ANSWER_FALLBACK
            confidence = "Low"
            completion_data["answerMatchType"] = "Fallback Response"
            self._attach_parts(completion_data, final_text=normalized)

        # `TerminalAnswerStreamer` already streamed citations progressively,
        # but the finalized text differs (confidence stripped, task markers
        # appended). Always emit one authoritative answer_chunk so the
        # streaming state is fully corrected before `complete` fires —
        # the frontend deduplicates citation-map updates by JSON key, so
        # when citations haven't changed this is effectively a no-op.
        # `raw_length` must cover the raw (pre-strip) final-turn text so the
        # AG-UI frontend can adopt this shorter confidence-stripped
        # `normalizedAnswer` — without it, `rawLength: 0` would block adoption
        # and leave `---\nConfidence: High` on screen (see agui-event-handler).
        for evt in self._context.formatter.answer_delta(
            self._context,
            chunk=normalized if notice_added or streamed_answer.strip() != agent_output.strip() else "",
            accumulated=normalized, citations=citations, confidence=confidence,
            raw_length=len(agent_output),
        ):
            await event_sink.write(evt)

        completion_data["answer"] = normalized
        completion_data["citations"] = citations
        completion_data["confidence"] = confidence
        _log_live_citations(log, citations)
        if awaiting_approval:
            completion_data["answerMatchType"] = "Approval Needed"
        reasoning_payload = build_reasoning_payload(reasoning_turns)
        if reasoning_payload is not None:
            completion_data["reasoning"] = reasoning_payload
        completion_data.update(_tool_names_from_state(state))
        completion_data.update(self._sources_read())
        if truncated_by in CUT_SHORT_REASONS:
            completion_data["truncatedBy"] = truncated_by
        label = request_label(self._context)
        if label is not None:
            # What this turn read, recorded on the answer so a later turn on today's loop decides from it (FG2).
            completion_data["label"] = label
        if not awaiting_approval and not agent_needs_input:
            choices = await offer_answer_choices(
                self._context, normalized, [r for c in citations if isinstance(r := (c.get("metadata") or {}).get("recordId"), str) and r],
            )
            if choices is not None:
                completion_data["answerChoices"] = choices
        state["response"] = normalized
        state["completion_data"] = completion_data
        await self._emit_ask_user_question_fallback(state, event_sink)
        for evt in self._context.formatter.answer_final(self._context, completion_data=completion_data):
            await event_sink.write(evt)
        log.debug(
            "AnswerFinalizer: finalized response (%d chars, %d citations)",
            len(normalized), len(citations),
        )
        # A turn that only asked for approval hasn't answered anything yet.
        if not awaiting_approval:
            _record_answer_generated(self._context, state, citations)
        return completion_data

    async def _run_cancelled_path(
        self,
        state: dict[str, Any],
        log: logging.Logger,
        event_sink: EventSink,
        streamed_answer: str,
        reasoning_turns: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Cooperative-cancel branch (Stop Generation, Phase 3b): finalizes
        whatever text `TerminalAnswerStreamer` already put on screen as a
        first-class (if partial) answer — `completion_data["status"] =
        "stopped"` propagates through `AGUIFormatter.answer_final`'s
        `STATE_SNAPSHOT`/`RUN_FINISHED` (and `LegacyFormatter`'s `complete`)
        so Node's `buildAIResponseMessage`/`saveCompleteConversation` persist
        a `Stopped` message/conversation instead of `Failed`.

        Deliberately NOT `_run_success_path` with `streamed_answer`
        substituted for `agent_output`: that method falls back to
        `_EMPTY_ANSWER_FALLBACK`'s apologetic text when the answer is empty,
        which is right for a genuine empty completion but wrong here — a
        cancel during "Thinking" (before any text streamed) should persist
        an empty answer, which Node's save path already treats as valid
        exactly when `status == "stopped"`.
        """
        final_results = self._collector.final_results
        virtual_record_map = self._collector.virtual_records
        ref_mapper = self._collector.citation_ref_mapper
        ref_to_url = ref_mapper.ref_to_url if ref_mapper is not None else None
        prior_web_records = self._collector.web_records

        clean_output, _ = parse_confidence_from_answer(streamed_answer)
        clean_output = repair_diff_blocks(clean_output)  # a diff closed before the stop is saved as it was shown
        completion_data: dict[str, Any] = {"status": "stopped"}
        # No answer text yet: the last text streamed was narration before a tool call, and stays.
        self._attach_parts(completion_data, final_text=clean_output, append=not clean_output)

        parts = completion_data.get("parts")
        if parts:
            from app.utils.streaming import (  # noqa: PLC0415
                strip_llm_authored_markers_in_parts,
            )

            strip_llm_authored_markers_in_parts(parts)
            removed = _keep_turn_citations_in_parts(parts, ref_mapper, self._context)
            normalized, citations = self._normalize_all_parts_citations(
                parts, final_results, self._collector.tool_records,
                ref_to_url, virtual_record_map, prior_web_records, dropped_before=removed,
            )
            for part in reversed(parts):
                if part.get("isFinal") and part.get("type") == "text":
                    normalized = part["content"]
                    break
        else:
            kept_output, removed = _kept_turn_citations(clean_output, ref_mapper, self._context)
            normalized, citations = normalize_citations_and_chunks(
                kept_output, final_results, self._collector.tool_records,
                ref_to_url=ref_to_url,
                virtual_record_id_to_result=virtual_record_map,
                web_records=prior_web_records,
                report_unresolved=True,
                dropped_before=removed,
            )

        for evt in self._context.formatter.answer_delta(
            self._context,
            chunk=normalized if normalized.strip() else "",
            accumulated=normalized, citations=citations,
            raw_length=len(streamed_answer),
        ):
            await event_sink.write(evt)

        completion_data["answer"] = normalized
        completion_data["citations"] = citations
        _log_live_citations(log, citations)
        reasoning_payload = build_reasoning_payload(reasoning_turns)
        if reasoning_payload is not None:
            completion_data["reasoning"] = reasoning_payload
        completion_data.update(_tool_names_from_state(state))
        completion_data.update(self._sources_read())
        label = request_label(self._context)
        if label is not None:
            # What this turn read, recorded on the answer so a later turn on today's loop decides from it (FG2).
            completion_data["label"] = label
        state["response"] = normalized
        state["completion_data"] = completion_data
        await self._emit_ask_user_question_fallback(state, event_sink)
        for evt in self._context.formatter.answer_final(self._context, completion_data=completion_data):
            await event_sink.write(evt)
        log.debug(
            "AnswerFinalizer: finalized STOPPED response (%d chars, %d citations)",
            len(normalized), len(citations),
        )
        # A stop during "Thinking" left nothing on screen, so it is not an answer.
        if normalized.strip():
            _record_answer_generated(self._context, state, citations, stopped=True)
        return completion_data

    async def _emit_ask_user_question_fallback(self, state: dict[str, Any], event_sink: EventSink) -> None:
        """Mirrors `nodes.py::_emit_ask_user_question_tool_event` — a safety
        net for when Phase 5's eager `ask_user_question_sse` POST_TOOL_USE
        hook didn't fire (e.g. `has_ui_client` was false during tool
        orchestration but the flag wasn't re-checked here); gated on the
        same `ask_user_question_emitted` flag so it never double-emits."""
        if state.get("ask_user_question_emitted") or not self._context.has_ui_client:
            return
        for row in _tool_names_and_results_from_state(state).get("tool_results") or []:
            if row.get("tool_name") not in _ASK_USER_QUESTION_TOOL_NAMES:
                continue
            raw_result = row.get("result", "")
            try:
                payload = json.loads(raw_result) if isinstance(raw_result, str) else raw_result
            except (json.JSONDecodeError, TypeError):
                payload = raw_result
            # A refused call showed no card; an event for it would make the client drop the
            # answer it is streaming in favour of a card with nothing to show.
            if row.get("status") == "error":
                continue
            for evt in self._context.formatter.ask_user_question(
                self._context, status=row.get("status"), tool_data=parked_turn.with_expiry(payload),
            ):
                await event_sink.write(evt)
            state["ask_user_question_emitted"] = True

    async def _emit_error_response(
        self, error_msg: str, *, event_sink: EventSink, error_code: str | None = None, cut_off_text: str = "",
    ) -> dict[str, Any]:
        from app.agents.agent_loop.private_turn import turn_profile

        profile = turn_profile(self._context)
        cpu = profile.private and profile.resolved is not None and profile.resolved.mode == "cpu"
        failure_code = error_code
        timed_out = model_failure_answer(error_code=error_code, cut_off_text=cut_off_text, cpu=cpu)
        error_code, user_message = timed_out or classify_error(error_msg)
        if timed_out is None and error_code == "timeout" and not error_msg.startswith(_MODEL_CALL_FAILED):
            # Something other than the model call timed out (a tool, an MCP server): no words that blame the model. A
            # model call's timeout of a type `model_call_failure_kind` does not know keeps the model's words.
            error_code, user_message = "unknown", _USER_MESSAGES["unknown"]
        answer, citations = user_message, []
        numbered = False
        if error_code.startswith("answer_cut_off"):
            # The answer keeps what the model had shown before it stopped; the web app words the cut-off notice from
            # the code, so the saved answer and a reload show the same thing.
            answer, citations = self._cut_off_answer(cut_off_text)
            numbered = self._context.transcript_collector is not None
            if not any(ch.isalnum() for ch in answer):
                # Nothing readable was shown (a rule, a marker the clean-up removed): the turn is a timeout, or a failure
                # with no text to keep, and an empty answer would not be saved at all.
                error_code, answer = model_failure_answer(error_code=failure_code, cut_off_text="", cpu=cpu) or (
                    "unknown", _USER_MESSAGES["unknown"],
                )
                # An answer replaced by an error sentence carries no citations, as a timeout that showed nothing does.
                citations = []
        error_response = {
            "answer": answer,
            "citations": citations,
            "confidence": "Low",
            "answerMatchType": "Error",
            "errorCode": error_code,
        }
        # The provider's own reason (a rejected key, a used-up budget), which the web app shows beside its words for
        # the code: without it the person reads only "the key was rejected", not what the provider said was wrong. A
        # model call that timed out, was cut off or never connected carries none: waiting fixes those.
        detail = error_detail(error_msg) if timed_out is None else None
        if detail:
            error_response["errorDetail"] = detail
        error_response.update(_tool_names_from_state(self._context.tool_state))
        error_response.update(self._sources_read())
        self._attach_parts(error_response, final_text=answer)
        from app.utils.streaming import strip_llm_authored_markers_in_parts

        strip_llm_authored_markers_in_parts(error_response.get("parts"))
        if not error_code.startswith("answer_cut_off") and (parts := error_response.get("parts")):
            # Only a cut-off answer keeps citations, as history reloads it (`runtime.ts` builds maps for no other error):
            # any other error answer saves its parts' words, sub-agents' included, with no link to a citation.
            if not numbered:
                self._number_parts(parts)
            for part, _ in _text_parts(parts):
                part["content"] = _CITATION_CHIP.sub("", part["content"])
        # Never streamed as answer text: the reason is the asker's (A2-22), and the chat's other readers follow every
        # streamed frame live. It goes whole in the final frame, and the row saved from it is projected per reader.
        await self._emit_ask_user_question_fallback(self._context.tool_state, event_sink)
        # Graceful error answer, not a transport failure — the run
        # completed WITH an answer (just an apologetic one), so this is
        # `RUN_FINISHED` in AG-UI mode, never `RUN_ERROR` (that's reserved
        # for pre-stream build failures — see `stream_bridge.py`/
        # `agent.py::_toolset_config_error_stream`).
        for evt in self._context.formatter.answer_final(self._context, completion_data=error_response):
            await event_sink.write(evt)
        self._context.tool_state["response"] = answer
        self._context.tool_state["completion_data"] = error_response
        return error_response

    def _number_parts(self, parts: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Every text part, a sub-agent's included, numbered in one pass with the turn's citations; those citations."""
        ref_mapper = self._collector.citation_ref_mapper
        removed = _keep_turn_citations_in_parts(parts, ref_mapper, self._context)
        _, citations = self._normalize_all_parts_citations(
            parts, self._collector.final_results, self._collector.tool_records,
            ref_mapper.ref_to_url if ref_mapper is not None else None,
            self._collector.virtual_records, self._collector.web_records, dropped_before=removed,
        )
        return citations

    def _cut_off_answer(self, text: str) -> tuple[str, list[dict[str, Any]]]:
        """The text a failed model call had shown, with its citations numbered as a stopped answer's are."""
        from app.utils.streaming import (
            _strip_llm_authored_markers,
            strip_partial_confidence_trailer,
        )

        ref_mapper = self._collector.citation_ref_mapper
        clean, _ = parse_confidence_from_answer(text)
        # As a finished answer is: no marker the model wrote, no half-written confidence trailer.
        clean = _strip_llm_authored_markers(strip_partial_confidence_trailer(clean)).rstrip()
        collector = self._context.transcript_collector
        if collector is not None:
            # A sub-agent's text is saved with this answer: its numbers come from the same pass as a stop's do.
            from app.utils.streaming import strip_llm_authored_markers_in_parts

            collector.replace_final_text(clean)
            strip_llm_authored_markers_in_parts(collector.parts)
            citations = self._number_parts(collector.parts)
            final = next(p for p in reversed(collector.parts) if p.get("isFinal") and p.get("type") == "text")
            return final["content"], citations
        kept, removed = _kept_turn_citations(clean, ref_mapper, self._context)
        return normalize_citations_and_chunks(
            kept, self._collector.final_results,
            self._collector.tool_records,
            ref_to_url=ref_mapper.ref_to_url if ref_mapper is not None else None,
            virtual_record_id_to_result=self._collector.virtual_records,
            web_records=self._collector.web_records,
            report_unresolved=True,
            dropped_before=removed,
        )


# A citation as normalization writes it: ` [3](https://…)`, or a record page's link.
_CITATION_CHIP = re.compile(r"(?P<space>[ \t]?)\[(?P<num>\d+)\]\((?P<url>[^()\s]+)\)")
# A link label the model opened at the very end of a part, a line break or spaces after it included.
_OPEN_LABEL = re.compile(r"\[(?P<label>[^\[\]\n]*?)\s*\Z")
_CLOSED_LABEL = re.compile(r"\s*\]\(")


def _rejoin_split_links(text_entries: list[tuple[dict[str, Any], bool]]) -> None:
    """A link the model began in one part and closed in the next (``[source`` | ``](ref2) …``) moves whole into the
    later part, so no link crosses a part boundary."""
    for (earlier, _), (later, _) in zip(text_entries, text_entries[1:], strict=False):
        if _CLOSED_LABEL.match(later["content"]) and (label := _OPEN_LABEL.search(earlier["content"])):
            earlier["content"] = earlier["content"][:label.start()].rstrip()
            later["content"] = f"[{label['label'].strip()}" + later["content"].lstrip()


def _number_each_part(
    text_entries: list[tuple[dict[str, Any], bool]],
    normalize: Callable[[str], tuple[str, list[dict[str, Any]]]],
) -> tuple[str, list[dict[str, Any]]]:
    """Each part normalized on its own, then numbered as one answer: a source keeps the number it first got, and no
    part's text reaches another's."""
    numbers: dict[str, int] = {}
    citations: list[dict[str, Any]] = []
    linked: dict[str, dict[str, Any]] = {}
    answer: list[str] = []
    for part, nested in text_entries:
        text, own = normalize(part["content"])
        shown = {int(chip["num"]) for chip in _CITATION_CHIP.finditer(text)}
        for citation in own:
            address = (citation.get("metadata") or {}).get("webUrl")
            if citation.get("chunkIndex") not in shown and address and f"]({address})" in text:
                linked.setdefault(split_fragment_directive(address)[0], citation)
        part["content"] = _shared_numbers(text, own, numbers, citations)
        if not nested:
            answer.append(part["content"])
    # Records linked at their source, as ``_cite_linked_sources`` adds them: after the numbered citations, with no number in
    # the text, and only those no part cites.
    cited = {split_fragment_directive((c.get("metadata") or {}).get("webUrl") or "")[0] for c in citations}
    for citation in (c for page, c in linked.items() if page not in cited):
        citations.append({**citation, "chunkIndex": len(citations) + 1})
    return "\n\n".join(answer), citations


def _shared_numbers(
    text: str, own: list[dict[str, Any]], numbers: dict[str, int], citations: list[dict[str, Any]],
) -> str:
    by_number = {c.get("chunkIndex"): c for c in own}

    def shared(chip: re.Match[str]) -> str:
        url, own_number = chip["url"], int(chip["num"])
        if url not in numbers and own_number in by_number:
            numbers[url] = len(citations) + 1
            citations.append({**by_number[own_number], "chunkIndex": numbers[url]})
        return f"{chip['space']}[{numbers[url]}]({url})" if url in numbers else chip.group(0)

    return _CITATION_CHIP.sub(shared, text)

# How the agent kernel starts the error of a failed model call (`Agent.fail(..., error_detail=f"LLM call failed: {e}")`).
_MODEL_CALL_FAILED = "LLM call failed:"

__all__ = ["AnswerFinalizer"]


def _record_answer_generated(
    context: "AgentContext", state: dict[str, Any], citations: list[dict[str, Any]],
    *, stopped: bool = False,
) -> None:
    """Activation signal: an answer with (or without) sources reached the user.

    Records counts and source *types* only — never the question, the answer,
    or record names. ``demo_sources`` is true when any cited record comes from
    the bundled Demo connector, which is how "demo query run" is measured.
    """
    try:
        # The agent route describes its sources in `agent_knowledge`
        # ({connectorId, type}); the chat route in `available_connectors`
        # ({id, type}). Either may be present, so read both.
        demo_ids: set[str] = set()
        sources: list[object] = list(state.get("agent_knowledge") or []) + list(
            state.get("available_connectors") or []
        )
        for entry in sources:
            if not isinstance(entry, dict):
                continue
            typed: dict[str, object] = dict(entry)  # type: ignore[arg-type]
            if str(typed.get("type") or "").lower() == "demo":
                demo_ids.add(str(typed.get("connectorId") or typed.get("id") or ""))
        demo_ids.discard("")
        connectors: set[str] = set()
        demo_sources = False
        for citation in citations:
            meta_obj: object = citation.get("metadata")
            if not isinstance(meta_obj, dict):
                continue
            meta: dict[str, object] = dict(meta_obj)  # type: ignore[arg-type]
            name = meta.get("connector") or meta.get("origin")
            if name:
                connectors.add(str(name))
            if str(meta.get("connectorId") or "") in demo_ids:
                demo_sources = True
        # The address itself stays out: the domain says which organisation
        # without naming a person, and the user id already identifies them.
        platform_events.emit(
            "answer.generated",
            org_id=context.org_id,
            user_id=context.user_id,
            email_domain=domain_from_email(str(context.user_email or "")),
            chat_mode=state.get("chat_mode"),
            citation_count=len(citations),
            connectors=sorted(connectors),
            demo_sources=demo_sources,
            # Stopped by the person after text was on screen: kept apart so
            # the cited ratio of finished answers stays comparable.
            stopped=stopped,
        )
    except Exception as exc:  # announcing the answer must never break it
        logging.getLogger(__name__).debug("answer.generated not announced: %s", error_text(exc))


def _keep_turn_citations(text: str, ref_mapper: object, context: Any) -> str:  # noqa: ANN401 - AgentContext
    """In a Private mode, only citations of this turn's evidence survive in ``text`` (`evidence.py`)."""
    return _kept_turn_citations(text, ref_mapper, context)[0]


def _kept_turn_citations(text: str, ref_mapper: object, context: Any) -> tuple[str, int]:  # noqa: ANN401
    """`_keep_turn_citations`, and how many citation ids it removed (for `citations.unresolved_refs`)."""
    from app.agents.agent_loop.private_turn import SHOWN_STATE_KEY, turn_profile
    from app.agents.chat_modes.evidence import accepted_turn_citations
    from app.utils.chat_helpers import CitationRefMapper

    if not text or not turn_profile(context).private:
        return text, 0
    mapper = ref_mapper if isinstance(ref_mapper, CitationRefMapper) else CitationRefMapper()
    kept, accepted, removed, removed_refs = accepted_turn_citations(
        text, mapper, context.tool_state.get(SHOWN_STATE_KEY) or ())
    if removed:
        logger.info("citations.private_removed", extra={"kept": accepted, "removed": removed})
    # Only citation ids: an ordinary link or URL it removes is on `citations.private_removed`, not unresolved.
    return kept, removed_refs


def _keep_turn_citations_in_parts(parts: list[dict[str, Any]], ref_mapper: object, context: Any) -> int:  # noqa: ANN401
    """`_keep_turn_citations` on every text part; how many citation ids it removed in all."""
    removed = 0
    for part, _ in _text_parts(parts):
        if part.get("type") == "text" and part.get("content"):
            part["content"], dropped = _kept_turn_citations(part["content"], ref_mapper, context)
            removed += dropped
    return removed


def _text_parts(parts: list[dict[str, Any]], *, nested: bool = False) -> Iterator[tuple[dict[str, Any], bool]]:
    """Every text part with content, in order, with whether it is a sub-agent's (at any depth)."""
    for part in parts:
        if part.get("type") == "text" and part.get("content"):
            yield part, nested
        elif part.get("type") == "sub_agent":
            yield from _text_parts(part.get("parts") or [], nested=True)
