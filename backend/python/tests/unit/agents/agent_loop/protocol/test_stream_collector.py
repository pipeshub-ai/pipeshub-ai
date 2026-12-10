"""`stream_collector` turns a chat SSE stream into the JSON reply of the
non-streaming `/chat` and `/agent/{id}/chat` routes."""

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock

import pytest

from app.agents.agent_loop.error_classification import _USER_MESSAGES
from app.agents.agent_loop.protocol import stream_collector
from app.agents.agent_loop.protocol.stream_collector import (
    _ERROR_CODE_STATUS,
    NO_RESPONSE_MESSAGE,
    NON_STREAMING_RUN_DEADLINE_S,
    RUN_DEADLINE_MESSAGE,
    SSEFrame,
    SSEFrameParser,
    StreamOutcome,
    collect_stream_outcome,
)


def _frame(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


def _run_finished(result: dict, **extra) -> str:
    return _frame("RUN_FINISHED", {"type": "RUN_FINISHED", "runId": "r1", "result": result, **extra})


def _run_error(message: str, code: str | None = None, **extra) -> str:
    data = {"type": "RUN_ERROR", "runId": "r1", "message": message, **extra}
    if code is not None:
        data["code"] = code
    return _frame("RUN_ERROR", data)


class _Stream:
    """Async iterator that records whether the collector closed it."""

    def __init__(self, *chunks: str | bytes) -> None:
        self._chunks = list(chunks)
        self.closed = False

    def __aiter__(self) -> AsyncIterator[str | bytes]:
        return self

    async def __anext__(self) -> str | bytes:
        if not self._chunks:
            raise StopAsyncIteration
        return self._chunks.pop(0)

    async def aclose(self) -> None:
        self.closed = True


def _body(response) -> dict:
    return json.loads(response.body)


class TestSSEFrameParser:
    def test_frame_split_across_chunks_is_parsed_once_whole(self):
        parser = SSEFrameParser()
        whole = _run_finished({"answer": "42"})
        cut = len(whole) // 2

        assert list(parser.feed(whole[:cut])) == []
        frames = list(parser.feed(whole[cut:]))

        assert frames == [SSEFrame("RUN_FINISHED", json.loads(whole.split("data: ", 1)[1]))]

    def test_several_frames_in_one_chunk(self):
        parser = SSEFrameParser()
        chunk = _frame("STEP_STARTED", {"stepName": "a"}) + _frame("STEP_FINISHED", {"stepName": "a"})

        assert [f.event for f in parser.feed(chunk)] == ["STEP_STARTED", "STEP_FINISHED"]

    def test_crlf_line_endings_and_bytes(self):
        parser = SSEFrameParser()
        chunk = b'event: complete\r\ndata: {"answer": "x"}\r\n\r\n'

        assert list(parser.feed(chunk)) == [SSEFrame("complete", {"answer": "x"})]

    def test_multi_line_data_is_joined(self):
        parser = SSEFrameParser()
        chunk = 'event: complete\ndata: {"answer":\ndata: "multi"}\n\n'

        assert list(parser.feed(chunk)) == [SSEFrame("complete", {"answer": "multi"})]

    def test_malformed_json_and_comment_frames_are_skipped(self):
        parser = SSEFrameParser()
        chunk = ": keep-alive\n\n" + "event: complete\ndata: {not json\n\n" + _frame("complete", {"answer": "ok"})

        assert list(parser.feed(chunk)) == [SSEFrame("complete", {"answer": "ok"})]

    def test_flush_returns_a_trailing_frame_without_blank_line(self):
        parser = SSEFrameParser()
        assert list(parser.feed('event: complete\ndata: {"answer": "tail"}')) == []

        assert list(parser.flush()) == [SSEFrame("complete", {"answer": "tail"})]
        assert list(parser.flush()) == []


class TestCollectStreamOutcome:
    async def test_root_run_finished_result_is_the_completion(self):
        stream = _Stream(
            _frame("RUN_STARTED", {"runId": "r1"}),
            _frame("TEXT_MESSAGE_CONTENT", {"delta": "4"}),
            _run_finished({"answer": "42", "citations": []}),
        )

        outcome = await collect_stream_outcome(stream)

        assert outcome == StreamOutcome(completion={"answer": "42", "citations": []})
        assert stream.closed

    async def test_legacy_complete_event_is_the_completion(self):
        outcome = await collect_stream_outcome(_Stream(_frame("complete", {"answer": "legacy"})))

        assert outcome.completion == {"answer": "legacy"}

    async def test_sub_agent_frames_do_not_decide_the_outcome(self):
        stream = _Stream(
            _run_error("child failed", "server_error", parentRunId="r1"),
            _frame("RUN_FINISHED", {"runId": "c1", "parentRunId": "r1"}),
            _run_finished({"answer": "parent answered"}),
        )

        outcome = await collect_stream_outcome(stream)

        assert outcome == StreamOutcome(completion={"answer": "parent answered"})

    async def test_run_finished_without_result_does_not_erase_completion(self):
        stream = _Stream(_run_finished({"answer": "kept"}), _frame("RUN_FINISHED", {"runId": "r1"}))

        assert (await collect_stream_outcome(stream)).completion == {"answer": "kept"}

    async def test_a_completion_after_an_error_wins(self):
        stream = _Stream(_run_error("transient", "server_error"), _run_finished({"answer": "recovered"}))

        response = (await collect_stream_outcome(stream)).to_response()

        assert response.status_code == 200
        assert _body(response) == {"answer": "recovered"}

    async def test_an_error_after_the_completion_wins(self):
        stream = _Stream(_run_finished({"answer": "unsaved"}), _run_error("The answer could not be saved.", "stream_error"))

        response = (await collect_stream_outcome(stream)).to_response()

        assert response.status_code == 500
        assert _body(response)["message"] == "The answer could not be saved."

    async def test_stream_without_terminal_frame_is_a_500(self):
        response = (await collect_stream_outcome(_Stream(_frame("STEP_STARTED", {})))).to_response()

        assert response.status_code == 500
        assert _body(response)["message"] == NO_RESPONSE_MESSAGE
        assert _body(response)["code"] == "no_response"

    async def test_frame_split_across_chunks_still_completes(self):
        whole = _run_finished({"answer": "split"})

        outcome = await collect_stream_outcome(_Stream(whole[:7], whole[7:20], whole[20:]))

        assert outcome.completion == {"answer": "split"}

    async def test_disconnected_client_stops_the_stream(self):
        stream = _Stream(_frame("STEP_STARTED", {}), _run_finished({"answer": "never read"}))
        is_disconnected = AsyncMock(return_value=True)

        outcome = await collect_stream_outcome(stream, is_disconnected)

        assert outcome.completion is None
        assert outcome.error["code"] == "client_disconnected"
        assert stream.closed
        is_disconnected.assert_awaited_once()

    async def test_iterator_is_closed_when_the_stream_raises(self):
        class _Boom(_Stream):
            async def __anext__(self):
                raise RuntimeError("upstream broke")

        stream = _Boom()
        with pytest.raises(RuntimeError):
            await collect_stream_outcome(stream)
        assert stream.closed


class _StallsAfter(_Stream):
    """Yields its chunks, then never yields again: a run stuck on a model call."""

    def __init__(self, *chunks: str | bytes) -> None:
        super().__init__(*chunks)
        self.stall_cancelled = False

    async def __anext__(self) -> str | bytes:
        if self._chunks:
            return self._chunks.pop(0)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.stall_cancelled = True
            raise
        raise AssertionError("unreachable")


class TestRunDeadline:
    """The non-streaming routes' own bound on a run, a backstop behind the caller's deadline."""

    async def test_a_run_that_stalls_ends_at_the_deadline_as_a_504(self) -> None:
        stream = _StallsAfter(_frame("STEP_STARTED", {}))

        outcome = await asyncio.wait_for(collect_stream_outcome(stream, deadline_s=0.05), timeout=5)

        response = outcome.to_response()
        assert response.status_code == 504
        assert _body(response)["code"] == "timeout"
        assert _body(response)["message"] == RUN_DEADLINE_MESSAGE
        assert stream.stall_cancelled
        assert stream.closed

    async def test_a_stream_whose_cleanup_stalls_does_not_hold_the_reply_past_the_deadline(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        release_close = asyncio.Event()

        class _CloseStalls(_StallsAfter):
            async def aclose(self) -> None:
                await release_close.wait()

        monkeypatch.setattr(stream_collector, "DEADLINE_CLOSE_TIMEOUT_S", 0.05)
        stream = _CloseStalls(_frame("STEP_STARTED", {}))

        outcome = await asyncio.wait_for(collect_stream_outcome(stream, deadline_s=0.05), timeout=5)

        assert outcome.error is not None
        assert outcome.error["code"] == "timeout"
        (close,) = stream_collector._PENDING_CLOSES
        release_close.set()
        await asyncio.wait_for(asyncio.wait({close}), timeout=5)
        assert not stream_collector._PENDING_CLOSES

    async def test_a_close_that_fails_after_its_allowance_is_logged_without_its_text_and_retired(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    ) -> None:
        release_close = asyncio.Event()

        class _LateCloseFails(_StallsAfter):
            async def aclose(self) -> None:
                await release_close.wait()
                raise OSError("connection reset by 10.0.0.7")

        monkeypatch.setattr(stream_collector, "DEADLINE_CLOSE_TIMEOUT_S", 0.05)
        stream = _LateCloseFails(_frame("STEP_STARTED", {}))

        with caplog.at_level(logging.WARNING, logger="app.agents.agent_loop.protocol.stream_collector"):
            outcome = await asyncio.wait_for(collect_stream_outcome(stream, deadline_s=0.05), timeout=5)
            assert outcome.error is not None
            assert outcome.error["code"] == "timeout"
            (close,) = stream_collector._PENDING_CLOSES
            release_close.set()
            await asyncio.wait_for(asyncio.wait({close}), timeout=5)

        failed = [r for r in caplog.records if r.getMessage() == "chat.run_close_failed"]
        assert len(failed) == 1
        assert (failed[0].error_type, failed[0].outcome, failed[0].levelno) == ("OSError", "failure", logging.WARNING)
        assert getattr(failed[0], "error_message", None) is None
        assert "10.0.0.7" not in caplog.text
        assert not stream_collector._PENDING_CLOSES

    async def test_a_close_that_keeps_tearing_down_does_not_hold_the_reply(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        release_teardown = asyncio.Event()
        teardown_done = asyncio.Event()

        class _SlowClose(_StallsAfter):
            async def aclose(self) -> None:
                # A teardown that goes on even when cancelled (producer and sandbox cleanup).
                while not release_teardown.is_set():
                    try:
                        await release_teardown.wait()
                    except asyncio.CancelledError:
                        continue
                teardown_done.set()

        monkeypatch.setattr(stream_collector, "DEADLINE_CLOSE_TIMEOUT_S", 0.05)
        stream = _SlowClose(_frame("STEP_STARTED", {}))

        outcome = await asyncio.wait_for(collect_stream_outcome(stream, deadline_s=0.05), timeout=5)

        # The reply came back while the teardown was still going on.
        assert outcome.error is not None
        assert outcome.error["code"] == "timeout"
        assert not teardown_done.is_set()
        (close,) = stream_collector._PENDING_CLOSES
        release_teardown.set()
        await asyncio.wait_for(asyncio.wait({close}), timeout=5)
        assert teardown_done.is_set()
        assert not stream_collector._PENDING_CLOSES

    async def test_an_async_generator_stream_is_closed_after_the_deadline(self) -> None:
        closed = asyncio.Event()

        async def _generator() -> AsyncIterator[str]:
            try:
                yield _frame("STEP_STARTED", {})
                await asyncio.Event().wait()
            finally:
                closed.set()

        outcome = await asyncio.wait_for(collect_stream_outcome(_generator(), deadline_s=0.05), timeout=5)

        assert outcome.error is not None
        assert outcome.error["code"] == "timeout"
        assert closed.is_set()

    async def test_a_close_that_fails_after_the_deadline_keeps_the_504(self) -> None:
        class _CloseFails(_StallsAfter):
            async def aclose(self) -> None:
                raise OSError("connection reset")

        outcome = await asyncio.wait_for(
            collect_stream_outcome(_CloseFails(_frame("STEP_STARTED", {})), deadline_s=0.05), timeout=5,
        )

        assert outcome.error is not None
        assert outcome.error["code"] == "timeout"

    async def test_a_close_that_fails_after_the_deadline_keeps_the_answer(self) -> None:
        class _CloseFails(_StallsAfter):
            async def aclose(self) -> None:
                raise OSError("connection reset")

        outcome = await asyncio.wait_for(
            collect_stream_outcome(_CloseFails(_run_finished({"answer": "in time"})), deadline_s=0.05), timeout=5,
        )

        assert outcome == StreamOutcome(completion={"answer": "in time"})

    async def test_an_answer_already_sent_is_kept_when_the_deadline_passes(self) -> None:
        stream = _StallsAfter(_run_finished({"answer": "in time"}))

        outcome = await asyncio.wait_for(collect_stream_outcome(stream, deadline_s=0.05), timeout=5)

        assert outcome == StreamOutcome(completion={"answer": "in time"})

    async def test_an_error_already_sent_is_kept_when_the_deadline_passes(self) -> None:
        stream = _StallsAfter(_run_error("Provider quota exceeded", code="rate_limit"))

        outcome = await asyncio.wait_for(collect_stream_outcome(stream, deadline_s=0.05), timeout=5)

        assert outcome.error is not None
        assert outcome.error["code"] == "rate_limit"
        assert outcome.error["message"] == "Provider quota exceeded"

    async def test_the_deadline_is_logged_as_a_deadline(self, caplog: pytest.LogCaptureFixture) -> None:
        stream = _StallsAfter(_frame("STEP_STARTED", {}))

        with caplog.at_level(logging.WARNING, logger="app.agents.agent_loop.protocol.stream_collector"):
            await asyncio.wait_for(collect_stream_outcome(stream, deadline_s=0.05), timeout=5)

        records = [r for r in caplog.records if r.getMessage() == "chat.run_deadline"]
        assert len(records) == 1
        assert (records[0].deadline_s, records[0].answered, records[0].failed) == (0.05, False, False)

    async def test_a_timeout_raised_by_the_stream_itself_is_not_the_deadline(self) -> None:
        class _Raises(_Stream):
            async def __anext__(self) -> str:
                raise TimeoutError("inner")

        with pytest.raises(TimeoutError, match="inner"):
            await collect_stream_outcome(_Raises(), deadline_s=60)

    def test_the_backstop_deadline_stays_under_the_header_timeout_a_fetch_caller_runs_under(self) -> None:
        # undici's default headersTimeout; Node's own, shorter deadline normally ends the call first.
        node_headers_timeout_s = 300
        assert 0 < NON_STREAMING_RUN_DEADLINE_S <= node_headers_timeout_s - 20


class TestErrorResponse:
    @pytest.mark.parametrize(
        ("code", "status"),
        [
            ("llm_initialization_failed", 424),
            ("llm_not_configured", 424),
            ("AI_MODE_PLACEMENT_REFUSED", 424),
            ("toolset_config_missing", 424),
            ("mcp_server_config_missing", 424),
            # A rejected key or missing model is the admin's to fix, not a PipesHub fault.
            ("auth_error", 424),
            ("model_not_found", 424),
            ("rate_limit", 429),
            ("content_filter", 422),
            ("selection_too_large", 422),
            ("selection_not_ready", 422),
            ("request_too_large", 413),
            ("invalid_request", 400),
            ("server_error", 502),
            ("timeout", 504),
            ("something_new", 500),
            (None, 500),
        ],
    )
    async def test_error_code_maps_to_status(self, code, status):
        outcome = await collect_stream_outcome(_Stream(_run_error("user-facing text", code)))

        response = outcome.to_response()

        assert response.status_code == status
        assert _body(response) == {
            "status": "error",
            "code": code or "unknown",
            "message": "user-facing text",
            "searchResults": [],
            "records": [],
        }

    async def test_explicit_status_code_wins(self):
        stream = _Stream(_frame("error", {"error": "Too many requests", "status_code": 429}))

        response = (await collect_stream_outcome(stream)).to_response()

        assert response.status_code == 429
        assert _body(response)["message"] == "Too many requests"

    async def test_out_of_range_status_code_is_ignored(self):
        stream = _Stream(_frame("error", {"message": "odd", "status_code": 200}))

        assert (await collect_stream_outcome(stream)).to_response().status_code == 500



class TestErrorAnswer:
    """A run that ended on an error answer (`respond.py::_emit_error_response`) answers that error's status, with the
    whole answer as the body so Node saves it as the stream path does."""

    @staticmethod
    def _error_answer(code: str) -> dict:
        return {
            "answer": "The words for the reader.",
            "citations": [],
            "confidence": "Low",
            "answerMatchType": "Error",
            "errorCode": code,
            "parts": [{"type": "text", "text": "The words for the reader."}],
            "toolNames": ["web_search"],
        }

    @pytest.mark.parametrize(
        ("code", "status"),
        [
            ("rate_limit", 429),
            ("quota_exceeded", 429),
            ("budget_exceeded", 429),
            ("budget_exhausted", 429),
            ("budget_insufficient", 429),
            ("needs_reconciliation", 409),
            ("model_access_denied", 403),
            ("auth_error", 424),
            ("request_too_large", 413),
            ("content_filter", 422),
            ("invalid_request", 400),
            ("server_error", 502),
            ("timeout", 504),
            ("unknown", 500),
        ],
    )
    async def test_answers_its_status_with_the_whole_answer(self, code: str, status: int) -> None:
        completion = self._error_answer(code)

        response = (await collect_stream_outcome(_Stream(_run_finished(completion)))).to_response()

        assert response.status_code == status
        assert _body(response) == {**completion, "code": code, "message": "The words for the reader."}

    async def test_keeps_the_events_it_was_asked_for(self) -> None:
        stream = _Stream(
            _frame("CUSTOM", {"type": "CUSTOM", "runId": "r1", "name": "agent_mention", "value": {"ref": "p2"}}),
            _run_finished(self._error_answer("rate_limit")),
        )

        response = (await collect_stream_outcome(stream, keep_events=frozenset({"agent_mention"}))).to_response()

        assert response.status_code == 429
        assert _body(response)["events"] == [{"name": "agent_mention", "value": {"ref": "p2"}}]

    @pytest.mark.parametrize(
        "completion",
        [
            {"answer": "42", "citations": [], "answerMatchType": "Derived From Blocks"},
            {"answer": "partial", "status": "stopped", "answerMatchType": "Fallback Response"},
            {"answer": "no code", "answerMatchType": "Error"},
            {"answer": "a code but no error answer", "errorCode": "rate_limit"},
        ],
    )
    async def test_anything_else_stays_a_200(self, completion: dict) -> None:
        response = (await collect_stream_outcome(_Stream(_run_finished(completion)))).to_response()

        assert response.status_code == 200
        assert _body(response) == completion

    def test_every_error_answer_code_but_unknown_has_its_own_status(self) -> None:
        """An error answer's code the reader can act on is never the generic 500: `unknown` alone is ours."""
        unmapped = sorted(code for code in _USER_MESSAGES if code != "unknown" and code not in _ERROR_CODE_STATUS)

        assert unmapped == []


class TestKeptEvents:
    """`keep_events`: the root run's custom events a non-streaming route returns with the answer."""

    def _custom(self, name: str, value: dict, **extra) -> str:
        return _frame("CUSTOM", {"type": "CUSTOM", "runId": "r1", "name": name, "value": value, **extra})

    async def test_named_root_events_go_back_with_the_answer_in_order(self) -> None:
        stream = _Stream(
            self._custom("agent_mention", {"type": "participant", "ref": "participant_2"}),
            self._custom("agent_draft", {"draft": "secret"}),
            self._custom("agent_mention", {"type": "participant", "ref": "participant_9"}, parentRunId="r0"),
            _frame("agent_mention", {"type": "participant", "ref": "participant_3"}),
            self._custom("agent_mention", {"type": "participant", "ref": "participant_4"}),
            _run_finished({"answer": "@Bea, over to you."}),
        )

        outcome = await collect_stream_outcome(stream, keep_events=frozenset({"agent_mention"}))

        assert _body(outcome.to_response()) == {
            "answer": "@Bea, over to you.",
            "events": [
                {"name": "agent_mention", "value": {"type": "participant", "ref": "participant_2"}},
                {"name": "agent_mention", "value": {"type": "participant", "ref": "participant_3"}},
                {"name": "agent_mention", "value": {"type": "participant", "ref": "participant_4"}},
            ],
        }

    async def test_without_keep_events_the_answer_is_unchanged(self) -> None:
        stream = _Stream(
            self._custom("agent_mention", {"type": "participant", "ref": "participant_2"}),
            _run_finished({"answer": "42"}),
        )

        assert _body((await collect_stream_outcome(stream)).to_response()) == {"answer": "42"}

    async def test_a_failed_run_returns_its_error_without_the_events(self) -> None:
        stream = _Stream(
            self._custom("agent_mention", {"type": "participant", "ref": "participant_2"}),
            _run_error("boom", "server_error"),
        )

        response = (await collect_stream_outcome(stream, keep_events=frozenset({"agent_mention"}))).to_response()

        assert response.status_code == 502
        assert "events" not in _body(response)
