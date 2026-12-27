"""`AGUIEventEmitter` (AG-UI migration plan, Phase 1b/1d) — the `EventEmitter`
sibling of `SSEEventEmitter` (see `test_sse_bridge.py`'s
`TestSSEEventEmitterTranslation` for the legacy-path equivalent) that
translates `AgentEvent`s into AG-UI-shaped `{"event", "data"}` frames,
including nested sub-agent run lifecycle via `run_context.parent_run_id`.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from app.agent_loop_lib.events.base import AgentEvent, EventType, RunContext, ToolCallStatus
from app.agents.agent_loop.protocol.agui_emitter import MESSAGE_DISCARDED_EVENT_NAME, AGUIEventEmitter
from app.agents.agent_loop.protocol.transcript_collector import TranscriptCollector

_ROOT_CTX = RunContext(role_name="pipeshub-agent", model="gpt-4")
_CHILD_CTX = _ROOT_CTX.child(role_name="internal_exploration_agent", model="gpt-4")


def _event(event_type: EventType, payload: dict[str, Any], run_context: RunContext = _ROOT_CTX) -> AgentEvent:
    return AgentEvent(event_type=event_type, run_context=run_context, payload=payload)


def _make_emitter() -> tuple[AGUIEventEmitter, MagicMock]:
    sink = MagicMock()
    sink.write = AsyncMock(return_value=True)
    return AGUIEventEmitter(sink, thread_id="thread-1"), sink


class TestRootRunLifecycle:
    async def test_run_started_maps_to_run_started_with_thread_id(self) -> None:
        emitter, sink = _make_emitter()

        await emitter.emit(_event(EventType.RUN_STARTED, {}))

        sink.write.assert_awaited_once()
        frame = sink.write.await_args.args[0]
        assert frame["event"] == "RUN_STARTED"
        assert frame["data"]["type"] == "RUN_STARTED"
        assert frame["data"]["threadId"] == "thread-1"
        assert frame["data"]["runId"] == _ROOT_CTX.run_id

    async def test_root_run_finished_is_suppressed(self) -> None:
        """Superseded by `AnswerFinalizer`'s authoritative STATE_SNAPSHOT +
        RUN_FINISHED (via `AGUIFormatter.answer_final`) — emitting it here
        too would double-signal completion before the final answer exists."""
        emitter, sink = _make_emitter()

        await emitter.emit(_event(EventType.RUN_FINISHED, {}))

        sink.write.assert_not_awaited()

    async def test_root_run_error_is_suppressed(self) -> None:
        """Graceful root failures are RUN_FINISHED (via AnswerFinalizer's
        error path); only child failures surface RUN_ERROR from this emitter."""
        emitter, sink = _make_emitter()

        await emitter.emit(_event(EventType.RUN_ERROR, {"error": "boom"}))

        sink.write.assert_not_awaited()


class TestChildRunLifecycle:
    async def test_child_run_started_emits_nested_step_and_run(self) -> None:
        emitter, sink = _make_emitter()

        await emitter.emit(_event(EventType.RUN_STARTED, {}, run_context=_CHILD_CTX))

        assert sink.write.await_count == 2
        step_frame, run_frame = (call.args[0] for call in sink.write.await_args_list)
        assert step_frame["event"] == "STEP_STARTED"
        assert step_frame["data"]["stepName"] == "sub_agent:internal_exploration_agent"
        assert step_frame["data"]["runId"] == _ROOT_CTX.run_id
        assert run_frame["event"] == "RUN_STARTED"
        assert run_frame["data"]["runId"] == _CHILD_CTX.run_id
        assert run_frame["data"]["parentRunId"] == _ROOT_CTX.run_id

    async def test_child_run_finished_emits_nested_finish_and_step_finished(self) -> None:
        emitter, sink = _make_emitter()

        await emitter.emit(_event(EventType.RUN_FINISHED, {}, run_context=_CHILD_CTX))

        assert sink.write.await_count == 2
        run_frame, step_frame = (call.args[0] for call in sink.write.await_args_list)
        assert run_frame["event"] == "RUN_FINISHED"
        assert run_frame["data"]["runId"] == _CHILD_CTX.run_id
        assert run_frame["data"]["parentRunId"] == _ROOT_CTX.run_id
        assert step_frame["event"] == "STEP_FINISHED"

    async def test_child_run_error_is_not_suppressed(self) -> None:
        """Unlike the root case, a child has nothing else to close its
        nested run — its RUN_ERROR must actually reach the wire."""
        emitter, sink = _make_emitter()

        await emitter.emit(_event(EventType.RUN_ERROR, {"error": "tool crashed"}, run_context=_CHILD_CTX))

        sink.write.assert_awaited_once()
        frame = sink.write.await_args.args[0]
        assert frame["event"] == "RUN_ERROR"
        assert frame["data"]["parentRunId"] == _ROOT_CTX.run_id
        assert frame["data"]["message"] == "tool crashed"


class TestToolCallTranslation:
    async def test_tool_call_start_emits_start_and_args(self) -> None:
        emitter, sink = _make_emitter()

        await emitter.emit(
            _event(EventType.TOOL_CALL_START, {"tool": "jira_search", "args": {"q": "bug"}, "tool_call_id": "call-1"})
        )

        assert sink.write.await_count == 2
        start_frame, args_frame = (call.args[0] for call in sink.write.await_args_list)
        assert start_frame["event"] == "TOOL_CALL_START"
        assert start_frame["data"]["toolCallId"] == "call-1"
        assert start_frame["data"]["toolCallName"] == "jira_search"
        assert args_frame["event"] == "TOOL_CALL_ARGS"
        assert json.loads(args_frame["data"]["delta"]) == {"q": "bug"}
        assert args_frame["data"]["argsPreview"] == args_frame["data"]["delta"]

    async def test_tool_call_end_success_emits_end_and_result(self) -> None:
        emitter, sink = _make_emitter()

        await emitter.emit(
            _event(EventType.TOOL_CALL_END, {"tool": "jira_search", "content": "3 issues", "is_error": False, "tool_call_id": "call-1"})
        )

        assert sink.write.await_count == 2
        end_frame, result_frame = (call.args[0] for call in sink.write.await_args_list)
        assert end_frame["event"] == "TOOL_CALL_END"
        assert end_frame["data"]["toolCallId"] == "call-1"
        assert result_frame["event"] == "TOOL_CALL_RESULT"
        assert result_frame["data"]["content"] == "3 issues"
        assert result_frame["data"]["role"] == "tool"
        assert result_frame["data"]["status"] == "completed"

    async def test_tool_call_end_failure_sets_failed_status(self) -> None:
        emitter, sink = _make_emitter()

        await emitter.emit(
            _event(EventType.TOOL_CALL_END, {"tool": "jira_search", "content": "boom", "is_error": True, "tool_call_id": "call-3"})
        )

        _, result_frame = (call.args[0] for call in sink.write.await_args_list)
        assert result_frame["data"]["status"] == "failed"

    async def test_tool_blocked_alias_uses_reason_as_content(self) -> None:
        """`TOOL_CALL_END` aliased from `TOOL_BLOCKED` carries an explicit
        `status: ToolCallStatus.BLOCKED` — same disambiguation
        `SSEEventEmitter` uses."""
        emitter, sink = _make_emitter()

        await emitter.emit(
            _event(EventType.TOOL_CALL_END, {
                "tool": "jira_search", "reason": "blocked after 3 failures", "tool_call_id": "call-2",
                "status": ToolCallStatus.BLOCKED,
            })
        )

        _, result_frame = (call.args[0] for call in sink.write.await_args_list)
        assert result_frame["data"]["content"] == "blocked after 3 failures"
        assert result_frame["data"]["status"] == "blocked"

    async def test_a_call_awaiting_approval_says_so(self) -> None:
        emitter, sink = _make_emitter()

        await emitter.emit(
            _event(EventType.TOOL_CALL_END, {
                "tool": "mcp_jira_create_issue", "reason": "Waiting for your approval.", "tool_call_id": "call-2",
                "status": ToolCallStatus.AWAITING_APPROVAL, "approval": {"approvalId": "ap-1"},
            })
        )

        _, result_frame = (call.args[0] for call in sink.write.await_args_list)
        assert result_frame["data"]["content"] == "Waiting for your approval."
        assert result_frame["data"]["status"] == "awaiting_approval"
        assert result_frame["data"]["approval"] == {"approvalId": "ap-1"}

    async def test_a_blocked_call_carries_no_approval(self) -> None:
        emitter, sink = _make_emitter()

        await emitter.emit(_event(EventType.TOOL_CALL_END, {
            "tool": "jira_search", "reason": "blocked", "tool_call_id": "call-9", "status": ToolCallStatus.BLOCKED,
            "approval": {"approvalId": "never-shown"},
        }))

        _, result_frame = (call.args[0] for call in sink.write.await_args_list)
        assert "approval" not in result_frame["data"]

    async def test_missing_tool_call_id_falls_back_to_generated_id(self) -> None:
        emitter, sink = _make_emitter()

        await emitter.emit(_event(EventType.TOOL_CALL_START, {"tool": "jira_search", "args": {}}))

        start_frame = sink.write.await_args_list[0].args[0]
        assert start_frame["data"]["toolCallId"].startswith("call_")

    async def test_an_approved_calls_start_says_so(self) -> None:
        emitter, sink = _make_emitter()

        await emitter.emit(_event(EventType.TOOL_CALL_START, {"tool": "x", "args": {}, "tool_call_id": "approved_1", "approved": True}))
        await emitter.emit(_event(EventType.TOOL_CALL_START, {"tool": "y", "args": {}, "tool_call_id": "call-2"}))

        starts = [c.args[0]["data"] for c in sink.write.await_args_list if c.args[0]["event"] == "TOOL_CALL_START"]
        assert starts[0]["approved"] is True
        assert "approved" not in starts[1]

    async def test_a_call_allowed_after_its_start_is_named_by_its_own_event(self) -> None:
        emitter, sink = _make_emitter()

        await emitter.emit(_event(EventType.TOOL_CALL_ALLOWED, {"tool": "x", "tool_call_id": "call-1"}, run_context=_CHILD_CTX))

        (call,) = sink.write.await_args_list
        assert call.args[0]["event"] == "CUSTOM"
        assert call.args[0]["data"] == {
            "type": "CUSTOM", "name": "tool_call_allowed", "runId": _CHILD_CTX.run_id,
            "value": {"toolCallId": "call-1", "toolCallName": "x"},
        }

    async def test_a_call_refused_for_lost_access_says_why_on_its_start(self) -> None:
        """So the asker's card can say why the call they approved didn't run."""
        emitter, sink = _make_emitter()

        await emitter.emit(_event(EventType.TOOL_CALL_START, {
            "tool": "x", "args": {}, "tool_call_id": "c1", "approval_answer": "allowed", "approval_reason": "access_lost",
        }))
        await emitter.emit(_event(EventType.TOOL_CALL_START, {
            "tool": "y", "args": {}, "tool_call_id": "c2", "approval_reason": "made_up",
        }))

        starts = [c.args[0]["data"] for c in sink.write.await_args_list if c.args[0]["event"] == "TOOL_CALL_START"]
        assert starts[0]["approvalReason"] == "access_lost"
        assert "approvalReason" not in starts[1]

    async def test_tool_call_start_forwards_args_summary(self) -> None:
        emitter, sink = _make_emitter()

        await emitter.emit(
            _event(EventType.TOOL_CALL_START, {
                "tool": "jira_search", "args": {"q": "bug"}, "tool_call_id": "call-4",
                "args_summary": "Searched for 'bug'",
            })
        )

        _, args_frame = (call.args[0] for call in sink.write.await_args_list)
        assert args_frame["data"]["argsSummary"] == "Searched for 'bug'"

    async def test_a_long_query_streams_as_the_transcript_saves_it(self) -> None:
        query = "SELECT id FROM users WHERE active = true" + "".join(f" AND c{i} = {i}" for i in range(300))
        start = _event(EventType.TOOL_CALL_START, {
            "tool": "sql__execute_sql_query", "args": {"query": query, "source_name": "PostgreSQL"},
            "tool_call_id": "call-7",
        })
        emitter, sink = _make_emitter()
        collector = TranscriptCollector()

        await emitter.emit(start)
        await collector.emit(_event(EventType.RUN_STARTED, {}))
        await collector.emit(start)

        _, args_frame = (call.args[0] for call in sink.write.await_args_list)
        preview = args_frame["data"]["argsPreview"]
        assert preview == collector.parts[0]["args"]
        assert json.loads(preview)["query"].endswith(f"… [truncated, 1200 of {len(query)} chars]")
        assert json.loads(args_frame["data"]["delta"])["query"] == query

    async def test_tool_call_end_forwards_result_summary(self) -> None:
        emitter, sink = _make_emitter()

        await emitter.emit(
            _event(EventType.TOOL_CALL_END, {
                "tool": "jira_search", "content": "3 issues", "is_error": False, "tool_call_id": "call-5",
                "result_summary": "Found 3 issues",
            })
        )

        _, result_frame = (call.args[0] for call in sink.write.await_args_list)
        assert result_frame["data"]["resultSummary"] == "Found 3 issues"
        assert "resultView" not in result_frame["data"]

    async def test_tool_call_end_forwards_the_result_view_within_the_replys_budget(self) -> None:
        emitter, sink = _make_emitter()
        view = {"kind": "records", "columns": ["Key"], "rows": [{"cells": ["PA-1"]}], "total": 1}
        big = {"kind": "records", "columns": ["Text"], "rows": [{"cells": ["x" * 120]}] * 50, "total": 50}
        mid = {"kind": "records", "columns": ["Text"], "rows": [{"cells": ["y" * 100]}] * 20, "total": 20}

        for n, result_view in enumerate([view, big, *[mid] * 40]):
            await emitter.emit(
                _event(EventType.TOOL_CALL_END, {
                    "tool": "jira_search", "content": "[]", "is_error": False, "tool_call_id": f"call-{n}",
                    "result_view": result_view,
                })
            )

        results = [call.args[0]["data"] for call in sink.write.await_args_list if call.args[0]["data"].get("role") == "tool"]
        assert results[0]["resultView"] == view
        assert "resultView" not in results[1], "one view over its own limit"
        kept = sum("resultView" in result for result in results)
        assert 3 < kept < len(results), "the reply's budget runs out"
        assert all("resultView" not in result for result in results[kept + 1:])

    async def test_tool_call_without_summaries_omits_fields(self) -> None:
        emitter, sink = _make_emitter()

        await emitter.emit(
            _event(EventType.TOOL_CALL_START, {"tool": "jira_search", "args": {"q": "bug"}, "tool_call_id": "call-6"})
        )
        await emitter.emit(
            _event(EventType.TOOL_CALL_END, {"tool": "jira_search", "content": "3 issues", "is_error": False, "tool_call_id": "call-6"})
        )

        _, args_frame, _, result_frame = (call.args[0] for call in sink.write.await_args_list)
        assert args_frame["data"]["argsSummary"] is None
        assert result_frame["data"]["resultSummary"] is None
        assert "resultView" not in result_frame["data"]


class TestTextMessageTranslation:
    async def test_text_message_lifecycle_shares_one_message_id(self) -> None:
        emitter, sink = _make_emitter()

        await emitter.emit(_event(EventType.TEXT_MESSAGE_START, {}))
        await emitter.emit(_event(EventType.TEXT_MESSAGE_CONTENT, {"delta": "Hello"}))
        await emitter.emit(_event(EventType.TEXT_MESSAGE_END, {}))

        start_frame, content_frame, end_frame = (call.args[0] for call in sink.write.await_args_list)
        message_id = start_frame["data"]["messageId"]
        assert content_frame["data"]["messageId"] == message_id
        assert content_frame["data"]["delta"] == "Hello"
        assert end_frame["data"]["messageId"] == message_id

    async def test_content_before_start_is_dropped(self) -> None:
        emitter, sink = _make_emitter()

        await emitter.emit(_event(EventType.TEXT_MESSAGE_CONTENT, {"delta": "orphaned"}))

        sink.write.assert_not_awaited()

    async def test_second_turn_gets_a_fresh_message_id(self) -> None:
        emitter, sink = _make_emitter()

        await emitter.emit(_event(EventType.TEXT_MESSAGE_START, {}))
        first_id = sink.write.await_args.args[0]["data"]["messageId"]
        await emitter.emit(_event(EventType.TEXT_MESSAGE_END, {}))
        await emitter.emit(_event(EventType.TEXT_MESSAGE_START, {}))
        second_id = sink.write.await_args.args[0]["data"]["messageId"]

        assert first_id != second_id

    async def test_discarded_message_is_closed_and_taken_back_without_its_withheld_text(self) -> None:
        """A model call that failed mid-stream: the client must drop the
        message rather than keep it as narration, and the partial confidence
        trailer withheld from it must not be flushed on the way out."""
        emitter, sink = _make_emitter()

        await emitter.emit(_event(EventType.TEXT_MESSAGE_START, {}))
        message_id = sink.write.await_args.args[0]["data"]["messageId"]
        await emitter.emit(_event(EventType.TEXT_MESSAGE_CONTENT, {"delta": "Partial answer\n---\nConf"}))
        sink.write.reset_mock()
        await emitter.emit(_event(EventType.TEXT_MESSAGE_END, {"turn_index": 0, "discarded": True}))

        frames = [call.args[0]["data"] for call in sink.write.await_args_list]
        assert [f["type"] for f in frames] == ["TEXT_MESSAGE_END", "CUSTOM"]
        assert frames[1]["name"] == MESSAGE_DISCARDED_EVENT_NAME
        assert frames[1]["value"] == {"messageId": message_id}

        sink.write.reset_mock()
        await emitter.emit(_event(EventType.TEXT_MESSAGE_CONTENT, {"delta": "late"}))
        sink.write.assert_not_awaited()

    async def test_a_reply_discarded_after_it_ended_is_taken_back(self) -> None:
        """A hook overruled the reply (`ask_in_text_recovery`): the message already ended, so only
        the take-back frame goes out, once."""
        emitter, sink = _make_emitter()

        await emitter.emit(_event(EventType.TEXT_MESSAGE_START, {}))
        message_id = sink.write.await_args.args[0]["data"]["messageId"]
        await emitter.emit(_event(EventType.TEXT_MESSAGE_CONTENT, {"delta": "Which report do you mean?"}))
        await emitter.emit(_event(EventType.TEXT_MESSAGE_END, {"turn_index": 0}))
        sink.write.reset_mock()
        await emitter.emit(_event(EventType.TEXT_MESSAGE_END, {"turn_index": 0, "discarded": True}))
        await emitter.emit(_event(EventType.TEXT_MESSAGE_END, {"turn_index": 0, "discarded": True}))

        frames = [call.args[0]["data"] for call in sink.write.await_args_list]
        assert [(f["type"], f["name"], f["value"]) for f in frames] == [
            ("CUSTOM", MESSAGE_DISCARDED_EVENT_NAME, {"messageId": message_id}),
        ]

    async def test_an_end_with_no_open_message_and_no_discard_sends_nothing(self) -> None:
        emitter, sink = _make_emitter()

        await emitter.emit(_event(EventType.TEXT_MESSAGE_START, {}))
        await emitter.emit(_event(EventType.TEXT_MESSAGE_END, {}))
        sink.write.reset_mock()
        await emitter.emit(_event(EventType.TEXT_MESSAGE_END, {}))

        sink.write.assert_not_awaited()


class TestReasoningTranslation:
    async def test_reasoning_lifecycle_wraps_with_start_and_end_markers(self) -> None:
        emitter, sink = _make_emitter()

        await emitter.emit(_event(EventType.REASONING_MESSAGE_START, {}))
        await emitter.emit(_event(EventType.REASONING_MESSAGE_CONTENT, {"delta": "thinking..."}))
        await emitter.emit(_event(EventType.REASONING_MESSAGE_END, {}))

        frames = [call.args[0] for call in sink.write.await_args_list]
        event_names = [f["event"] for f in frames]
        assert event_names == [
            "REASONING_START",
            "REASONING_MESSAGE_START",
            "REASONING_MESSAGE_CONTENT",
            "REASONING_MESSAGE_END",
            "REASONING_END",
        ]
        assert frames[2]["data"]["delta"] == "thinking..."


class TestSourcesReadSoFar:
    """A run cut off before its answer: Node saves what it had read by then."""

    async def _frames(self, read: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
        sink = MagicMock()
        sink.write = AsyncMock(return_value=True)
        emitter = AGUIEventEmitter(sink, thread_id="thread-1", read_so_far=lambda: read)
        await emitter.emit(_event(EventType.TEXT_MESSAGE_START, {}))
        await emitter.emit(_event(
            EventType.TOOL_CALL_END, {"tool_call_id": "c1", "content": "cut short"}, run_context=_CHILD_CTX,
        ))
        return {call.args[0]["event"]: call.args[0]["data"] for call in sink.write.await_args_list}

    async def test_a_service_agents_run_says_what_it_has_read(self) -> None:
        read = {"recordIds": ["rec-d"], "complete": True, "asAgent": True}
        frames = await self._frames(read)
        assert frames["TEXT_MESSAGE_START"]["sourcesRead"] == read
        assert frames["TOOL_CALL_RESULT"]["sourcesRead"] == read

    async def test_any_other_run_says_it_once_for_the_check_of_the_running_answer(self) -> None:
        assert all("sourcesRead" not in data for data in (await self._frames(None)).values())
        frames = await self._frames({"recordIds": ["rec-d"], "complete": True})
        assert [event for event, data in frames.items() if "sourcesRead" in data] == ["TEXT_MESSAGE_START"]
        assert "asAgent" not in frames["TEXT_MESSAGE_START"]["sourcesRead"]


class TestUnmappedEvents:
    async def test_unmapped_event_types_are_silently_dropped(self) -> None:
        emitter, sink = _make_emitter()

        await emitter.emit(_event(EventType.CHECKPOINT_SAVED, {}))
        await emitter.emit(_event(EventType.TURN_START, {}))

        sink.write.assert_not_awaited()


class TestSourcesRead:
    """What the run's tools read so far is said beside a frame when it changed, for the Node relay."""

    async def _said(self, reads: list[dict[str, Any] | None], events: list[AgentEvent]) -> list[tuple[str, Any]]:
        sink = MagicMock()
        sink.write = AsyncMock(return_value=True)
        now: list[dict[str, Any] | None] = [None]
        emitter = AGUIEventEmitter(sink, thread_id="thread-1", read_so_far=lambda: now[0])
        for read, event in zip(reads, events, strict=True):
            now[0] = read
            await emitter.emit(event)
        return [(c.args[0]["event"], c.args[0]["data"].get("sourcesRead")) for c in sink.write.await_args_list]

    async def test_said_on_the_first_frame_after_it_changed_and_not_again(self) -> None:
        first = {"recordIds": ["a"], "complete": True}
        more = {"recordIds": ["a", "b"], "complete": True, "asAgent": True}
        start = _event(EventType.TOOL_CALL_START, {"tool": "search", "args": {"q": "x"}, "tool_call_id": "t"})
        assert await self._said([None, first, dict(first), more], [start] * 4) == [
            ("TOOL_CALL_START", None), ("TOOL_CALL_ARGS", None),
            ("TOOL_CALL_START", first), ("TOOL_CALL_ARGS", None),
            ("TOOL_CALL_START", None), ("TOOL_CALL_ARGS", None),
            ("TOOL_CALL_START", more), ("TOOL_CALL_ARGS", None),
        ]

    async def test_a_tools_result_says_what_the_tool_read(self) -> None:
        read = {"recordIds": ["a"], "complete": True}
        said = await self._said([read], [_event(EventType.TOOL_CALL_END, {
            "tool": "search", "content": "found", "is_error": False, "tool_call_id": "t",
        })])
        assert said[0][1] == read
        assert "TOOL_CALL_RESULT" in [event for event, _ in said]

    async def test_not_asked_for_beside_a_piece_of_text(self) -> None:
        piece = _event(EventType.TEXT_MESSAGE_CONTENT, {"delta": "Hi"})
        read = {"recordIds": ["a"], "complete": True}
        assert all(said is None for _, said in await self._said([read, read], [piece, piece]))

    async def test_without_a_reader_nothing_is_said(self) -> None:
        emitter, sink = _make_emitter()
        await emitter.emit(_event(EventType.RUN_STARTED, {}))
        assert "sourcesRead" not in sink.write.await_args.args[0]["data"]
