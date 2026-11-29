"""A chat turn through the model-call interceptor seam, on the real pipeline (`tests/support/chat_turn_rig.py`).

Proves the seam end to end: a record/replay of a whole turn needs no model, the run-end callback sees the finished
turn, and which bytes of the first model request vary between two identical requests (the byte-stability measurement).
"""

from __future__ import annotations

import difflib
import time
from typing import Any

import pytest

from app.agent_loop_lib.core.responses import ModelResponse
from app.agents.agent_loop.model_call_interceptor import (
    RecordReplayInterceptor,
    RunFacts,
    canonical_json,
    using_model_call_interceptor,
)
from tests.support.chat_turn_rig import EchoChatModel, bound_as_auth, run_turn  # noqa: F401  (fixture)

DOCS = {"vr1": "The refund window is thirty days."}
BODY: dict[str, Any] = {
    "query": "What is the refund window?", "chatMode": "internal_search",
    "timezone": "Asia/Kolkata", "currentTime": "2026-11-29T10:15:33+05:30",
}


@pytest.fixture(autouse=True)
def _no_sandbox(monkeypatch: pytest.MonkeyPatch, bound_as_auth: None) -> None:  # noqa: ARG001
    monkeypatch.delenv("SANDBOX_MODE", raising=False)


class _Tap:
    """Records every call and how the run ended; answers nothing."""

    def __init__(self) -> None:
        self.calls: list = []
        self.ended: list[RunFacts] = []

    async def intercept(self, call):  # noqa: ANN001, ANN201
        self.calls.append(call)

    async def observe(self, call, response) -> None:  # noqa: ANN001
        return None

    async def on_run_end(self, facts: RunFacts) -> None:
        self.ended.append(facts)


async def _first_call(body: dict[str, Any]) -> str:
    tap = _Tap()
    with using_model_call_interceptor(tap):
        await run_turn(EchoChatModel(), DOCS, body)
    return canonical_json(next(c for c in tap.calls if c.kind == "stream"))


def _changed_lines(a: str, b: str) -> list[str]:
    split = lambda s: s.replace("\\n", "\n").split("\n")  # noqa: E731
    return [d for d in difflib.unified_diff(split(a), split(b), lineterm="", n=0) if d[:1] in "+-" and d[:3] not in ("+++", "---")]


# which bytes of the first request vary between two identical requests
class TestFirstRequestBytes:
    async def test_two_identical_first_turns_render_identical_bytes(self) -> None:
        a = await _first_call({**BODY, "conversationId": "c1", "runId": "11111111-1111-4111-8111-111111111111"})
        b = await _first_call({**BODY, "conversationId": "c2", "runId": "22222222-2222-4222-8222-222222222222"})
        assert a == b

    async def test_the_client_clock_to_the_second_is_the_one_volatile_field(self) -> None:
        a = await _first_call(BODY)
        b = await _first_call({**BODY, "currentTime": "2026-11-29T10:15:34+05:30"})
        assert a != b
        changed = _changed_lines(a, b)
        # The line sits in both the system text and its blocks: one old and one new line each.
        assert changed
        assert all("Current time" in line for line in changed)

    async def test_with_only_a_zone_the_server_clock_is_rendered_to_the_second(self) -> None:
        body = {k: v for k, v in BODY.items() if k != "currentTime"}
        a = await _first_call(body)
        time.sleep(1.1)
        b = await _first_call(body)
        assert a != b
        assert all("Current time" in line for line in _changed_lines(a, b))

    async def test_a_request_with_no_time_fields_is_stable(self) -> None:
        body = {k: v for k, v in BODY.items() if k not in ("currentTime", "timezone")}
        assert await _first_call(body) == await _first_call(body)


class TestTurnThroughTheSeam:
    async def test_run_end_sees_the_finished_turn(self) -> None:
        tap = _Tap()
        with using_model_call_interceptor(tap):
            events = await run_turn(EchoChatModel(), DOCS, BODY)
        [facts] = tap.ended
        assert facts.success and not facts.cancelled and not facts.needs_input and not facts.awaiting_approval
        assert facts.tool_calls == ()
        assert facts.answer.startswith("[echo]")
        assert events.answer.startswith("[echo]")
        assert len([c for c in tap.calls if c.kind == "stream"]) == 1

    async def test_a_recorded_turn_replays_with_no_model(self, tmp_path) -> None:  # noqa: ANN001
        path = tmp_path / "turn.json"
        model = EchoChatModel(tag="recorded")
        with using_model_call_interceptor(RecordReplayInterceptor(path, mode="record")):
            recorded = await run_turn(model, DOCS, BODY)
        assert len(model.calls) == 1

        never = EchoChatModel(tag="must-not-run")
        replay = RecordReplayInterceptor(path, mode="replay")
        with using_model_call_interceptor(replay):
            replayed = await run_turn(never, DOCS, BODY)
        assert never.calls == []
        assert replayed.answer == recorded.answer
        assert "recorded" in replayed.answer
        assert replay.ended and replay.ended[0].success
        # The run-end facts carry the answer the person was shown, not the model's raw output.
        assert replay.ended[0].answer == replayed.answer

    async def test_a_replay_that_drifted_from_its_recording_fails_the_turn_and_asks_no_model(self, tmp_path) -> None:  # noqa: ANN001
        path = tmp_path / "turn.json"
        with using_model_call_interceptor(RecordReplayInterceptor(path, mode="record")):
            await run_turn(EchoChatModel(), DOCS, BODY)
        never = EchoChatModel(tag="must-not-run")
        replay = RecordReplayInterceptor(path, mode="replay")
        with using_model_call_interceptor(replay):
            drifted = await run_turn(never, DOCS, {**BODY, "query": "A question the recording never saw?"})
        assert never.calls == []
        assert "[echo]" not in str(drifted.events.get("RUN_FINISHED")), "no answer came from a model"
        assert not replay.ended or not replay.ended[0].success

    async def test_a_replayed_call_is_a_usage_row_with_no_tokens(self, tmp_path, caplog) -> None:  # noqa: ANN001
        path = tmp_path / "turn.json"
        with using_model_call_interceptor(RecordReplayInterceptor(path, mode="record")):
            await run_turn(EchoChatModel(), DOCS, BODY)
        caplog.clear()
        with using_model_call_interceptor(RecordReplayInterceptor(path, mode="replay")):
            await run_turn(EchoChatModel(), DOCS, BODY)
        [end] = [r for r in caplog.records if r.getMessage() == "agent_turn.end"]
        fields = " ".join(f"{k}={v}" for k, v in vars(end).items())
        assert "llm_calls=0" in fields and "tokens_in=0" in fields, "a replayed call is a row, not a provider call"

    async def test_replay_reports_no_model_usage(self, tmp_path, caplog) -> None:  # noqa: ANN001
        path = tmp_path / "turn.json"
        with using_model_call_interceptor(RecordReplayInterceptor(path, mode="record")):
            await run_turn(EchoChatModel(), DOCS, BODY)
        caplog.clear()
        with using_model_call_interceptor(RecordReplayInterceptor(path, mode="replay")):
            await run_turn(EchoChatModel(), DOCS, BODY)
        assert not [r for r in caplog.records if r.getMessage() == "llm_call.end"]

    async def test_without_an_interceptor_the_turn_is_as_before(self) -> None:
        plain = (await run_turn(EchoChatModel(), DOCS, BODY)).answer
        tap = _Tap()
        with using_model_call_interceptor(tap):
            tapped = (await run_turn(EchoChatModel(), DOCS, BODY)).answer
        assert plain == tapped
