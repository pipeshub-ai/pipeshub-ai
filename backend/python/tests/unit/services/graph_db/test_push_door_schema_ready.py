"""Nobody is opened on ArangoDB unless the live ``users`` schema takes the door fields."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider


@pytest.mark.parametrize(("applied", "wide", "answer"), [(True, True, True), (False, True, True), (False, False, False)],
                         ids=["put-back-now", "already-ours", "still-the-older-one"])
async def test_a_door_is_opened_only_under_our_users_schema(applied: bool, wide: bool, answer: bool) -> None:
    provider = ArangoHTTPProvider(logging.getLogger("t"), MagicMock())
    guard = SimpleNamespace(ensure_wide=AsyncMock(return_value=applied), is_wide=AsyncMock(return_value=wide))
    provider.http_client = SimpleNamespace(user_guard=guard)
    assert await provider.can_open_push_doors() is answer


async def test_a_provider_that_is_not_connected_opens_nobody() -> None:
    assert await ArangoHTTPProvider(logging.getLogger("t"), MagicMock()).can_open_push_doors() is False
