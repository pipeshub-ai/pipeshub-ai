"""``create_connector_and_await_sync`` returns once the first sync has ended, not when its records are there.

The records land before the run ends, and PipesHub refuses a resync asked for meanwhile (409).
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from helper import connector_lifecycle, graph_provider_utils

pytestmark = pytest.mark.unit


class _Client:
    def __init__(self, statuses: list[str]) -> None:
        self.statuses = statuses

    def create_connector(self, **_: Any) -> SimpleNamespace:
        return SimpleNamespace(connector_id="c1")

    def toggle_sync(self, connector_id: str, enable: bool) -> None: ...

    def get_connector(self, connector_id: str) -> dict[str, str]:
        return {"status": self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]}


class _Graph:
    async def count_records(self, connector_id: str) -> int:
        return 3


async def _start(client: _Client, monkeypatch: pytest.MonkeyPatch, **kwargs: Any) -> dict[str, Any]:
    async def no_wait(_: float) -> None: ...

    monkeypatch.setattr(graph_provider_utils.asyncio, "sleep", no_wait)
    return await connector_lifecycle.create_connector_and_await_sync(
        client, _Graph(), {}, connector_type="Nextcloud", connector_name="n", connector_config={}, expected_records=3,
        **kwargs,
    )


async def test_it_waits_for_the_sync_to_end_after_the_records_are_there(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _Client(["SYNCING", "SYNCING", "IDLE"])
    assert await _start(client, monkeypatch) == {"connector_id": "c1", "full_sync_count": 3}
    assert client.statuses == ["IDLE"]


async def test_a_sync_that_never_ends_fails_the_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(TimeoutError, match="the end of the full sync"):
        await _start(_Client(["SYNCING"]), monkeypatch, timeout=0.05)
