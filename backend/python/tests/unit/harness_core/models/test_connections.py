"""``connections``: a model's reply read by the event loop's own transport, an event stream a piece at a time. The same
bytes and the same errors as httpx' own network layer, beneath the wrappers that check an endpoint's address."""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import socket
import ssl
import time
from typing import TYPE_CHECKING, Any

import h11
import httpcore
import httpx
import pytest

from app.utils.model_egress import (
    EndpointRefused,
    VettedAsyncBackend,
    guard_httpx_client,
)
from harness_core.kernel.core.exceptions import TransportError
from harness_core.kernel.core.messages import UserMessage
from harness_core.kernel.core.streaming import StreamCompleteEvent, TextDeltaEvent
from harness_core.models.transports import connections
from harness_core.models.transports.openai import OpenAITransport, RequestDefaults
from tests.support.loopback_client import loopback_client
from tests.support.settle import settle
from tests.support.tls_certs import make_pki

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable
    from pathlib import Path

    Reply = Callable[[asyncio.StreamWriter, bytes], Awaitable[None]]

HEAD = b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\ntransfer-encoding: chunked\r\n\r\n"
END = b"0\r\n\r\n"


def _part(data: bytes) -> bytes:
    return b"%x\r\n" % len(data) + data + b"\r\n"


def _event(delta: dict[str, Any], finish: str | None = None) -> bytes:
    return _part(b"data: " + json.dumps({"id": "c1", "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}).encode() + b"\n\n")


DONE = _part(b"data: [DONE]\n\n")


@pytest.fixture(autouse=True, params=[float("inf"), -1.0], ids=["idle loop", "busy loop"])
def busy(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> bool:
    """Everything holds as well when the loop has much else to do and the socket is left alone between two pieces."""
    monkeypatch.setattr(connections, "_BUSY_S", request.param)
    return request.param < 0


class _Server:
    """A real HTTP/1.1 server on loopback; ``reply`` writes the answer to each request."""

    def __init__(self, reply: Reply, context: ssl.SSLContext | None = None) -> None:
        self._reply = reply
        self._context = context
        self.connections = 0
        self.closed = asyncio.Event()
        self._writers: list[asyncio.StreamWriter] = []

    async def __aenter__(self) -> _Server:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0, ssl=self._context)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *_: object) -> None:
        self._server.close()
        for writer in self._writers:
            writer.transport.abort()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        self._writers.append(writer)
        try:
            while head := await reader.readuntil(b"\r\n\r\n"):
                length = next((int(line.split(b":")[1]) for line in head.lower().split(b"\r\n") if line.startswith(b"content-length")), 0)
                await self._reply(writer, head if length > 1_000_000 else await reader.readexactly(length))
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            self.closed.set()
            writer.close()


@contextlib.asynccontextmanager
async def _client(**kwargs: Any) -> AsyncIterator[httpx.AsyncClient]:  # noqa: ANN401 - httpx.AsyncClient's own keywords
    async with loopback_client(trust_env=False, **kwargs) as client:
        connections.install(client)
        yield client


def _pieces_read(client: httpx.AsyncClient) -> list[bytes]:
    """What each read of the network gave, recorded for the client's next connections."""
    seen: list[bytes] = []
    backend = client._transport._pool._network_backend  # type: ignore[attr-defined]
    dial = backend.connect_tcp

    async def connect_tcp(*args: object, **kwargs: object) -> object:
        stream = await dial(*args, **kwargs)
        read = stream.read

        async def recorded(*a: object, **k: object) -> bytes:
            seen.append(await read(*a, **k))
            return seen[-1]

        stream.read = recorded
        return stream

    backend.connect_tcp = connect_tcp
    return seen


async def test_a_stream_of_tokens_is_read_in_pieces_with_the_first_and_the_last_at_once(busy: bool) -> None:
    sent: list[float] = []

    async def reply(writer: asyncio.StreamWriter, _: bytes) -> None:
        writer.write(HEAD)
        sent.append(time.monotonic())
        for i in range(100):
            writer.write(_part(b"%d " % i))
            await writer.drain()
            await asyncio.sleep(0.002)
        sent.append(time.monotonic())
        writer.write(END)

    first_late, end_late = [], []
    async with _Server(reply) as server, _client() as client:
        reads = _pieces_read(client)
        for _ in range(3):
            reads.clear()
            sent.clear()
            arrived: list[float] = []
            got = b""
            async with client.stream("GET", f"http://127.0.0.1:{server.port}/") as response:
                async for part in response.aiter_bytes():
                    arrived.append(time.monotonic())
                    got += part
            ended = time.monotonic()

            assert got == b"".join(b"%d " % i for i in range(100))
            pieces = (ended - sent[0]) / connections.PIECE_S
            assert len(reads) <= connections._EAGER_READS + pieces + 2, "a read per piece, not per token"
            assert len(arrived) <= len(reads), "what came in one piece goes up as one"
            first_late.append(arrived[0] - sent[0])
            end_late.append(ended - sent[1])
    # wall-clock-ok: held back, each of the three waits a whole PIECE_S; the best of them takes about a millisecond
    assert min(first_late) < connections.PIECE_S / 2
    # wall-clock-ok: as above, and on the busy loop one more PIECE_S at most
    assert min(end_late) < connections.PIECE_S * (1.5 if busy else 0.5)


async def test_a_read_limit_shorter_than_a_piece_is_for_a_silent_server_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(connections, "PIECE_S", 1.5)

    async def reply(writer: asyncio.StreamWriter, _: bytes) -> None:
        writer.write(HEAD)
        for _i in range(20):
            writer.write(_part(b"data: a\n\n"))
            await writer.drain()
            await asyncio.sleep(0.06)
        writer.write(END)

    async with _Server(reply) as server, _client(timeout=httpx.Timeout(20, read=1)) as client:
        assert (await client.get(f"http://127.0.0.1:{server.port}/")).content == b"data: a\n\n" * 20


async def test_only_a_late_loop_leaves_the_socket_alone_and_reads_it_again_after(monkeypatch: pytest.MonkeyPatch) -> None:
    turns: list[str] = []
    for name in ("pause_reading", "resume_reading"):
        real = getattr(asyncio.selector_events._SelectorTransport, name)  # type: ignore[attr-defined]
        monkeypatch.setattr(asyncio.selector_events._SelectorTransport, name, lambda t, n=name, r=real: (turns.append(n), r(t))[1])  # type: ignore[attr-defined]

    async def reply(writer: asyncio.StreamWriter, _: bytes) -> None:
        writer.write(HEAD)
        for _i in range(60):
            writer.write(_part(b"word "))
            await writer.drain()
            await asyncio.sleep(0.005)
        writer.write(END)

    async def much_else_to_do() -> None:
        while True:
            time.sleep(0.02)
            await asyncio.sleep(0)

    async with _Server(reply) as server, _client() as client:
        monkeypatch.setattr(connections, "_BUSY_S", float("inf"))
        assert (await client.get(f"http://127.0.0.1:{server.port}/")).content == b"word " * 60
        assert turns == []
        monkeypatch.setattr(connections, "_BUSY_S", 0.005)
        other = asyncio.create_task(much_else_to_do())
        for _ in range(2):
            assert (await client.get(f"http://127.0.0.1:{server.port}/")).content == b"word " * 60
        other.cancel()
    assert server.connections == 1
    assert turns[:2] == ["pause_reading", "resume_reading"]
    assert turns == ["pause_reading", "resume_reading"] * (len(turns) // 2)


async def test_text_is_not_kept_for_the_end_of_the_chunk_it_came_in() -> None:
    read = asyncio.Event()

    async def reply(writer: asyncio.StreamWriter, _: bytes) -> None:
        writer.write(HEAD)
        for _i in range(5):
            writer.write(_part(b"data: a\n\n"))
        writer.write(b"400\r\ndata: here\n\n")
        await writer.drain()
        await read.wait()
        writer.write(b"x" * (0x400 - 12) + b"\r\n" + END)

    async def whole() -> bytes:
        got = b""
        async with _Server(reply) as server, _client() as client, client.stream("GET", f"http://127.0.0.1:{server.port}/") as response:
            async for part in response.aiter_bytes():
                got += part
                if got.endswith(b"here\n\n"):
                    read.set()
        return got

    assert await settle(whole()) == b"data: a\n\n" * 5 + b"data: here\n\n" + b"x" * (0x400 - 12)


def test_chunks_are_joined_again_after_one_that_came_in_parts() -> None:
    chunks = connections._Chunks()
    a, b, c, d = map(_part, (b"a", b"b", b"c", b"d"))
    assert chunks.joined(a + b + b"5\r\nhe") == _part(b"ab") + b"5\r\nhe"
    assert chunks.joined(b"ll") == b"ll"
    assert chunks.joined(b"o\r\n" + c + d + b"5\r\n") == b"o\r\n" + _part(b"cd")
    assert chunks.joined(b"again\r\n" + END) == _part(b"again") + END


def test_joined_chunks_carry_the_same_body() -> None:
    parts = [b"data: 1\n\n", b"\r\n", b"x" * 300, b"0\r\n\r\n", b"a"]
    for end in (END, b"0\r\nExpires: 0\r\n\r\n"):
        wire = b"".join(map(_part, parts)) + end
        assert connections._Chunks().joined(wire) == _part(b"".join(parts)) + end
        for step in (1, 2, 3, 7, 50):
            for first in range(step):
                chunks = connections._Chunks()
                cuts = [0, *range(first, len(wire), step), len(wire)]
                sent = [chunks.joined(wire[a:b]) for a, b in itertools.pairwise(cuts) if a < b]
                assert _body(b"".join(sent)) == b"".join(parts)


@pytest.mark.parametrize("odd", [
    b"xyz\r\nno size\r\n", b"X\r\n", b"0 \r\n\r\n", b"0;x\r\n\r\n", b"3;name=value\r\nabc\r\n", b"3\r\nabcd\r\n", b"-3\r\nabc\r\n", b"0x3\r\nabc\r\n", b"fffffffff\r\n",
    _part(b"y" * 20_000),
])
def test_what_is_no_plain_small_chunk_stays_as_it_is(odd: bytes) -> None:
    going_on = _part(b"one") + odd + _part(b"next") + END
    for wire in (going_on, _part(b"one") + odd):
        assert connections._Chunks().joined(wire) == wire, "nothing of it waits for more"
    for wire in (going_on, _part(b"one") + odd, _part(b"one") + b"5\r\ncut o"):
        whole, bits = connections._Chunks(), connections._Chunks()
        assert whole.joined(wire) + whole.joined(b"") == wire
        assert b"".join(bits.joined(wire[i : i + 1]) for i in range(len(wire))) + bits.joined(b"") == wire


def _body(wire: bytes) -> bytes:
    """As h11, which httpx uses, reads it."""
    connection = h11.Connection(h11.CLIENT)
    connection.send(h11.Request(method="GET", target="/", headers=[("host", "x")]))
    connection.send(h11.EndOfMessage())
    connection.receive_data(HEAD + wire)
    got = []
    while not isinstance(event := connection.next_event(), h11.EndOfMessage):
        if isinstance(event, h11.Data):
            got.append(bytes(event.data))
    return b"".join(got)


async def test_a_large_event_does_not_come_in_slow_steps() -> None:
    big = b"x" * 2_000_000

    async def reply(writer: asyncio.StreamWriter, _: bytes) -> None:
        writer.write(HEAD + _part(b"a") + _part(big) + END)

    async with _Server(reply) as server, _client() as client:
        start = time.monotonic()
        response = await client.get(f"http://127.0.0.1:{server.port}/")
        took = time.monotonic() - start

    assert response.content == b"a" + big
    # wall-clock-ok: a PIECE_S per part would take over a second; read as it comes it takes a few milliseconds
    assert took < len(big) / 65_536 * connections.PIECE_S / 2


async def test_a_reply_that_is_no_event_stream_is_read_as_it_comes() -> None:
    async def reply(writer: asyncio.StreamWriter, _: bytes) -> None:
        writer.write(b"HTTP/1.1 200 OK\r\ncontent-length: 40\r\n\r\n")
        for _i in range(20):
            writer.write(b"ab")
            await writer.drain()
            await asyncio.sleep(0.002)

    async with _Server(reply) as server, _client() as client:
        reads = _pieces_read(client)
        assert (await client.get(f"http://127.0.0.1:{server.port}/")).content == b"ab" * 20
    assert len(reads) > 10


async def test_the_answer_a_server_gives_before_it_has_read_the_request_is_seen() -> None:
    async def refuse(writer: asyncio.StreamWriter, _: bytes) -> None:
        writer.write(b"HTTP/1.1 413 Too Large\r\ncontent-length: 5\r\nconnection: close\r\n\r\nlarge")
        await writer.drain()
        writer.close()

    async with _Server(refuse) as server, _client() as client:
        response = await client.post(f"http://127.0.0.1:{server.port}/", content=b"x" * 5_000_000)
    assert (response.status_code, response.content) == (413, b"large")


async def test_errors_are_those_of_httpx() -> None:
    async def breaks_off(writer: asyncio.StreamWriter, _: bytes) -> None:
        writer.write(HEAD + _part(b"some"))
        await writer.drain()
        writer.transport.abort()
        await asyncio.sleep(0)
        raise ConnectionError

    async def silent(writer: asyncio.StreamWriter, _: bytes) -> None:
        writer.write(HEAD + _part(b"some"))
        await writer.wait_closed()

    async with _Server(breaks_off) as server, _client() as client:
        with pytest.raises((httpx.RemoteProtocolError, httpx.ReadError)):
            await client.get(f"http://127.0.0.1:{server.port}/")
    async with _Server(silent) as server, _client(timeout=0.1) as client:
        with pytest.raises(httpx.ReadTimeout):
            await client.get(f"http://127.0.0.1:{server.port}/")
    async with _client() as client:
        with pytest.raises(httpx.ConnectError):
            await client.get(f"http://127.0.0.1:{server.port}/")


@pytest.mark.parametrize("closes", [True, False], ids=["closed after", "left open"])
@pytest.mark.parametrize("wire", [
    HEAD + _part(b"one") + _part(b"two") + END,
    HEAD + _part(b"one") + b"0\r\nexpires: 0\r\n\r\n",
    HEAD + _part(b"one") + b"0 \r\n\r\n",
    HEAD + _part(b"one") + b"0;x\r\n\r\n",
    HEAD + _part(b"one") + b"3;x=y\r\ntwo\r\n" + END,
    HEAD + _part(b"one") + b"X\r\n",
    HEAD + _part(b"one") + b"3\r\ntw",
    HEAD.replace(b"transfer-encoding: chunked", b"content-length: 6") + b"onetwo",
    HEAD.replace(b"transfer-encoding: chunked", b"content-length: 6") + b"one",
    HEAD.replace(b"transfer-encoding: chunked\r\n", b"") + b"one",
    HEAD + _part(b"one") + END + b"more than one reply",
    b"HTTP/1.1 204 No Content\r\n\r\n",
    b"no HTTP\r\n\r\n",
], ids=lambda wire: str(wire.removeprefix(HEAD))[2:40])
async def test_a_reply_gives_what_httpx_own_layer_gives(wire: bytes, closes: bool) -> None:
    async def reply(writer: asyncio.StreamWriter, _: bytes) -> None:
        for at in range(0, len(wire), 40):
            writer.write(wire[at : at + 40])
            await writer.drain()
            await asyncio.sleep(0.001)
        if closes:
            raise ConnectionError

    got = []
    async with _Server(reply) as server:
        for ours in (False, True):
            async with httpx.AsyncClient(trust_env=False, timeout=0.3) as client:
                if ours:
                    connections.install(client)
                body, status, error = b"", 0, None
                try:
                    async with client.stream("GET", f"http://127.0.0.1:{server.port}/") as response:
                        status = response.status_code
                        async for part in response.aiter_bytes():
                            body += part
                except httpx.HTTPError as exc:
                    error = type(exc)
                got.append((status, body, error))
    assert got[1] == got[0]


async def test_leaving_a_stream_closes_its_connection_at_once() -> None:
    async def endless(writer: asyncio.StreamWriter, _: bytes) -> None:
        writer.write(HEAD)
        while True:
            writer.write(_part(b"more"))
            await writer.drain()
            await asyncio.sleep(0.001)

    async with _Server(endless) as server, _client() as client:
        async with client.stream("GET", f"http://127.0.0.1:{server.port}/") as response:
            async for _ in response.aiter_bytes():
                break
        async with asyncio.timeout(1):
            await server.closed.wait()


async def test_a_connection_the_server_closed_is_not_used_again() -> None:
    async def once(writer: asyncio.StreamWriter, _: bytes) -> None:
        writer.write(b"HTTP/1.1 200 OK\r\ncontent-length: 2\r\n\r\nok")
        await writer.drain()
        writer.close()
        raise ConnectionError

    async with _Server(once) as server, _client() as client:
        for _ in range(3):
            assert (await client.get(f"http://127.0.0.1:{server.port}/")).text == "ok"
            while not all(c.has_expired() for c in client._transport._pool.connections):  # type: ignore[attr-defined]  # noqa: ASYNC110 - httpx tells of it only when asked
                await asyncio.sleep(0)
    assert server.connections == 3


async def test_a_hosts_next_address_is_tried_when_the_first_does_not_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    loop = asyncio.get_running_loop()
    dial = loop.sock_connect

    async def sock_connect(sock: socket.socket, address: tuple[str, int]) -> None:
        if address[1] == 1:
            await asyncio.Event().wait()
        await dial(sock, address)

    async def getaddrinfo(_host: str, port: int, **_: object) -> list[tuple]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", p)) for p in (1, port)]

    monkeypatch.setattr(loop, "sock_connect", sock_connect)
    monkeypatch.setattr(loop, "getaddrinfo", getaddrinfo)

    async def reply(writer: asyncio.StreamWriter, _: bytes) -> None:
        writer.write(HEAD + _part(b"ok") + END)

    async with _Server(reply) as server, _client(timeout=2) as client:
        assert (await client.get(f"http://model.test:{server.port}/")).text == "ok"


async def test_a_socket_option_the_system_refuses_is_a_failed_connection_that_is_closed() -> None:
    async def never(_writer: asyncio.StreamWriter, _: bytes) -> None: ...

    refused = httpx.AsyncHTTPTransport(socket_options=[(socket.SOL_SOCKET, 999_999, 1)])
    async with _Server(never) as server, _client(transport=refused) as client:
        with pytest.raises(httpx.ConnectError):
            await client.get(f"http://127.0.0.1:{server.port}/")
        async with asyncio.timeout(1):
            await server.closed.wait()


async def test_over_tls_the_certificate_is_still_checked(tmp_path: Path) -> None:
    pki = make_pki("localhost")
    (tmp_path / "cert.pem").write_bytes(pki.cert_pem)
    (tmp_path / "key.pem").write_bytes(pki.key_pem)
    serving = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    serving.load_cert_chain(tmp_path / "cert.pem", tmp_path / "key.pem")

    async def reply(writer: asyncio.StreamWriter, body: bytes) -> None:
        writer.write(HEAD + _part(body[:4]) + _part(b"b") + END)

    async with _Server(reply, serving) as server:
        trusting = ssl.create_default_context(cadata=pki.ca_pem.decode())
        async with _client(verify=trusting) as client:
            for _ in range(2):
                assert (await client.post(f"https://localhost:{server.port}/", content=b"a" * 700_000)).content == b"aaaab"
            assert server.connections == 1
            with pytest.raises(httpx.ConnectError):  # the certificate names localhost, not the address
                await client.get(f"https://127.0.0.1:{server.port}/")
        async with _client(verify=ssl.create_default_context()) as client:
            with pytest.raises(httpx.ConnectError, match="CERTIFICATE_VERIFY_FAILED"):
                await client.get(f"https://localhost:{server.port}/")


async def test_the_address_check_stays_above_it_whichever_comes_first(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(var, raising=False)
    first, second = loopback_client(), loopback_client()
    guard_httpx_client(first, "http://169.254.169.254/v1")
    connections.install(first)
    connections.install(second)
    guard_httpx_client(second, "http://169.254.169.254/v1")
    for client in (first, second):
        connections.install(client)
        backend = client._transport._pool._network_backend  # type: ignore[attr-defined]
        assert isinstance(backend, VettedAsyncBackend)
        assert type(backend._inner) is connections._Backend
        with pytest.raises((httpx.ConnectError, EndpointRefused)):
            await client.get("http://169.254.169.254/v1")
        await client.aclose()


async def test_a_network_layer_of_the_callers_own_is_left_alone() -> None:
    own = httpcore.AsyncMockBackend([])
    async with loopback_client() as client:
        client._transport._pool._network_backend = own  # type: ignore[attr-defined]
        connections.install(client)
        assert client._transport._pool._network_backend is own  # type: ignore[attr-defined]
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(204))) as client:
        connections.install(client)
        assert (await client.get("http://model.test/")).status_code == 204
    connections.install(object())


@pytest.mark.parametrize("ends", [True, False], ids=["the body ends after DONE", "the body is left open"])
async def test_model_calls_share_a_connection_when_the_provider_ends_the_body(ends: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(connections, "PIECE_S", 0.2)  # far longer than the transport waits for the end of the body

    async def reply(writer: asyncio.StreamWriter, _: bytes) -> None:
        for part in (HEAD, _event({"content": "one two "}), _event({"content": "three"}) + _event({}, "stop") + DONE):
            writer.write(part)
            await writer.drain()
            await asyncio.sleep(0.005)
        if ends:  # in the fourth read, the first one that could be held back
            writer.write(END)

    async with _Server(reply) as server, loopback_client(trust_env=False) as client:
        transport = OpenAITransport("sk-test", base_url=f"http://127.0.0.1:{server.port}/v1", http_client=client, max_retries=0)
        for _ in range(3):
            start = time.monotonic()
            events = [event async for event in transport.stream([UserMessage(content="hi")])]
            # wall-clock-ok: waiting for a body left open would take the client's 20 s; the transport stops after 50 ms
            assert time.monotonic() - start < 5
            assert "".join(e.delta for e in events if isinstance(e, TextDeltaEvent)) == "one two three"
            assert isinstance(events[-1], StreamCompleteEvent)
    assert server.connections == (1 if ends else 3)


@pytest.mark.parametrize("responses", [False, True], ids=["chat", "responses"])
async def test_an_answer_that_fails_leaves_its_place_in_the_pool_to_the_next(responses: bool) -> None:
    async def reply(writer: asyncio.StreamWriter, _: bytes) -> None:
        writer.write(HEAD + _event({"content": "some"}))
        await writer.drain()
        await asyncio.sleep(0.005)
        writer.write(_part(b'data: {"type": "error", "error": {"message": "overloaded"}}\n\n') + END)

    one = httpx.Limits(max_connections=1)
    async with _Server(reply) as server, httpx.AsyncClient(trust_env=False, limits=one, timeout=1) as client:
        transport = OpenAITransport(
            "sk-test", base_url=f"http://127.0.0.1:{server.port}/v1", http_client=client, max_retries=0,
            defaults=RequestDefaults(model="gpt-x", use_responses_api=responses),
        )
        for _ in range(3):
            with pytest.raises(TransportError, match="overloaded"):
                [event async for event in transport.stream([UserMessage(content="hi")])]
