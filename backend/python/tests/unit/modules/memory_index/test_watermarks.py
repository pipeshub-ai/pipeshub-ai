"""Projection watermarks: compare-and-set, never backwards, full-pass time kept, failures raised (review of #8114)."""
from __future__ import annotations

import pytest

from app.config.configuration_service import ConfigKeyNotDeletedError
from app.core.org_context import for_org
from app.modules.memory_index.items import PartitionKey
from app.modules.memory_index.watermarks import ProjectionWatermarks, Watermark
from tests.support.in_memory_config import InMemoryConfigService
from tests.support.in_memory_vector_db import InMemoryVectorDBService
from tests.support.memory_index_contract import PERSON, World

P = PartitionKey("person", "u1")


class _RacingConfig(InMemoryConfigService):
    """Another writer lands a higher watermark between this writer's read and its compare-and-set, once."""

    def __init__(self) -> None:
        super().__init__()
        self.raced = False

    async def compare_and_set_config(self, key, expected, new) -> bool:
        if not self.raced and "/p/" in key:
            self.raced = True
            self.values[key] = {"epoch": "e", "seq": 12, "at": 5, "gen": 0, "full": 5}
        return await super().compare_and_set_config(key, expected, new)


async def test_an_overlapping_lower_write_never_moves_the_watermark_back() -> None:
    marks = ProjectionWatermarks(_RacingConfig())
    await marks.advance("memory", "o1", P, Watermark("e", 11, 10), full=False)
    stored = await marks.get("memory", "o1", P)
    assert stored is not None and stored.seq == 12 and stored.full_at_ms == 5


async def test_an_incremental_pass_keeps_the_last_full_pass_time() -> None:
    marks = ProjectionWatermarks(InMemoryConfigService())
    await marks.advance("memory", "o1", P, Watermark("e", 3, 100), full=True)
    await marks.advance("memory", "o1", P, Watermark("e", 4, 200), full=False)
    stored = await marks.get("memory", "o1", P)
    assert stored is not None and (stored.seq, stored.at_ms, stored.full_at_ms) == (4, 200, 100)


class _KeepsKeys(InMemoryConfigService):
    async def delete_config(self, key: str) -> bool:
        return False


async def test_a_watermark_the_store_did_not_delete_raises() -> None:
    config = _KeepsKeys()
    marks = ProjectionWatermarks(config)
    await marks.advance("memory", "o1", P, Watermark("e", 3, 100), full=True)
    with pytest.raises(ConfigKeyNotDeletedError):
        await marks.forget("memory", "o1", P)


async def test_a_partition_delete_whose_watermark_cannot_go_keeps_its_points() -> None:
    w = World(InMemoryVectorDBService(), "in-memory")
    w.authority.put(w.org, w.item(PERSON, 1))
    await w.run(w.projector().catch_up(w.org, PERSON))

    async def kept(key: str) -> bool:
        return False

    w.config.delete_config = kept  # type: ignore[method-assign]
    with for_org(w.org, job="t"), pytest.raises(ConfigKeyNotDeletedError):
        await w.index.delete_partition(w.org, PERSON)
    assert await w.held(PERSON) == {"item-1": "v1"}   # a retry still finds the partition through its points


async def test_orgs_are_every_org_a_watermark_or_generation_is_held_for() -> None:
    marks = ProjectionWatermarks(InMemoryConfigService())
    await marks.advance("memory", "o1", P, Watermark("e", 3, 100), full=True)
    await marks.begin_reset("memory", "o2")
    assert await marks.orgs() == {"o1", "o2"}


async def test_a_failed_point_delete_keeps_the_org_listed_after_its_watermark_went() -> None:
    """The org's last partition: its watermark is forgotten first, then the store fails the delete. With no registry rows
    left, only the deleting marker keeps the org in the round's listing, until a later delete succeeds."""
    w = World(InMemoryVectorDBService(), "in-memory")
    w.authority.put(w.org, w.item(PERSON, 1))
    await w.run(w.projector().catch_up(w.org, PERSON))
    real = w.service.delete_points

    async def down(*a: object, **kw: object) -> None:
        raise ConnectionError("store down")

    w.service.delete_points = down  # type: ignore[method-assign]
    with for_org(w.org, job="t"), pytest.raises(ConnectionError):
        await w.index.delete_partition(w.org, PERSON)
    assert await w.watermarks.get(w.index.collection, w.org, PERSON) is None
    assert w.org in await w.watermarks.orgs()
    w.service.delete_points = real  # type: ignore[method-assign]
    with for_org(w.org, job="t"):
        await w.index.delete_partition(w.org, PERSON)
    assert await w.held(PERSON) == {} and w.org not in await w.watermarks.orgs()
