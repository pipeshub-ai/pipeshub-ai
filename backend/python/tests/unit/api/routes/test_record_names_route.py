"""Names on the per-viewer record access route.

A name is given only for an asked id the viewer's own check found readable in this call, as that check named it. A
field a client adds to ask for other names changes nothing. No name reaches a log line.
"""

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.api.routes.chatbot import check_viewer_record_access
from tests.support.log_capture import assert_not_logged

VIEWER = {"orgId": "org-1", "userId": "viewer"}
SECRET = "Merger memo (restricted)"


def _request(body: dict) -> MagicMock:
    request = MagicMock()
    request.json = AsyncMock(return_value=body)
    return request


async def _call(body: dict, readable: dict[str, str]) -> dict:
    graph = AsyncMock()
    graph.get_nodes_by_field_in = AsyncMock(return_value=[])
    graph.get_org_apps = AsyncMock(return_value=[])
    with patch("app.api.routes.chatbot.readable_for_reader", AsyncMock(return_value=readable)):
        return await check_viewer_record_access(_request(body), graph, VIEWER)


@pytest.mark.asyncio
async def test_only_readable_asked_ids_are_named() -> None:
    out = await _call({"recordIds": ["a", "b"]}, {"a": "Plan A", "c": "Plan C"})
    # "b" is not readable; "c" was readable but not asked.
    assert out["accessible"] == ["a"]
    assert out["names"] == {"a": "Plan A"}


@pytest.mark.asyncio
async def test_asking_for_other_names_changes_nothing() -> None:
    out = await _call({"recordIds": ["a"], "nameIds": ["a", "x"]}, {"a": "Plan A", "x": SECRET})
    assert out["names"] == {"a": "Plan A"}


ROUTE_LOGGER = "app.api.routes.chatbot"


@pytest.mark.asyncio
async def test_no_name_reaches_a_log_line(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG):
        # Control: a line from the route's logger reaches this capture, so a silenced logger cannot pass.
        logging.getLogger(ROUTE_LOGGER).debug("record_access.control", extra={"record_id": "a"})
        out = await _call({"recordIds": ["a", "gone"]}, {"a": SECRET})
    assert out["names"] == {"a": SECRET}
    assert [r for r in caplog.records if r.name == ROUTE_LOGGER and r.getMessage() == "record_access.control"]
    assert_not_logged(caplog.records, SECRET)
