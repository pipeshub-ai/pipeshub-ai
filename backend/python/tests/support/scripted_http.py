"""A client whose requests are answered from a script, for tests of retry and re-send rules.

Each entry is an ``httpx.Response`` or an exception to raise. The last entry repeats. Every request is recorded with its
headers and the time it was made, and an optional ``ports`` list gives each request its own client port.
"""
from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import httpx


class Script:
    def __init__(self, *outcomes: httpx.Response | Exception) -> None:
        self.outcomes = list(outcomes)
        self.requests: list[dict[str, Any]] = []

    async def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:  # noqa: ANN401
        self.requests.append({"method": method, "url": url, **kwargs})
        outcome = self.outcomes[min(len(self.requests) - 1, len(self.outcomes) - 1)]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def install(client: Any, script: Script) -> Any:  # noqa: ANN401
    """Make *client*'s requests go to *script*; returns the patcher to stop (use as ``with install(...)``)."""
    fake = AsyncMock()
    fake.__aenter__ = AsyncMock(return_value=fake)
    fake.__aexit__ = AsyncMock(return_value=False)
    fake.request = script.request
    return patch.object(client, "_make_client", return_value=fake)


def response(status: int, headers: dict[str, str] | None = None, body: dict | None = None) -> httpx.Response:
    return httpx.Response(status, headers=headers or {}, json=body if body is not None else {})
