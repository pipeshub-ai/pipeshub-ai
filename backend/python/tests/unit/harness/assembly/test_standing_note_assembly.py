"""MEM-V2 V1.5: a run its admission gave memories gets the standing note's resolver, on its kernel (``notes``) and its
turn shaper; a run given none, or one that may only write memories, gets none."""

from __future__ import annotations

import dataclasses
from typing import TYPE_CHECKING, Any

import pytest

from app.harness.assembly.assembler import PipesHubRuntimeAssembler
from harness_core.contracts import validate_contract
from harness_core.contracts.generated.run_spec import RunSpec
from harness_core.memories import MemoryNoteResolver, RecalledMemory
from harness_core.memories.memory import InMemoryMemorySource
from harness_core.testing import ModelScript, Reply, ScriptedModel, Turn
from harness_core.testing.durable import ScriptedModelPort

from . import world as w

if TYPE_CHECKING:
    from collections.abc import Iterator

PREF = RecalledMemory("mem_pref", "user", "preference", "Prefers answers in German.", {"complete": True, "sources": []})


@pytest.fixture(autouse=True)
def _deployment(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("PIPESHUB_ENABLE_LAZY_TOOLS", "false")
    monkeypatch.setenv("PIPESHUB_ENABLE_FINAL_ANSWER", "false")
    with w.deployment():
        yield


async def _runtime(memory: dict[str, Any] | None) -> Any:  # noqa: ANN401 - the assembled runtime
    raw = w.pinned_spec(tool_ids=[]).model_dump(by_alias=True, exclude_none=True)
    if memory is not None:
        raw["extensions"]["x.pipeshub"]["memory"] = memory
    port = ScriptedModelPort(ScriptedModel(ModelScript(id="t", turns=[Turn(reply=Reply(text="ok"))])))
    assembler = PipesHubRuntimeAssembler(w.Services(), model_factory=w.model_factory(port))
    claim = w.claim(validate_contract(RunSpec, raw), query="what should I wear?")
    return await assembler.build(dataclasses.replace(claim, memories=InMemoryMemorySource([PREF])))


async def test_a_run_given_memories_has_the_resolver_on_its_kernel() -> None:
    runtime = await _runtime({"recalled": ["mem_pref"], "writeScopes": []})
    assert isinstance(runtime.notes, MemoryNoteResolver)


@pytest.mark.parametrize("memory", [None, {"recalled": [], "writeScopes": ["user"]}], ids=["no pin", "write only"])
async def test_a_run_given_no_memories_has_none(memory: dict[str, Any] | None) -> None:
    runtime = await _runtime(memory)
    assert runtime.notes is None
