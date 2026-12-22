"""The two sync-point writes that move the event position to v2 commit apart. A stop between them must never leave a
v1 position beside a v2 record, or an older build would resume from v1 without the walk or the pending marks."""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import MagicMock

import pytest

from app.connectors.sources.box.state import V1_KEY, V2_KEY, Anchor, OwedWalk, WalkState


class StopsAtV2Write:
    """Sync points that stop the process at the v2 write, as a crash would."""

    def __init__(self) -> None:
        self.docs: dict[str, dict[str, Any]] = {V1_KEY: {"cursor": "old", "cursor_updated_at": 1}}

    async def update_sync_point(self, key: str, data: dict[str, Any]) -> None:
        if key == V2_KEY:
            raise SystemExit("stopped")
        self.docs.setdefault(key, {}).update(data)

    async def delete_sync_point(self, key: str) -> None:
        self.docs.pop(key, None)


def _state(points: StopsAtV2Write) -> WalkState:
    return WalkState(logging.getLogger("test.box.state"), points, MagicMock(), "box-1")


async def test_a_stop_while_pending_marks_are_saved_leaves_no_v1_position() -> None:
    points = StopsAtV2Write()

    with pytest.raises(SystemExit):
        await _state(points).save_position(Anchor("new", 2), held_attempts=0, marks_pending=True)

    assert V1_KEY not in points.docs


async def test_a_stop_while_a_walk_is_owed_leaves_no_v1_position() -> None:
    points = StopsAtV2Write()

    with pytest.raises(SystemExit):
        await _state(points).owe(OwedWalk({"gap"}))

    assert V1_KEY not in points.docs
