"""Agent-loop events -> PipesHub SSE event format (`sse_emitter.py`) and the
push-to-pull streaming bridge (`stream_bridge.py`) — Phase 7/8 of the
migration, plus the live-answer-streaming fix (`stream_bridge.py` now drives
`agent.stream(goal)` + `agent.last_stream_result` rather than plain
`agent.run(goal)` — see `answer_streamer.py`)."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any, Never
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agent_loop_lib.events.base import (
    AgentEvent,
    EventType,
    RunContext,
    ToolCallStatus,
)
from app.agents.agent_loop.error_classification import _USER_MESSAGES
from app.agents.agent_loop.sse_emitter import SSEEventEmitter
from app.agents.agent_loop.stream_bridge import (
    QueueEventSink,
    _heartbeat,
    run_agent_loop_stream,
    sse_queue_maxsize,
)
from app.utils.conversation_tasks import _conversation_tasks, register_task
from tests.support.settle import settle

_RUN_CTX = RunContext(role_name="pipeshub-agent", model="gpt-4")


def _event(event_type: EventType, payload: dict[str, Any]) -> AgentEvent:
    return AgentEvent(event_type=event_type, run_context=_RUN_CTX, payload=payload)


def _stream_agent(result: Any, events: list[AgentEvent] | None = None) -> MagicMock:
    """Builds a `MagicMock` agent whose `.stream(goal)` yields `events` (if
    any) then leaves `.last_stream_result` set to `result` — the shape
    `stream_bridge.py::_produce()` drives now (`agent.stream()` +
    `agent.last_stream_result`, not a plain `await agent.run(goal)`)."""
    agent = MagicMock()
    agent.last_stream_result = None

    async def _fake_stream(goal, **kwargs):
        for event in events or []:
            yield event
        agent.last_stream_result = result

    agent.stream = _fake_stream
    return agent


def _slow_stream_agent(result: Any, delay: float) -> MagicMock:
    """Like `_stream_agent`, but `.stream()` sleeps `delay` seconds before
    completing (yielding no events) — used to exercise the `_heartbeat`
    task, which only has something to do while the agent run is between
    real events."""
    agent = MagicMock()
    agent.last_stream_result = None

    async def _fake_stream(goal, **kwargs):
        await asyncio.sleep(delay)
        agent.last_stream_result = result
        return
        yield  # pragma: no cover - unreachable; marks this as an async generator

    agent.stream = _fake_stream
    return agent


class TestQueueEventSink:
    async def test_write_puts_event_on_queue(self) -> None:
        queue: asyncio.Queue = asyncio.Queue()
        sink = QueueEventSink(queue)

        result = await sink.write({"event": "status", "data": {"message": "hi"}})

        assert result is True
        assert queue.qsize() == 1
        assert await queue.get() == {"event": "status", "data": {"message": "hi"}}

    async def test_preserves_fifo_order(self) -> None:
        queue: asyncio.Queue = asyncio.Queue()
        sink = QueueEventSink(queue)

        await sink.write({"event": "a"})
        await sink.write({"event": "b"})

        assert (await queue.get())["event"] == "a"
        assert (await queue.get())["event"] == "b"


class TestSseQueueMaxsize:
    def test_default_is_bounded(self, monkeypatch) -> None:
        monkeypatch.delenv("PIPESHUB_SSE_QUEUE_MAXSIZE", raising=False)
        assert sse_queue_maxsize() == 1000

    def test_reads_env_override(self, monkeypatch) -> None:
        monkeypatch.setenv("PIPESHUB_SSE_QUEUE_MAXSIZE", "42")
        assert sse_queue_maxsize() == 42

    def test_invalid_env_falls_back_to_default(self, monkeypatch) -> None:
        monkeypatch.setenv("PIPESHUB_SSE_QUEUE_MAXSIZE", "not-a-number")
        assert sse_queue_maxsize() == 1000

    def test_non_positive_env_falls_back_to_default(self, monkeypatch) -> None:
        monkeypatch.setenv("PIPESHUB_SSE_QUEUE_MAXSIZE", "0")
        assert sse_queue_maxsize() == 1000


class TestQueueEventSinkCoalescing:
    """Regression coverage for the reduce-request-hotpath todo: token/
    thinking deltas must coalesce (not grow the queue unbounded, and not
    stall the run) once the bounded queue is full, while every other event
    kind keeps strict FIFO ordering and is never dropped or merged."""

    async def _fill_queue(self, queue: "asyncio.Queue[Any]") -> None:
        for i in range(queue.maxsize):
            queue.put_nowait({"event": "filler", "data": {"i": i}})

    async def test_answer_chunk_deltas_merge_while_queue_is_full(self) -> None:
        queue: asyncio.Queue = asyncio.Queue(maxsize=2)
        sink = QueueEventSink(queue)
        await self._fill_queue(queue)

        await sink.write({"event": "answer_chunk", "data": {"chunk": "Hel", "accumulated": "Hel"}})
        await sink.write({"event": "answer_chunk", "data": {"chunk": "lo", "accumulated": "Hello"}})

        # Still full -- both deltas merged into the one pending slot rather
        # than blocking `write()` or growing the queue past maxsize.
        assert queue.qsize() == 2

        await queue.get()  # drain one filler -> room for the merged delta below
        await sink.flush()
        assert queue.qsize() == 2  # remaining filler + the merged delta
        await queue.get()  # remaining filler
        merged = await queue.get()
        assert merged == {"event": "answer_chunk", "data": {"chunk": "Hello", "accumulated": "Hello"}}

    async def test_text_message_content_deltas_key_on_message_id(self) -> None:
        """Two different messages' deltas (e.g. main answer vs. a spawned
        sub-agent's) must never merge into each other even though both use
        the same event name, and each keeps its own pending slot rather than
        evicting the other."""
        queue: asyncio.Queue = asyncio.Queue(maxsize=1)
        sink = QueueEventSink(queue)
        await self._fill_queue(queue)

        await sink.write({"event": "TEXT_MESSAGE_CONTENT", "data": {"messageId": "m1", "delta": "A"}})
        await sink.write({"event": "TEXT_MESSAGE_CONTENT", "data": {"messageId": "m2", "delta": "B"}})
        # Both held (queue full); neither write blocked on the other's flush.
        assert queue.qsize() == 1

        await queue.get()  # drain filler
        # maxsize=1, so flush() blocks after m1 until the consumer drains it.
        flush_task = asyncio.ensure_future(sink.flush())

        # Flushed in arrival order, unmerged.
        assert await queue.get() == {"event": "TEXT_MESSAGE_CONTENT", "data": {"messageId": "m1", "delta": "A"}}
        assert await queue.get() == {"event": "TEXT_MESSAGE_CONTENT", "data": {"messageId": "m2", "delta": "B"}}
        await settle(flush_task)

    async def test_non_coalescable_event_flushes_pending_delta_first_then_blocks(self) -> None:
        """A tool/lifecycle event must never be silently dropped or
        reordered ahead of an already-pending delta, even under backpressure."""
        queue: asyncio.Queue = asyncio.Queue(maxsize=1)
        sink = QueueEventSink(queue)
        await self._fill_queue(queue)

        await sink.write({"event": "answer_chunk", "data": {"chunk": "a", "accumulated": "a"}})

        write_task = asyncio.ensure_future(
            sink.write({"event": "tool_call_start", "data": {"tool": "web_search"}})
        )
        await asyncio.sleep(0)
        assert not write_task.done()  # blocked: queue still full of filler + pending delta

        # `maxsize=1` means the pending delta and the new event each need
        # their own freed slot -- two drains before `write_task` (flush-
        # pending-then-put-new) can finish.
        await queue.get()  # drain filler -> pending delta flushes into the freed slot
        await queue.get()  # drain the flushed delta -> tool_call_start itself flushes
        await settle(write_task)
        assert await queue.get() == {"event": "tool_call_start", "data": {"tool": "web_search"}}

    async def test_flush_is_a_noop_with_nothing_pending(self) -> None:
        queue: asyncio.Queue = asyncio.Queue()
        sink = QueueEventSink(queue)
        await sink.flush()
        assert queue.qsize() == 0

    async def test_uncoalescable_events_never_merge(self) -> None:
        queue: asyncio.Queue = asyncio.Queue()
        sink = QueueEventSink(queue)

        await sink.write({"event": "status", "data": {"message": "one"}})
        await sink.write({"event": "status", "data": {"message": "two"}})

        assert queue.qsize() == 2

    async def test_state_delta_add_op_never_coalesces_with_pending_replace_snapshot(self) -> None:
        """Regression for the artifact-events fix: `AGUIFormatter.artifact()`
        emits `STATE_DELTA` with an `add /artifacts/-` op, on the SAME event
        name `AGUIFormatter.answer_delta()`'s `replace` snapshot uses. Naive
        snapshot coalescing (treat every `STATE_DELTA` as supersedable) would
        let the artifact `add` silently overwrite -- or be overwritten by --
        an adjacent answer-delta snapshot. Both must reach the queue."""
        queue: asyncio.Queue = asyncio.Queue(maxsize=1)
        sink = QueueEventSink(queue)
        await self._fill_queue(queue)

        answer_delta = {
            "event": "STATE_DELTA",
            "data": {"delta": [{"op": "replace", "path": "/normalizedAnswer", "value": "Hel"}]},
        }
        artifact_add = {
            "event": "STATE_DELTA",
            "data": {"delta": [{"op": "add", "path": "/artifacts/-", "value": {"fileName": "out.csv"}}]},
        }
        await sink.write(answer_delta)
        # Pending now holds the answer-delta snapshot (queue full).

        write_task = asyncio.ensure_future(sink.write(artifact_add))
        await asyncio.sleep(0)
        assert not write_task.done()  # blocked: flushing the pending snapshot needs a freed slot

        # `maxsize=1` means the flushed snapshot and the `add` op each need
        # their own freed slot -- two drains before `write_task` (flush-
        # pending-then-put-new) can finish, same shape as the existing
        # non-coalescable-event test above.
        await queue.get()  # drain filler -> pending answer-delta snapshot flushes
        flushed_snapshot = await queue.get()  # drain it -> artifact_add itself flushes
        await settle(write_task)

        assert flushed_snapshot == answer_delta
        assert await queue.get() == artifact_add

    async def test_a_newer_snapshot_keeps_what_it_leaves_out_of_the_one_it_is_merged_with(self) -> None:
        """A snapshot leaves its citations out when they are those of the one before, which the client then never saw."""
        queue: asyncio.Queue = asyncio.Queue(maxsize=1)
        sink = QueueEventSink(queue)
        await self._fill_queue(queue)

        def snapshot(**values: object) -> dict[str, Any]:
            return {"event": "STATE_DELTA", "data": {"delta": [{"op": "replace", "path": f"/{k}", "value": v} for k, v in values.items()], "runId": "r"}}

        await sink.write(snapshot(citations=[], normalizedAnswer="a", rawLength=1))
        await sink.write(snapshot(citations=[{"id": 1}], normalizedAnswer="ab", rawLength=2))
        await sink.write(snapshot(normalizedAnswer="abc", rawLength=3))
        await queue.get()
        await sink.flush()

        assert await queue.get() == snapshot(citations=[{"id": 1}], normalizedAnswer="abc", rawLength=3)

    async def test_the_snapshot_marking_a_discard_never_merges_into_the_next(self) -> None:
        """The client drops answer snapshots after `message_discarded` until it
        sees the one marked `/discarded`; merged away, the marker is lost and
        the error answer or retry that follows would be dropped too."""
        queue: asyncio.Queue = asyncio.Queue(maxsize=1)
        sink = QueueEventSink(queue)
        await self._fill_queue(queue)

        cleared = {"event": "STATE_DELTA", "data": {"delta": [
            {"op": "replace", "path": "/normalizedAnswer", "value": ""},
            {"op": "replace", "path": "/discarded", "value": True},
        ]}}
        error = {"event": "STATE_DELTA", "data": {"delta": [
            {"op": "replace", "path": "/normalizedAnswer", "value": "The call failed."},
        ]}}
        cleared_write = asyncio.ensure_future(sink.write(cleared))
        await asyncio.sleep(0)
        assert not cleared_write.done(), "a marked snapshot waits for a slot instead of pending"

        await queue.get()
        await settle(cleared_write)
        await sink.write(error)

        assert await queue.get() == cleared
        await sink.flush()
        assert await queue.get() == error

    async def test_state_delta_two_adjacent_add_ops_never_merge(self) -> None:
        """Two artifacts registered back-to-back must both survive even
        though they share the same `(STATE_DELTA, "")` coalesce key an
        `add`-unaware implementation would use."""
        queue: asyncio.Queue = asyncio.Queue()
        sink = QueueEventSink(queue)

        first = {"event": "STATE_DELTA", "data": {"delta": [{"op": "add", "path": "/artifacts/-", "value": {"fileName": "a.csv"}}]}}
        second = {"event": "STATE_DELTA", "data": {"delta": [{"op": "add", "path": "/artifacts/-", "value": {"fileName": "b.csv"}}]}}
        await sink.write(first)
        await sink.write(second)

        assert queue.qsize() == 2
        assert await queue.get() == first
        assert await queue.get() == second


class TestSSEEventEmitterTranslation:
    async def test_run_started_maps_to_planning_status(self) -> None:
        sink = MagicMock()
        sink.write = AsyncMock(return_value=True)
        emitter = SSEEventEmitter(sink)

        await emitter.emit(_event(EventType.RUN_STARTED, {}))

        sink.write.assert_awaited_once_with(
            {"event": "status", "data": {"status": "planning", "message": "Planning next step..."}}
        )

    async def test_tool_call_start_maps_to_executing_status(self) -> None:
        sink = MagicMock()
        sink.write = AsyncMock(return_value=True)
        emitter = SSEEventEmitter(sink)

        await emitter.emit(_event(EventType.TOOL_CALL_START, {"tool": "jira_search"}))

        sink.write.assert_awaited_once_with(
            {"event": "status", "data": {"status": "executing", "message": "Using jira_search..."}}
        )

    async def test_tool_call_end_success_maps_to_tool_result(self) -> None:
        sink = MagicMock()
        sink.write = AsyncMock(return_value=True)
        emitter = SSEEventEmitter(sink)

        await emitter.emit(_event(EventType.TOOL_CALL_END, {"tool": "jira_search", "content": "3 issues found"}))

        sink.write.assert_awaited_once_with(
            {
                "event": "tool_result",
                "data": {
                    "tool": "jira_search",
                    "result": "3 issues found",
                    "status": "success",
                    "summary": None,
                },
            }
        )

    async def test_tool_call_end_success_includes_result_summary_when_present(self) -> None:
        sink = MagicMock()
        sink.write = AsyncMock(return_value=True)
        emitter = SSEEventEmitter(sink)

        await emitter.emit(
            _event(
                EventType.TOOL_CALL_END,
                {"tool": "jira_search", "content": "3 issues found", "result_summary": "Found 3 issues"},
            )
        )

        sink.write.assert_awaited_once_with(
            {
                "event": "tool_result",
                "data": {
                    "tool": "jira_search",
                    "result": "3 issues found",
                    "status": "success",
                    "summary": "Found 3 issues",
                },
            }
        )

    async def test_tool_call_end_error_maps_to_error_status(self) -> None:
        sink = MagicMock()
        sink.write = AsyncMock(return_value=True)
        emitter = SSEEventEmitter(sink)

        await emitter.emit(
            _event(EventType.TOOL_CALL_END, {"tool": "jira_search", "content": None, "is_error": True})
        )

        sink.write.assert_awaited_once_with(
            {
                "event": "tool_result",
                "data": {"tool": "jira_search", "result": None, "status": "error", "summary": None},
            }
        )

    async def test_tool_blocked_alias_maps_to_error_tool_result(self) -> None:
        """`TOOL_CALL_END` aliased from `TOOL_BLOCKED` carries an explicit
        `status: ToolCallStatus.BLOCKED` — see `sse_emitter.py`'s module
        docstring."""
        sink = MagicMock()
        sink.write = AsyncMock(return_value=True)
        emitter = SSEEventEmitter(sink)

        await emitter.emit(
            _event(EventType.TOOL_CALL_END, {
                "tool": "jira_search", "reason": "blocked after 3 failures", "status": ToolCallStatus.BLOCKED,
            })
        )

        sink.write.assert_awaited_once_with(
            {"event": "tool_result", "data": {"tool": "jira_search", "result": "blocked after 3 failures", "status": "error"}}
        )

    async def test_a_call_awaiting_approval_is_an_unrun_call_for_legacy_clients(self) -> None:
        sink = MagicMock()
        sink.write = AsyncMock(return_value=True)
        emitter = SSEEventEmitter(sink)

        await emitter.emit(
            _event(EventType.TOOL_CALL_END, {
                "tool": "mcp_jira_create_issue", "reason": "Waiting for your approval.",
                "status": ToolCallStatus.AWAITING_APPROVAL,
            })
        )

        sink.write.assert_awaited_once_with(
            {"event": "tool_result", "data": {"tool": "mcp_jira_create_issue", "result": "Waiting for your approval.", "status": "error"}}
        )

    async def test_unmapped_event_types_are_silently_dropped(self) -> None:
        sink = MagicMock()
        sink.write = AsyncMock(return_value=True)
        emitter = SSEEventEmitter(sink)

        await emitter.emit(_event(EventType.RUN_FINISHED, {}))
        await emitter.emit(_event(EventType.TEXT_MESSAGE_CONTENT, {"delta": "hi"}))

        sink.write.assert_not_awaited()


_CHILD_CTX = _RUN_CTX.child(role_name="internal_exploration_agent", model="gpt-4")


def _child_event(event_type: EventType, payload: dict[str, Any]) -> AgentEvent:
    return AgentEvent(event_type=event_type, run_context=_CHILD_CTX, payload=payload)


class TestSSEEventEmitterChildVisibility:
    """A sub-agent's events (`run_context.parent_run_id is not None`) must
    be distinguishable from the top-level agent's own — mirrors
    `AGUIEventEmitter`'s `parentRunId` nesting, translated into the legacy
    flat `{event, data}` shape instead of AG-UI frames (see `sse_emitter.py`
    module docstring). Every root-level case above is unaffected — asserted
    again here as a contrast, not just by omission."""

    async def test_child_run_started_is_not_a_second_planning_status(self) -> None:
        sink = MagicMock()
        sink.write = AsyncMock(return_value=True)
        emitter = SSEEventEmitter(sink)

        await emitter.emit(_child_event(EventType.RUN_STARTED, {}))

        sink.write.assert_awaited_once_with({
            "event": "status",
            "data": {
                "status": "sub_agent_started",
                "message": "Delegating to internal_exploration_agent...",
                "agent": "internal_exploration_agent",
                "run_id": _CHILD_CTX.run_id,
                "parent_run_id": _RUN_CTX.run_id,
            },
        })

    async def test_child_run_finished_is_surfaced_unlike_root(self) -> None:
        """Root RUN_FINISHED is silently dropped (see
        `test_unmapped_event_types_are_silently_dropped`) — a child's is
        the only thing that closes its nested activity for a legacy client."""
        sink = MagicMock()
        sink.write = AsyncMock(return_value=True)
        emitter = SSEEventEmitter(sink)

        await emitter.emit(_child_event(EventType.RUN_FINISHED, {}))

        sink.write.assert_awaited_once_with({
            "event": "status",
            "data": {
                "status": "sub_agent_finished",
                "message": "internal_exploration_agent finished.",
                "agent": "internal_exploration_agent",
                "run_id": _CHILD_CTX.run_id,
                "parent_run_id": _RUN_CTX.run_id,
            },
        })

    async def test_child_run_error_is_surfaced_unlike_root(self) -> None:
        sink = MagicMock()
        sink.write = AsyncMock(return_value=True)
        emitter = SSEEventEmitter(sink)

        await emitter.emit(_child_event(EventType.RUN_ERROR, {"error": "connector timed out"}))

        sink.write.assert_awaited_once_with({
            "event": "status",
            "data": {
                "status": "sub_agent_error",
                "message": "internal_exploration_agent failed: connector timed out",
                "agent": "internal_exploration_agent",
                "run_id": _CHILD_CTX.run_id,
                "parent_run_id": _RUN_CTX.run_id,
            },
        })

    async def test_child_tool_call_start_names_the_sub_agent(self) -> None:
        sink = MagicMock()
        sink.write = AsyncMock(return_value=True)
        emitter = SSEEventEmitter(sink)

        await emitter.emit(_child_event(EventType.TOOL_CALL_START, {"tool": "jira_search"}))

        sink.write.assert_awaited_once_with({
            "event": "status",
            "data": {
                "status": "executing",
                "message": "internal_exploration_agent using jira_search...",
                "agent": "internal_exploration_agent",
                "run_id": _CHILD_CTX.run_id,
                "parent_run_id": _RUN_CTX.run_id,
            },
        })

    async def test_child_tool_call_end_includes_agent_and_run_ids(self) -> None:
        sink = MagicMock()
        sink.write = AsyncMock(return_value=True)
        emitter = SSEEventEmitter(sink)

        await emitter.emit(
            _child_event(EventType.TOOL_CALL_END, {"tool": "jira_search", "content": "3 issues found"})
        )

        sink.write.assert_awaited_once_with({
            "event": "tool_result",
            "data": {
                "tool": "jira_search",
                "result": "3 issues found",
                "status": "success",
                "summary": None,
                "agent": "internal_exploration_agent",
                "run_id": _CHILD_CTX.run_id,
                "parent_run_id": _RUN_CTX.run_id,
            },
        })

    async def test_child_tool_blocked_alias_includes_agent_and_run_ids(self) -> None:
        sink = MagicMock()
        sink.write = AsyncMock(return_value=True)
        emitter = SSEEventEmitter(sink)

        await emitter.emit(_child_event(EventType.TOOL_CALL_END, {
            "tool": "jira_search", "reason": "blocked after 3 failures", "status": ToolCallStatus.BLOCKED,
        }))

        sink.write.assert_awaited_once_with({
            "event": "tool_result",
            "data": {
                "tool": "jira_search",
                "result": "blocked after 3 failures",
                "status": "error",
                "agent": "internal_exploration_agent",
                "run_id": _CHILD_CTX.run_id,
                "parent_run_id": _RUN_CTX.run_id,
            },
        })

    async def test_root_events_are_completely_unaffected_by_child_support(self) -> None:
        """Contrast case: the exact same event types on the ROOT context
        must keep producing the EXACT pre-existing shape (no `agent`/
        `run_id`/`parent_run_id` keys) — this is the back-compat guarantee
        every test in `TestSSEEventEmitterTranslation` above already pins,
        restated here next to the child cases for visibility."""
        sink = MagicMock()
        sink.write = AsyncMock(return_value=True)
        emitter = SSEEventEmitter(sink)

        await emitter.emit(_event(EventType.TOOL_CALL_START, {"tool": "jira_search"}))

        sink.write.assert_awaited_once_with(
            {"event": "status", "data": {"status": "executing", "message": "Using jira_search..."}}
        )


# 2026-07-27 03:00:00 UTC, a Monday; Sunday 8:00 PM in California.
_MON_0300_UTC = 1785121200000


def _record_header_created_at() -> str:
    """The `Created At:` line a tool renders for a record, as the model sees it."""
    from app.config.constants.arangodb import Connectors, OriginTypes
    from app.models.entities import Record, RecordType

    record = Record(
        record_name="r", record_type=RecordType.FILE, external_record_id="e", version=1,
        origin=OriginTypes.CONNECTOR, connector_name=Connectors.GOOGLE_DRIVE, connector_id="c",
        source_created_at=_MON_0300_UTC,
    )
    return next(line for line in record.to_llm_context().splitlines() if line.startswith("Created At:"))


class TestRunAgentLoopStream:
    @staticmethod
    def _base_kwargs() -> dict[str, Any]:
        return {
            "query_info": {"query": "hello", "chatMode": "react"},
            "user_info": {"userId": "user-1", "orgId": "org-1"},
            "llm": MagicMock(),
            "log": MagicMock(),
            "retrieval_service": MagicMock(),
            "graph_provider": MagicMock(),
            "reranker_service": MagicMock(),
            "config_service": MagicMock(),
        }

    async def test_build_initial_state_failure_yields_error_event(self) -> None:
        with (
            patch(
                "app.modules.agents.qna.chat_state.build_initial_state",
                side_effect=RuntimeError("boom"),
            ),
            patch(
                "app.utils.execute_query.has_sql_connector_configured",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "app.utils.fetch_slack_thread.has_slack_connector_configured",
                new=AsyncMock(return_value=False),
            ),
        ):
            events = [chunk async for chunk in run_agent_loop_stream(**self._base_kwargs())]

        assert len(events) == 1
        assert events[0].startswith("event: error\n")
        # Raw exception text is classified (`error_classification.py`) into a
        # stable `type` + friendly `message` rather than leaked verbatim.
        payload = json.loads(events[0].split("data: ", 1)[1].strip())
        assert payload["type"] == "unknown"
        assert "boom" not in payload["message"]

    @pytest.mark.parametrize("keeps_raw_text", [True, False])
    async def test_a_failed_run_is_answered_from_its_raw_error(self, keeps_raw_text: bool) -> None:
        """The answer's code comes from the provider's own text (`error_detail`): `error` holds only why, for the
        frames and the parent model, and would read as an unknown failure. A result that keeps no raw text (a
        duck-typed one) is answered from its `error`."""
        from app.agent_loop_lib.core.types import AgentResult, Goal

        raw = "LLM call failed: LangChain transport error (complete): RateLimitError: Error code: 429 - slow down"
        failed: Any = (
            AgentResult(goal=Goal(description="q"), success=False,
                        error="LLM call failed: rate_limited (RateLimitError, HTTP 429)").with_error_detail(raw)
            if keeps_raw_text else SimpleNamespace(success=False, error=raw, cancelled=False, confidence=None,
                                                   output=None, needs_input=None, end_event="llm_call_failed",
                                                   error_class="rate_limited")
        )
        seen: dict[str, Any] = {}

        async def _fake_create(self, context, llm, chat_mode, *, query, model_name="", session_id=None, model_key=None) -> tuple[Any, ...]:
            return _stream_agent(failed), MagicMock(), MagicMock(), []

        async def _fake_finalizer_run(self, **kwargs: object) -> dict[str, str]:
            seen.update(kwargs)
            return {"answer": "x"}

        with (
            patch("app.modules.agents.qna.chat_state.build_initial_state",
                  return_value={"org_id": "org-1", "user_id": "user-1", "query": "hello"}),
            patch("app.utils.execute_query.has_sql_connector_configured", new=AsyncMock(return_value=False)),
            patch("app.utils.fetch_slack_thread.has_slack_connector_configured", new=AsyncMock(return_value=False)),
            patch("app.agents.agent_loop.stream_bridge.PipesHubAgentFactory.create", new=_fake_create),
            patch("app.agents.agent_loop.stream_bridge.AnswerFinalizer.run", new=_fake_finalizer_run),
        ):
            [chunk async for chunk in run_agent_loop_stream(**self._base_kwargs())]

        assert (seen["agent_success"], seen["agent_error"]) == (False, raw)

    async def test_successful_run_streams_events_then_completes(self) -> None:
        async def _fake_create(self, context, llm, chat_mode, *, query, model_name="", session_id=None, model_key=None):
            await context.event_sink.write({"event": "status", "data": {"status": "planning", "message": "..."}})
            agent = _stream_agent(MagicMock(success=True, error=None))
            return agent, MagicMock(), MagicMock(), []

        async def _fake_finalizer_run(self, *, agent_success, agent_error, event_sink, agent_output=None, streamed_answer="", reasoning_turns=None, agent_confidence=None, agent_cancelled=False, agent_needs_input=None):
            await event_sink.write({"event": "complete", "data": {"answer": "42"}})
            return {"answer": "42"}

        with (
            patch(
                "app.modules.agents.qna.chat_state.build_initial_state",
                return_value={"org_id": "org-1", "user_id": "user-1", "query": "hello"},
            ),
            patch(
                "app.utils.execute_query.has_sql_connector_configured",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "app.utils.fetch_slack_thread.has_slack_connector_configured",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "app.agents.agent_loop.stream_bridge.PipesHubAgentFactory.create",
                new=_fake_create,
            ),
            patch(
                "app.agents.agent_loop.stream_bridge.AnswerFinalizer.run",
                new=_fake_finalizer_run,
            ),
        ):
            events = [chunk async for chunk in run_agent_loop_stream(**self._base_kwargs())]

        assert len(events) == 2
        assert events[0].startswith("event: status\n")
        assert events[1].startswith("event: complete\n")
        assert json.loads(events[1].split("data: ", 1)[1].strip()) == {"answer": "42"}

    async def test_record_dates_in_the_run_use_the_users_time_zone(self) -> None:
        """Tools run inside the run's task render record dates in the user's
        zone, weekday included; nothing outside the run is affected."""
        seen: dict[str, str] = {}

        async def _fake_create(self, context, llm, chat_mode, *, query, model_name="", session_id=None, model_key=None) -> tuple[Any, Any, Any, list[Any]]:
            seen["header"] = await asyncio.create_task(asyncio.to_thread(_record_header_created_at))
            return _stream_agent(MagicMock(success=True, error=None)), MagicMock(), MagicMock(), []

        async def _fake_finalizer_run(self, **kwargs) -> dict[str, str]:
            return {"answer": "ok"}

        with (
            patch(
                "app.modules.agents.qna.chat_state.build_initial_state",
                return_value={
                    "org_id": "org-1", "user_id": "user-1", "query": "hello",
                    "timezone": "America/Los_Angeles",
                },
            ),
            patch(
                "app.agents.agent_loop.stream_bridge.PipesHubAgentFactory.create",
                new=_fake_create,
            ),
            patch(
                "app.agents.agent_loop.stream_bridge.AnswerFinalizer.run",
                new=_fake_finalizer_run,
            ),
        ):
            [chunk async for chunk in run_agent_loop_stream(**self._base_kwargs())]

        assert seen["header"] == "Created At: 2026-07-27 03:00:00 UTC (Sun, Jul 26, 2026, 8:00 PM PDT)"
        assert _record_header_created_at().endswith("(Mon, Jul 27, 2026, 3:00 AM UTC)")

    async def test_sql_allowlist_is_agent_knowledge_intersected_with_user_connectors(self) -> None:
        """Only a SQL connector that is both attached to the agent AND visible
        to this user (in this org) may be queried by `execute_sql_query`."""
        captured: dict[str, Any] = {}

        async def _fake_create(self, context, llm, chat_mode, *, query, model_name="", session_id=None, model_key=None):
            captured["allowed"] = context.tool_state.get("allowed_sql_connector_ids")
            return _stream_agent(MagicMock(success=True, error=None)), MagicMock(), MagicMock(), []

        async def _fake_finalizer_run(self, **kwargs):
            return {"answer": "ok"}

        user_instances = [
            {"_key": "pg-attached", "type": "POSTGRESQL", "isConfigured": True, "orgId": "org-1"},
            {"_key": "pg-not-attached", "type": "POSTGRESQL", "isConfigured": True, "orgId": "org-1"},
            {"_key": "pg-other-org", "type": "POSTGRESQL", "isConfigured": True, "orgId": "org-2"},
        ]
        agent_knowledge = [
            {"connectorId": "pg-attached", "type": "POSTGRESQL"},
            {"connectorId": "pg-other-org", "type": "POSTGRESQL"},
            {"connectorId": "pg-user-cannot-see", "type": "POSTGRESQL"},
        ]
        with (
            patch(
                "app.utils.connector_instances.fetch_user_connector_instances",
                new=AsyncMock(return_value=user_instances),
            ),
            patch(
                "app.modules.agents.qna.chat_state.build_initial_state",
                return_value={
                    "org_id": "org-1", "user_id": "user-1", "query": "hello",
                    "agent_knowledge": agent_knowledge,
                },
            ),
            patch(
                "app.agents.agent_loop.stream_bridge.PipesHubAgentFactory.create",
                new=_fake_create,
            ),
            patch(
                "app.agents.agent_loop.stream_bridge.AnswerFinalizer.run",
                new=_fake_finalizer_run,
            ),
        ):
            [chunk async for chunk in run_agent_loop_stream(**self._base_kwargs())]

        assert captured["allowed"] == {"pg-attached"}

    @pytest.mark.parametrize(("flags", "expected"), [
        ({"is_service_account": False}, {"pg-mine", "pg-team"}),
        # Anyone in the org may use a service agent.
        ({"is_service_account": True}, {"pg-team"}),
        ({"is_service_account": False, "service_agent": True}, {"pg-team"}),
    ])
    async def test_a_service_account_agent_queries_only_the_orgs_databases(self, flags, expected) -> None:
        captured: dict[str, Any] = {}

        async def _fake_create(self, context, llm, chat_mode, *, query, model_name="", session_id=None, model_key=None) -> tuple[Any, Any, Any, list[Any]]:
            captured["allowed"] = context.tool_state.get("allowed_sql_connector_ids")
            return _stream_agent(MagicMock(success=True, error=None)), MagicMock(), MagicMock(), []

        async def _fake_finalizer_run(self, **kwargs: object) -> dict[str, str]:
            return {"answer": "ok"}

        instances = [
            {"_key": "pg-mine", "type": "POSTGRESQL", "isConfigured": True, "orgId": "org-1", "scope": "personal"},
            {"_key": "pg-team", "type": "POSTGRESQL", "isConfigured": True, "orgId": "org-1", "scope": "team"},
        ]
        knowledge = [{"connectorId": "pg-mine", "type": "POSTGRESQL"}, {"connectorId": "pg-team", "type": "POSTGRESQL"}]
        kwargs = self._base_kwargs()
        kwargs["query_info"].update(flags)
        with (
            patch("app.utils.connector_instances.fetch_user_connector_instances", new=AsyncMock(return_value=instances)),
            patch(
                "app.modules.agents.qna.chat_state.build_initial_state",
                return_value={"org_id": "org-1", "user_id": "user-1", "query": "hello", "agent_knowledge": knowledge},
            ),
            patch("app.agents.agent_loop.stream_bridge.PipesHubAgentFactory.create", new=_fake_create),
            patch("app.agents.agent_loop.stream_bridge.AnswerFinalizer.run", new=_fake_finalizer_run),
        ):
            [chunk async for chunk in run_agent_loop_stream(**kwargs)]

        assert captured["allowed"] == expected

    async def test_terminal_answer_streamed_live_before_finalizer_runs(self) -> None:
        """`_produce()` must drive the agent via `agent.stream(goal)` and
        feed every yielded event through `TerminalAnswerStreamer` — a
        `TEXT_MESSAGE_CONTENT` delta must reach the client as a live
        `answer_chunk`, BEFORE the finalizer's own `complete` event."""
        events_to_yield = [
            _event(EventType.TEXT_MESSAGE_START, {}),
            _event(EventType.TEXT_MESSAGE_CONTENT, {"delta": "The answer is 42."}),
            _event(EventType.AGENT_COMPLETE, {"output": "The answer is 42."}),
        ]

        captured_streamed_answer: dict[str, str] = {}

        async def _fake_create(self, context, llm, chat_mode, *, query, model_name="", session_id=None, model_key=None):
            agent = _stream_agent(
                MagicMock(success=True, error=None, output="The answer is 42."),
                events=events_to_yield,
            )
            return agent, MagicMock(), MagicMock(), []

        async def _fake_finalizer_run(self, *, agent_success, agent_error, event_sink, agent_output=None, streamed_answer="", reasoning_turns=None, agent_confidence=None, agent_cancelled=False, agent_needs_input=None):
            captured_streamed_answer["value"] = streamed_answer
            await event_sink.write({"event": "complete", "data": {"answer": agent_output}})
            return {"answer": agent_output}

        with (
            patch(
                "app.modules.agents.qna.chat_state.build_initial_state",
                return_value={"org_id": "org-1", "user_id": "user-1", "query": "hello"},
            ),
            patch(
                "app.utils.execute_query.has_sql_connector_configured",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "app.utils.fetch_slack_thread.has_slack_connector_configured",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "app.agents.agent_loop.stream_bridge.PipesHubAgentFactory.create",
                new=_fake_create,
            ),
            patch(
                "app.agents.agent_loop.stream_bridge.AnswerFinalizer.run",
                new=_fake_finalizer_run,
            ),
        ):
            events = [chunk async for chunk in run_agent_loop_stream(**self._base_kwargs())]

        event_names = [chunk.split("\n", 1)[0] for chunk in events]
        assert event_names == ["event: answer_chunk", "event: complete"]
        chunk_payload = json.loads(events[0].split("data: ", 1)[1].strip())
        assert chunk_payload["accumulated"] == "The answer is 42."
        assert captured_streamed_answer["value"] == "The answer is 42."

    async def test_a_failed_run_hands_the_finalizer_its_error_code_and_the_cut_off_text(self) -> None:
        """A model call that stopped mid-answer is discarded for a retry; when the run then fails, the finalizer gets
        that text and the run's error code, so it can keep the partial answer (`answer_cut_off`, `model_busy`)."""
        events_to_yield = [
            _event(EventType.TEXT_MESSAGE_START, {}),
            _event(EventType.TEXT_MESSAGE_CONTENT, {"delta": "The deploy failed because "}),
            _event(EventType.TEXT_MESSAGE_END, {"discarded": True}),
        ]
        captured: dict[str, Any] = {}

        async def _fake_create(
            self, context, llm, chat_mode, *, query, model_name="", session_id=None, model_key=None,
        ) -> tuple[Any, MagicMock, MagicMock, list[Any]]:
            failed = MagicMock(success=False, error="LLM call failed: timeout", output=None, error_code="model_busy")
            failed.error_detail = "LLM call failed: APITimeoutError: Request timed out."
            return _stream_agent(failed, events=events_to_yield), MagicMock(), MagicMock(), []

        async def _fake_finalizer_run(self, **kwargs: Any) -> dict[str, Any]:  # noqa: ANN401 - AnswerFinalizer.run's keywords
            captured.update(kwargs)
            await kwargs["event_sink"].write({"event": "complete", "data": {"answer": ""}})
            return {"answer": ""}

        with (
            patch(
                "app.modules.agents.qna.chat_state.build_initial_state",
                return_value={"org_id": "org-1", "user_id": "user-1", "query": "hello"},
            ),
            patch("app.utils.execute_query.has_sql_connector_configured", new=AsyncMock(return_value=False)),
            patch("app.utils.fetch_slack_thread.has_slack_connector_configured", new=AsyncMock(return_value=False)),
            patch("app.agents.agent_loop.stream_bridge.PipesHubAgentFactory.create", new=_fake_create),
            patch("app.agents.agent_loop.stream_bridge.AnswerFinalizer.run", new=_fake_finalizer_run),
        ):
            _ = [chunk async for chunk in run_agent_loop_stream(**self._base_kwargs())]

        assert captured["agent_success"] is False
        assert captured["agent_error"] == "LLM call failed: APITimeoutError: Request timed out."
        assert captured["agent_error_code"] == "model_busy"
        assert captured["cut_off_answer"] == "The deploy failed because "

    @pytest.mark.parametrize("mode", ["cloud", "gpu_large"])
    async def test_an_agent_run_carries_the_routes_profile_into_the_turn(self, mode: str) -> None:
        """A built agent in a Private mode is run as a Private turn (its history and citations), from the profile the
        route resolved; a cloud run gets no profile, as before."""
        from app.agents.agent_loop.private_turn import PROFILE_STATE_KEY
        from app.agents.chat_modes.private_mode import CLOUD_PROFILE, ChatProfile
        from app.ai_mode.budget import STARTING_BUDGETS
        from app.ai_mode.contract import load_contract
        from app.ai_mode.resolver import ResolvedMode

        if mode == "cloud":
            profile = CLOUD_PROFILE
        else:
            contract = load_contract()
            resolved = ResolvedMode(mode, contract.policy(mode), "stored", False, None, contract.version, {})
            profile = ChatProfile(resolved, STARTING_BUDGETS[mode])
        seen: dict[str, Any] = {}

        async def _fake_create(
            self, context, llm, chat_mode, *, query, model_name="", session_id=None, model_key=None,
        ) -> tuple[Any, MagicMock, MagicMock, list[Any]]:
            seen.update(context.tool_state)
            ok = MagicMock(success=True, error=None, output="done", error_code=None)
            return _stream_agent(ok, events=[]), MagicMock(), MagicMock(), []

        async def _fake_finalizer_run(self, **kwargs: Any) -> dict[str, Any]:  # noqa: ANN401 - AnswerFinalizer.run's keywords
            await kwargs["event_sink"].write({"event": "complete", "data": {"answer": ""}})
            return {"answer": ""}

        with (
            patch(
                "app.modules.agents.qna.chat_state.build_initial_state",
                return_value={"org_id": "org-1", "user_id": "user-1", "query": "hello"},
            ),
            patch("app.utils.execute_query.has_sql_connector_configured", new=AsyncMock(return_value=False)),
            patch("app.utils.fetch_slack_thread.has_slack_connector_configured", new=AsyncMock(return_value=False)),
            patch("app.agents.agent_loop.stream_bridge.PipesHubAgentFactory.create", new=_fake_create),
            patch("app.agents.agent_loop.stream_bridge.AnswerFinalizer.run", new=_fake_finalizer_run),
        ):
            _ = [chunk async for chunk in run_agent_loop_stream(**self._base_kwargs(), chat_profile=profile)]

        assert seen.get("org_id") == "org-1", "the run reached the factory"
        if profile.private:
            assert seen[PROFILE_STATE_KEY] is profile
        else:
            assert PROFILE_STATE_KEY not in seen

    async def test_confidence_trailer_hidden_on_the_agent_api_path(self) -> None:
        """The agent API (`run_agent_loop_stream`) and the chat API
        (`stream_bridge.run_chat_stream`) drive the SAME
        `TerminalAnswerStreamer`/`AnswerFinalizer` pair off the same
        `PipesHubAgentFactory`, so the `---\\nConfidence:` trailer that
        `prompt_builder.py`'s `_ANSWER_CONFIDENCE` asks for must be hidden from
        the streamed text here exactly as it is on the chat path — while the raw
        text still reaches the finalizer, which parses the level off it."""
        answer = "The answer is 42."
        events_to_yield = [
            _event(EventType.TEXT_MESSAGE_START, {}),
            _event(EventType.TEXT_MESSAGE_CONTENT, {"delta": answer}),
            _event(EventType.TEXT_MESSAGE_CONTENT, {"delta": "\n\n---\nConfidence: High"}),
            _event(EventType.AGENT_COMPLETE, {}),
        ]
        captured_streamed_answer: dict[str, str] = {}

        async def _fake_create(self, context, llm, chat_mode, *, query, model_name="", session_id=None, model_key=None):
            agent = _stream_agent(
                MagicMock(success=True, error=None, output=f"{answer}\n\n---\nConfidence: High"),
                events=events_to_yield,
            )
            return agent, MagicMock(), MagicMock(), []

        async def _fake_finalizer_run(self, *, agent_success, agent_error, event_sink, agent_output=None, streamed_answer="", reasoning_turns=None, agent_confidence=None, agent_cancelled=False, agent_needs_input=None):
            captured_streamed_answer["value"] = streamed_answer
            await event_sink.write({"event": "complete", "data": {"answer": agent_output}})
            return {"answer": agent_output}

        with (
            patch(
                "app.modules.agents.qna.chat_state.build_initial_state",
                return_value={"org_id": "org-1", "user_id": "user-1", "query": "hello"},
            ),
            patch(
                "app.utils.execute_query.has_sql_connector_configured",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "app.utils.fetch_slack_thread.has_slack_connector_configured",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "app.agents.agent_loop.stream_bridge.PipesHubAgentFactory.create",
                new=_fake_create,
            ),
            patch(
                "app.agents.agent_loop.stream_bridge.AnswerFinalizer.run",
                new=_fake_finalizer_run,
            ),
        ):
            events = [chunk async for chunk in run_agent_loop_stream(**self._base_kwargs())]

        streamed = [
            json.loads(chunk.split("data: ", 1)[1].strip())
            for chunk in events
            if chunk.startswith("event: answer_chunk")
        ]
        assert streamed, "the terminal answer should have streamed live"
        assert all(payload["accumulated"] == answer for payload in streamed)
        assert streamed[-1]["confidence"] == "High"
        assert captured_streamed_answer["value"] == f"{answer}\n\n---\nConfidence: High"

    async def test_clarifying_questions_short_circuit_skips_agent_run(self) -> None:
        """When `factory.create()` returns non-empty `clarifying_questions`,
        `_produce()` must call `emit_pre_run_clarification()` instead of
        `agent.stream()`/`AnswerFinalizer.run()` — see `clarification.py`."""
        from app.agent_loop_lib.core.types import Goal
        from app.agents.actions.internal_tools.intrim_tools import (
            AskUserQuestionItemInput,
        )

        question = AskUserQuestionItemInput(
            question="Which project should this apply to?",
            options=[{"label": "Project A"}, {"label": "Project B"}, {"label": "Project C"}],
            multiSelect=False,
        )
        goal = Goal(description="do the ambiguous thing")
        agent_stream = MagicMock(side_effect=AssertionError("agent.stream() must not be called"))
        finalizer_run = AsyncMock(side_effect=AssertionError("AnswerFinalizer.run() must not be called"))

        async def _fake_create(self, context, llm, chat_mode, *, query, model_name="", session_id=None, model_key=None):
            agent = MagicMock()
            agent.stream = agent_stream
            return agent, MagicMock(), goal, [question]

        with (
            patch(
                "app.modules.agents.qna.chat_state.build_initial_state",
                return_value={
                    "org_id": "org-1", "user_id": "user-1", "query": "hello", "has_ui_client": True,
                },
            ),
            patch(
                "app.utils.execute_query.has_sql_connector_configured",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "app.utils.fetch_slack_thread.has_slack_connector_configured",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "app.agents.agent_loop.stream_bridge.PipesHubAgentFactory.create",
                new=_fake_create,
            ),
            patch(
                "app.agents.agent_loop.stream_bridge.AnswerFinalizer.run",
                new=finalizer_run,
            ),
        ):
            events = [chunk async for chunk in run_agent_loop_stream(**self._base_kwargs())]

        agent_stream.assert_not_called()
        finalizer_run.assert_not_called()
        event_names = [chunk.split("\n", 1)[0] for chunk in events]
        assert "event: ask_user_question" in event_names
        assert event_names[-1] == "event: complete"
        complete_payload = json.loads(events[-1].split("data: ", 1)[1].strip())
        assert complete_payload["answerMatchType"] == "Clarification Needed"

    async def test_agent_run_failure_emits_error_event(self) -> None:
        async def _fake_create(self, context, llm, chat_mode, *, query, model_name="", session_id=None, model_key=None):
            raise RuntimeError("transport exploded")

        with (
            patch(
                "app.modules.agents.qna.chat_state.build_initial_state",
                return_value={"org_id": "org-1", "user_id": "user-1", "query": "hello"},
            ),
            patch(
                "app.utils.execute_query.has_sql_connector_configured",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "app.utils.fetch_slack_thread.has_slack_connector_configured",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "app.agents.agent_loop.stream_bridge.PipesHubAgentFactory.create",
                new=_fake_create,
            ),
        ):
            events = [chunk async for chunk in run_agent_loop_stream(**self._base_kwargs())]

        assert len(events) == 1
        assert events[0].startswith("event: error\n")
        payload = json.loads(events[0].split("data: ", 1)[1].strip())
        assert payload["type"] == "unknown"
        assert "transport exploded" not in payload["message"]

    async def test_agent_run_failure_classifies_rate_limit_error(self) -> None:
        """A 429 raised anywhere in `_produce()` must surface with
        `type: "rate_limit"` and a friendly message — see
        `error_classification.py`."""
        async def _fake_create(self, context, llm, chat_mode, *, query, model_name="", session_id=None, model_key=None):
            raise RuntimeError("Error code: 429 - rate limit exceeded")

        with (
            patch(
                "app.modules.agents.qna.chat_state.build_initial_state",
                return_value={"org_id": "org-1", "user_id": "user-1", "query": "hello"},
            ),
            patch(
                "app.utils.execute_query.has_sql_connector_configured",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "app.utils.fetch_slack_thread.has_slack_connector_configured",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "app.agents.agent_loop.stream_bridge.PipesHubAgentFactory.create",
                new=_fake_create,
            ),
        ):
            events = [chunk async for chunk in run_agent_loop_stream(**self._base_kwargs())]

        assert len(events) == 1
        payload = json.loads(events[0].split("data: ", 1)[1].strip())
        assert payload["type"] == "rate_limit"
        assert payload["message"] == _USER_MESSAGES["rate_limit"]

    async def test_agent_run_failure_surfaces_invalid_request_provider_message(self) -> None:
        async def _fake_create(self, context, llm, chat_mode, *, query, model_name="", session_id=None, model_key=None):
            raise RuntimeError(
                "LangChain transport error (stream): Error code: 400 - "
                "{'error': {'message': 'invalid Qwen3.8 reasoning_effort', "
                "'type': 'invalid_request_error'}}"
            )

        with (
            patch(
                "app.modules.agents.qna.chat_state.build_initial_state",
                return_value={"org_id": "org-1", "user_id": "user-1", "query": "hello"},
            ),
            patch(
                "app.utils.execute_query.has_sql_connector_configured",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "app.utils.fetch_slack_thread.has_slack_connector_configured",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "app.agents.agent_loop.stream_bridge.PipesHubAgentFactory.create",
                new=_fake_create,
            ),
        ):
            events = [chunk async for chunk in run_agent_loop_stream(**self._base_kwargs())]

        assert len(events) == 1
        payload = json.loads(events[0].split("data: ", 1)[1].strip())
        assert payload["type"] == "invalid_request"
        assert payload["message"] == (
            "The AI model rejected this request: invalid Qwen3.8 reasoning_effort"
        )

    async def test_sandbox_manager_destroyed_on_successful_completion(self) -> None:
        """Phase 8's `_produce()` `finally` block must tear down the
        per-request `SandboxManager` whenever one was stashed on the
        context — normal completion, agent failure, and (separately,
        see below) client-disconnect cancellation alike."""
        sandbox_manager = MagicMock()
        sandbox_manager.destroy_all = AsyncMock()

        async def _fake_create(self, context, llm, chat_mode, *, query, model_name="", session_id=None, model_key=None):
            context.sandbox_manager = sandbox_manager
            agent = _stream_agent(MagicMock(success=True, error=None))
            return agent, MagicMock(), MagicMock(), []

        async def _fake_finalizer_run(self, *, agent_success, agent_error, event_sink, agent_output=None, streamed_answer="", reasoning_turns=None, agent_confidence=None, agent_cancelled=False, agent_needs_input=None):
            await event_sink.write({"event": "complete", "data": {"answer": "42"}})
            return {"answer": "42"}

        with (
            patch(
                "app.modules.agents.qna.chat_state.build_initial_state",
                return_value={"org_id": "org-1", "user_id": "user-1", "query": "hello"},
            ),
            patch(
                "app.utils.execute_query.has_sql_connector_configured",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "app.utils.fetch_slack_thread.has_slack_connector_configured",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "app.agents.agent_loop.stream_bridge.PipesHubAgentFactory.create",
                new=_fake_create,
            ),
            patch(
                "app.agents.agent_loop.stream_bridge.AnswerFinalizer.run",
                new=_fake_finalizer_run,
            ),
        ):
            events = [chunk async for chunk in run_agent_loop_stream(**self._base_kwargs())]

        assert len(events) == 1
        sandbox_manager.destroy_all.assert_awaited_once()

    async def test_sandbox_manager_destroyed_even_when_agent_run_fails(self) -> None:
        sandbox_manager = MagicMock()
        sandbox_manager.destroy_all = AsyncMock()

        async def _fake_create(self, context, llm, chat_mode, *, query, model_name="", session_id=None, model_key=None):
            context.sandbox_manager = sandbox_manager
            raise RuntimeError("boom")

        with (
            patch(
                "app.modules.agents.qna.chat_state.build_initial_state",
                return_value={"org_id": "org-1", "user_id": "user-1", "query": "hello"},
            ),
            patch(
                "app.utils.execute_query.has_sql_connector_configured",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "app.utils.fetch_slack_thread.has_slack_connector_configured",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "app.agents.agent_loop.stream_bridge.PipesHubAgentFactory.create",
                new=_fake_create,
            ),
        ):
            events = [chunk async for chunk in run_agent_loop_stream(**self._base_kwargs())]

        assert len(events) == 1
        assert events[0].startswith("event: error\n")
        sandbox_manager.destroy_all.assert_awaited_once()

    async def test_sandbox_cleanup_failure_does_not_prevent_stream_completion(self) -> None:
        """A broken `destroy_all()` must be swallowed (logged), not
        propagate and break the SSE stream for the client."""
        sandbox_manager = MagicMock()
        sandbox_manager.destroy_all = AsyncMock(side_effect=RuntimeError("teardown exploded"))

        async def _fake_create(self, context, llm, chat_mode, *, query, model_name="", session_id=None, model_key=None):
            context.sandbox_manager = sandbox_manager
            agent = _stream_agent(MagicMock(success=True, error=None))
            return agent, MagicMock(), MagicMock(), []

        async def _fake_finalizer_run(self, *, agent_success, agent_error, event_sink, agent_output=None, streamed_answer="", reasoning_turns=None, agent_confidence=None, agent_cancelled=False, agent_needs_input=None):
            await event_sink.write({"event": "complete", "data": {"answer": "42"}})
            return {"answer": "42"}

        with (
            patch(
                "app.modules.agents.qna.chat_state.build_initial_state",
                return_value={"org_id": "org-1", "user_id": "user-1", "query": "hello"},
            ),
            patch(
                "app.utils.execute_query.has_sql_connector_configured",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "app.utils.fetch_slack_thread.has_slack_connector_configured",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "app.agents.agent_loop.stream_bridge.PipesHubAgentFactory.create",
                new=_fake_create,
            ),
            patch(
                "app.agents.agent_loop.stream_bridge.AnswerFinalizer.run",
                new=_fake_finalizer_run,
            ),
        ):
            events = [chunk async for chunk in run_agent_loop_stream(**self._base_kwargs())]

        assert len(events) == 1
        assert events[0].startswith("event: complete\n")
        sandbox_manager.destroy_all.assert_awaited_once()

    async def test_detached_and_orphaned_spawn_tasks_are_cancelled_before_sandbox_teardown(self) -> None:
        """Regression for the disconnect-cancellation fix: `_produce()`'s
        `finally` must cancel+await any still-running `agent._detached_tasks`
        / `agent._pending_spawn_tasks` entries BEFORE destroying the
        sandbox — otherwise a still-running child can execute against an
        already-destroyed sandbox."""
        sandbox_manager = MagicMock()
        destroy_order: list[str] = []
        detached_started = asyncio.Event()
        pending_started = asyncio.Event()

        async def _slow_detached() -> None:
            detached_started.set()
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                destroy_order.append("detached_cancelled")
                raise

        async def _slow_pending() -> None:
            pending_started.set()
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                destroy_order.append("pending_cancelled")
                raise

        async def _destroy_all() -> None:
            destroy_order.append("sandbox_destroyed")

        sandbox_manager.destroy_all = AsyncMock(side_effect=_destroy_all)

        async def _fake_create(self, context, llm, chat_mode, *, query, model_name="", session_id=None, model_key=None):
            context.sandbox_manager = sandbox_manager
            agent = _stream_agent(MagicMock(success=True, error=None))
            agent._detached_tasks = {asyncio.create_task(_slow_detached())}
            agent._pending_spawn_tasks = {"c1": asyncio.create_task(_slow_pending())}
            # Let the event loop actually start both background tasks (past
            # their first await point) before `_produce()` reaches its
            # `finally` — otherwise cancelling a task that never got its
            # first scheduling turn skips its body (including the except
            # block) entirely, which would make this test's ordering
            # assertion vacuous rather than a real race.
            await detached_started.wait()
            await pending_started.wait()
            return agent, MagicMock(), MagicMock(), []

        async def _fake_finalizer_run(self, *, agent_success, agent_error, event_sink, agent_output=None, streamed_answer="", reasoning_turns=None, agent_confidence=None, agent_cancelled=False, agent_needs_input=None):
            await event_sink.write({"event": "complete", "data": {"answer": "42"}})
            return {"answer": "42"}

        with (
            patch(
                "app.modules.agents.qna.chat_state.build_initial_state",
                return_value={"org_id": "org-1", "user_id": "user-1", "query": "hello"},
            ),
            patch(
                "app.utils.execute_query.has_sql_connector_configured",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "app.utils.fetch_slack_thread.has_slack_connector_configured",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "app.agents.agent_loop.stream_bridge.PipesHubAgentFactory.create",
                new=_fake_create,
            ),
            patch(
                "app.agents.agent_loop.stream_bridge.AnswerFinalizer.run",
                new=_fake_finalizer_run,
            ),
        ):
            events = [chunk async for chunk in run_agent_loop_stream(**self._base_kwargs())]

        # The normal-exit path intentionally does NOT await the _produce() cleanup
        # tail (orphan cancellation + sandbox teardown) so the SSE response closes
        # promptly. The cleanup runs as a background task. Yield to the event loop
        # enough times for: (1) CancelledError to land in both slow tasks, (2) their
        # except-blocks to run, (3) gather to complete, and (4) destroy_all() to fire.
        for _ in range(20):
            await asyncio.sleep(0)

        assert len(events) == 1
        # Both background tasks must have been cancelled, and BOTH before
        # the sandbox was destroyed — never the other way around.
        assert destroy_order[-1] == "sandbox_destroyed"
        assert set(destroy_order[:-1]) == {"detached_cancelled", "pending_cancelled"}
        sandbox_manager.destroy_all.assert_awaited_once()

    async def test_background_tasks_belong_to_the_run_and_are_cancelled_when_left(self) -> None:
        """Tasks the run's tools start are kept under the run; one it never collects (it
        stopped, waited or failed) is cancelled, not left for the next run of the chat."""
        started: list[tuple[asyncio.Task, list[Any]]] = []

        async def _fake_create(self, context, llm, chat_mode, *, query, model_name="", session_id=None, model_key=None) -> tuple[Any, Any, Any, list[Any]]:
            task = asyncio.create_task(asyncio.sleep(10))
            register_task(context.conversation_id, task)
            started.append((task, list(_conversation_tasks)))
            return _stream_agent(MagicMock(success=True, error=None)), MagicMock(), MagicMock(), []

        async def _fake_finalizer_run(self, **kwargs) -> dict[str, str]:
            return {"answer": "stopped"}

        kwargs = self._base_kwargs()
        kwargs["query_info"] = {**kwargs["query_info"], "runId": "run-1"}
        with (
            patch(
                "app.modules.agents.qna.chat_state.build_initial_state",
                return_value={"org_id": "org-1", "user_id": "user-1", "query": "hello", "conversation_id": "conv-1"},
            ),
            patch(
                "app.agents.agent_loop.stream_bridge.PipesHubAgentFactory.create",
                new=_fake_create,
            ),
            patch(
                "app.agents.agent_loop.stream_bridge.AnswerFinalizer.run",
                new=_fake_finalizer_run,
            ),
        ):
            [chunk async for chunk in run_agent_loop_stream(**kwargs)]

        ((task, keys),) = started
        assert ("conv-1", "run-1") in keys
        (outcome,) = await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), timeout=5)
        assert isinstance(outcome, asyncio.CancelledError)
        assert ("conv-1", "run-1") not in _conversation_tasks

    async def test_no_sandbox_manager_is_a_no_op(self) -> None:
        """When code execution isn't enabled for the request,
        `context.sandbox_manager` stays `None` — the cleanup block must
        skip cleanly rather than erroring on a missing manager."""
        async def _fake_create(self, context, llm, chat_mode, *, query, model_name="", session_id=None, model_key=None):
            assert context.sandbox_manager is None
            agent = _stream_agent(MagicMock(success=True, error=None))
            return agent, MagicMock(), MagicMock(), []

        async def _fake_finalizer_run(self, *, agent_success, agent_error, event_sink, agent_output=None, streamed_answer="", reasoning_turns=None, agent_confidence=None, agent_cancelled=False, agent_needs_input=None):
            await event_sink.write({"event": "complete", "data": {"answer": "42"}})
            return {"answer": "42"}

        with (
            patch(
                "app.modules.agents.qna.chat_state.build_initial_state",
                return_value={"org_id": "org-1", "user_id": "user-1", "query": "hello"},
            ),
            patch(
                "app.utils.execute_query.has_sql_connector_configured",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "app.utils.fetch_slack_thread.has_slack_connector_configured",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "app.agents.agent_loop.stream_bridge.PipesHubAgentFactory.create",
                new=_fake_create,
            ),
            patch(
                "app.agents.agent_loop.stream_bridge.AnswerFinalizer.run",
                new=_fake_finalizer_run,
            ),
        ):
            events = [chunk async for chunk in run_agent_loop_stream(**self._base_kwargs())]

        assert len(events) == 1
        assert events[0].startswith("event: complete\n")


class TestHeartbeat:
    """Task 6: `_heartbeat()` keeps AG-UI SSE connections alive during long
    sub-agent tool executions by putting periodic `HEARTBEAT` frames on the
    shared queue — see `stream_bridge.py`'s module docstring and
    `_heartbeat`'s own docstring."""

    async def test_heartbeat_puts_heartbeat_frames_on_queue(self) -> None:
        queue: asyncio.Queue = asyncio.Queue()
        task = asyncio.create_task(_heartbeat(queue, interval=0.01))
        try:
            # Wait for the frames, not for a fixed time: a loaded host delays them but does not stop them. A heartbeat
            # that never fires fails here after the bound instead of passing or failing by luck of the clock.
            items = [await asyncio.wait_for(queue.get(), timeout=10) for _ in range(2)]  # at least a couple fired
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        for item in items:
            assert item["event"] == "HEARTBEAT"
            assert item["data"]["type"] == "HEARTBEAT"

    async def test_no_heartbeat_events_for_legacy_protocol(self) -> None:
        """Default `protocol="legacy"` must not start the heartbeat task at
        all — only AG-UI clients understand a `HEARTBEAT` frame."""
        async def _fake_create(self, context, llm, chat_mode, *, query, model_name="", session_id=None, model_key=None):
            agent = _stream_agent(MagicMock(success=True, error=None))
            return agent, MagicMock(), MagicMock(), []

        async def _fake_finalizer_run(self, *, agent_success, agent_error, event_sink, agent_output=None, streamed_answer="", reasoning_turns=None, agent_confidence=None, agent_cancelled=False, agent_needs_input=None):
            await event_sink.write({"event": "complete", "data": {"answer": "42"}})
            return {"answer": "42"}

        with (
            patch(
                "app.modules.agents.qna.chat_state.build_initial_state",
                return_value={"org_id": "org-1", "user_id": "user-1", "query": "hello"},
            ),
            patch(
                "app.utils.execute_query.has_sql_connector_configured",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "app.utils.fetch_slack_thread.has_slack_connector_configured",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "app.agents.agent_loop.stream_bridge.PipesHubAgentFactory.create",
                new=_fake_create,
            ),
            patch(
                "app.agents.agent_loop.stream_bridge.AnswerFinalizer.run",
                new=_fake_finalizer_run,
            ),
        ):
            events = [
                chunk
                async for chunk in run_agent_loop_stream(**TestRunAgentLoopStream._base_kwargs())
            ]

        assert not any(chunk.startswith("event: HEARTBEAT") for chunk in events)
        assert events[-1].startswith("event: complete\n")

    async def test_heartbeat_started_for_agui_protocol(self) -> None:
        """`protocol="agui"` must start the heartbeat task, and it must fire
        while the agent run is still in progress (before the terminal
        `complete` event)."""
        async def _fast_heartbeat(queue: "asyncio.Queue[Any]", interval: float = 15.0) -> None:
            # Patched in place of the real `_heartbeat` so the test doesn't
            # need to wait out the real 15s interval.
            await _heartbeat(queue, interval=0.01)

        async def _fake_create(self, context, llm, chat_mode, *, query, model_name="", session_id=None, model_key=None):
            agent = _slow_stream_agent(MagicMock(success=True, error=None, output="done"), delay=0.05)
            return agent, MagicMock(), MagicMock(), []

        async def _fake_finalizer_run(self, *, agent_success, agent_error, event_sink, agent_output=None, streamed_answer="", reasoning_turns=None, agent_confidence=None, agent_cancelled=False, agent_needs_input=None):
            await event_sink.write({"event": "complete", "data": {"answer": "42"}})
            return {"answer": "42"}

        with (
            patch(
                "app.modules.agents.qna.chat_state.build_initial_state",
                return_value={"org_id": "org-1", "user_id": "user-1", "query": "hello"},
            ),
            patch(
                "app.utils.execute_query.has_sql_connector_configured",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "app.utils.fetch_slack_thread.has_slack_connector_configured",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "app.agents.agent_loop.stream_bridge.PipesHubAgentFactory.create",
                new=_fake_create,
            ),
            patch(
                "app.agents.agent_loop.stream_bridge.AnswerFinalizer.run",
                new=_fake_finalizer_run,
            ),
            patch(
                "app.agents.agent_loop.stream_bridge._heartbeat",
                new=_fast_heartbeat,
            ),
        ):
            events = [
                chunk
                async for chunk in run_agent_loop_stream(
                    protocol="agui", **TestRunAgentLoopStream._base_kwargs()
                )
            ]

        assert any(chunk.startswith("event: HEARTBEAT") for chunk in events)
        assert events[-1].startswith("event: complete\n")

    async def test_heartbeat_cancelled_cleanly_on_stream_end(self) -> None:
        """Once the stream ends, the heartbeat task must be cancelled and
        awaited (not leaked) — `run_agent_loop_stream`'s `finally` block
        gathers `[producer, heartbeat]` before the generator returns."""
        async def _fake_create(self, context, llm, chat_mode, *, query, model_name="", session_id=None, model_key=None):
            agent = _stream_agent(MagicMock(success=True, error=None))
            return agent, MagicMock(), MagicMock(), []

        async def _fake_finalizer_run(self, *, agent_success, agent_error, event_sink, agent_output=None, streamed_answer="", reasoning_turns=None, agent_confidence=None, agent_cancelled=False, agent_needs_input=None):
            await event_sink.write({"event": "complete", "data": {"answer": "42"}})
            return {"answer": "42"}

        with (
            patch(
                "app.modules.agents.qna.chat_state.build_initial_state",
                return_value={"org_id": "org-1", "user_id": "user-1", "query": "hello"},
            ),
            patch(
                "app.utils.execute_query.has_sql_connector_configured",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "app.utils.fetch_slack_thread.has_slack_connector_configured",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "app.agents.agent_loop.stream_bridge.PipesHubAgentFactory.create",
                new=_fake_create,
            ),
            patch(
                "app.agents.agent_loop.stream_bridge.AnswerFinalizer.run",
                new=_fake_finalizer_run,
            ),
        ):
            tasks_before = asyncio.all_tasks()
            events = [
                chunk
                async for chunk in run_agent_loop_stream(
                    protocol="agui", **TestRunAgentLoopStream._base_kwargs()
                )
            ]
            tasks_after = asyncio.all_tasks()

        assert events[-1].startswith("event: complete\n")
        # The generator's `finally` block already awaited both background
        # tasks before yielding StopAsyncIteration, so nothing new is left
        # running by the time the comprehension above finishes.
        leaked_tasks = tasks_after - tasks_before
        assert all(task.done() for task in leaked_tasks)


class TestConnectorFlagsReachChatState:
    """The agent-loop half of the same wiring `run_chat_stream` carries.

    `has_code_connector` is keyword-only on `build_initial_state` with a
    `False` default; neither stream entry point passed it, so
    `tool_loader`'s `has_code_connector and has_code_knowledge` gate could
    never open and the code-graph toolset was absent from every request. Both
    bridges need this pinned, or fixing one leaves the other silently broken.
    """

    @staticmethod
    def _kwargs() -> dict[str, Any]:
        return {
            "query_info": {"query": "hello", "chatMode": "react"},
            "user_info": {"userId": "user-1", "orgId": "org-1"},
            "llm": MagicMock(),
            "log": MagicMock(),
            "retrieval_service": MagicMock(),
            "graph_provider": MagicMock(),
            "reranker_service": MagicMock(),
            "config_service": MagicMock(),
        }

    async def _captured_kwargs(self, instances: list[dict[str, Any]]) -> dict[str, Any]:
        seen: dict[str, Any] = {}

        def _capture(*args, **kwargs) -> Never:
            seen.update(kwargs)
            raise RuntimeError("stop here — the call is what is under test")

        # `stream_bridge` imports the fetch inside the function, so the patch
        # has to land on the defining module rather than on the bridge.
        with (
            patch("app.modules.agents.qna.chat_state.build_initial_state", new=_capture),
            patch(
                "app.utils.connector_instances.fetch_user_connector_instances",
                new=AsyncMock(return_value=instances),
            ),
        ):
            [_ async for _ in run_agent_loop_stream(**self._kwargs())]
        return seen

    async def test_a_configured_repo_connector_reaches_build_initial_state(self) -> None:
        seen = await self._captured_kwargs([{"type": "GitLab", "isConfigured": True}])
        assert seen["has_code_connector"] is True

    async def test_an_unconfigured_repo_connector_leaves_the_flag_off(self) -> None:
        """Present but never set up — the tools would load and find nothing."""
        seen = await self._captured_kwargs([{"type": "GitLab", "isConfigured": False}])
        assert seen["has_code_connector"] is False

    async def test_a_non_repo_connector_does_not_open_the_gate(self) -> None:
        seen = await self._captured_kwargs([{"type": "SLACK", "isConfigured": True}])
        assert seen["has_code_connector"] is False
        assert seen["has_slack_connector"] is True, "the other flags still work"
