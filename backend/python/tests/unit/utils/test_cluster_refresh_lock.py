"""The shared refresh lock: taken with a TTL, released only by its holder, and a failed release changes nothing."""
from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.utils.cluster_refresh_lock import (
    CLUSTER_LOCK_TTL_SECONDS,
    RefreshLockTimeoutError,
    cluster_refresh_lock,
)

KEY = "/services/connectors/c1/refresh-lock"


class _Store:
    def __init__(self) -> None:
        self.data: dict[str, Any] = {}
        self.ttls: list[int | None] = []

    async def get_config(self, key: str, default: Any = None, **_: Any) -> Any:  # noqa: ANN401
        return self.data.get(key, default)

    async def create_config_if_absent(self, key: str, value: Any, *, ttl_seconds: int | None = None) -> bool:  # noqa: ANN401
        if key in self.data:
            return False
        self.data[key] = value
        self.ttls.append(ttl_seconds)
        return True

    async def delete_config(self, key: str) -> bool:
        return self.data.pop(key, None) is not None


async def test_held_for_the_block_with_a_ttl_then_released() -> None:
    store = _Store()
    async with cluster_refresh_lock(store, KEY):  # type: ignore[arg-type]
        assert KEY in store.data
    assert store.ttls == [CLUSTER_LOCK_TTL_SECONDS]
    assert KEY not in store.data


async def test_a_held_lock_times_out_as_lock_contention() -> None:
    store = _Store()
    store.data[KEY] = {"owner": "another-process"}
    with pytest.raises(RefreshLockTimeoutError) as raised:
        async with cluster_refresh_lock(store, KEY, wait_seconds=0, poll_seconds=0):  # type: ignore[arg-type]
            pytest.fail("entered a lock another process holds")
    assert raised.value.refresh_reason == "lock_contention"
    assert store.data[KEY] == {"owner": "another-process"}


async def test_a_lock_that_changed_hands_is_left_to_its_new_holder() -> None:
    store = _Store()
    async with cluster_refresh_lock(store, KEY):  # type: ignore[arg-type]
        store.data[KEY] = {"owner": "successor"}
    assert store.data[KEY] == {"owner": "successor"}


async def test_a_failed_release_does_not_replace_the_blocks_own_error() -> None:
    store = _Store()
    store.get_config = AsyncMock(side_effect=ConnectionError("store down"))  # type: ignore[method-assign]
    with pytest.raises(ValueError, match="the refresh's own failure"):
        async with cluster_refresh_lock(store, KEY):  # type: ignore[arg-type]
            raise ValueError("the refresh's own failure")
