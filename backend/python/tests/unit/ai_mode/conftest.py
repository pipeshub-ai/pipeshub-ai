"""Fixtures for every AI-mode test."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator

PROXY_VARIABLES = tuple(
    name for scheme in ("HTTP", "HTTPS", "ALL", "NO") for name in (f"{scheme}_PROXY", f"{scheme.lower()}_proxy")
)


def _clear_shared_clients() -> None:
    from langchain_openai.chat_models import _client_utils

    _client_utils._cached_async_httpx_client.cache_clear()
    _client_utils._cached_sync_httpx_client.cache_clear()


@pytest.fixture(autouse=True)
def _no_inherited_proxy(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A proxy in the caller's shell gives every client built here a proxy mount, and httpx sends through a mount
    ahead of the transport a test swaps in, so the Private-mode guard refuses the proxy before the fake server sees
    the request. Tests about proxies set their own. LangChain shares one client per base URL across tests, so a client
    built under another proxy setting is dropped on both sides of each test."""
    for name in PROXY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    _clear_shared_clients()
    yield
    _clear_shared_clients()
