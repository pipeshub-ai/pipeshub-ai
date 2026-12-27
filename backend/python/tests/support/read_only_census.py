"""Every HTTP client a read-only connector builds, found as it is built, and a write sent through each.

The static check (``tests/unit/connectors/test_source_read_only_calls.py``) reads the code; this census does not
depend on how the code is written. While it is on, every ``httpx`` client, ``requests`` session, ``aiohttp`` session
and raw ``http.client`` connection that comes into being is recorded, however it was reached: an import alias, a client factory (kiota's, Graph's), a second SDK client, a
fresh network client handed to a view. ``assert_every_client_refuses_writes`` then sends writes through each one's
own transports, adapters, mounts or middleware, with the real network replaced by a tripwire, and requires every
write to be refused. A client built before the census watches is not seen: ``module_level_clients`` finds those.
"""

from __future__ import annotations

import contextlib
import http.client
import sys
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import aiohttp
import httpx
import pytest
import requests
from requests.adapters import HTTPAdapter
from yarl import URL

from app.sources.client.http.read_only import (
    ReadOnlyConnector,
    ReadOnlyMiddleware,
    SourceWriteRefused,
)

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
    # A session the guard did not build has no guard middleware: a write through it reaches the network.
    aiohttp_sessions: list[Any] = field(default_factory=list)
    # No raw connection has a guard: in a census whose network is faked, any one is a way out.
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
        # An aiohttp session drops its connector when it closes: keep what it was built with.
        self._census_connector = getattr(self, "_connector", None)
        kept.append(self)
    return __init__


def _httpx_transports(client: httpx.AsyncClient | httpx.Client) -> list[object]:
    """Its pool and every mount (a per-host transport, a proxy): each is a way out for some URL."""
    return [client._transport, *(t for t in client._mounts.values() if t is not None)]


async def assert_every_client_refuses_writes(
    census: ClientCensus, monkeypatch: pytest.MonkeyPatch, writes: Iterable[tuple[str, str]] = WRITES,
    sign_in: Callable[[object], bool] = lambda _client: False,
) -> int:
    """Send each write through every client the census saw, through each of its transports, adapters and mounts; each
    must be refused before the last hop. Returns how many clients were checked, and fails when there were none (a
    census that saw nothing proves nothing). ``sign_in`` names the clients that only fetch the app's own token from
    the identity provider (not the source), which a test passes by what it built them from."""
    def tripwire(*_args: object, **_kwargs: object) -> None:
        raise ReachedTheNetwork("a write reached the network")

    async def async_tripwire(*_args: object, **_kwargs: object) -> None:
        raise ReachedTheNetwork("a write reached the network")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", async_tripwire)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", tripwire)
    monkeypatch.setattr(HTTPAdapter, "send", tripwire)
    writes = list(writes)
    assert census.connections == [], "a raw HTTP connection was opened past every fake and guard"
    httpx_clients = [c for c in census.httpx_clients if not sign_in(c)]
    sessions = [s for s in census.sessions if not sign_in(s)]
    for client in httpx_clients:
        for transport in _httpx_transports(client):
            for method, url in writes:
                request = httpx.Request(method, url)
                with pytest.raises(SourceWriteRefused):
                    if isinstance(client, httpx.AsyncClient):
                        await transport.handle_async_request(request)  # type: ignore[attr-defined]
                    else:
                        transport.handle_request(request)  # type: ignore[attr-defined]
    for session in sessions:
        for adapter in session.adapters.values():
            for method, url in writes:
                with pytest.raises(SourceWriteRefused):
                    adapter.send(requests.Request(method, url).prepare())
    aiohttp_sessions = list(census.aiohttp_sessions)
    for aiohttp_session in aiohttp_sessions:
        guards = [m for m in aiohttp_session._middlewares if isinstance(m, ReadOnlyMiddleware)]
        assert guards, "an aiohttp session was built without the read-only middleware"
        # A request may replace the middlewares (middlewares=()), never the connector.
        connector = aiohttp_session._census_connector
        assert isinstance(connector, ReadOnlyConnector), "an aiohttp session was built without the read-only connector"
        for method, url in writes:
            request = SimpleNamespace(method=method, url=URL(url), headers={})
            with pytest.raises(SourceWriteRefused):
                await guards[0](request, async_tripwire)
            with pytest.raises(SourceWriteRefused):
                await connector.connect(request, [], None)  # type: ignore[arg-type]
    checked = len(httpx_clients) + len(sessions) + len(aiohttp_sessions)
    assert checked, "the census saw no client"
    return checked


async def read_body_offline(response: Any, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN401
    """Read a streamed file's body with every aiohttp connection refused, so the download session it builds (after
    ``stream_record`` returned) is built, and seen by a census, without reaching any network."""
    async def offline(*_args: object, **_kwargs: object) -> None:
        raise OSError("offline")

    monkeypatch.setattr(aiohttp.BaseConnector, "connect", offline)
    with contextlib.suppress(Exception):
        async for _chunk in response.body_iterator:
            pass


CLIENT_TYPES = (httpx.AsyncClient, httpx.Client, requests.Session, aiohttp.ClientSession, http.client.HTTPConnection)


def module_level_clients(prefixes: Iterable[str]) -> list[str]:
    """HTTP clients held at the top level of a loaded module under ``prefixes``: built at import, before any census
    watches, so the census cannot see them. A read-only connector builds every client on its guard, per use."""
    prefixes = tuple(prefixes)
    return [
        f"{name}.{attr}" for name, module in list(sys.modules.items())
        if module is not None and name.startswith(prefixes)
        for attr, value in list(vars(module).items()) if isinstance(value, CLIENT_TYPES)
    ]


def without_proxy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Clients built after this go to the network the test put in place, not to a proxy the machine is set up with."""
    for name in ("http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)
