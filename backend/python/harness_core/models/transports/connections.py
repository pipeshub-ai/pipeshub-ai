# pyright: basic
"""The connection a model's reply comes in on, read by the event loop's own transport and, for an event stream, a piece
at a time.

A model sends one small TLS record per token, and httpx' network layer wakes a task and runs a dozen Python calls for
each: at 650 tokens an answer the largest single cost of a busy query process. Here the loop's transport takes the
records in as they come, and a ``text/event-stream`` reply is handed on at most every ``PIECE_S``, with all that arrived
meanwhile. Everything above the socket stays httpx: pool, timeouts, retries, hooks, proxies, and the wrappers that check
an endpoint's address before it is dialled, which ``install`` goes beneath."""

from __future__ import annotations

import asyncio
import re
import ssl
from collections.abc import Iterable
from typing import Any

import httpcore
import httpx
from httpcore._backends.auto import AutoBackend
from httpcore._utils import is_socket_readable

__all__ = ["install"]

#: Shorter than a reader of the text notices.
PIECE_S = 0.04
#: Reads that wait for nothing: the headers, the opening event and the first words.
_EAGER_READS = 3
#: Held back no longer once this much is there: an event of hundreds of kilobytes must not take a PIECE_S per part.
_FULL = 16_384
#: A loop this late has more to do than to take in each token as it comes.
_BUSY_S = 0.005

#: A chunk's size, without the extensions nobody sends, and the start of one that is not whole yet.
_SIZE_LINE = re.compile(rb"([0-9a-fA-F]{1,8})\r\n")
_SIZE_START = re.compile(rb"[0-9a-fA-F]{0,8}\r?")

_NAMES = {"ssl_object": "ssl_object", "client_addr": "sockname", "server_addr": "peername", "socket": "socket"}


def install(client: object) -> None:
    """Read the replies of an httpx client this way. Replaces only httpcore's own network layer, beneath whatever wraps
    it: a client with a transport of its own, and requests that go through a proxy, stay as they are."""
    transport = getattr(client, "_transport", None)
    pool = getattr(getattr(transport, "inner", None) or transport, "_pool", None)
    if not isinstance(client, httpx.AsyncClient) or not isinstance(pool, httpcore.AsyncConnectionPool):
        return
    holder, name = pool, "_network_backend"
    while getattr(getattr(holder, name), "_inner", None) is not None:
        holder, name = getattr(holder, name), "_inner"
    if type(getattr(holder, name)) in (AutoBackend, httpcore.AnyIOBackend):
        setattr(holder, name, _Backend())


class _Reader(asyncio.StreamReader):
    """Knows how much it holds, and when waiting for more gains nothing."""

    def __init__(self) -> None:
        super().__init__()
        self.held = 0
        self.gone = False
        self.failure: Exception | None = None
        self.due = asyncio.Event()

    def feed_data(self, data: bytes) -> None:
        super().feed_data(data)
        self.held += len(data)
        if self.held >= _FULL or data.endswith(b"0\r\n\r\n"):  # the end of a chunked body
            self.due.set()

    def feed_eof(self) -> None:
        super().feed_eof()
        self.gone = True
        self.due.set()

    def set_exception(self, exc: Exception) -> None:
        # What the server sent before it broke off stays readable: it can be the reason, such as a 413.
        self.failure = exc
        self.feed_eof()

    async def take(self, max_bytes: int) -> bytes:
        data = await self.read(max_bytes)
        self.held -= len(data)
        if not self.held and not self.gone:
            self.due.clear()
        return data


class _Chunks:
    """A chunked body whose chunks that are there together become one: h11 and httpx spend the same on each, and a model
    sends one per token. Any hop may do so (RFC 9112, 7.1). A chunk that comes in parts is handed on as it comes: its text is
    not kept for its end. From the last chunk on, a large one, or what is no chunk, the bytes stay as they are, for h11 to
    judge."""

    def __init__(self) -> None:
        self._rest = b""  # a chunk's size line, or the start of it, with nothing after it yet
        self._to_come = 0  # of a chunk whose first part was handed on
        self._over = False

    def joined(self, data: bytes) -> bytes:
        """What can be handed on: nothing while only a chunk's size is there, and all that is left when *data* is empty."""
        data, self._rest, self._over = self._rest + data, b"", self._over or not data
        parts: list[bytes] = []
        at = begin = min(self._to_come, len(data))
        self._to_come -= at
        while not self._over:
            line = _SIZE_LINE.match(data, at)
            if line is None:
                if _SIZE_START.fullmatch(data, at):
                    self._rest = data[at:]
                else:
                    self._over = True
                break
            start, size = line.end(), int(line[1], 16)
            if not 0 < size <= _FULL or data[start + size : start + size + 2] not in (b"\r\n", b"\r", b""):
                self._over = True
            elif len(data) < start + size + 2:
                if len(data) == start:
                    self._rest = data[at:]
                else:
                    self._to_come = start + size + 2 - len(data)
                break
            else:
                parts.append(data[start : start + size])
                at = start + size + 2
        rest = b"" if self._rest else data[at:]
        body = b"".join(parts)
        return data[:begin] + (b"%x\r\n%b\r\n%b" % (len(body), body, rest) if body else rest)


class _Stream(httpcore.AsyncNetworkStream):
    def __init__(self, reader: _Reader, writer: asyncio.StreamWriter) -> None:
        self._reader = reader
        self._writer = writer
        self._socket = writer.transport  # stays the TCP one when TLS is laid over it
        self._busy = False
        self._last_read = 0.0
        self._new_reply()

    def _new_reply(self) -> None:
        self._reads = 0
        self._event_stream = False
        self._chunks: _Chunks | None = None

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        while True:
            await self._next_piece()  # outside the limit: that is for a server that sends nothing
            try:
                async with asyncio.timeout(timeout):
                    came = await self._take(max_bytes)
            except TimeoutError as exc:
                raise httpcore.ReadTimeout(exc) from exc
            if self._reads == 1 and self._event_stream:
                head, blank, body = came.partition(b"\r\n\r\n")
                if blank and b"transfer-encoding: chunked" in head.lower():
                    self._chunks = _Chunks()
                    return head + blank + (self._chunks.joined(body) if body else b"")
            data = self._chunks.joined(came) if self._chunks else came
            if data:
                return data
            if not came:
                if self._reader.failure is not None:
                    raise httpcore.ReadError(self._reader.failure) from self._reader.failure
                return b""

    async def _next_piece(self) -> None:
        """An event stream is read a piece at a time: all that came within PIECE_S."""
        next_piece = self._last_read + PIECE_S
        if self._event_stream and self._reads >= _EAGER_READS and next_piece > asyncio.get_running_loop().time():
            await self._hold_back(next_piece)

    async def _take(self, max_bytes: int) -> bytes:
        """What the connection has."""
        data = await self._reader.take(max_bytes)
        self._reads += 1
        self._last_read = asyncio.get_running_loop().time()
        if self._reads <= _EAGER_READS and b"text/event-stream" in data:
            self._event_stream = True
        if data[-16:].rstrip().endswith(b"[DONE]"):
            # Only the end of the body is still to come, and the connection is kept when it is read soon.
            self._event_stream = False
        return data

    async def _hold_back(self, until: float) -> None:
        """Wait, or less when the reply ends before. On a busy loop the socket is left alone meanwhile: what has arrived
        then comes in with one read instead of a wake-up per token."""
        loop = asyncio.get_running_loop()
        timer = loop.call_at(until, self._reader.due.set)
        paused = self._busy
        if paused:
            self._socket.pause_reading()
        try:
            await self._reader.due.wait()
        finally:
            timer.cancel()
            if paused:
                self._socket.resume_reading()
        self._busy = loop.time() - until > _BUSY_S

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        if not buffer:
            return
        self._new_reply()
        try:
            async with asyncio.timeout(timeout):
                self._writer.write(buffer)
                await self._writer.drain()
        except TimeoutError as exc:
            raise httpcore.WriteTimeout(exc) from exc
        except OSError as exc:
            raise httpcore.WriteError(exc) from exc

    async def aclose(self) -> None:
        self._writer.transport.abort()  # at once: a stopped answer must stop the provider's work too

    async def start_tls(
        self, ssl_context: ssl.SSLContext, server_hostname: str | None = None, timeout: float | None = None,
    ) -> httpcore.AsyncNetworkStream:
        try:
            async with asyncio.timeout(timeout):
                # The loop's own limit (60 s when unset) must not end the handshake before this one does.
                await self._writer.start_tls(
                    ssl_context, server_hostname=server_hostname, ssl_handshake_timeout=timeout and timeout + 1,
                )
        except TimeoutError as exc:
            await self.aclose()
            raise httpcore.ConnectTimeout(exc) from exc
        except OSError as exc:  # ssl.SSLError is one
            await self.aclose()
            raise httpcore.ConnectError(exc) from exc
        except BaseException:
            await self.aclose()
            raise
        return self

    def get_extra_info(self, info: str) -> Any:
        if info == "is_readable":  # asked of an idle connection: anything to read means it cannot be used again
            socket = self._writer.get_extra_info("socket")
            return self._reader.gone or self._reader.held > 0 or is_socket_readable(socket)
        return self._writer.get_extra_info(_NAMES[info]) if info in _NAMES else None


class _Backend(httpcore.AnyIOBackend):
    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        loop = asyncio.get_running_loop()
        reader = _Reader()
        protocol = asyncio.StreamReaderProtocol(reader, loop=loop)
        # A host's next address is tried when the first does not answer, as anyio does. uvloop has no such option.
        next_address: dict[str, Any] = {"happy_eyeballs_delay": 0.25} if isinstance(loop, asyncio.BaseEventLoop) else {}
        try:
            async with asyncio.timeout(timeout):
                transport, _ = await loop.create_connection(
                    lambda: protocol, host, port, local_addr=(local_address, 0) if local_address else None, **next_address,
                )
        except TimeoutError as exc:
            raise httpcore.ConnectTimeout(exc) from exc
        except OSError as exc:
            raise httpcore.ConnectError(exc) from exc
        try:
            for option in socket_options or ():
                transport.get_extra_info("socket").setsockopt(*option)
        except OSError as exc:
            transport.abort()
            raise httpcore.ConnectError(exc) from exc
        return _Stream(reader, asyncio.StreamWriter(transport, protocol, reader, loop))
