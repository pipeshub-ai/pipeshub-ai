"""`TranscriptCollector` ("Parts-Based Agent Message Transcript" plan) —
the `EventEmitter` sibling of `AGUIEventEmitter` (see `test_agui_emitter.py`)
that assembles the ordered `MessagePart[]` transcript from the SAME
`AgentEvent` stream, including nested sub-agent activity via
`run_context.parent_run_id`.
"""

from __future__ import annotations

import json
from typing import Any

from app.agent_loop_lib.agent.tool_loop import RESULT_PREVIEW_CHARS
from app.agent_loop_lib.events.base import AgentEvent, EventType, RunContext, ToolCallStatus
from app.agents.agent_loop.protocol.transcript_collector import TranscriptCollector

_ROOT_CTX = RunContext(role_name="pipeshub-agent", model="gpt-4")
_CHILD_CTX = _ROOT_CTX.child(role_name="internal_exploration_agent", model="gpt-4")


def _event(event_type: EventType, payload: dict[str, Any], run_context: RunContext = _ROOT_CTX) -> AgentEvent:
    return AgentEvent(event_type=event_type, run_context=run_context, payload=payload)


class TestTextAndReasoningParts:
    async def test_text_message_lifecycle_produces_one_text_part(self) -> None:
        collector = TranscriptCollector()

        await collector.emit(_event(EventType.RUN_STARTED, {}))
        await collector.emit(_event(EventType.TEXT_MESSAGE_START, {}))
        await collector.emit(_event(EventType.TEXT_MESSAGE_CONTENT, {"delta": "Hel"}))
        await collector.emit(_event(EventType.TEXT_MESSAGE_CONTENT, {"delta": "lo"}))
        await collector.emit(_event(EventType.TEXT_MESSAGE_END, {}))

        assert collector.parts == [{"type": "text", "content": "Hello", "runId": _ROOT_CTX.run_id}]

    async def test_reasoning_lifecycle_produces_one_reasoning_part(self) -> None:
        collector = TranscriptCollector()

        await collector.emit(_event(EventType.RUN_STARTED, {}))
        await collector.emit(_event(EventType.REASONING_MESSAGE_START, {}))
        await collector.emit(_event(EventType.REASONING_MESSAGE_CONTENT, {"delta": "thinking..."}))
        await collector.emit(_event(EventType.REASONING_MESSAGE_END, {}))

        assert collector.parts == [{"type": "reasoning", "content": "thinking...", "runId": _ROOT_CTX.run_id}]

    async def test_multiple_turns_produce_separate_ordered_parts(self) -> None:
        collector = TranscriptCollector()

        await collector.emit(_event(EventType.RUN_STARTED, {}))
        await collector.emit(_event(EventType.REASONING_MESSAGE_START, {}))
        await collector.emit(_event(EventType.REASONING_MESSAGE_CONTENT, {"delta": "plan"}))
        await collector.emit(_event(EventType.REASONING_MESSAGE_END, {}))
        await collector.emit(_event(EventType.TEXT_MESSAGE_START, {}))
        await collector.emit(_event(EventType.TEXT_MESSAGE_CONTENT, {"delta": "answer"}))
        await collector.emit(_event(EventType.TEXT_MESSAGE_END, {}))

        assert [p["type"] for p in collector.parts] == ["reasoning", "text"]

    async def test_content_before_start_is_dropped(self) -> None:
        collector = TranscriptCollector()

        await collector.emit(_event(EventType.TEXT_MESSAGE_CONTENT, {"delta": "orphaned"}))

        assert collector.parts == []


class TestDiscardedModelCall:
    """A model call that failed mid-stream is retried; what it streamed is
    not in the conversation history and must not be saved either."""

    async def test_discarded_call_drops_its_text_and_reasoning_but_keeps_earlier_turns(self) -> None:
        collector = TranscriptCollector()

        await collector.emit(_event(EventType.RUN_STARTED, {}))
        await collector.emit(_event(EventType.TEXT_MESSAGE_START, {}))
        await collector.emit(_event(EventType.TEXT_MESSAGE_CONTENT, {"delta": "Searching."}))
        await collector.emit(_event(EventType.TEXT_MESSAGE_END, {}))
        await collector.emit(_event(EventType.TEXT_MESSAGE_START, {}))
        await collector.emit(_event(EventType.REASONING_MESSAGE_START, {}))
        await collector.emit(_event(EventType.REASONING_MESSAGE_CONTENT, {"delta": "Think"}))
        await collector.emit(_event(EventType.REASONING_MESSAGE_END, {"discarded": True}))
        await collector.emit(_event(EventType.TEXT_MESSAGE_END, {"discarded": True}))
        await collector.emit(_event(EventType.TEXT_MESSAGE_START, {}))
        await collector.emit(_event(EventType.TEXT_MESSAGE_CONTENT, {"delta": "Answer"}))
        await collector.emit(_event(EventType.TEXT_MESSAGE_END, {}))

        assert [(p["type"], p["content"]) for p in collector.parts] == [
            ("text", "Searching."), ("text", "Answer"),
        ]

    async def test_a_reply_discarded_after_it_ended_is_not_saved(self) -> None:
        """A hook overruled the reply (`ask_in_text_recovery`) once it had ended: its text and
        reasoning go, the earlier turn and the card that replaced it stay."""
        collector = TranscriptCollector()

        await collector.emit(_event(EventType.RUN_STARTED, {}))
        await collector.emit(_event(EventType.TEXT_MESSAGE_START, {}))
        await collector.emit(_event(EventType.TEXT_MESSAGE_CONTENT, {"delta": "Searching."}))
        await collector.emit(_event(EventType.TEXT_MESSAGE_END, {}))
        await collector.emit(_event(EventType.TEXT_MESSAGE_START, {}))
        await collector.emit(_event(EventType.REASONING_MESSAGE_START, {}))
        await collector.emit(_event(EventType.REASONING_MESSAGE_CONTENT, {"delta": "Ask which"}))
        await collector.emit(_event(EventType.REASONING_MESSAGE_END, {}))
        await collector.emit(_event(EventType.TEXT_MESSAGE_CONTENT, {"delta": "Which report do you mean?"}))
        await collector.emit(_event(EventType.TEXT_MESSAGE_END, {}))
        await collector.emit(_event(EventType.TEXT_MESSAGE_END, {"discarded": True}))
        await collector.emit(_event(EventType.TEXT_MESSAGE_START, {}))
        await collector.emit(_event(EventType.TEXT_MESSAGE_END, {}))
        await collector.emit(_event(EventType.TOOL_CALL_START, {"tool": "ask_user_question", "tool_call_id": "c1"}))

        assert [(p["type"], p.get("content")) for p in collector.parts] == [
            ("text", "Searching."), ("text", ""), ("tool_call", None),
        ]


class TestToolCallParts:
    async def test_tool_call_lifecycle_produces_completed_part(self) -> None:
        collector = TranscriptCollector()

        await collector.emit(_event(EventType.RUN_STARTED, {}))
        await collector.emit(
            _event(EventType.TOOL_CALL_START, {"tool": "jira_search", "args": {"q": "bug"}, "tool_call_id": "call-1"})
        )
        await collector.emit(
            _event(EventType.TOOL_CALL_END, {"tool": "jira_search", "content": "3 issues", "is_error": False, "tool_call_id": "call-1"})
        )

        assert len(collector.parts) == 1
        part = collector.parts[0]
        assert part["type"] == "tool_call"
        assert part["toolCallId"] == "call-1"
        assert part["toolName"] == "jira_search"
        assert json.loads(part["args"]) == {"q": "bug"}
        assert part["status"] == "completed"
        assert part["resultPreview"] == "3 issues"

    async def test_tool_call_failure_sets_failed_status(self) -> None:
        collector = TranscriptCollector()

        await collector.emit(_event(EventType.RUN_STARTED, {}))
        await collector.emit(_event(EventType.TOOL_CALL_START, {"tool": "jira_search", "args": {}, "tool_call_id": "call-2"}))
        await collector.emit(
            _event(EventType.TOOL_CALL_END, {"tool": "jira_search", "content": "boom", "is_error": True, "tool_call_id": "call-2"})
        )

        assert collector.parts[0]["status"] == "failed"

    async def test_tool_blocked_alias_sets_blocked_status_and_reason_preview(self) -> None:
        collector = TranscriptCollector()

        await collector.emit(_event(EventType.RUN_STARTED, {}))
        await collector.emit(_event(EventType.TOOL_CALL_START, {"tool": "jira_search", "args": {}, "tool_call_id": "call-3"}))
        await collector.emit(
            _event(EventType.TOOL_CALL_END, {
                "tool": "jira_search", "reason": "blocked after 3 failures", "tool_call_id": "call-3",
                "status": ToolCallStatus.BLOCKED,
            })
        )

        part = collector.parts[0]
        assert part["status"] == "blocked"
        assert part["resultPreview"] == "blocked after 3 failures"

    async def test_a_call_awaiting_approval_is_kept_as_such(self) -> None:
        collector = TranscriptCollector()

        await collector.emit(_event(EventType.RUN_STARTED, {}))
        await collector.emit(_event(EventType.TOOL_CALL_START, {"tool": "mcp_jira_create_issue", "args": {}, "tool_call_id": "call-5"}))
        await collector.emit(
            _event(EventType.TOOL_CALL_END, {
                "tool": "mcp_jira_create_issue", "reason": "Waiting for your approval.", "tool_call_id": "call-5",
                "status": ToolCallStatus.AWAITING_APPROVAL, "approval": {"approvalId": "ap-1", "toolName": "create_issue"},
            })
        )

        part = collector.parts[0]
        assert part["status"] == "awaiting_approval"
        assert part["resultPreview"] == "Waiting for your approval."
        # Kept with the conversation, so the card is there after a reload.
        assert part["approval"] == {"approvalId": "ap-1", "toolName": "create_issue"}

    async def test_a_call_a_person_approved_is_marked_on_its_part(self) -> None:
        """So the reply that ran it isn't regenerated (which could run it again)."""
        collector = TranscriptCollector()

        await collector.emit(_event(EventType.RUN_STARTED, {}))
        await collector.emit(_event(EventType.TOOL_CALL_START, {
            "tool": "mcp_jira_create_issue", "args": {}, "tool_call_id": "approved_ap1", "approved": True,
        }))
        await collector.emit(_event(EventType.TOOL_CALL_START, {"tool": "jira_search", "args": {}, "tool_call_id": "call-9"}))

        assert collector.parts[0]["approved"] is True
        assert "approved" not in collector.parts[1]

    async def test_why_an_approved_call_didnt_run_is_kept_on_its_part(self) -> None:
        """So the card still says it after a reload."""
        collector = TranscriptCollector()

        await collector.emit(_event(EventType.RUN_STARTED, {}))
        await collector.emit(_event(EventType.TOOL_CALL_START, {
            "tool": "mcp_jira_create_issue", "args": {}, "tool_call_id": "c1", "approval_answer": "allowed",
            "approval_reason": "access_lost",
        }))
        await collector.emit(_event(EventType.TOOL_CALL_START, {
            "tool": "jira_search", "args": {}, "tool_call_id": "c2", "approval_reason": "made_up",
        }))

        assert collector.parts[0]["approvalReason"] == "access_lost"
        assert "approvalReason" not in collector.parts[1]

    async def test_result_preview_is_truncated(self) -> None:
        collector = TranscriptCollector()

        await collector.emit(_event(EventType.RUN_STARTED, {}))
        await collector.emit(_event(EventType.TOOL_CALL_START, {"tool": "jira_search", "args": {}, "tool_call_id": "call-4"}))
        await collector.emit(
            _event(EventType.TOOL_CALL_END, {"tool": "jira_search", "content": "x" * 10_000, "is_error": False, "tool_call_id": "call-4"})
        )

        assert len(collector.parts[0]["resultPreview"]) == RESULT_PREVIEW_CHARS

    async def test_end_without_matching_start_is_dropped(self) -> None:
        collector = TranscriptCollector()

        await collector.emit(_event(EventType.RUN_STARTED, {}))
        await collector.emit(
            _event(EventType.TOOL_CALL_END, {"tool": "jira_search", "content": "orphaned", "tool_call_id": "no-such-call"})
        )

        assert collector.parts == []

    async def test_tool_call_lifecycle_stores_args_summary(self) -> None:
        collector = TranscriptCollector()

        await collector.emit(_event(EventType.RUN_STARTED, {}))
        await collector.emit(
            _event(EventType.TOOL_CALL_START, {
                "tool": "jira_search", "args": {"q": "bug"}, "tool_call_id": "call-6",
                "args_summary": "Searched for 'bug'",
            })
        )

        assert collector.parts[0]["argsSummary"] == "Searched for 'bug'"

    async def test_tool_call_lifecycle_stores_result_summary(self) -> None:
        collector = TranscriptCollector()

        await collector.emit(_event(EventType.RUN_STARTED, {}))
        await collector.emit(_event(EventType.TOOL_CALL_START, {"tool": "jira_search", "args": {}, "tool_call_id": "call-7"}))
        await collector.emit(
            _event(EventType.TOOL_CALL_END, {
                "tool": "jira_search", "content": "3 issues", "is_error": False, "tool_call_id": "call-7",
                "result_summary": "Found 3 issues",
            })
        )

        assert collector.parts[0]["resultSummary"] == "Found 3 issues"

    async def test_the_result_view_is_kept_like_the_live_one(self) -> None:
        from app.agents.agent_loop.protocol.agui_emitter import AGUIEventEmitter

        collector = TranscriptCollector()
        live: list[dict] = []

        class _Sink:
            async def write(self, frame: dict) -> None:
                live.append(frame)

        emitter = AGUIEventEmitter(_Sink(), thread_id="t")  # type: ignore[arg-type]
        view = {"kind": "records", "columns": ["Text"], "rows": [{"cells": ["y" * 100]}] * 20, "total": 20}
        await collector.emit(_event(EventType.RUN_STARTED, {}))
        for n in range(40):
            await collector.emit(_event(EventType.TOOL_CALL_START, {"tool": "jira_search", "args": {}, "tool_call_id": f"c-{n}"}))
            end = _event(EventType.TOOL_CALL_END, {
                "tool": "jira_search", "content": "[]", "is_error": False, "tool_call_id": f"c-{n}", "result_view": view,
            })
            await collector.emit(end)
            await emitter.emit(end)

        saved = ["resultView" in part for part in collector.parts]
        shown = ["resultView" in frame["data"] for frame in live if frame["data"].get("role") == "tool"]
        assert saved == shown
        assert saved[0] and not saved[-1]

    async def test_tool_call_without_summaries_still_works(self) -> None:
        collector = TranscriptCollector()

        await collector.emit(_event(EventType.RUN_STARTED, {}))
        await collector.emit(_event(EventType.TOOL_CALL_START, {"tool": "jira_search", "args": {}, "tool_call_id": "call-8"}))
        await collector.emit(
            _event(EventType.TOOL_CALL_END, {"tool": "jira_search", "content": "3 issues", "is_error": False, "tool_call_id": "call-8"})
        )

        part = collector.parts[0]
        assert "argsSummary" not in part
        assert "resultSummary" not in part
        assert "resultView" not in part


    async def test_a_call_allowed_after_its_start_is_kept_as_approved_however_it_ends(self) -> None:
        collector = TranscriptCollector()

        for call_id in ("c1", "c2", "c3"):
            await collector.emit(_event(EventType.TOOL_CALL_START, {"tool": "x", "args": {}, "tool_call_id": call_id}))
        await collector.emit(_event(EventType.TOOL_CALL_ALLOWED, {"tool": "x", "tool_call_id": "c1"}))
        await collector.emit(_event(EventType.TOOL_CALL_END, {"tool": "x", "content": "", "is_error": True, "tool_call_id": "c1"}))
        await collector.emit(_event(EventType.TOOL_CALL_END, {"tool": "x", "content": "", "is_error": False, "tool_call_id": "c2"}))
        # The run was stopped while this one ran.
        await collector.emit(_event(EventType.TOOL_CALL_ALLOWED, {"tool": "x", "tool_call_id": "c3"}))

        assert [(p["status"], p.get("approved")) for p in collector.parts] == [
            ("failed", True), ("completed", None), ("running", True),
        ]
        # Nobody answered a card: the row must not say anyone did.
        assert all("approvalAnswer" not in p for p in collector.parts)

    async def test_a_sub_agents_allowed_call_is_kept_as_approved(self) -> None:
        collector = TranscriptCollector()

        await collector.emit(_event(EventType.RUN_STARTED, {}))
        await collector.emit(_event(EventType.RUN_STARTED, {}, run_context=_CHILD_CTX))
        await collector.emit(_event(EventType.TOOL_CALL_START, {"tool": "x", "args": {}, "tool_call_id": "c1"}, run_context=_CHILD_CTX))
        await collector.emit(_event(EventType.TOOL_CALL_ALLOWED, {"tool": "x", "tool_call_id": "c1"}, run_context=_CHILD_CTX))

        assert collector.parts[0]["parts"][0]["approved"] is True


class TestSubAgentNesting:
    async def test_child_activity_nests_under_sub_agent_part(self) -> None:
        collector = TranscriptCollector()

        await collector.emit(_event(EventType.RUN_STARTED, {}))
        await collector.emit(_event(EventType.RUN_STARTED, {}, run_context=_CHILD_CTX))
        await collector.emit(_event(EventType.TEXT_MESSAGE_START, {}, run_context=_CHILD_CTX))
        await collector.emit(_event(EventType.TEXT_MESSAGE_CONTENT, {"delta": "delegate answer"}, run_context=_CHILD_CTX))
        await collector.emit(_event(EventType.TEXT_MESSAGE_END, {}, run_context=_CHILD_CTX))
        await collector.emit(_event(EventType.RUN_FINISHED, {}, run_context=_CHILD_CTX))

        assert len(collector.parts) == 1
        sub_agent_part = collector.parts[0]
        assert sub_agent_part["type"] == "sub_agent"
        assert sub_agent_part["runId"] == _CHILD_CTX.run_id
        assert sub_agent_part["roleName"] == "internal_exploration_agent"
        assert sub_agent_part["parts"] == [
            {"type": "text", "content": "delegate answer", "runId": _CHILD_CTX.run_id}
        ]

    async def test_root_level_activity_is_unaffected_by_child_activity(self) -> None:
        collector = TranscriptCollector()

        await collector.emit(_event(EventType.RUN_STARTED, {}))
        await collector.emit(_event(EventType.TEXT_MESSAGE_START, {}))
        await collector.emit(_event(EventType.TEXT_MESSAGE_CONTENT, {"delta": "before delegation"}))
        await collector.emit(_event(EventType.TEXT_MESSAGE_END, {}))
        await collector.emit(_event(EventType.RUN_STARTED, {}, run_context=_CHILD_CTX))
        await collector.emit(_event(EventType.RUN_FINISHED, {}, run_context=_CHILD_CTX))
        await collector.emit(_event(EventType.TEXT_MESSAGE_START, {}))
        await collector.emit(_event(EventType.TEXT_MESSAGE_CONTENT, {"delta": "after delegation"}))
        await collector.emit(_event(EventType.TEXT_MESSAGE_END, {}))

        assert [p["type"] for p in collector.parts] == ["text", "sub_agent", "text"]
        assert collector.parts[0]["content"] == "before delegation"
        assert collector.parts[2]["content"] == "after delegation"


class TestReplaceFinalText:
    def test_replaces_last_text_part_content(self) -> None:
        collector = TranscriptCollector()
        collector.parts = [
            {"type": "reasoning", "content": "thinking"},
            {"type": "text", "content": "draft answer"},
        ]

        collector.replace_final_text("final normalized answer")

        assert collector.parts[1]["content"] == "final normalized answer"
        assert collector.parts[0]["content"] == "thinking"

    def test_marks_replaced_text_part_as_final(self) -> None:
        collector = TranscriptCollector()
        collector.parts = [{"type": "text", "content": "draft answer"}]

        collector.replace_final_text("final normalized answer")

        assert collector.parts[0]["isFinal"] is True

    def test_appends_text_part_when_none_exists(self) -> None:
        collector = TranscriptCollector()
        collector.parts = [{"type": "tool_call", "toolCallId": "call-1"}]

        collector.replace_final_text("fallback answer")

        assert collector.parts[-1] == {"type": "text", "content": "fallback answer", "isFinal": True}

    def test_only_the_last_text_part_is_marked_final(self) -> None:
        """Earlier root `text` parts are narration turns (Cursor-Style
        Agent Transparency plan) and must stay unmarked so the frontend
        renders them, not the final answer."""
        collector = TranscriptCollector()
        collector.parts = [
            {"type": "text", "content": "Let me check the tests first."},
            {"type": "tool_call", "toolCallId": "call-1"},
            {"type": "text", "content": "draft answer"},
        ]

        collector.replace_final_text("final normalized answer")

        assert "isFinal" not in collector.parts[0]
        assert collector.parts[2]["isFinal"] is True


class TestNarrationSequence:
    """End-to-end shape from the "Cursor-Style Agent Transparency" plan: a
    preamble turn narrates before a tool call, then the terminal turn's
    text is corrected to the final answer via `replace_final_text` and
    marked `isFinal` — narration stays unmarked."""

    async def test_preamble_then_tool_call_then_final_answer(self) -> None:
        collector = TranscriptCollector()

        await collector.emit(_event(EventType.RUN_STARTED, {}))
        await collector.emit(_event(EventType.TEXT_MESSAGE_START, {}))
        await collector.emit(_event(EventType.TEXT_MESSAGE_CONTENT, {"delta": "Let me check the tests first."}))
        await collector.emit(_event(EventType.TEXT_MESSAGE_END, {}))
        await collector.emit(
            _event(EventType.TOOL_CALL_START, {"tool": "run_tests", "args": {}, "tool_call_id": "call-1"})
        )
        await collector.emit(
            _event(EventType.TOOL_CALL_END, {"tool": "run_tests", "content": "30 passed", "is_error": False, "tool_call_id": "call-1"})
        )
        await collector.emit(_event(EventType.TEXT_MESSAGE_START, {}))
        await collector.emit(_event(EventType.TEXT_MESSAGE_CONTENT, {"delta": "All tests pass."}))
        await collector.emit(_event(EventType.TEXT_MESSAGE_END, {}))
        collector.replace_final_text("All 30 tests pass.")

        assert [p["type"] for p in collector.parts] == ["text", "tool_call", "text"]
        narration, tool_call, final = collector.parts
        assert narration["content"] == "Let me check the tests first."
        assert "isFinal" not in narration
        assert tool_call["toolName"] == "run_tests"
        assert final["content"] == "All 30 tests pass."
        assert final["isFinal"] is True


class TestNoFullToolResultsLeak:
    async def test_result_preview_never_exceeds_bound_even_for_huge_payload(self) -> None:
        """Structural guarantee behind "don't persist full external tool
        results": no matter how large the raw tool output, the collected
        part's `resultPreview` is bounded — see module docstring."""
        collector = TranscriptCollector()
        huge_result = "y" * 1_000_000

        await collector.emit(_event(EventType.RUN_STARTED, {}))
        await collector.emit(_event(EventType.TOOL_CALL_START, {"tool": "big_tool", "args": {}, "tool_call_id": "call-5"}))
        await collector.emit(
            _event(EventType.TOOL_CALL_END, {"tool": "big_tool", "content": huge_result, "is_error": False, "tool_call_id": "call-5"})
        )

        assert len(collector.parts[0]["resultPreview"]) <= RESULT_PREVIEW_CHARS


class TestLargeToolArgsStayParseable:
    """The transcript's `args` are re-parsed with `JSON.parse` on the Node
    side (`enterprise_search/utils/utils.ts::toolResultsFromParts`) to rebuild
    a previous turn's tool calls. Truncating the serialized JSON at a byte
    offset leaves a document that cannot parse, and Node's `catch` then drops
    `args` ENTIRELY — so `run_code`'s program disappeared from history rather
    than arriving shortened, and the model rewrote from scratch instead of
    editing.
    """

    async def _tool_call_part(self, args: dict[str, Any]) -> dict[str, Any]:
        collector = TranscriptCollector()
        await collector.emit(_event(EventType.RUN_STARTED, {}))
        await collector.emit(_event(EventType.TOOL_CALL_START, {
            "tool_call_id": "call_1", "tool": "run_code", "args": args,
        }))
        return next(p for p in collector.parts if p["type"] == "tool_call")

    async def test_oversized_args_still_parse_as_json(self) -> None:
        # 3322 chars: the exact program size from the production failure.
        part = await self._tool_call_part({
            "code": "x" * 3322, "language": "typescript", "packages": ["pptxgenjs"],
        })
        parsed = json.loads(part["args"])  # must not raise
        assert isinstance(parsed, dict)

    async def test_oversized_args_keep_every_key(self) -> None:
        """Only the oversized VALUE is shortened. Dropping the small keys
        alongside it would lose the language and package list, which are
        exactly what a follow-up turn needs to reproduce the setup."""
        part = await self._tool_call_part({
            "code": "x" * 5000, "language": "typescript", "packages": ["pptxgenjs"],
        })
        parsed = json.loads(part["args"])
        assert parsed["language"] == "typescript"
        assert parsed["packages"] == ["pptxgenjs"]

    async def test_truncation_is_visible_not_silent(self) -> None:
        """A prefix presented as the whole program is worse than no program:
        the model would treat a half-written script as complete."""
        part = await self._tool_call_part({"code": "x" * 5000})
        code = json.loads(part["args"])["code"]
        assert len(code) < 5000
        assert "truncated" in code.lower()
        assert "5000" in code, "the true length should be recoverable"

    async def test_small_args_are_untouched(self) -> None:
        args = {"code": 'console.log("hi")', "language": "typescript"}
        part = await self._tool_call_part(args)
        assert json.loads(part["args"]) == args

    async def test_stays_within_the_size_budget(self) -> None:
        """The cap exists to bound the persisted Mongo document."""
        part = await self._tool_call_part({
            "code": "x" * 50_000, "notes": "y" * 50_000,
        })
        assert len(part["args"]) <= 4000

    async def test_non_string_values_survive(self) -> None:
        part = await self._tool_call_part({
            "code": "x" * 5000, "timeout": 30, "allow_network": True, "retries": None,
        })
        parsed = json.loads(part["args"])
        assert parsed["timeout"] == 30
        assert parsed["allow_network"] is True
        assert parsed["retries"] is None

    async def test_unserializable_args_do_not_explode(self) -> None:
        """`default=str` handled this before; it still has to."""
        part = await self._tool_call_part({"when": object(), "code": "x" * 5000})
        assert json.loads(part["args"])


class TestNarrationCitations:
    async def test_descriptive_link_text_is_kept_before_the_badge(self) -> None:
        collector = TranscriptCollector()
        text = "Per the [Velora renewal](ref5), the cap is 15% [source](https://ref6.xyz)."

        await collector.emit(_event(EventType.RUN_STARTED, {}))
        await collector.emit(_event(EventType.TEXT_MESSAGE_START, {}))
        await collector.emit(_event(EventType.TEXT_MESSAGE_CONTENT, {"delta": text}))
        await collector.emit(_event(EventType.TEXT_MESSAGE_END, {}))

        assert collector.parts[0]["content"] == (
            "Per the Velora renewal [1](ref5), the cap is 15% [2](https://ref6.xyz)."
        )

    async def test_repeated_link_text_is_written_once(self) -> None:
        collector = TranscriptCollector()
        text = "See the [pricing review](ref1) [pricing review](ref2)."

        await collector.emit(_event(EventType.RUN_STARTED, {}))
        await collector.emit(_event(EventType.TEXT_MESSAGE_START, {}))
        await collector.emit(_event(EventType.TEXT_MESSAGE_CONTENT, {"delta": text}))
        await collector.emit(_event(EventType.TEXT_MESSAGE_END, {}))

        assert collector.parts[0]["content"] == "See the pricing review [1](ref1) [2](ref2)."

    async def test_a_record_link_before_a_ref_link_writes_their_text_once(self) -> None:
        collector = TranscriptCollector()
        record = "https://host/record/abc-123/preview"
        text = f"See [Pricing]({record}) [Pricing](ref1)."

        await collector.emit(_event(EventType.RUN_STARTED, {}))
        await collector.emit(_event(EventType.TEXT_MESSAGE_START, {}))
        await collector.emit(_event(EventType.TEXT_MESSAGE_CONTENT, {"delta": text}))
        await collector.emit(_event(EventType.TEXT_MESSAGE_END, {}))

        assert collector.parts[0]["content"] == f"See Pricing [1]({record}) [2](ref1)."


class TestSignedStorageLinksAreNotStored:
    """A signed storage link opens its file without a sign-in for as long as it lasts. The stored step
    keeps the rest of the link but not its signature: later turns read the step's summary, not this copy."""

    SIGNED = (
        "https://files-bucket.s3.us-west-2.amazonaws.com/org-1/KnowledgeBase/private/doc-1/current/report.pdf"
        "?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Credential=AKIAEXAMPLE%2F20261117%2Fus-west-2%2Fs3%2Faws4_request"
        "&X-Amz-Date=20261117T000000Z&X-Amz-Expires=3600&X-Amz-Signature=0123abcd&X-Amz-SignedHeaders=host"
    )
    PLAIN = "https://shop.example/item?code=123&state=CA&key=blue"

    async def _stored(self, start: dict[str, Any], end: dict[str, Any]) -> dict[str, Any]:
        collector = TranscriptCollector()
        await collector.emit(_event(EventType.RUN_STARTED, {}))
        await collector.emit(_event(EventType.TOOL_CALL_START, {"tool_call_id": "call-1", **start}))
        await collector.emit(_event(EventType.TOOL_CALL_END, {"tool_call_id": "call-1", "is_error": False, **end}))
        return collector.parts[0]

    def _hidden(self, stored: str) -> None:
        assert "0123abcd" not in stored and "AKIAEXAMPLE" not in stored
        assert "files-bucket.s3.us-west-2.amazonaws.com/org-1/KnowledgeBase/private/doc-1/current/report.pdf" in stored

    async def test_download_tool_result(self) -> None:
        result = json.dumps({
            "success": True, "record_id": "rec-1", "download_url": self.SIGNED, "file_name": "report.pdf",
            "url_type": "direct_download",
        })
        part = await self._stored(
            {"tool": "artifacts__get_record_download_url", "args": {"record_id": "rec-1"}},
            {"tool": "artifacts__get_record_download_url", "content": result, "result_summary": "Completed successfully"},
        )
        self._hidden(part["resultPreview"])
        stored = json.loads(part["resultPreview"])  # still JSON, the rest unchanged
        assert {k: v for k, v in stored.items() if k != "download_url"} == {
            "success": True, "record_id": "rec-1", "file_name": "report.pdf", "url_type": "direct_download",
        }
        assert part["resultSummary"] == "Completed successfully"

    async def test_a_quoted_link_inside_a_json_string_keeps_the_json_valid(self) -> None:
        """In JSON text the quote that closes the link is escaped; the backslash must stay."""
        part = await self._stored(
            {"tool": "some_tool", "args": {}},
            # The signature last, so the escaped closing quote follows it directly.
            {"tool": "some_tool", "content": json.dumps({"message": 'Open "' + self.SIGNED.removesuffix("&X-Amz-SignedHeaders=host") + '"'})},
        )
        self._hidden(part["resultPreview"])
        assert json.loads(part["resultPreview"])["message"].endswith('"')

    async def test_fetch_url_arguments_and_label(self) -> None:
        part = await self._stored(
            {"tool": "dynamic__fetch_url", "args": {"url": self.SIGNED}, "args_summary": f"Reading {self.SIGNED}"},
            {"tool": "dynamic__fetch_url", "content": "{}"},
        )
        self._hidden(part["args"])
        self._hidden(json.loads(part["args"])["url"])
        self._hidden(part["argsSummary"])

    async def test_a_summary_quoting_the_link(self) -> None:
        part = await self._stored(
            {"tool": "some_tool", "args": {}},
            {"tool": "some_tool", "content": "done", "result_summary": f"Saved to {self.SIGNED}"},
        )
        self._hidden(part["resultSummary"])

    async def test_other_links_are_stored_as_they_were(self) -> None:
        part = await self._stored(
            {"tool": "dynamic__fetch_url", "args": {"url": self.PLAIN}, "args_summary": f"Reading {self.PLAIN}"},
            {"tool": "dynamic__fetch_url", "content": json.dumps({"url": self.PLAIN}), "result_summary": f"Read {self.PLAIN}"},
        )
        assert json.loads(part["args"]) == {"url": self.PLAIN}
        assert part["argsSummary"] == f"Reading {self.PLAIN}"
        assert json.loads(part["resultPreview"]) == {"url": self.PLAIN}
        assert part["resultSummary"] == f"Read {self.PLAIN}"
