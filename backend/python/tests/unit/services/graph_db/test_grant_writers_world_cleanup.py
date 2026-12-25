"""The grant-writer worlds the real-store tests seed are removed when seeding them fails part way, so none is left in the shared database."""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from tests.integration.graph_db import grant_writers_support as gw


def _provider() -> MagicMock:
    p = MagicMock()
    for name in ("batch_upsert_nodes", "batch_create_edges", "delete_edges_to", "delete_nodes"):
        setattr(p, name, AsyncMock())
    p.http_client.execute_aql = AsyncMock(side_effect=RuntimeError("store down"))
    return p


def _removed(p: MagicMock) -> set[str]:
    return {key for call in p.delete_nodes.await_args_list for key in call.args[0]}


async def test_a_world_whose_app_document_removal_fails_is_removed() -> None:
    p = _provider()
    with pytest.raises(RuntimeError, match="store down"):
        await gw.seed(p, 2, 1, app_document=False)
    seeded = {d["_key"] for call in p.batch_upsert_nodes.await_args_list for d in call.args[0]}
    assert seeded and seeded <= _removed(p)


async def test_a_world_whose_seeding_fails_is_removed() -> None:
    p = _provider()
    p.batch_create_edges.side_effect = RuntimeError("store down")
    with pytest.raises(RuntimeError, match="store down"):
        await gw.seed(p, 2, 1)
    seeded = {d["_key"] for call in p.batch_upsert_nodes.await_args_list for d in call.args[0]}
    assert seeded and seeded <= _removed(p)


@pytest.mark.parametrize("failure", [RuntimeError("first failure"), asyncio.CancelledError("first failure")])
async def test_the_seedings_own_failure_is_raised_when_the_clean_up_fails_too(failure: BaseException) -> None:
    p = _provider()
    p.batch_upsert_nodes.side_effect = failure
    p.delete_edges_to.side_effect = RuntimeError("clean-up failure")
    with pytest.raises(type(failure), match="first failure"):
        await gw.seed(p, 2, 1)
    p.delete_edges_to.assert_awaited()


async def test_a_seeded_world_keeps_its_app_document_by_default() -> None:
    p = _provider()
    w = await gw.seed(p, 2, 1)
    p.http_client.execute_aql.assert_not_awaited()
    p.delete_nodes.assert_not_awaited()
    assert w.conn
