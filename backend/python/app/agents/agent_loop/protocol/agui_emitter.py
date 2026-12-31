"""`AGUIEventEmitter`: `EventEmitter` sibling of `SSEEventEmitter`
(`app/agents/agent_loop/sse_emitter.py`), wired in by `PipesHubAgentFactory`
in place of it when a request negotiates the `agui` protocol.

Why this can't be a queue-drain adapter over `SSEEventEmitter`'s output:
run/parent-run identity (`AgentEvent.run_context`) and per-call correlation
(`payload["tool_call_id"]`, added in Phase 0) exist ONLY on the `AgentEvent`
itself — `SSEEventEmitter._translate()` already discards both, producing
anonymous `{event, data}` dicts. Sub-agent nesting and tool-call
correlation are unrecoverable once that happens, so the AG-UI translation
has to sit exactly where `SSEEventEmitter` sits: receiving the full
`AgentEvent` straight from `Agent.emit()`.

Mirrors `SSEEventEmitter`'s "translate only the AG-UI-aliased vocabulary"
convention (see that module's docstring): `Agent.emit()` fires BOTH a
legacy event type (`TOOL_CALL`, `AGENT_START`, ...) and its AG-UI alias
(`TOOL_CALL_START`, `RUN_STARTED`, ...) for the same occurrence with the
same payload (`AG_UI_ALIASES` in `app/agent_loop_lib/ag_ui.py`). Translating on the
legacy AND the alias would double-emit every occurrence, so this class
only matches on the alias side, exactly like `SSEEventEmitter` does.

Sub-agent identity: every child agent (domain-agent delegates via
`AgentTool.handle()`, deep-mode `spawn_agent`/`best_of_n`) is launched
through `AgentRuntime.run_child()` and shares the runtime's ONE
`event_emitter` — so this same instance sees top-level AND every child's
events, distinguished only by `event.run_context.parent_run_id`. Without
branching on that, a child's `AGENT_START`/`AGENT_COMPLETE` would emit a
SECOND top-level `RUN_STARTED`/`RUN_FINISHED` and corrupt the run
lifecycle the moment the first domain-agent call happens — see the
`RUN_STARTED`/`RUN_FINISHED`/`RUN_ERROR` branches below.
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any

from app.agent_loop_lib.events.base import EventEmitter, EventType, ToolCallStatus
from app.agents.agent_loop.protocol.agui import AGUIEventType, frame, new_id
from app.agents.agent_loop.protocol.result_views import ResultViewBudget
from app.agents.agent_loop.protocol.transcript_collector import serialize_tool_args
from app.agents.agent_loop.server_lists import without_list_offer
from app.utils.confidence_trailer import (
    parse_confidence_from_answer,
    strip_partial_confidence_trailer,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from app.agent_loop_lib.core.context import RunContext
    from app.agent_loop_lib.events.base import AgentEvent
    from app.modules.agents.event_sink import EventSink

logger = logging.getLogger(__name__)

# CUSTOM event: drop the named text message and everything its run streamed
# after it. Sent when a model call fails mid-stream, or when a hook overrules
# the reply it ended with (see `Agent.step()`).
MESSAGE_DISCARDED_EVENT_NAME = "message_discarded"

# How a call that waited for approval was settled (`tool_approvals.Outcome.answer`).
_APPROVAL_ANSWERS = ("allowed", "declined", "expired")
# Why an allowed call didn't run (`tool_approvals.Outcome.reason`), which the card says.
_APPROVAL_REASONS = ("access_lost",)


_TEXT_PIECES = frozenset({EventType.TEXT_MESSAGE_CONTENT, EventType.REASONING_MESSAGE_CONTENT})


class AGUIEventEmitter(EventEmitter):
    """Translates agent-loop `AgentEvent`s into AG-UI-shaped SSE frames and
    forwards them through an `EventSink`. One instance per request/run
    tree — `_open_messages` and `_tool_call_ids` are keyed by `run_id` so
    a root run and any number of concurrently-spawned children never
    collide on message/tool-call bookkeeping."""

    def __init__(
        self, event_sink: "EventSink", *, thread_id: str,
        text_filter: "Callable[[str, bool], str] | None" = None,
        read_so_far: "Callable[[], dict[str, Any] | None] | None" = None,
    ) -> None:
        self._event_sink = event_sink
        self._thread_id = thread_id
        # (text so far, whether the message ended) -> what of it may be sent; it must only ever extend what it
        # gave before, as the frames are append-only.
        self._text_filter = text_filter
        # What the run's tools have read by now (`sources_read_of_state`), sub-agents' included: said beside the frames
        # when it changed, for the Node relay alone, which asks whether the asker can still open it and never passes it on.
        self._read_so_far = read_so_far
        self._said_read: dict[str, Any] | None = None
        # (run_id, kind) -> open messageId, kind in {"text", "reasoning"}
        self._open_messages: dict[tuple[str, str], str] = {}
        # run_id -> the text messageId of its latest model call, open or ended.
        self._model_call_messages: dict[str, str] = {}
        # Confidence-trailer stripping: buffer raw text per run_id so we
        # can withhold the trailing `---\nConfidence: <level>` marker
        # (and its partial forms) from TEXT_MESSAGE_CONTENT frames.
        self._text_buffers: dict[str, str] = {}
        self._emitted_len: dict[str, int] = {}
        self._view_budget = ResultViewBudget()

    async def emit(self, event: "AgentEvent") -> None:
        frames = self._translate(event)
        # Not beside each piece of text: a tool that read something ends before the model says more.
        if frames and event.event_type not in _TEXT_PIECES:
            self._say_read(frames[0])
        for sse_event in frames:
            await self._event_sink.write(sse_event)

    def _sources_read(self) -> dict[str, Any]:
        """What the run has read as a service agent by now; nothing for any other run. A run cut off before its answer
        never says what it read, and a result's `content` is cut short: Node keeps this for the answer it then saves,
        and never forwards it. On a text's start too, since a run can read before its first tool call."""
        read = self._read_so_far() if self._read_so_far is not None else None
        return {"sourcesRead": read} if read is not None and read.get("asAgent") is True else {}

    def _say_read(self, first: dict) -> None:
        read = self._read_so_far() if self._read_so_far is not None else None
        if read is not None and read != self._said_read:
            self._said_read = read
            first["data"]["sourcesRead"] = read

    @staticmethod
    def _message_discarded(message_id: str, run_id: str) -> dict:
        return frame(
            AGUIEventType.CUSTOM, name=MESSAGE_DISCARDED_EVENT_NAME, value={"messageId": message_id}, runId=run_id,
        )

    def _translate(self, event: "AgentEvent") -> list[dict]:
        run_ctx: "RunContext" = event.run_context
        payload = event.payload
        run_id = run_ctx.run_id
        parent_run_id = run_ctx.parent_run_id
        is_child = parent_run_id is not None

        if event.event_type == EventType.RUN_STARTED:
            if not is_child:
                return [frame(AGUIEventType.RUN_STARTED, threadId=self._thread_id, runId=run_id)]
            return [
                frame(AGUIEventType.STEP_STARTED, stepName=f"sub_agent:{run_ctx.role_name}", runId=parent_run_id),
                frame(
                    AGUIEventType.RUN_STARTED, threadId=self._thread_id, runId=run_id, parentRunId=parent_run_id,
                ),
            ]

        if event.event_type == EventType.RUN_FINISHED:
            # Root RUN_FINISHED is superseded by `AnswerFinalizer`'s
            # authoritative STATE_SNAPSHOT + RUN_FINISHED (via
            # `ProtocolFormatter.answer_final` — see formatter.py):
            # emitting it here too would double-signal completion for
            # the SAME run_id before the final answer is even attached.
            if not is_child:
                return []
            return [
                frame(AGUIEventType.RUN_FINISHED, runId=run_id, parentRunId=parent_run_id),
                frame(AGUIEventType.STEP_FINISHED, stepName=f"sub_agent:{run_ctx.role_name}", runId=parent_run_id),
            ]

        if event.event_type == EventType.RUN_ERROR:
            # Root-level failures reach `AnswerFinalizer._emit_error_response`
            # too, which emits a graceful RUN_FINISHED for the same run —
            # see the migration plan's "graceful error answers are
            # RUN_FINISHED, not RUN_ERROR" decision. Only a CHILD failure
            # has nothing else to close its nested run, so only that case
            # surfaces RUN_ERROR here.
            if not is_child:
                return []
            return [frame(
                AGUIEventType.RUN_ERROR, runId=run_id, parentRunId=parent_run_id,
                message=str(payload.get("error", "")), code="agent_error",
            )]

        if event.event_type == EventType.TOOL_CALL_START:
            tool_call_id = payload.get("tool_call_id") or new_id("call")
            start_kwargs: dict[str, Any] = dict(
                toolCallId=tool_call_id,
                toolCallName=payload.get("tool", "tool"), runId=run_id,
            )
            display_name = payload.get("display_name")
            if display_name:
                start_kwargs["displayName"] = display_name
            if payload.get("approved") is True:
                start_kwargs["approved"] = True
            if payload.get("approval_answer") in _APPROVAL_ANSWERS:
                start_kwargs["approvalAnswer"] = payload["approval_answer"]
            if payload.get("approval_reason") in _APPROVAL_REASONS:
                start_kwargs["approvalReason"] = payload["approval_reason"]
            args = payload.get("args", {})
            return [
                frame(AGUIEventType.TOOL_CALL_START, **start_kwargs),
                frame(
                    AGUIEventType.TOOL_CALL_ARGS, toolCallId=tool_call_id,
                    delta=json.dumps(args, default=str), runId=run_id,
                    argsSummary=payload.get("args_summary"),
                    # Shortened as the saved part's `args` are: cutting `delta` to that size broke
                    # its JSON. `delta` stays whole; the Slack bot reads ask_user's questions from it.
                    argsPreview=serialize_tool_args(args),
                ),
            ]

        if event.event_type == EventType.TOOL_CALL_END:
            tool_call_id = payload.get("tool_call_id") or new_id("call")
            # Same disambiguation `SSEEventEmitter._translate` uses: both
            # TOOL_RESULT and TOOL_BLOCKED alias to TOOL_CALL_END, and only
            # `payload["status"]` (set by the producer — see `ToolCallStatus`'s
            # docstring) says which one this actually was.
            # `status` (the outgoing AG-UI field, distinct from the payload's
            # own `status` key) is additive (old clients only ever read
            # `content`) — it lets the frontend's live parts timeline (see
            # `agui-event-handler.ts`) show the same running/completed/
            # failed/blocked state `TranscriptCollector` persists, instead
            # of only ever knowing "the call ended".
            failure: dict[str, Any] = {}
            approval = None
            result_view = None
            if payload.get("status") in (ToolCallStatus.BLOCKED, ToolCallStatus.AWAITING_APPROVAL):
                content = payload.get("reason")
                status = "blocked" if payload.get("status") == ToolCallStatus.BLOCKED else "awaiting_approval"
                result_summary = None
                # What the client's approval card shows; the transcript keeps it on the part.
                approval = payload.get("approval") if status == "awaiting_approval" else None
            else:
                content = payload.get("content")
                if isinstance(content, str):
                    content = without_list_offer(content)
                status = "failed" if payload.get("is_error") else "completed"
                result_summary = payload.get("result_summary")
                if payload.get("error_code"):
                    failure["errorCode"] = payload["error_code"]
                if payload.get("nothing_sent"):
                    failure["nothingSent"] = True
                result_view = self._view_budget.admit(payload.get("result_view"))
            result_fields: dict[str, Any] = {"resultSummary": result_summary, **failure}
            if approval:
                result_fields["approval"] = approval
            if result_view:
                result_fields["resultView"] = result_view
            result_fields.update(self._sources_read())
            return [
                frame(AGUIEventType.TOOL_CALL_END, toolCallId=tool_call_id, runId=run_id),
                frame(
                    AGUIEventType.TOOL_CALL_RESULT, toolCallId=tool_call_id,
                    content=content, role="tool", status=status, runId=run_id, **result_fields,
                ),
            ]

        if event.event_type == EventType.TEXT_MESSAGE_START:
            message_id = new_id("msg")
            self._open_messages[(run_id, "text")] = message_id
            self._model_call_messages[run_id] = message_id
            self._text_buffers[run_id] = ""
            self._emitted_len[run_id] = 0
            return [frame(
                AGUIEventType.TEXT_MESSAGE_START, messageId=message_id, role="assistant", runId=run_id,
                **self._sources_read(),
            )]

        if event.event_type == EventType.TEXT_MESSAGE_CONTENT:
            message_id = self._open_messages.get((run_id, "text"))
            if message_id is None:
                return []
            self._text_buffers[run_id] = self._text_buffers.get(run_id, "") + payload.get("delta", "")
            clean, _ = parse_confidence_from_answer(self._text_buffers[run_id])
            clean = strip_partial_confidence_trailer(clean)
            if self._text_filter is not None:
                clean = self._text_filter(clean, False)
            prev = self._emitted_len.get(run_id, 0)
            if len(clean) > prev:
                new_delta = clean[prev:]
                self._emitted_len[run_id] = len(clean)
                return [frame(
                    AGUIEventType.TEXT_MESSAGE_CONTENT, messageId=message_id,
                    delta=new_delta, runId=run_id,
                )]
            return []

        if event.event_type == EventType.TEXT_MESSAGE_END:
            message_id = self._open_messages.pop((run_id, "text"), None)
            if message_id is None:
                # A hook overruled the reply this run's message already ended with.
                ended = self._model_call_messages.pop(run_id, None) if payload.get("discarded") else None
                return [self._message_discarded(ended, run_id)] if ended else []
            raw = self._text_buffers.pop(run_id, "")
            if payload.get("discarded"):
                # The model call failed mid-stream and may be retried: the
                # client drops this message and the reasoning streamed after it.
                self._emitted_len.pop(run_id, None)
                return [
                    frame(AGUIEventType.TEXT_MESSAGE_END, messageId=message_id, runId=run_id),
                    self._message_discarded(message_id, run_id),
                ]
            clean, _ = parse_confidence_from_answer(raw)
            if self._text_filter is not None:
                clean = self._text_filter(clean, True)
            prev = self._emitted_len.pop(run_id, 0)
            frames: list[dict] = []
            if len(clean) > prev:
                frames.append(frame(
                    AGUIEventType.TEXT_MESSAGE_CONTENT, messageId=message_id,
                    delta=clean[prev:], runId=run_id,
                ))
            frames.append(frame(AGUIEventType.TEXT_MESSAGE_END, messageId=message_id, runId=run_id))
            return frames

        if event.event_type == EventType.REASONING_MESSAGE_START:
            message_id = new_id("msg")
            self._open_messages[(run_id, "reasoning")] = message_id
            return [
                frame(AGUIEventType.REASONING_START, runId=run_id),
                frame(AGUIEventType.REASONING_MESSAGE_START, messageId=message_id, role="assistant", runId=run_id),
            ]

        if event.event_type == EventType.REASONING_MESSAGE_CONTENT:
            message_id = self._open_messages.get((run_id, "reasoning"))
            if message_id is None:
                return []
            return [frame(
                AGUIEventType.REASONING_MESSAGE_CONTENT, messageId=message_id,
                delta=payload.get("delta", ""), runId=run_id,
            )]

        if event.event_type == EventType.REASONING_MESSAGE_END:
            message_id = self._open_messages.pop((run_id, "reasoning"), None)
            if message_id is None:
                return []
            return [
                frame(AGUIEventType.REASONING_MESSAGE_END, messageId=message_id, runId=run_id),
                frame(AGUIEventType.REASONING_END, runId=run_id),
            ]

        if event.event_type == EventType.TOOL_CALL_ALLOWED:
            # Its TOOL_CALL_START was sent before the checks; a client that doesn't know this name ignores it.
            return [frame(
                AGUIEventType.CUSTOM, name="tool_call_allowed", runId=run_id,
                value={"toolCallId": payload.get("tool_call_id"), "toolCallName": payload.get("tool", "tool")},
            )]

        if event.event_type == EventType.TOOL_UNAVAILABLE:
            return [frame(AGUIEventType.CUSTOM, name="tool_unavailable", value=dict(payload), runId=run_id)]

        if event.event_type == EventType.STATE_SNAPSHOT:
            # Low-level AgentState progress snapshot (see
            # `agent/observability.py::write_state`) — distinct from, and
            # superseded by, `AnswerFinalizer`'s final-answer STATE_SNAPSHOT
            # (see formatter.py); AG-UI allows multiple STATE_SNAPSHOTs per
            # run, the frontend just applies the latest.
            return [frame(AGUIEventType.STATE_SNAPSHOT, runId=run_id, snapshot=payload)]

        # Everything else (legacy AGENT_START/AGENT_COMPLETE/ERROR/TOOL_CALL/
        # TOOL_RESULT/TOOL_BLOCKED duplicates already handled via their
        # alias above; TURN_START/TURN_COMPLETE/CHECKPOINT_SAVED/
        # BUDGET_WARNING/CANCELLATION/STATUS_CHANGE/CHILD_*/HIL_*/
        # STATE_DELTA) has no AG-UI wire equivalent in this migration and
        # is silently ignored — same convention `SSEEventEmitter` documents.
        return []


__all__ = ["MESSAGE_DISCARDED_EVENT_NAME", "AGUIEventEmitter"]
