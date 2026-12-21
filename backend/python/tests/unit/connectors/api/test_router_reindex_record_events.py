"""A person's reindex of one file asks that its indexing outcome be reported (``recordEvents``); a reindex through the
connector (a folder, or a file of a connector that walks it) does not."""
from __future__ import annotations

import pytest

from tests.unit.connectors.api.test_router_user_force_reindex import _published


@pytest.mark.parametrize("body", [{"depth": 0}, {"depth": 0, "force": True}, None])
async def test_a_reindex_of_one_file_asks_for_its_outcome(body: dict | None) -> None:
    assert (await _published(body, "record-events"))["recordEvents"] is True


async def test_a_reindex_through_the_connector_does_not() -> None:
    assert "recordEvents" not in await _published({"depth": 1}, "sync-events")
