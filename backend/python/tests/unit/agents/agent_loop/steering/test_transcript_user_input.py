"""A question the run read midway is saved as a `user_input` step, in place among the steps."""

from __future__ import annotations

from app.agents.agent_loop.protocol.transcript_collector import TranscriptCollector


def test_the_question_is_saved_after_the_steps_before_it_and_before_the_ones_after() -> None:
    collector = TranscriptCollector()
    collector.parts.append({"type": "tool_call", "toolCallId": "t1", "toolName": "search"})
    collector.record_user_input(1, "also tell me which came first")
    collector.parts.append({"type": "tool_call", "toolCallId": "t2", "toolName": "search"})

    assert [p["type"] for p in collector.parts] == ["tool_call", "user_input", "tool_call"]
    assert collector.parts[1] == {"type": "user_input", "content": "also tell me which came first", "messageSeq": 1}


def test_the_question_names_the_root_run_once_it_is_known() -> None:
    collector = TranscriptCollector()
    collector._root_run_id = "run-1"
    collector.record_user_input(2, "q")
    assert collector.parts[0]["runId"] == "run-1"
