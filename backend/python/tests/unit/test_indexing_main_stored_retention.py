"""Stored-record retention in the recovery pass: a pause says which of its reasons caused it."""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app import indexing_main as m
from app.utils.logger import log_record_fields
from tests.support.log_capture import logged_line
from tests.support.stored_retention_fakes import FakeBlob, FakeGraph
from tests.unit.test_indexing_main import _make_container

if TYPE_CHECKING:
    from collections.abc import Iterator

LOG = logging.getLogger("stored-retention-tick")
PAUSED = (
    "Stored-record retention paused: an indexing member does not follow the stored-write protocol, "
    "or the membership check is not available"
)


@pytest.fixture(autouse=True)
def _cursors() -> Iterator[None]:
    m._stored_retention_cursor = m._stored_stray_cursor = None
    yield
    m._stored_retention_cursor = m._stored_stray_cursor = None


async def _paused_fields(caplog: pytest.LogCaptureFixture, list_keys: AsyncMock, entry: dict[str, Any] | None = None) -> dict[str, object]:
    """The fields of the pause line of one tick over one mapping, with the membership directory answering as given."""
    container, graph, blob = _make_container(), FakeGraph(), FakeBlob()
    container.blob_storage = MagicMock(return_value=blob)
    config = container.config_service()
    config.list_keys_in_directory = list_keys
    config.get_config = AsyncMock(return_value=entry)
    graph.add("v1")

    with caplog.at_level(logging.WARNING, logger=LOG.name):
        purged = await m._sweep_stored_records(
            app_container=container, graph_provider=graph, logger=LOG, lease_held=lambda: True,  # type: ignore[arg-type]
        )

    assert purged == 0 and blob.purged == []
    line = logged_line(caplog.records, logging.WARNING, PAUSED)
    assert line.getMessage() == PAUSED
    return log_record_fields(line)


async def test_a_pause_for_an_older_member_names_it(caplog: pytest.LogCaptureFixture) -> None:
    entry = {
        "checkedAt": int(time.time() * 1000), "untagged": ["records-old", "pipeline-old"],
        "groupsChecked": ["g"], "groupsExpected": ["g"],
    }

    fields = await _paused_fields(caplog, AsyncMock(return_value=["holder"]), entry)

    assert fields["reason"] == "untagged" and fields["untagged"] == "pipeline-old, records-old"


@pytest.mark.parametrize(
    "list_keys", [AsyncMock(return_value=[]), AsyncMock(side_effect=ConnectionError("store down"))], ids=["no_entry", "unreadable"],
)
async def test_a_pause_without_a_usable_result_says_stale(caplog: pytest.LogCaptureFixture, list_keys: AsyncMock) -> None:
    fields = await _paused_fields(caplog, list_keys)

    assert fields["reason"] == "stale" and fields["untagged"] is None
