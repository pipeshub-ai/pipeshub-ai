"""A store that refuses an older build's write because a newer writer holds the edge (ArangoDB error 1200) has told that build it is
no longer the owner: it stops as a lost lease instead of raising the store's error."""
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.modules.code_graph import edge_builder as eb
from app.modules.code_graph.edge_build_trigger import LeaseLostError


class _Conflict(Exception):
    pass


def _provider() -> MagicMock:
    provider = MagicMock()
    provider.is_write_conflict = lambda exc: isinstance(exc, _Conflict)
    provider.batch_upsert_node_relations = AsyncMock()
    provider.delete_edges_by_source_keys = AsyncMock()
    return provider


async def _held() -> None:
    return None


async def _lost() -> None:
    raise LeaseLostError("lost")


@pytest.mark.asyncio
async def test_a_refused_keep_newer_write_is_a_lost_lease_when_the_lease_is_gone() -> None:
    provider = _provider()
    provider.batch_upsert_node_relations.side_effect = _Conflict("1200")
    with pytest.raises(LeaseLostError):
        await eb._write_edges_as_owner(provider, [{"_from": "a", "_to": "b"}], _lost)


@pytest.mark.asyncio
async def test_a_refused_final_pass_delete_is_a_lost_lease_when_the_lease_is_gone() -> None:
    provider = _provider()
    provider.delete_edges_by_source_keys.side_effect = _Conflict("1200")
    with pytest.raises(LeaseLostError):
        await eb._delete_previous_edges(provider, "org", "rg", ["blocks/b1"], "build", 6, fence=_lost)


@pytest.mark.asyncio
async def test_a_conflict_for_an_owner_that_still_holds_its_lease_is_the_stores_own_error() -> None:
    """A lock timeout against an indexer's write is a failure to record and retry, not a lost lease."""
    provider = _provider()
    provider.batch_upsert_node_relations.side_effect = _Conflict("lock timeout")
    provider.delete_edges_by_source_keys.side_effect = _Conflict("lock timeout")
    with pytest.raises(_Conflict):
        await eb._write_edges_as_owner(provider, [{}], _held)
    with pytest.raises(_Conflict):
        await eb._delete_previous_edges(provider, "org", "rg", ["blocks/b1"], "build", 6, fence=_held)


@pytest.mark.asyncio
async def test_other_store_errors_are_not_mistaken_for_a_lost_lease() -> None:
    provider = _provider()
    provider.batch_upsert_node_relations.side_effect = RuntimeError("down")
    provider.delete_edges_by_source_keys.side_effect = RuntimeError("down")
    with pytest.raises(RuntimeError):
        await eb._write_edges_as_owner(provider, [{}])
    with pytest.raises(RuntimeError):
        await eb._delete_previous_edges(provider, "org", "rg", ["blocks/b1"], "build", 6)
