"""Every HTTP client a read-only connector builds, found as it is built, and a write sent through each.

The static check (``tests/unit/connectors/test_source_read_only_calls.py``) reads the code; this census does not
depend on how the code is written. While it is on, every ``httpx`` client, ``requests`` session, ``aiohttp`` session
and raw ``http.client`` connection that comes into being is recorded, however it was reached: an import alias, a client factory (kiota's, Graph's), a second SDK client, a
fresh network client handed to a view. ``assert_every_client_refuses_writes`` then sends writes through each one's
own transport or adapters, with the real network replaced by a tripwire, and requires every write to be refused.
"""

from __future__ import annotations

import http.client
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import aiohttp
import httpx
import pytest
import requests
from requests.adapters import HTTPAdapter

from app.sources.client.http.read_only import SourceWriteRefused

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

WRITES = (
    ("DELETE", "https://graph.microsoft.com/v1.0/drives/d/items/i"),
    ("POST", "https://contoso.sharepoint.com/_api/web/lists"),
    ("DELETE", "https://api.box.com/2.0/files/1"),
    ("PUT", "http://api.box.com/2.0/files/1"),
)


class ReachedTheNetwork(AssertionError):
    """A write got past every guard to the last hop."""


@dataclass
class ClientCensus:
    httpx_clients: list[httpx.AsyncClient | httpx.Client] = field(default_factory=list)
    sessions: list[requests.Session] = field(default_factory=list)
    # Neither has a read-only guard: in a census whose network is faked, any one of them is a way out.
    aiohttp_sessions: list[Any] = field(default_factory=list)
    connections: list[http.client.HTTPConnection] = field(default_factory=list)

    def watch(self, monkeypatch: pytest.MonkeyPatch) -> ClientCensus:
        for cls, kept in ((httpx.AsyncClient, self.httpx_clients), (httpx.Client, self.httpx_clients),
                          (requests.Session, self.sessions), (aiohttp.ClientSession, self.aiohttp_sessions),
                          (http.client.HTTPConnection, self.connections)):
            monkeypatch.setattr(cls, "__init__", _recording(cls.__init__, kept))
        return self


def _recording(init: Any, kept: list[Any]) -> Any:  # noqa: ANN401
    def __init__(self: Any, *args: object, **kwargs: object) -> None:  # noqa: ANN401
        init(self, *args, **kwargs)
        kept.append(self)
    return __init__


async def assert_every_client_refuses_writes(
    census: ClientCensus, monkeypatch: pytest.MonkeyPatch, writes: Iterable[tuple[str, str]] = WRITES,
    sign_in: Callable[[object], bool] = lambda _client: False,
) -> int:
    """Send each write through every client the census saw; each must be refused before the last hop. Returns how
    many clients were checked. ``sign_in`` names the clients that only fetch the app's own token from the identity
    provider (not the source), which a test passes by what it built them from."""
    def tripwire(*_args: object, **_kwargs: object) -> None:
        raise ReachedTheNetwork("a write reached the network")

    async def async_tripwire(*_args: object, **_kwargs: object) -> None:
        raise ReachedTheNetwork("a write reached the network")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", async_tripwire)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", tripwire)
    monkeypatch.setattr(HTTPAdapter, "send", tripwire)
    writes = list(writes)
    assert census.aiohttp_sessions == [], "an aiohttp session has no read-only guard"
    assert census.connections == [], "a raw HTTP connection was opened past every fake and guard"
    for client in [c for c in census.httpx_clients if not sign_in(c)]:
        for method, url in writes:
            request = httpx.Request(method, url)
            # The transport it would pick for this URL (its pool, a mount, a proxy); a closed client still shows it.
            transport = client._transport_for_url(request.url)
            with pytest.raises(SourceWriteRefused):
                if isinstance(client, httpx.AsyncClient):
                    await transport.handle_async_request(request)  # type: ignore[union-attr]
                else:
                    transport.handle_request(request)  # type: ignore[union-attr]
    for session in [s for s in census.sessions if not sign_in(s)]:
        for method, url in writes:
            with pytest.raises(SourceWriteRefused):
                session.request(method, url)
    return sum(not sign_in(c) for c in [*census.httpx_clients, *census.sessions])
