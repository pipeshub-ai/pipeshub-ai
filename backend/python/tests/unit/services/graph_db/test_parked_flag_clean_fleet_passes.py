"""Once the fleet is clean again after an older member was seen, the parked-flag backfill runs one full pass per walk, not one per page.

A row held by a writer fails its own batch, so the pass is incomplete and ``_older_member_seen`` stays set. Every call then used to see "clean after
older" and reset the backfill, so each page of a walk (``restart=False`` too) ran a full pass over every connector.
"""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock

import pytest

from app.services.graph_db.neo4j import neo4j_provider as m

pytestmark = pytest.mark.asyncio


class _Fleet:
    def __init__(self, generation: int) -> None:
        self.generation = generation

    async def oldest_schema_generation(self) -> int:
        return self.generation

    async def settle(self) -> None:
        return None


def _provider(fleet: _Fleet) -> tuple[m.Neo4jProvider, list[str | None]]:
    provider = m.Neo4jProvider.__new__(m.Neo4jProvider)
    m.Neo4jProvider.__init__(provider, logging.getLogger("t"), None)
    provider.fleet_verdict = fleet
    provider._reason_index_gone = AsyncMock(return_value=True)          # the reason's index is retired: only the flag read is left
    calls: list[str | None] = []

    async def backfill(batch: int = 5000, write_batch: int = 500, connector: str | None = None) -> bool:
        calls.append(connector)
        if connector is None:
            provider._backfill_failed = {"c0"}                           # one row on c0 is held by a writer: its batch fails
        return False                                                     # an incomplete pass (and c0's own retry fails too)

    provider._backfill_parked_flag = backfill                            # type: ignore[method-assign]
    return provider, calls


async def test_a_held_row_after_an_older_member_costs_one_full_pass_per_walk_not_one_per_page() -> None:
    fleet = _Fleet(m.SCHEMA_GENERATION - 1)
    provider, calls = _provider(fleet)
    await provider._parked_flag_in_use(restart=True, connector="c1")      # an older member is seen
    fleet.generation = m.SCHEMA_GENERATION                                # the fleet is clean again
    calls.clear()
    await provider._parked_flag_in_use(restart=True, connector="c1")
    for _ in range(5):
        await provider._parked_flag_in_use(restart=False, connector="c1")
    assert calls.count(None) == 1, f"{calls.count(None)} full passes over one 6-page walk"
    # A later walk of c0, whose write failed, retries c0's own rows at its start, not another full pass.
    await provider._parked_flag_in_use(restart=True, connector="c0")
    assert calls.count(None) == 1 and calls.count("c0") == 1
