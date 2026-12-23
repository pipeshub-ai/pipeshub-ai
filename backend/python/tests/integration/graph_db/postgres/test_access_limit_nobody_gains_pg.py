"""Limiting a connector to its creator gives nobody anything, on PostgreSQL (``tests/permissions/test_access_limit_nobody_gains.py``)."""
from __future__ import annotations

import pytest

from tests.permissions.test_access_limit_nobody_gains import (
    CHUNK,
    KINDS,
    gain_findings,
    pairs,
)

from .test_conformance import PgLayer

pytestmark = [pytest.mark.integration, pytest.mark.timeout(3600)]


@pytest.mark.parametrize("all_grants", [False, True], ids=["per_node", "all_grants"])
@pytest.mark.parametrize("kind", KINDS)
async def test_the_limit_gives_nobody_anything(pg_provider, pg_db, kind: str, all_grants: bool) -> None:
    layer = PgLayer(pg_provider, pg_db, all_grants=all_grants)
    todo = pairs(kind)
    found: list[str] = []
    kept = 0
    try:
        for start in range(0, len(todo), CHUNK):
            chunk = todo[start:start + CHUNK]
            worlds = [w for base, limited, _ in chunk for w in (base, limited)]
            await layer.preload(worlds)
            bad, read = await gain_findings(kind, layer.admitted, chunk, start)
            found, kept = found + bad, kept + read
            await layer.release(worlds)
    finally:
        await layer.release(list(layer._prefix))
    assert kept, "no creator read anything: nothing was checked"
    assert not found, "\n".join(found[:40])
