"""A TCP front for a test server that delays every reply, drops every connection for a while (a failover), swallows everything or lets
the open connections go silent."""
from __future__ import annotations

import asyncio
import time


class DelayProxy:
    """A TCP front for a test server: every reply is held back ``delay`` seconds (a healthy but slow server), or, with
    ``dark``, everything is swallowed (a server that accepts and never answers)."""

    def __init__(self, upstream_host: str, upstream_port: int, delay: float = 0.0, dark: bool = False) -> None:
        self.upstream = (upstream_host, upstream_port)
        self.delay, self.dark = delay, dark
        self._server: asyncio.AbstractServer | None = None
        self._writers: list[asyncio.StreamWriter] = []
        self._muted: set[asyncio.StreamWriter] = set()
        self._refusing_until = 0.0

    def kill(self) -> None:
        """The store dies and stays dead: every connection is dropped and every new one refused."""
        self.failover(1e9)

    def failover(self, down: float) -> None:
        """A failover or a load balancer reset as the client sees it: every open connection is dropped, so calls in
        flight fail together, and new connections are refused for ``down`` seconds."""
        self._refusing_until = time.monotonic() + down
        for w in self._writers:
            w.close()

    def mute(self) -> None:
        """The connections open now stay open and never answer again (a lost NAT or service entry); later ones work."""
        self._muted.update(self._writers)

    async def __aenter__(self) -> int:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        return self._server.sockets[0].getsockname()[1]

    async def __aexit__(self, *_exc: object) -> None:
        assert self._server is not None
        self._server.close()
        for w in self._writers:
            w.close()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if time.monotonic() < self._refusing_until:
            writer.close()
            return
        self._writers.append(writer)
        ur, uw = await asyncio.open_connection(*self.upstream)
        self._writers.append(uw)

        async def pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter, reply: bool) -> None:
            try:
                while data := await src.read(65536):
                    if self.dark or dst in self._muted:
                        continue
                    if reply and self.delay:
                        await asyncio.sleep(self.delay)
                    dst.write(data)
                    await dst.drain()
            except Exception:
                pass
            finally:
                dst.close()

        await asyncio.gather(pipe(reader, uw, False), pipe(ur, writer, True))
