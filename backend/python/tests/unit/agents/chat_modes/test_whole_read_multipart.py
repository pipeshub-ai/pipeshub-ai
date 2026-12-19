"""A server read of a whole document whose fetch came back as text and image parts (a multimodal model) is placed
in the first call, not dropped for the fetch hint: the fetch already counted the record as read."""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.agent_loop_lib.core.messages import ImagePart, ImageSource, TextPart
from app.agents.agent_loop.private_turn import WHOLE_READ_TARGET_STATE_KEY
from app.agents.chat_modes.setup import (
    RETRIEVED_IMAGES_NOTE,
    WHOLE_DOCUMENT_HINT,
    WHOLE_READ_NOTE,
    read_whole_target,
)


def _context() -> SimpleNamespace:
    return SimpleNamespace(tool_state={WHOLE_READ_TARGET_STATE_KEY: "rec-a"}, attachment_image_blocks=[])


def _goal() -> SimpleNamespace:
    return SimpleNamespace(attachment_text="", constraints=[])


async def _read(data: object) -> tuple[SimpleNamespace, SimpleNamespace]:
    context, goal = _context(), _goal()
    output = SimpleNamespace(success=True, data=data)
    with patch("app.agents.actions.knowledge_graph.ops.fetch.execute_fetch_record",
               AsyncMock(return_value=(output, None))), \
         patch("app.agents.agent_loop.private_turn.shrink_history_for_read", AsyncMock(return_value=False)):
        await read_whole_target(context, goal, log=logging.getLogger("test"))
    return context, goal


@pytest.mark.asyncio
async def test_a_multipart_read_is_placed_with_its_images() -> None:
    image = ImagePart(source=ImageSource(type="base64", media_type="image/png", data="iVBORw0KGgo="))
    context, goal = await _read([TextPart(text="Section 1\nThe whole document."), image])
    assert goal.attachment_text.startswith(WHOLE_READ_NOTE) and "The whole document." in goal.attachment_text
    assert WHOLE_DOCUMENT_HINT not in goal.attachment_text
    assert context.attachment_image_blocks == [{"image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}}]
    assert RETRIEVED_IMAGES_NOTE in goal.constraints


@pytest.mark.asyncio
async def test_a_text_read_is_placed_as_before() -> None:
    context, goal = await _read("Section 1\nThe whole document.")
    assert "The whole document." in goal.attachment_text and context.attachment_image_blocks == []
    assert goal.constraints == []


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["content_being_prepared", "index_not_ready"])
async def test_a_record_not_ready_to_read_leaves_the_hint_not_a_read(status: str) -> None:
    """Its typed answer names the record, not its text: placed as a read, the model would think the file was read."""
    _, goal = await _read(json.dumps({"status": status, "records": [{"recordId": "rec-a"}], "message": "m"}))
    assert goal.attachment_text == WHOLE_DOCUMENT_HINT and WHOLE_READ_NOTE not in goal.attachment_text
