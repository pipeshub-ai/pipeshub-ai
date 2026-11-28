"""R3-7: the guard the stack tests run under fails a connection to a public address and lets loopback through."""

from __future__ import annotations

import socket

import pytest

from tests.support.no_outbound import OutboundConnection, refuse_public


def test_a_public_address_is_refused_and_loopback_is_not(monkeypatch: pytest.MonkeyPatch) -> None:
    refuse_public(monkeypatch)
    with pytest.raises(OutboundConnection):
        socket.socket().connect(("140.82.112.3", 443))
    with pytest.raises(OutboundConnection):
        socket.socket().connect_ex(("8.8.8.8", 53))
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    client = socket.socket()
    client.connect(server.getsockname())  # loopback: allowed
    client.close()
    server.close()
