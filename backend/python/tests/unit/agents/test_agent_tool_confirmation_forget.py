"""Dropping an agent's tool confirmation: a mark the store kept is never reported as dropped."""

from __future__ import annotations

from typing import Any

import pytest

from app.agents import agent_tool_confirmation
from app.config.configuration_service import ConfigKeyNotDeletedError


class _Store:
    def __init__(self, *, delete_works: bool) -> None:
        self.values: dict[str, Any] = {}
        self.delete_works = delete_works

    async def delete_config(self, key: str) -> bool:
        if not self.delete_works:
            return False  # the store failed and kept the key
        return self.values.pop(key, None) is not None

    async def get_config(self, key: str, **_: Any) -> Any:  # noqa: ANN401
        return self.values.get(key)


_PATH = agent_tool_confirmation.confirmation_path("org-1", "agent-1")


async def test_a_mark_the_store_kept_raises() -> None:
    store = _Store(delete_works=False)
    store.values[_PATH] = {"confirmedBy": "u", "confirmedAt": 1}
    with pytest.raises(ConfigKeyNotDeletedError):
        await agent_tool_confirmation.forget(store, "org-1", "agent-1")  # type: ignore[arg-type]


async def test_a_deleted_mark_is_gone() -> None:
    store = _Store(delete_works=True)
    store.values[_PATH] = {"confirmedBy": "u", "confirmedAt": 1}
    await agent_tool_confirmation.forget(store, "org-1", "agent-1")  # type: ignore[arg-type]
    assert _PATH not in store.values


async def test_an_absent_mark_counts_as_dropped() -> None:
    await agent_tool_confirmation.forget(_Store(delete_works=False), "org-1", "agent-1")  # type: ignore[arg-type]
