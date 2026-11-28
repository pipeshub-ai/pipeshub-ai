"""A guard that fails any test that opens a connection to a public address.

The stack and git-mode tests talk to a simulator and to loopback servers; a test that reaches a real host (github.com, with
the simulator's token) depends on the internet and on what that host answers. ``refuse_public`` patches
``socket.socket.connect`` and ``connect_ex`` of the test process; children (git) are kept off the network by their own
configuration (the connector's git mode is ``api`` unless the test serves its own git host).
"""

from __future__ import annotations

import ipaddress
import socket
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import pytest


class OutboundConnection(AssertionError):
    """A test tried to reach a public address."""


def _check(address: object) -> None:
    host = address[0] if isinstance(address, tuple) and address else None
    if not isinstance(host, str):
        return
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return  # a name: it resolves before it connects, and the connect carries the address
    if ip.is_global:
        raise OutboundConnection(f"a test connected to the public address {host}")


def refuse_public(monkeypatch: pytest.MonkeyPatch) -> None:
    real_connect, real_connect_ex = socket.socket.connect, socket.socket.connect_ex

    def connect(self: socket.socket, address: object) -> None:
        _check(address)
        return real_connect(self, address)  # type: ignore[arg-type]

    def connect_ex(self: socket.socket, address: object) -> int:
        _check(address)
        return real_connect_ex(self, address)  # type: ignore[arg-type]

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
