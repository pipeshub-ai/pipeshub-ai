"""A tool result's non-ASCII text reaches the model as raw text, not as ``\\u`` escapes, however the tool returned it."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from harness_core.kernel.durable import ToolExecution

from .support import World, reply, scripted

if TYPE_CHECKING:
    from collections.abc import Mapping

    from pydantic import JsonValue

    from harness_core.kernel.durable import ToolContext

TEXT = "ranked sample — other records may match; café; 日本語"


@pytest.mark.parametrize("shape", ["text", "mapping", "list"])
async def test_non_ascii_tool_result_reaches_the_model_unchanged(shape: str) -> None:
    world = World()

    async def say(args: Mapping[str, JsonValue], ctx: ToolContext) -> ToolExecution:
        content: JsonValue = {"text": TEXT} if shape == "mapping" else [TEXT] if shape == "list" else TEXT
        return ToolExecution(status="ok", content=content)

    world.tools.add("say", say, tags=[("category", "read")])
    world.admit()
    model, port = scripted(reply("", ("say", {})), reply("done"))
    _ = await world.run(world.kernel(port))
    seen = [m for call in model.requests for m in call.messages if m.role == "tool"]
    assert seen, "the model was never given the tool result"
    assert TEXT in seen[-1].text, ascii(seen[-1].text)
