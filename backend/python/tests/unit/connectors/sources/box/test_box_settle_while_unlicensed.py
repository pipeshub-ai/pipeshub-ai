"""A "Shared with Me" unlink owed by a share or group taken away is kept while the connector is unlicensed: the
processor skips it, and the full sync that lifts the limit does not unlink, so only a licensed run may settle it."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.sources.box.connector import BoxConnector


def _connector(*, unlicensed: bool) -> BoxConnector:
    connector = object.__new__(BoxConnector)
    connector.logger = MagicMock()
    connector.connector_id = "box-1"
    processor = MagicMock()
    processor.skips_permission_writes = AsyncMock(return_value=unlicensed)
    processor.link_shared_records = AsyncMock(return_value=0)
    processor.unlink_shared_records_except = AsyncMock(return_value=1)
    connector.data_entities_processor = processor
    return connector


def _walk() -> MagicMock:
    walk = MagicMock()
    walk.roots_listed = {"u-1": ["item-1"]}
    walk.current_owner.return_value = "u-2"
    return walk


@pytest.mark.asyncio
async def test_an_owed_unlink_stays_owed_while_unlicensed() -> None:
    connector = _connector(unlicensed=True)
    user = MagicMock(source_user_id="u-1", email="bob@acme.test")
    assert await connector._settle_shared_with_me(user, _walk(), unlink=True) is False
    connector.data_entities_processor.unlink_shared_records_except.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_join_settles_while_unlicensed_and_an_unlink_once_licensed() -> None:
    user = MagicMock(source_user_id="u-1", email="bob@acme.test")
    assert await _connector(unlicensed=True)._settle_shared_with_me(user, _walk(), unlink=False) is True
    licensed = _connector(unlicensed=False)
    assert await licensed._settle_shared_with_me(user, _walk(), unlink=True) is True
    licensed.data_entities_processor.unlink_shared_records_except.assert_awaited_once()
