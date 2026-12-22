"""A tool result's non-ASCII text reaches the model as raw text, not as ``\\u`` escapes, however the tool returned it."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from harness_core.contracts.canonical_json import canonical_json
from harness_core.kernel.core.tool_content import content_to_json, tool_message_content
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


@pytest.mark.parametrize("content", [{"text": f"{TEXT} \ud800 end"}, [TEXT, "\udfff"]])
def test_a_lone_surrogate_keeps_its_escape_so_the_tool_message_still_journals(content: JsonValue) -> None:
    """A lone surrogate cannot be encoded as UTF-8 or canonical JSON, so only it keeps its ``\\u`` escape."""
    shown = tool_message_content(content)
    assert isinstance(shown, str)
    canonical_json(shown)
    shown.encode("utf-8")
    assert "café" in shown and ("\\ud800" in shown or "\\udfff" in shown), ascii(shown)


def test_content_to_json_round_trips_and_encodes() -> None:
    for content in ({"text": f"{TEXT} \ud800 \udfff"}, [TEXT, "\udbff"], {"k\ud801": TEXT}):
        dumped = content_to_json(content)
        dumped.encode("utf-8")
        assert json.loads(dumped) == content
        assert "café" in dumped
