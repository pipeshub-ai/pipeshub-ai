"""A MariaDB server can answer any query with a request for a file of the client's machine. The driver sends it unless it
said in the handshake that it does not, so the handshake is what is checked, against a server of our own."""

from __future__ import annotations

import socket
import struct
import threading

import pytest

mariadb = pytest.importorskip("mariadb")

from app.sources.client.mariadb.mariadb import MariaDBClient, _off_loop_connect  # noqa: E402

_LOCAL_FILES = 0x80


def _greeting() -> bytes:
    capabilities = 0xFFFFF7FF & ~0x800  # everything but TLS, local files among them
    body = b"\x0a" + b"5.5.5-10.11.6-MariaDB\0" + struct.pack("<I", 1) + b"a" * 8 + b"\0"
    body += struct.pack("<H", capabilities & 0xFFFF) + b"\x21" + struct.pack("<H", 2)
    body += struct.pack("<H", capabilities >> 16) + bytes([21]) + bytes(10) + b"b" * 12 + b"\0" + b"mysql_native_password\0"
    return struct.pack("<I", len(body))[:3] + b"\0" + body


class _Server:
    """Greets one client and keeps the capabilities it answers with."""

    def __init__(self) -> None:
        self._socket = socket.create_server(("127.0.0.1", 0))
        self.port = self._socket.getsockname()[1]
        self.capabilities: int | None = None
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        self._socket.settimeout(10)
        connection, _ = self._socket.accept()
        with connection:
            connection.settimeout(10)
            connection.sendall(_greeting())
            answer = connection.recv(4096)
            self.capabilities = struct.unpack("<I", answer[4:8])[0]

    def close(self) -> None:
        self._thread.join(10)
        self._socket.close()


def _client(port: int) -> MariaDBClient:
    return MariaDBClient(host="127.0.0.1", port=port, user="reader", password="x", database="shop", timeout=3)


async def _greeted(connect: object) -> int:
    server = _Server()
    try:
        kwargs = await _client(server.port)._connect_kwargs()
        with pytest.raises(Exception):  # noqa: B017, PT011 - the server hangs up after the greeting
            await connect(kwargs)
    finally:
        server.close()
    assert server.capabilities is not None
    return server.capabilities


async def _blocking(kwargs: dict) -> None:
    import asyncio

    await asyncio.to_thread(lambda: mariadb.connect(**kwargs))


async def _pooled(kwargs: dict) -> None:
    await _off_loop_connect(5)(**kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize("connect", [_blocking, _pooled], ids=["blocking", "pooled"])
async def test_the_client_never_offers_its_files(connect: object) -> None:
    assert not await _greeted(connect) & _LOCAL_FILES
