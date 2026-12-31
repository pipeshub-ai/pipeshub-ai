"""`TerminalAnswerStreamer`: live token streaming of the agent's own final
answer (Phase 1 of the "no separate responder" fix — see `respond.py`'s
module docstring for why the answer is the ReAct loop's own terminal text,
never a second LLM call).

Before this, `stream_bridge.py` ran `agent.run(goal)` to full completion
non-streaming, then `AnswerFinalizer` replayed the ALREADY-FINISHED text
word-by-word to simulate streaming. That meant: live tool-orchestration
events, then silence for the whole duration of the final answer's
generation, then a fake burst of "streamed" chunks. `Agent.stream()`
(`agent_loop_lib/agent/streaming.py`) already turns on real per-token
`TEXT_MESSAGE_START/CONTENT/END` events (`Agent.step()`'s streaming branch)
— this class is the consumer that turns those into PipesHub's `answer_chunk`
SSE events as they actually arrive, one per model turn's text.

A model turn's text is not known to be the final answer until the turn
ends: a tool-calling turn can also emit text first (a "let me search for
that..." preamble) before its tool_calls arrive. So every `TEXT_MESSAGE_START`
resets the buffer (new turn), and a `TOOL_CALL_START` for the turn just
streamed clears whatever was shown so far (the frontend renders
`accumulated` by replacement — see `frontend/app/(main)/chat/streaming.ts`).
The one turn that ends via `AGENT_COMPLETE` instead of a tool call is, by
`Agent.step()`'s own contract, always the terminal turn — see
`agent_loop_lib/agent/__init__.py::step()`'s no-tool-calls branch — so
whatever is in the buffer at that point IS the streamed answer.

Citation refs (`[source](refN)`) are resolved progressively via
`normalize_citations_and_chunks`, using the `ref_to_url` mapping from
`CitationCollector` — the same function `AnswerFinalizer` uses for the
authoritative `complete` event, so numbered citations appear live as the
answer streams in. That resolution re-runs over the whole accumulated answer,
so it is rate-limited (`PIPESHUB_ANSWER_DELTA_INTERVAL_MS`, default 250 ms)
rather than run per token, and forced once more at `AGENT_COMPLETE`; raw text
streams as it comes on its own channel. The citation ids (`ref_to_url`) are
read at each refresh, as a list the server writes into the answer cites its
rows while the turn streams (`server_lists.py`); `web_records` is snapshotted
once per turn at `TEXT_MESSAGE_START` — stable within a turn since no tools execute between
the model call's first token and its completion.

The answer's trailing `---\\nConfidence: <level>` marker (asked for by
`prompt_builder.py`'s `_ANSWER_CONFIDENCE`, consumed by `AnswerFinalizer`)
is stripped from the streamed text here — including the partial states it
passes through token by token — so it never reaches the screen.
"""

from __future__ import annotations

import logging
import os
import time
from typing import TYPE_CHECKING, Any

from app.agent_loop_lib.events.base import EventType
from app.utils.citations import normalize_citations_and_chunks
from app.utils.diff_blocks import repair_diff_blocks
from app.utils.streaming import (
    parse_confidence_from_answer,
    strip_partial_confidence_trailer,
)

logger = logging.getLogger(__name__)


def answer_delta_min_interval() -> float:
    """Seconds between live citation refreshes; 0 restores per-token emits."""
    raw = os.getenv("PIPESHUB_ANSWER_DELTA_INTERVAL_MS", "250")
    try:
        value = float(raw)
    except ValueError:
        logger.warning("Invalid PIPESHUB_ANSWER_DELTA_INTERVAL_MS=%r, falling back to 250", raw)
        return 0.25
    return max(value, 0.0) / 1000.0


def resolve_streamed_answer(
    text: str,
    collector: "CitationCollector",
    *,
    ref_to_url: dict[str, str] | None,
    web_records: list[dict[str, Any]],
    quote_memo: "QuoteMemo | None" = None,
) -> tuple[str, list[dict[str, Any]], str | None]:
    """The answer streamed so far as it is shown: confidence trailer hidden,
    citation refs numbered against the sources the collector holds."""
    answer_text, confidence = parse_confidence_from_answer(text)
    answer_text = repair_diff_blocks(strip_partial_confidence_trailer(answer_text))
    normalized, citations = normalize_citations_and_chunks(
        answer_text,
        collector.final_results,
        collector.tool_records,
        ref_to_url=ref_to_url,
        virtual_record_id_to_result=collector.virtual_records,
        web_records=web_records,
        quote_memo=quote_memo,
    )
    return normalized, citations, confidence


if TYPE_CHECKING:
    from app.agent_loop_lib.events.base import AgentEvent
    from app.agents.agent_loop.context import AgentContext
    from app.agents.agent_loop.hooks.citations import CitationCollector
    from app.modules.agents.event_sink import EventSink
    from app.utils.citation_fields import QuoteMemo

__all__ = ["TerminalAnswerStreamer", "resolve_streamed_answer"]


class TerminalAnswerStreamer:
    """Consumes the `AgentEvent`s yielded by `Agent.stream(goal)` (top-level
    agent only — see `stream_bridge.py`) and turns `TEXT_MESSAGE_CONTENT`
    deltas into live `answer_chunk` SSE writes with progressively resolved
    citations. `streamed_answer` holds the raw text of whichever turn last
    completed via `AGENT_COMPLETE`, for `AnswerFinalizer` to compare against
    `AgentResult.output`."""

    def __init__(
        self, context: "AgentContext", collector: "CitationCollector", event_sink: "EventSink",
    ) -> None:
        self._context = context
        self._collector = collector
        self._event_sink = event_sink

        self._buffer = ""
        # Length of the cut-off reply's text carried into `_buffer` by a
        # continuing turn; dropped again if that turn ends in a terminal tool.
        self._carried = 0
        self._web_records: list[dict[str, Any]] = []
        self._quote_memo: QuoteMemo = {}
        self.streamed_answer = ""
        # The text a model call had shown when it failed mid-stream and was taken back; "" once another call starts.
        # A run that ends on that failure keeps it as its answer (`model_failure_answer`, `answer_cut_off`).
        self.cut_off_answer = ""
        self._emit_interval = answer_delta_min_interval()
        self._last_emit = 0.0
        # What this turn's last live refresh sent; None before its first.
        self._sent_citations: list[dict[str, Any]] | None = None
        self._withheld = False
        # A text-only reply a POST_MODEL hook sent back for another try stays
        # on screen after the next turn resets `_buffer`; clear it then.
        self._stale_on_screen = False

        # Reasoning/thinking accumulation (Phase 1f) — one entry per model
        # turn that actually reasoned. Populated from the SAME `AgentEvent`
        # stream `Agent.stream()` fans this class's events out of, so it
        # requires no separate subscription; `AnswerFinalizer` reads
        # `reasoning_turns` once the run completes to decide whether/how
        # much to persist (see `reasoning_persistence.py`).
        self._reasoning_buffer = ""
        self.reasoning_turns: list[dict[str, Any]] = []
        self._model_call_reasoning_start = 0

    async def on_event(self, event: "AgentEvent") -> None:
        if event.event_type == EventType.TEXT_MESSAGE_START:
            self._start_turn(continues=bool(event.payload.get("continues_truncated")))
        elif event.event_type == EventType.TEXT_MESSAGE_CONTENT:
            await self._on_delta(event.payload.get("delta", ""))
        elif event.event_type == EventType.TEXT_MESSAGE_END:
            if event.payload.get("discarded"):
                await self._discard_model_call()
        elif event.event_type == EventType.TOOL_CALL_START:
            # Skip clearing the buffer for terminal tools whose answer is
            # streamed via TEXT_MESSAGE_CONTENT deltas extracted from the
            # tool call arguments (e.g. final_answer.answer_markdown).
            # Clearing now would erase the live answer before the run ends.
            tool_name = event.payload.get("tool", "")
            if self._is_streaming_terminal_tool(tool_name):
                await self._drop_carried_text()
            else:
                await self._clear_preamble()
        elif event.event_type in (EventType.AGENT_COMPLETE, EventType.CANCELLATION):
            # A stopped run ends in CANCELLATION, never AGENT_COMPLETE; without
            # this the finalizer saw "" and saved the stopped answer empty.
            self.streamed_answer = self._buffer
            # Flush only what the limiter actually withheld, so a turn it
            # never throttled does not pay for a second full-size frame.
            if self._withheld and self._buffer:
                await self._emit_state_delta()
        elif event.event_type == EventType.CANCELLATION:
            # A stopped run never completes: its answer so far is the turn still on screen.
            self.streamed_answer = self._buffer
        elif event.event_type == EventType.REASONING_MESSAGE_START:
            self._reasoning_buffer = ""
        elif event.event_type == EventType.REASONING_MESSAGE_CONTENT:
            self._reasoning_buffer += event.payload.get("delta", "")
        elif event.event_type == EventType.REASONING_MESSAGE_END:
            if self._reasoning_buffer and not event.payload.get("discarded"):
                self.reasoning_turns.append({
                    "turnIndex": event.payload.get("turn_index"),
                    "content": self._reasoning_buffer,
                })
            self._reasoning_buffer = ""

    @staticmethod
    def _is_streaming_terminal_tool(tool_name: str) -> bool:
        """Return True for terminal tools that stream their answer via
        TEXT_MESSAGE_CONTENT deltas extracted from tool call arguments.
        Clearing the preamble buffer for these tools would erase the live
        answer mid-flight."""
        from app.agent_loop_lib.tools.builtin.planning.final_answer import (
            final_answer_enabled,
        )
        if not final_answer_enabled():
            return False
        from app.agent_loop_lib.tools.builtin.planning.final_answer import (
            FinalAnswerTool,
        )
        return tool_name == FinalAnswerTool().name

    def _start_turn(self, *, continues: bool = False) -> None:
        """Snapshot the citation state for this turn's normalization calls.
        Stable within a turn since no tools execute mid-model-call.
        `continues`: this turn resumes a reply cut off at the output-token
        limit, so the text streamed so far stays on screen unless the turn
        ends in a tool call instead."""
        self._carried = len(self._buffer) if continues else 0
        self.cut_off_answer = ""
        if not continues:
            self._stale_on_screen = self._stale_on_screen or bool(self._buffer)
            self._buffer = ""
        self._model_call_reasoning_start = len(self.reasoning_turns)
        self._last_emit = 0.0
        self._sent_citations = None
        self._withheld = False
        self._web_records = self._collector.web_records

    async def _on_delta(self, delta: str) -> None:
        if not delta:
            return
        self._buffer += delta
        if self._due_for_emit():
            await self._emit_state_delta(delta)

    def _due_for_emit(self) -> bool:
        """Rate-limit the live-citation refresh.

        `_emit_state_delta` re-normalizes the WHOLE accumulated answer, so
        per-token calls made it quadratic in answer length (22% of
        query-service CPU). Raw text still streams per token on its own
        channel; only the citation overlay refreshes less often.
        """
        if self._emit_interval <= 0:
            return True
        now = time.monotonic()
        if (now - self._last_emit) < self._emit_interval:
            self._withheld = True
            return False
        self._last_emit = now
        self._withheld = False
        return True

    async def _emit_state_delta(self, chunk: str = "", *, discarded: bool = False) -> None:
        self._stale_on_screen = False
        from app.agents.agent_loop.private_turn import private_stream_text

        # A Private mode shows only this turn's citations here too, before the numbering would take any https link.
        # Read at each refresh: a list the server writes into the answer (``server_lists``) cites its rows as they come.
        ref_mapper = self._collector.citation_ref_mapper
        normalized, citations, confidence = resolve_streamed_answer(
            private_stream_text(self._context, self._buffer, final=True), self._collector,
            ref_to_url=ref_mapper.ref_to_url if ref_mapper is not None else None, web_records=self._web_records, quote_memo=self._quote_memo,
        )
        # The client keeps what it has: every cited passage in full with each refresh was most of an answer's stream.
        # Not after a discard, as it drops the refreshes that came before that one.
        same_citations = not discarded and citations == self._sent_citations
        self._sent_citations = citations
        for evt in self._context.formatter.answer_delta(
            self._context, chunk=chunk, accumulated=normalized, citations=citations, same_citations=same_citations,
            confidence=confidence, raw_length=len(self._buffer), discarded=discarded,
        ):
            await self._event_sink.write(evt)

    async def _discard_model_call(self) -> None:
        """The model call failed mid-stream and may be retried: take back
        what it streamed so the retry does not show it a second time."""
        del self.reasoning_turns[self._model_call_reasoning_start:]
        self.cut_off_answer = self._buffer
        self._buffer = self._buffer[:self._carried]
        await self._emit_state_delta(discarded=True)

    async def _drop_carried_text(self) -> None:
        """A turn that followed a cut-off reply wrote its answer through a
        terminal tool instead of continuing it, so the carried-over text is
        not part of the answer."""
        if not self._carried:
            # Nothing of this turn is on screen yet, but a reply sent back may be.
            if self._stale_on_screen and not self._buffer:
                await self._clear_preamble()
            return
        self._buffer = self._buffer[self._carried:]
        self._carried = 0
        await self._emit_state_delta()

    async def _clear_preamble(self) -> None:
        """A tool call is about to run for the turn that was just streamed
        — it was never the final answer. Clear it immediately rather than
        leaving it on screen until the next turn's `TEXT_MESSAGE_START`
        (which could be many seconds away, or never, if this was the run's
        last tool call). No-ops on the 2nd+ tool call within the same turn
        (buffer already cleared by the 1st).

        AG-UI mode needs no separate signal here: `Agent.step()`'s
        streaming branch always emits `TEXT_MESSAGE_END` for a turn before
        its tool calls are dispatched, so `AGUIEventEmitter` has already
        closed that turn's message by the time this fires — the frontend
        drops an ended message with no following `RUN_FINISHED` the same
        way it drops this legacy empty-buffer reset."""
        self._carried = 0
        if not self._buffer and not self._stale_on_screen:
            return
        self._buffer = ""
        self._stale_on_screen = False
        self._sent_citations = []
        for evt in self._context.formatter.answer_delta(
            self._context, chunk="", accumulated="", citations=[], raw_length=0,
        ):
            await self._event_sink.write(evt)
