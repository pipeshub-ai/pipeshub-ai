"""The Box pickers through the connectors service's filter options route (``get_filter_field_options``).

The real route, with the Box connector's real registry metadata, calls the real connector, whose Box SDK talks to
``FakeBoxApi``. Only the registry's instance lookup and the beta check are stubbed.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from box_behaviour_fakes import (
    CONNECTOR_ID,
    FakeBoxApi,
    FakeBoxRecordsDb,
    FakeCheckpointStore,
    ready_connector,
)
from fastapi import HTTPException

from app.config.constants.arangodb import Connectors
from app.connectors.api import router as routes
from app.connectors.sources.box.connector import BoxConnector
from app.models.entities import AppUser

pytestmark = pytest.mark.asyncio


def _request() -> MagicMock:
    request = MagicMock()
    request.state.user = {"userId": "u1", "orgId": "org-1", "role": "admin"}
    request.headers = {}
    request.app.container.logger.return_value = MagicMock()
    registry = AsyncMock()
    registry.get_connector_instance = AsyncMock(return_value={
        "_key": CONNECTOR_ID, "type": "Box", "scope": "team", "createdBy": "u1", "authType": "OAUTH_ADMIN_CONSENT",
        "isActive": True, "isConfigured": True, "isAuthenticated": True, "name": "Box",
    })
    registry.get_connector_metadata = AsyncMock(return_value=BoxConnector._connector_metadata)
    request.app.state.connector_registry = registry
    return request


async def _route(
    connector: Any, filter_key: str, search: str | None, page: int = 1, limit: int = 20,  # noqa: ANN401
    ids: list[str] | None = None,
) -> Any:  # noqa: ANN401
    with patch.object(routes, "check_beta_connector_access", AsyncMock()), \
         patch.object(routes, "_get_connector_from_container", return_value=connector):
        try:
            return 200, await routes.get_filter_field_options(
                CONNECTOR_ID, filter_key, _request(), page=page, limit=limit, search=search, cursor=None,
                context_group_path=None, exclude_context_group_path=None, ids=ids, graph_provider=AsyncMock(),
            ), {}
        except HTTPException as exc:
            return exc.status_code, exc.detail, dict(exc.headers or {})


@pytest.fixture
def world(box_api: FakeBoxApi, db: FakeBoxRecordsDb) -> FakeBoxApi:
    box_api.add_user("7", "ann@acme.test", "Ann Lee")
    box_api.add_folder("101", "Finance", owner="7")
    box_api.add_folder("102", "2026", owner="7", parent="101")
    db.app_users["ann@acme.test"] = AppUser(
        app_name=Connectors.BOX, connector_id=CONNECTOR_ID, source_user_id="7", email="ann@acme.test", full_name="Ann Lee",
    )
    return box_api


async def test_the_owner_picker_answers_through_the_route(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    connector = await ready_connector(db, checkpoints)

    status, body, _ = await _route(connector, "owner_ids", "ann")

    assert status == 200
    assert body == {"success": True, "options": [{"id": "7", "label": "Ann Lee (ann@acme.test)"}], "page": 1,
                    "limit": 20, "hasMore": False}


async def test_the_folder_picker_answers_through_the_route(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    connector = await ready_connector(db, checkpoints)

    by_path = await _route(connector, "folder_ids", "ann@acme.test:/Finance/2026")
    by_name = await _route(connector, "folder_ids", "finance")

    assert by_path[:2] == (200, {"success": True, "options": [{"id": "102", "label": "Finance / 2026 — ann@acme.test"}],
                                 "page": 1, "limit": 20, "hasMore": False})
    assert by_name[0] == 200 and by_name[1]["options"] == [{"id": "101", "label": "Finance — ann@acme.test"}]


async def test_box_throttling_the_search_is_answered_as_a_429_not_as_no_folders(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    connector = await ready_connector(db, checkpoints)
    world.fail("GET", "/2.0/search", 429, times=50, headers={"Retry-After": "7"})

    status, detail, headers = await _route(connector, "folder_ids", "finance")

    assert status == 429, (status, detail)
    assert headers.get("Retry-After")


async def test_box_failing_the_search_is_answered_as_box_unreachable(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    connector = await ready_connector(db, checkpoints)
    world.fail("GET", "/2.0/search", 503, times=50)

    status, detail, _ = await _route(connector, "folder_ids", "finance")

    assert status == 502 and "Could not reach" in str(detail), (status, detail)


# ---- labels of saved values (``ids``) ---------------------------------------------------------------------------------


async def test_saved_folders_get_their_current_labels_and_the_gone_ones_are_named(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    world.add_folder("301", "Shared", owner="svc-1")
    world.add_folder("401", "Old", owner="svc-1")
    world.trash("401")
    connector = await ready_connector(db, checkpoints)
    world.items["301"]["name"] = "Shared (renamed)"

    status, body, _ = await _route(
        connector, "folder_ids", None, ids=["301", "https://app.box.com/folder/301", "401", "999", "301"],
    )

    assert status == 200
    assert body["options"] == [
        {"id": "301", "label": "Shared (renamed) — svc-1@box.test"},
        {"id": "https://app.box.com/folder/301", "label": "Shared (renamed) — svc-1@box.test"},
    ]
    assert body["missing"] == ["401", "999"] and body["hasMore"] is False


async def test_saved_owners_typed_as_ids_or_logins_get_labels_with_no_box_call(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    connector = await ready_connector(db, checkpoints)
    before = len(world.requests)

    status, body, _ = await _route(connector, "owner_ids", None, ids=["7", "ANN@acme.test", "gone@acme.test"])

    assert status == 200
    assert body["options"] == [
        {"id": "7", "label": "Ann Lee (ann@acme.test)"}, {"id": "ANN@acme.test", "label": "Ann Lee (ann@acme.test)"},
    ]
    assert body["missing"] == ["gone@acme.test"]
    assert len(world.requests) == before


async def test_a_lookup_of_too_many_values_is_refused(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    connector = await ready_connector(db, checkpoints)

    status, detail, _ = await _route(connector, "owner_ids", None, ids=[str(n) for n in range(1, 102)])

    assert (status, detail) == (400, "Look up at most 100 values at once.")


async def test_a_connector_that_cannot_look_values_up_answers_no_missing_list() -> None:
    connector = MagicMock(display_name="Box")
    connector.get_filter_option_labels = AsyncMock(return_value=None)

    status, body, _ = await _route(connector, "owner_ids", None, ids=["7"])

    assert status == 200 and body["options"] == [] and "missing" not in body
