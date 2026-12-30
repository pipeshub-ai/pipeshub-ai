"""`ProtocolFormatter` (AG-UI migration plan, Phase 1b) — the wire-shape
strategy `AnswerFinalizer`/`TerminalAnswerStreamer`/`emit_pre_run_clarification`/
the `ask_user_question` hook/`tool_adapter`/`sandbox_bridge` all delegate to
via `AgentContext.formatter` instead of hand-building `{event, data}` dicts.
`LegacyFormatter` must stay byte-identical to the pre-migration literals;
`AGUIFormatter` must produce valid AG-UI frames carrying `context.run_id`.
"""

from __future__ import annotations

from app.agents.agent_loop.protocol.formatter import (
    AGUIFormatter,
    ArtifactSSEPayload,
    LegacyFormatter,
)
from tests.unit.agents.adapter.conftest import make_context

_ARTIFACT_PAYLOAD = ArtifactSSEPayload(
    artifactId="art-1",
    fileName="report.pdf",
    mimeType="application/pdf",
    sizeBytes=1024,
    downloadUrl="https://example.com/report.pdf",
    artifactType="OTHER",
)


class TestLegacyFormatter:
    def setup_method(self) -> None:
        self.formatter = LegacyFormatter()
        self.context = make_context()

    def test_answer_delta_without_confidence(self) -> None:
        frames = self.formatter.answer_delta(
            self.context, chunk="Hel", accumulated="Hel", citations=[{"id": 1}],
        )

        assert frames == [
            {"event": "answer_chunk", "data": {"chunk": "Hel", "accumulated": "Hel", "citations": [{"id": 1}]}}
        ]

    def test_answer_delta_accepts_raw_length_without_putting_it_on_the_wire(self) -> None:
        """Legacy `answer_chunk` has no `rawLength` field — AG-UI needs it for
        STATE_DELTA adoption, but passing it here must not TypeError or leak
        into the legacy payload."""
        frames = self.formatter.answer_delta(
            self.context, chunk="Hel", accumulated="Hel", citations=[], raw_length=99,
        )

        assert "rawLength" not in frames[0]["data"]
        assert "raw_length" not in frames[0]["data"]

    def test_answer_delta_with_confidence(self) -> None:
        frames = self.formatter.answer_delta(
            self.context, chunk="lo", accumulated="Hello", citations=[], confidence="high",
        )

        assert frames[0]["data"]["confidence"] == "high"

    def test_answer_final_passes_completion_data_through_unchanged(self) -> None:
        completion_data = {"answer": "42", "citations": []}

        frames = self.formatter.answer_final(self.context, completion_data=completion_data)

        assert frames == [{"event": "complete", "data": completion_data}]

    def test_ask_user_question(self) -> None:
        frames = self.formatter.ask_user_question(self.context, status="pending", tool_data={"question": "Which?"})

        assert frames == [
            {"event": "ask_user_question", "data": {"status": "pending", "toolData": {"question": "Which?"}}}
        ]

    def test_artifact(self) -> None:
        frames = self.formatter.artifact(self.context, artifact_data=_ARTIFACT_PAYLOAD)

        assert frames == [{"event": "artifact", "data": _ARTIFACT_PAYLOAD.to_wire_dict()}]

    def test_tool_unavailable(self) -> None:
        frames = self.formatter.tool_unavailable(
            self.context, tool="jira_search", toolset="jira", reason="not_authenticated", message="Connect Jira",
        )

        assert frames == [{
            "event": "tool_unavailable",
            "data": {"tool": "jira_search", "toolset": "jira", "reason": "not_authenticated", "message": "Connect Jira"},
        }]

    def test_error(self) -> None:
        frames = self.formatter.error(self.context, message="Rate limited", code="rate_limit")

        assert frames == [{"event": "error", "data": {"message": "Rate limited", "type": "rate_limit"}}]

    def test_tool_progress_is_a_status(self) -> None:
        frames = self.formatter.tool_progress(self.context, tool="mcp_jira_search", progress=2.0, total=5.0, message=None)

        assert frames == [{
            "event": "status",
            "data": {"status": "running_tool", "tool": "mcp_jira_search", "progress": 2.0, "total": 5.0, "message": None},
        }]


class TestAGUIFormatter:
    def setup_method(self) -> None:
        self.formatter = AGUIFormatter()
        self.context = make_context(protocol="agui", run_id="run-1", conversation_id="thread-1")

    def test_answer_delta_emits_state_delta_with_replace_ops(self) -> None:
        frames = self.formatter.answer_delta(
            self.context, chunk="Hel", accumulated="Hel", citations=[{"id": 1}],
        )

        assert len(frames) == 1
        frame = frames[0]
        assert frame["event"] == "STATE_DELTA"
        assert frame["data"]["runId"] == "run-1"
        ops = {op["path"]: op["value"] for op in frame["data"]["delta"]}
        assert ops["/citations"] == [{"id": 1}]
        assert ops["/normalizedAnswer"] == "Hel"
        assert ops["/rawLength"] == 0

    def test_answer_delta_says_when_the_run_reads_as_a_service_agent(self) -> None:
        self.context.tool_state.update(service_agent=True, user_id="asker", knowledge_user_id="agent")
        [as_agent] = self.formatter.answer_delta(self.context, chunk="Hel", accumulated="Hel", citations=[])
        assert as_agent["data"]["asAgent"] is True

        self.context.tool_state["knowledge_user_id"] = "asker"
        [as_asker] = self.formatter.answer_delta(self.context, chunk="Hel", accumulated="Hel", citations=[])
        assert "asAgent" not in as_asker["data"]

    def test_answer_final_names_what_was_read_beside_the_snapshot(self) -> None:
        read = {"recordIds": ["r1"], "complete": True}
        snapshot, _finished = self.formatter.answer_final(
            self.context, completion_data={"answer": "42", "citations": [], "sourcesRead": read},
        )
        assert snapshot["data"]["sourcesRead"] == read
        assert "sourcesRead" not in snapshot["data"]["snapshot"]

    def test_answer_delta_includes_raw_length_when_given(self) -> None:
        frames = self.formatter.answer_delta(
            self.context, chunk="lo", accumulated="Hello", citations=[], raw_length=12,
        )

        ops = {op["path"]: op["value"] for op in frames[0]["data"]["delta"]}
        assert ops["/rawLength"] == 12
        assert ops["/normalizedAnswer"] == "Hello"
        assert "/discarded" not in ops

    def test_answer_delta_leaves_out_citations_the_client_already_has(self) -> None:
        frames = self.formatter.answer_delta(
            self.context, chunk="lo", accumulated="Hello", citations=[{"id": 1}], same_citations=True,
        )

        assert {op["path"] for op in frames[0]["data"]["delta"]} == {"/normalizedAnswer", "/rawLength"}

    def test_answer_delta_after_a_discard_is_marked(self) -> None:
        frames = self.formatter.answer_delta(
            self.context, chunk="", accumulated="", citations=[], discarded=True,
        )

        ops = {op["path"]: op["value"] for op in frames[0]["data"]["delta"]}
        assert ops["/discarded"] is True

    def test_answer_delta_includes_confidence_when_given(self) -> None:
        frames = self.formatter.answer_delta(
            self.context, chunk="lo", accumulated="Hello", citations=[], confidence="high",
        )

        ops = {op["path"]: op["value"] for op in frames[0]["data"]["delta"]}
        assert ops["/confidence"] == "high"

    def test_answer_final_emits_snapshot_then_run_finished(self) -> None:
        completion_data = {"answer": "42", "citations": []}

        frames = self.formatter.answer_final(self.context, completion_data=completion_data)

        assert [f["event"] for f in frames] == ["STATE_SNAPSHOT", "RUN_FINISHED"]
        assert frames[0]["data"]["snapshot"] == {"final": True, **completion_data}
        assert frames[0]["data"]["runId"] == "run-1"
        assert frames[1]["data"]["runId"] == "run-1"
        assert frames[1]["data"]["threadId"] == "thread-1"
        assert frames[1]["data"]["result"] == completion_data

    def test_ask_user_question_wraps_in_custom_event(self) -> None:
        frames = self.formatter.ask_user_question(self.context, status="pending", tool_data={"question": "Which?"})

        assert frames[0]["event"] == "CUSTOM"
        assert frames[0]["data"]["name"] == "ask_user_question"
        assert frames[0]["data"]["value"] == {"status": "pending", "toolData": {"question": "Which?"}}
        assert frames[0]["data"]["runId"] == "run-1"

    def test_artifact_emits_state_delta_add_op(self) -> None:
        """`artifact()` rides `STATE_DELTA` with an `add /artifacts/-` op
        (not `CUSTOM`) so stock AG-UI clients can accumulate artifact state
        off a well-known JSON Patch path — see `QueueEventSink._coalesce_key`
        for why this must be an `add`, never a `replace`."""
        frames = self.formatter.artifact(self.context, artifact_data=_ARTIFACT_PAYLOAD)

        assert len(frames) == 1
        frame = frames[0]
        assert frame["event"] == "STATE_DELTA"
        assert frame["data"]["runId"] == "run-1"
        assert frame["data"]["delta"] == [
            {"op": "add", "path": "/artifacts/-", "value": _ARTIFACT_PAYLOAD.to_wire_dict()}
        ]

    def test_tool_unavailable_wraps_in_custom_event(self) -> None:
        frames = self.formatter.tool_unavailable(
            self.context, tool="jira_search", toolset="jira", reason="not_authenticated", message="Connect Jira",
        )

        assert frames[0]["event"] == "CUSTOM"
        assert frames[0]["data"]["name"] == "tool_unavailable"
        assert frames[0]["data"]["value"] == {
            "tool": "jira_search", "toolset": "jira", "reason": "not_authenticated", "message": "Connect Jira",
        }

    def test_tool_progress_is_a_running_tool_snapshot(self) -> None:
        frames = self.formatter.tool_progress(self.context, tool="mcp_jira_search", progress=2.0, total=5.0, message="Page 2")

        assert frames == [{
            "event": "STATE_SNAPSHOT",
            "data": {
                "type": "STATE_SNAPSHOT", "runId": "run-1",
                "snapshot": {
                    "status": "running_tool", "current_tool": "mcp_jira_search",
                    "progress": 2.0, "total": 5.0, "progress_message": "Page 2",
                },
            },
        }]

    def test_tool_progress_leaves_out_what_the_server_didnt_say(self) -> None:
        (frame,) = self.formatter.tool_progress(self.context, tool="t", progress=7.0, total=None, message=None)

        assert frame["data"]["snapshot"] == {"status": "running_tool", "current_tool": "t", "progress": 7.0}

    def test_error_emits_run_error(self) -> None:
        frames = self.formatter.error(self.context, message="Rate limited", code="rate_limit")

        assert frames == [{
            "event": "RUN_ERROR",
            "data": {"type": "RUN_ERROR", "runId": "run-1", "message": "Rate limited", "code": "rate_limit"},
        }]


class TestAgentContextFormatterSelection:
    def test_default_protocol_selects_legacy_formatter(self) -> None:
        context = make_context()

        assert isinstance(context.formatter, LegacyFormatter)

    def test_agui_protocol_selects_agui_formatter(self) -> None:
        context = make_context(protocol="agui")

        assert isinstance(context.formatter, AGUIFormatter)

    def test_formatter_is_a_shared_singleton_not_reallocated_per_access(self) -> None:
        """Both formatters are stateless — `AgentContext.formatter` must
        return the SAME instance across accesses (even across different
        `AgentContext`s), not allocate a new one every time it's read
        (this property is read multiple times per streamed chunk)."""
        legacy_context = make_context()
        agui_context = make_context(protocol="agui")

        assert legacy_context.formatter is legacy_context.formatter
        assert agui_context.formatter is agui_context.formatter
        assert legacy_context.formatter is make_context().formatter
        assert agui_context.formatter is make_context(protocol="agui").formatter
