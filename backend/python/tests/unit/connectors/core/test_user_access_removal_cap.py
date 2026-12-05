"""Removal markers of a per-user connection are capped at the newest ``REMOVAL_MARKERS_KEEP`` per user."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.connectors.core.base import user_access
from app.connectors.core.base.user_access import (
    REMOVAL_MARKERS_KEEP,
    _removed_at,
    list_connections,
    mark_removed,
    prune_removals,
    removal_path,
)
from tests.support.config_double import bridge_cas_class


@bridge_cas_class  # the code writes with update_config; the fake keeps what it saved
class _Store:
    """The four calls ``user_access`` makes, over a dict, listing keys under an org scope as some stores do."""

    def __init__(self, scope: str = "org-1") -> None:
        self.data: dict[str, Any] = {}
        self.scope = scope
        self.fail_list = False

    async def set_config(self, key: str, value: Any, **_: Any) -> bool:  # noqa: ANN401
        self.data[key] = value
        return True

    async def get_config(self, key: str, **_: Any) -> Any:  # noqa: ANN401
        return self.data.get(key.removeprefix(f"{self.scope}"))

    async def delete_config(self, key: str) -> bool:
        return self.data.pop(key.removeprefix(f"{self.scope}"), None) is not None

    async def list_keys_in_directory(self, prefix: str) -> list[str]:
        if self.fail_list:
            raise ConnectionError("store down")
        return [f"{self.scope}{k}" for k in self.data if k.startswith(prefix)]


def _markers(store: _Store, user: str) -> list[int]:
    prefix = f"/services/connectors/c1/removed/{user}/"
    return sorted(int(k[len(prefix):]) for k in store.data if k.startswith(prefix))


async def _seed(store: _Store, user: str, n: int) -> None:
    for i in range(n):
        store.data[removal_path("c1", user, 1000 + i)] = {"removedAt": 1000 + i}


@pytest.mark.asyncio
async def test_mark_removed_keeps_the_newest_twenty() -> None:
    store = _Store()
    await _seed(store, "u1", 25)
    await mark_removed(store, "c1", "u1", 5000)  # type: ignore[arg-type]
    kept = _markers(store, "u1")
    assert len(kept) == REMOVAL_MARKERS_KEEP
    assert kept[-1] == 5000
    assert kept[0] == 1000 + 25 - (REMOVAL_MARKERS_KEEP - 1)
    assert await _removed_at(store, "c1", "u1") == 5000  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_other_users_markers_are_untouched() -> None:
    store = _Store()
    await _seed(store, "u1", 25)
    await _seed(store, "u2", 25)
    await mark_removed(store, "c1", "u1", 5000)  # type: ignore[arg-type]
    assert len(_markers(store, "u2")) == 25


@pytest.mark.asyncio
async def test_a_failed_prune_does_not_fail_the_removal() -> None:
    store = _Store()
    await _seed(store, "u1", 25)

    async def broken(*_: Any, **__: Any) -> int:  # noqa: ANN401
        raise ConnectionError("store down")

    original = user_access.prune_removals
    user_access.prune_removals = broken  # type: ignore[assignment]
    try:
        await mark_removed(store, "c1", "u1", 5000)  # type: ignore[arg-type]
    finally:
        user_access.prune_removals = original
    assert removal_path("c1", "u1", 5000) in store.data
    assert len(_markers(store, "u1")) == 26


@pytest.mark.asyncio
async def test_prune_is_idempotent_and_under_cap_is_a_no_op() -> None:
    store = _Store()
    await _seed(store, "u1", 5)
    assert await prune_removals(store, "c1", "u1") == 0  # type: ignore[arg-type]
    await _seed(store, "u1", 30)
    assert await prune_removals(store, "c1", "u1") == 10  # type: ignore[arg-type]
    assert await prune_removals(store, "c1", "u1") == 0  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_listing_prunes_an_over_cap_set_in_the_background() -> None:
    store = _Store()
    await _seed(store, "u1", 24)
    assert await list_connections(store, "c1") == []  # type: ignore[arg-type]
    await asyncio.gather(*list(user_access._pruning))
    assert len(_markers(store, "u1")) == REMOVAL_MARKERS_KEEP
    assert _markers(store, "u1")[-1] == 1023
