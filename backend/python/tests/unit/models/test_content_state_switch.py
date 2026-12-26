"""The release order of ``CONTENT_STATE_WRITE``: a state written while no store moves a record's change marker is never
seen by the record index, so the switch turns on only with ``ATTR_REV_WRITE`` or after it."""

from __future__ import annotations

from app.models import content_state
from app.services.graph_db import attr_rev


def test_content_states_are_written_only_once_the_change_marker_moves() -> None:
    assert not content_state.CONTENT_STATE_WRITE or attr_rev.ATTR_REV_WRITE
