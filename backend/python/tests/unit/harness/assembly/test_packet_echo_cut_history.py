"""The memory packet's echo test against the product's history rendering: a long imported question the history window
cuts to its kept head (``history_messages``, through ``LegacyHistory``) holds the passages inside that head, and not one
past the cut, which stays memory."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from app.agents.agent_loop.history_window import REDUCED_QUESTION_CHARS
from app.harness.assembly.assembler import PipesHubRuntimeAssembler
from app.harness.assembly.history import LegacyHistory
from harness_core.contracts import canonical_json
from harness_core.memories.packet import Held, PacketCandidate, Passage
from harness_core.testing import ModelScript, Reply, ScriptedModel, Turn
from harness_core.testing.durable import ScriptedModelPort

from . import world as w

if TYPE_CHECKING:
    from collections.abc import Iterator

HEAD = "The offsite budget is 40k and the venue is the lakeside hall."
TAIL = "Catering is booked with Rosa's for the second evening."
# Far past the history's share of any model window: the exchange is replayed reduced, its question cut.
QUESTION = HEAD + " " + "Details follow here. " * 60_000 + TAIL


@pytest.fixture(autouse=True)
def _deployment(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("PIPESHUB_ENABLE_LAZY_TOOLS", "false")
    monkeypatch.setenv("PIPESHUB_ENABLE_FINAL_ANSWER", "false")
    with w.deployment():
        yield


async def _history() -> LegacyHistory:
    spec = w.pinned_spec(tool_ids=[f"jira@{w.JIRA}/search_issues"], kb=["kb-1"])
    port = ScriptedModelPort(ScriptedModel(ModelScript(id="p", turns=[Turn(reply=Reply(text="ok"))])))
    claim = w.claim(spec, query="and the catering?", chat_mode="quick", current_time="2026-10-01T12:00:00Z")
    runtime: Any = await PipesHubRuntimeAssembler(w.Services(agent=w.agent_doc()), model_factory=w.model_factory(port)).build(claim)
    assert isinstance(runtime.history, LegacyHistory)
    return runtime.history


def _passage(start: int, text: str) -> Passage:
    return Passage(PacketCandidate("a" * 64, start, start + len(text)), text, "user", 0, "typed")


async def test_a_cut_question_holds_its_kept_head_and_not_its_cut_tail() -> None:
    history = await _history()
    turns = [{"role": "user_query", "content": QUESTION}, {"role": "bot_response", "content": "Noted."}]
    messages = await history.messages(canonical_json(turns))
    held = Held.of(messages)
    assert held.user and all(len(text) < REDUCED_QUESTION_CHARS + 100 for text in held.user), "the question was cut"
    assert held.holds(_passage(0, HEAD)), "the head is replayed word for word"
    assert not held.holds(_passage(QUESTION.index(TAIL), TAIL)), "past the cut, the passage is memory"
