"""An older release that starts puts its strict ``users`` schema back over a person whose door is open. On a real ArangoDB:
the door still closes, after which the person can be renamed and deactivated; and no door is opened before the schema is ours.

  docker run -d --rm --name arango-ensure-it -p 18529:8529 -e ARANGO_ROOT_PASSWORD=ensure-it-pass arangodb:3.12
"""

from __future__ import annotations

import copy
import logging
import os
import uuid
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from app.config.constants.arangodb import CollectionNames
from app.schema.arango.documents import user_schema
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.common.push_door import PUSH_DOOR_FIELDS
from tests.support import it_backends

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.integration

USERS = CollectionNames.USERS.value


@pytest.fixture
async def arango() -> AsyncIterator[ArangoHTTPProvider]:
    url = it_backends.endpoint("ARANGO_IT_URL")
    config = AsyncMock()
    config.get_config = AsyncMock(return_value={
        "url": url, "username": "root", "password": os.environ.get("ARANGO_IT_PASSWORD", "ensure-it-pass"),
        "db": os.environ.get("ARANGO_IT_DB", "push_door_it"),
    })
    provider = ArangoHTTPProvider(logging.getLogger("push-door-schema-it"), config)
    if not await provider.connect():
        it_backends.unavailable("ARANGO_IT_URL", f"ArangoDB not reachable at {url}")
    assert await provider.ensure_schema()
    yield provider
    await provider.disconnect()


def _earlier_release_schema() -> dict:
    """``user_schema`` as a release without the door has it: no door fields and no generation."""
    schema = copy.deepcopy(user_schema)
    for field in PUSH_DOOR_FIELDS:
        schema["rule"]["properties"].pop(field, None)
    del schema["rule"]["$comment"]
    return schema


async def _write(provider: ArangoHTTPProvider, key: str, change: dict) -> bool:
    try:
        await provider.http_client.execute_aql(
            "UPDATE @key WITH @change IN @@users OPTIONS {keepNull: false}",
            {"key": key, "change": change, "@users": USERS})
    except Exception:
        return False
    return True


async def test_a_door_opened_before_a_rollback_still_closes(arango: ArangoHTTPProvider) -> None:
    key = uuid.uuid4().hex
    assert await arango.can_open_push_doors()
    await arango.http_client.execute_aql("INSERT @person INTO @@users", {"@users": USERS, "person": {
        "_key": key, "email": f"{key}@example.com", "userId": key, "orgId": "org-it", "isActive": True,
        "pushOpenFor": key, "pushCheck": "", "pushOwnerAccount": key, "pushOwnerLife": "1:a"}})
    try:
        assert await arango.http_client.update_collection_schema(USERS, _earlier_release_schema())
        assert not await _write(arango, key, {"firstName": "renamed"}), "the control: the old schema refuses the person"
        assert not await _write(arango, key, {"pushOpenFor": None, "pushCheck": None}), "a close that leaves a field behind"

        assert await _write(arango, key, dict.fromkeys(PUSH_DOOR_FIELDS))
        assert await _write(arango, key, {"firstName": "renamed"})
        assert await _write(arango, key, {"isActive": False})

        # The next opening first puts our schema back.
        assert await arango.can_open_push_doors()
        assert await _write(arango, key, {"pushOpenFor": key})
    finally:
        await arango.http_client.update_collection_schema(USERS, user_schema)
        await arango.http_client.execute_aql("REMOVE @key IN @@users", {"key": key, "@users": USERS})
