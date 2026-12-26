"""The HTTP transport an Azure SDK client sends through.

The storage account endpoint is typed by the person who creates the connector. The SDK
resolves and connects by itself, so a hostname check before the client is built is not
enough: the name can answer differently when the SDK looks it up (DNS rebinding), and a
redirect can name another host. This transport makes the SDK's own aiohttp session resolve
through a guard that refuses non-public answers, connect to the answer it checked, and check
every IP literal the SDK is sent to, redirect hops included. A team connector's endpoint is
an admin's, so its rule is the deployment's: private addresses while
PIPESHUB_BLOCK_PRIVATE_ADDRESSES is off, never loopback, link-local or cloud metadata.
"""

from __future__ import annotations

import functools

import aiohttp
from azure.core.pipeline.transport import AioHttpTransport  # type: ignore

from app.connectors.sources.web.address_guard import (
    _check_proxied_hop,
    guarded_session_kwargs,
)
from app.utils.http_client_events import aiohttp_tracing
from app.utils.url_fetcher import private_addresses_blocked
from app.utils.web_fetch_proxy import env_proxy_hosts


def guarded_transport(*, public_only: bool) -> AioHttpTransport:
    """An SDK transport under the connector scope's address rule (http or https);
    ``public_only`` (a personal connector) reaches public addresses only.

    The session is created when the transport is built and closed with the SDK client
    (``session_owner=True``). Build it from a running event loop.
    """
    kwargs = guarded_session_kwargs(
        allow_private=not public_only and not private_addresses_blocked(), operator_hosts=not public_only,
        # The proxy is operator configuration, often on a private address: the resolver accepts its host.
        trusted_proxy_hosts=frozenset() if public_only else env_proxy_hosts(),
    )
    if not public_only:
        # A team client keeps HTTP(S)_PROXY, as azure-core's own transport does; the proxy, not
        # the resolver, looks a proxied host up, so each hop's host is checked here (as MinIO's).
        kwargs["trust_env"] = True
        kwargs["middlewares"] = tuple(
            functools.partial(_check_proxied_hop, public_only=False, operator_hosts=True, guard=guard)
            for guard in kwargs["middlewares"]  # type: ignore[attr-defined]
        )
    session = aiohttp.ClientSession(
        **aiohttp_tracing("connector_source"),
        **kwargs,  # type: ignore[arg-type]
        # As azure-core's own transport: the SDK decodes a gzip body itself.
        auto_decompress=False,
    )
    return AioHttpTransport(session=session, session_owner=True)
