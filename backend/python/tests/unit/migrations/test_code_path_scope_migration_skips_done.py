"""An org the code path scope backfill already marked is not asked for on its own again on the next start."""

from __future__ import annotations

import logging
from typing import Any

from app.migrations import code_path_scope_migration as migration


class FakeGraph:
    """Orgs, sync points and the two backfill queries, counting the scans."""

    def __init__(self, orgs: list[str], done: set[str], pending: dict[str, int]) -> None:
        self.orgs = orgs
        self.points = {migration.marker_key(o): {"orgId": o, "done": True} for o in done}
        self.pending = dict(pending)
        self.scanned: list[str] = []

    async def get_all_orgs(self, **kwargs: Any) -> list[dict]:  # noqa: ANN401
        return [] if kwargs.get("is_external") else [{"_key": o, "id": o} for o in self.orgs]

    async def get_sync_point(self, key: str, collection: str, *, raise_on_error: bool = False) -> dict | None:
        return self.points.get(key)

    async def upsert_sync_point(self, key: str, data: dict, collection: str) -> None:
        self.points[key] = data

    async def backfill_code_path_scope(self, batch: int, *, org_id: str | None = None, cursor: Any = None) -> int:  # noqa: ANN401
        """The store-wide walk (no org) fills every pending org in one page and is done at the next call; a call for one org reads only that org."""
        self.scanned.append(org_id or "*")
        if cursor is not None:
            if cursor.exhausted:
                return 0
            cursor.exhausted = True
        orgs = [org_id] if org_id else list(self.pending)
        updated = sum(self.pending.get(o, 0) for o in orgs)
        for o in orgs:
            self.pending[o] = 0
        return updated

    async def code_path_scope_pending(self, *, org_id: str | None = None) -> bool:
        return any(n > 0 for o, n in self.pending.items() if org_id in (None, o))


async def test_a_marked_org_is_skipped_and_an_unmarked_one_is_filled_and_marked() -> None:
    graph = FakeGraph(orgs=["done", "todo"], done={"done"}, pending={"todo": 7})

    total = await migration.run_code_path_scope_backfill(graph, logging.getLogger("test"))  # type: ignore[arg-type]

    assert total == 7
    assert "done" not in graph.scanned, "a marked org is never asked for on its own"
    assert "*" in graph.scanned, "the unmarked one is filled by the store-wide walk"
    assert await migration.scope_ready(graph, "todo")  # type: ignore[arg-type]


async def test_a_start_after_every_org_is_marked_scans_nothing() -> None:
    graph = FakeGraph(orgs=["a", "b", "c"], done={"a", "b", "c"}, pending={})
    assert await migration.run_code_path_scope_backfill(graph, logging.getLogger("test")) == 0  # type: ignore[arg-type]
    assert graph.scanned == []
