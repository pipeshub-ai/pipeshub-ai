
"""Code files are read from ``/repository/files/:path/raw``; the size comes from the answer's header.

The real data source, runtime and record reader run over an ``httpx.MockTransport``; nothing leaves the process.
"""
from __future__ import annotations

import os
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi import HTTPException

from app.connectors.core.base.connector.stream_purpose import streaming_for_indexing
from app.connectors.core.base.error.stream_errors import SOURCE_REFUSAL_HEADER
from app.connectors.core.code_file_limits import (
    CODE_FILE_MAX_SIZE_BYTES,
    too_large_reason,
)
from app.connectors.sources.gitlab.repos import ReposSync
from app.sources.external.gitlab.gitlab_data_source import GitLabDataSource

from .conftest import FakeTime, _runtime, make_mock_connector

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

pytestmark = pytest.mark.anyio

LIMIT = CODE_FILE_MAX_SIZE_BYTES
_CHUNK = 65536


class CountingBody(httpx.AsyncByteStream):
    """A response body that counts the bytes the client actually pulled from it."""

    def __init__(self, size: int, fail_after: int | None = None) -> None:
        self.size, self.fail_after, self.consumed = size, fail_after, 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        sent = 0
        while sent < self.size:
            if self.fail_after is not None and sent >= self.fail_after:
                raise httpx.ReadError("connection reset")
            n = min(_CHUNK, self.size - sent)
            sent += n
            self.consumed += n
            yield b"x" * n


class Raw:
    """GitLab's raw endpoint for one request at a time: what was asked, and the answer to give."""

    def __init__(self, answer: Callable[[httpx.Request], httpx.Response]) -> None:
        self.answer, self.requests = answer, []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.answer(request)


def _record(path: str = "src/a.py") -> MagicMock:
    return MagicMock(weburl=f"https://gitlab.com/acme/big/-/blob/HEAD/{path}", file_path=path,
                     external_record_group_id="7-code-repository", commit_sha=None, id="rec-1")


def _world(raw: Raw, fake_time: FakeTime) -> tuple[MagicMock, ReposSync]:
    c = make_mock_connector()
    ds = GitLabDataSource(MagicMock())
    ds.token = "token"
    ds._http_client = httpx.AsyncClient(transport=httpx.MockTransport(raw.handle))
    c.data_source = ds
    c.external_client = None
    _runtime(c, fake_time)
    return c, ReposSync(c)


async def _read(repos: ReposSync, record: MagicMock | None = None, *, indexing: bool = True) -> bytes:
    """Read a code file the way the indexer does (the 5 MiB limit applies), or as a person opening it."""
    if not indexing:
        return b"".join([chunk async for chunk in repos._fetch_code_file_content(record or _record())])
    with streaming_for_indexing():
        return b"".join([chunk async for chunk in repos._fetch_code_file_content(record or _record())])


async def _close(c: MagicMock) -> None:
    c.runtime.shutdown()
    await c.data_source.aclose()


def _sized(size: int, *, body: bytes | None = None, headers: dict[str, str] | None = None) -> Callable[[httpx.Request], httpx.Response]:
    def answer(_: httpx.Request) -> httpx.Response:
        content = body if body is not None else b"x" * size
        return httpx.Response(200, content=content, headers={"Content-Length": str(size), **(headers or {})})
    return answer


class TestRequest:
    async def test_the_raw_endpoint_is_read_once_with_the_ref_and_the_encoded_path(self, fake_time: FakeTime) -> None:
        raw = Raw(_sized(3, body=b"abc"))
        c, repos = _world(raw, fake_time)
        record = _record("dir with space/#a%20b.py")
        record.commit_sha = "c" * 40
        try:
            body = await _read(repos, record)
        finally:
            await _close(c)

        assert body == b"abc"
        (request,) = raw.requests
        assert request.url.raw_path.decode() == (
            f"/api/v4/projects/7/repository/files/dir%20with%20space%2F%23a%2520b.py/raw?ref={'c' * 40}"
        )
        assert request.headers["Authorization"] == "Bearer token"
        assert request.headers["Accept-Encoding"] == "identity"

    async def test_raw_equals_base64(self, fake_time: FakeTime) -> None:
        """Every byte value, 123,049 bytes: what is stored is exactly the file, with no decoding in between."""
        data = bytes(range(256)) * 480 + os.urandom(169)
        assert len(data) == 123049
        c, repos = _world(Raw(_sized(len(data), body=data)), fake_time)
        try:
            assert await _read(repos) == data
        finally:
            await _close(c)


class TestSize:
    async def test_size_boundary(self, fake_time: FakeTime) -> None:
        """Exactly the limit is read; one byte more is refused before any of the body is read."""
        bodies: list[CountingBody] = []

        def answer(size: int) -> Callable[[httpx.Request], httpx.Response]:
            def respond(_: httpx.Request) -> httpx.Response:
                body = CountingBody(size)
                bodies.append(body)
                return httpx.Response(200, headers={"Content-Length": str(size)}, stream=body)
            return respond

        c, repos = _world(Raw(answer(LIMIT)), fake_time)
        try:
            assert len(await _read(repos)) == LIMIT
        finally:
            await _close(c)

        c, repos = _world(Raw(answer(LIMIT + 1)), fake_time)
        try:
            with pytest.raises(HTTPException) as raised:
                await _read(repos)
        finally:
            await _close(c)

        assert raised.value.status_code == 413
        assert raised.value.detail == too_large_reason(LIMIT + 1)
        assert raised.value.headers[SOURCE_REFUSAL_HEADER] == "1"
        assert bodies[-1].consumed == 0, "the body of a file over the limit was read"

    async def test_the_size_header_of_gitlab_alone_is_enough(self, fake_time: FakeTime) -> None:
        """No Content-Length (as a compressed or proxied answer may have): ``X-Gitlab-Size`` still decides, unread."""
        body = CountingBody(LIMIT + 10)
        c, repos = _world(Raw(lambda _: httpx.Response(200, headers={"X-Gitlab-Size": str(LIMIT + 10)}, stream=body)), fake_time)
        try:
            with pytest.raises(HTTPException) as raised:
                await _read(repos)
        finally:
            await _close(c)

        assert raised.value.status_code == 413 and body.consumed == 0

    async def test_chunked_over_limit(self, fake_time: FakeTime) -> None:
        """No size in the answer: counted as it arrives, and stopped just past the limit."""
        body = CountingBody(LIMIT * 3)
        c, repos = _world(Raw(lambda _: httpx.Response(200, headers={"Transfer-Encoding": "chunked"}, stream=body)), fake_time)
        try:
            with pytest.raises(HTTPException) as raised:
                await _read(repos)
        finally:
            await _close(c)

        assert raised.value.status_code == 413
        assert LIMIT < body.consumed <= LIMIT + _CHUNK, "read far past the limit"

    async def test_a_person_opening_a_file_over_the_limit_gets_all_of_it(self, fake_time: FakeTime) -> None:
        """The limit is for indexing. A person opening the file asked for it: served whole, as before."""
        size = LIMIT + 4096
        c, repos = _world(Raw(_sized(size)), fake_time)
        try:
            assert len(await _read(repos, indexing=False)) == size
        finally:
            await _close(c)

        c, repos = _world(Raw(lambda _: httpx.Response(200, headers={"Transfer-Encoding": "chunked"}, stream=CountingBody(size))), fake_time)
        try:
            assert len(await _read(repos, indexing=False)) == size
        finally:
            await _close(c)

    async def test_no_size_in_the_answer_says_over_the_limit_not_a_size(self, fake_time: FakeTime) -> None:
        """Counted as it arrives, the file is only known to be past the limit: the reason must not give the bytes read."""
        body = CountingBody(LIMIT * 3)
        c, repos = _world(Raw(lambda _: httpx.Response(200, headers={"Transfer-Encoding": "chunked"}, stream=body)), fake_time)
        try:
            with pytest.raises(HTTPException) as raised:
                await _read(repos)
        finally:
            await _close(c)

        assert raised.value.detail == too_large_reason(None)
        assert "over" in raised.value.detail
        assert str(body.consumed) not in raised.value.detail

    async def test_a_path_that_is_not_utf8_is_requested_safely(self, fake_time: FakeTime) -> None:
        """A git path is bytes. One that is not UTF-8 (surrogate-escaped) is percent-encoded, not an exception."""
        raw = Raw(_sized(3, body=b"abc"))
        c, repos = _world(raw, fake_time)
        try:
            body = await _read(repos, _record("dir/caf\udce9.py"))
        finally:
            await _close(c)

        assert body == b"abc"
        assert "caf%E9.py" in raw.requests[0].url.raw_path.decode()

    async def test_chunked_at_the_limit_is_read(self, fake_time: FakeTime) -> None:
        body = CountingBody(LIMIT)
        c, repos = _world(Raw(lambda _: httpx.Response(200, headers={"Transfer-Encoding": "chunked"}, stream=body)), fake_time)
        try:
            assert len(await _read(repos)) == LIMIT
        finally:
            await _close(c)

    async def test_special_blobs(self, fake_time: FakeTime) -> None:
        """Empty file, a symlink (the answer is the target text) and an LFS pointer come through as they are."""
        pointer = b"version https://git-lfs.github.com/spec/v1\noid sha256:" + b"a" * 64 + b"\nsize 123456789\n"
        for name, data in (("empty.txt", b""), ("link.py", b"../real/target.py"), ("lfs/model.bin", pointer)):
            c, repos = _world(Raw(_sized(len(data), body=data)), fake_time)
            try:
                assert await _read(repos, _record(name)) == data, name
            finally:
                await _close(c)

    def test_the_lfs_pointer_is_still_skipped_by_the_parser(self) -> None:
        """The pointer is indexed no differently than before: the shared parser recognises it and skips it."""
        from app.modules.parsers.code_parser import routing

        pointer = b"version https://git-lfs.github.com/spec/v1\noid sha256:" + b"a" * 64 + b"\nsize 123456789\n"
        plan = routing.repository_skip("model.bin", "lfs/model.bin", pointer)
        assert plan is not None
        assert "LFS_POINTER" in repr(plan).upper() or "LFS" in repr(plan).upper()


class TestErrors:
    @pytest.mark.parametrize(("status", "expected"), [(404, 404), (403, 403), (401, 409), (500, 502), (503, 502)])
    async def test_raw_errors(self, status: int, expected: int, fake_time: FakeTime) -> None:
        """Refusals and outages reach the indexer as they did when the file was read as JSON."""
        c, repos = _world(Raw(lambda _: httpx.Response(status, json={"message": "no"})), fake_time)
        try:
            with pytest.raises(HTTPException) as raised:
                await _read(repos)
        finally:
            await _close(c)

        assert raised.value.status_code == expected

    @pytest.mark.parametrize("indexing", [True, False])
    @pytest.mark.parametrize("error", [httpx.ReadTimeout, httpx.ConnectTimeout])
    async def test_a_timeout_is_a_504_that_names_the_connector(
        self, error: type[httpx.TimeoutException], indexing: bool, fake_time: FakeTime,
    ) -> None:
        """httpx's timeouts have an empty text: the answer must still say what happened, and at which source."""
        def stalled(request: httpx.Request) -> httpx.Response:
            raise error("", request=request)

        raw = Raw(stalled)
        c, repos = _world(raw, fake_time)
        try:
            with pytest.raises(HTTPException) as raised:
                await _read(repos, indexing=indexing)
        finally:
            await _close(c)

        assert raised.value.status_code == 504
        assert raised.value.detail == "The request to GitLab timed out. Please try again."
        assert SOURCE_REFUSAL_HEADER not in (raised.value.headers or {}), "a timeout is not a refusal: it is retried"
        assert len(raw.requests) == 1

    async def test_a_stall_mid_body_is_a_504(self, fake_time: FakeTime) -> None:
        class Stalling(httpx.AsyncByteStream):
            async def __aiter__(self) -> AsyncIterator[bytes]:
                yield b"x" * _CHUNK
                raise httpx.ReadTimeout("")

        c, repos = _world(Raw(lambda _: httpx.Response(200, headers={"Content-Length": "1000000"}, stream=Stalling())), fake_time)
        try:
            with pytest.raises(HTTPException) as raised:
                await _read(repos)
        finally:
            await _close(c)

        assert raised.value.status_code == 504

    async def test_a_429_carries_the_wait_gitlab_asked_for(self, fake_time: FakeTime) -> None:
        c, repos = _world(Raw(lambda _: httpx.Response(
            429, headers={"Retry-After": "2452", "RateLimit-Remaining": "0"}, json={"message": "Retry later"})), fake_time)
        try:
            with pytest.raises(HTTPException) as raised:
                await _read(repos)
        finally:
            await _close(c)

        assert raised.value.status_code == 429
        assert raised.value.headers["Retry-After"] == "2452"

    async def test_a_connection_lost_mid_body_is_a_failure_not_a_short_file(self, fake_time: FakeTime) -> None:
        body = CountingBody(1_000_000, fail_after=200_000)
        c, repos = _world(Raw(lambda _: httpx.Response(200, headers={"Content-Length": "1000000"}, stream=body)), fake_time)
        try:
            with pytest.raises(Exception) as raised:
                await _read(repos)
        finally:
            await _close(c)

        assert not isinstance(raised.value, StopAsyncIteration)


class TestAnswersAsGitlabComSendsThem:
    """Headers recorded from gitlab.com's raw endpoint (small file, a file one byte over, an LFS pointer, an empty file)."""

    @pytest.mark.parametrize(("size", "content_type"), [(130, "text/plain; charset=utf-8"), (0, "text/plain"),
                                                         (LIMIT + 1, "text/plain; charset=utf-8")])
    async def test_content_length_and_x_gitlab_size_agree_and_the_rate_limit_rides_along(
        self, size: int, content_type: str, fake_time: FakeTime,
    ) -> None:
        seen: list[httpx.Request] = []

        def answer(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, content=b"x" * size, headers={
                "Content-Length": str(size), "X-Gitlab-Size": str(size), "Content-Type": content_type,
                "RateLimit-Limit": "100", "RateLimit-Remaining": "86", "RateLimit-Reset": "1797448920",
                "RateLimit-Name": "burst_traffic_per_user_free_plan"})

        c, _repos = _world(Raw(answer), fake_time)
        try:
            res = await c.data_source.get_raw_file(7, "a.txt", "HEAD", max_bytes=LIMIT)
        finally:
            await _close(c)

        if size > LIMIT:
            assert (res.success, res.status_code, res.data) == (False, 413, size)
        else:
            assert res.success and len(res.data) == size
        assert res.rate_limit_remaining == 86
