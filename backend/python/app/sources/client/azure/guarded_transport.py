"""The HTTP transport an Azure SDK client of a personal connector sends through.

The storage account endpoint is typed by the person who creates the connector. The SDK
resolves and connects by itself, so a hostname check before the client is built is not
enough: the name can answer differently when the SDK looks it up (DNS rebinding), and a
redirect can name another host. This transport makes the SDK's own aiohttp session resolve
through a guard that refuses non-public answers, connect to the answer it checked, and check
every IP literal the SDK is sent to, redirect hops included.
"""

from __future__ import annotations

import aiohttp
from azure.core.pipeline.transport import AioHttpTransport  # type: ignore

from app.connectors.sources.web.address_guard import guarded_session_kwargs


def public_only_transport() -> AioHttpTransport:
    """An SDK transport that reaches public addresses only (http or https).

    The session is created when the transport is built and closed with the SDK client
    (``session_owner=True``). Build it from a running event loop.
    """
    session = aiohttp.ClientSession(  # type: ignore[arg-type]
        **guarded_session_kwargs(allow_private=False, operator_hosts=False),
        # As azure-core's own transport: the SDK decodes a gzip body itself.
        auto_decompress=False,
    )
    return AioHttpTransport(session=session, session_owner=True)
