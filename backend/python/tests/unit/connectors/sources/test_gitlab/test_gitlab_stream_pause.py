
"""Indexing holds the whole connector when the account's API quota is spent.

The real runtime and data source run over a scripted GitLab (``httpx.MockTransport``); waits go to a fake clock. What is under test is the answer the indexer gets for a code file, and which answers pause every record.
"""
from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi import HTTPException

from app.connectors.core.base.connector.stream_purpose import streaming_for_indexing
from app.connectors.core.base.error.stream_errors import (
    SOURCE_PAUSED_SCOPE_CONNECTOR,
    SOURCE_PAUSED_SCOPE_HEADER,
)
from app.connectors.sources.gitlab.repos import ReposSync
from app.connectors.sources.gitlab.streaming import StreamingHelper
from app.models.entities import CodeFileRecord, RecordType
from app.sources.external.gitlab.gitlab_data_source import GitLabDataSource

from .conftest import FakeTime, _runtime, make_mock_connector

if TYPE_CHECKING:
    from app.connectors.sources.gitlab.runtime import RuntimeHelper

pytestmark = pytest.mark.anyio

_FILE = b"print(1)\n"


class Transport:
    """GitLab's raw endpoint answering with the next scripted (status, headers, body), the last one from then on."""

    def __init__(self, answers: list[tuple[int, dict[str, str], Any]]) -> None:
        self.answers, self.urls = list(answers), []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.urls.append(str(request.url))
        status, headers, body = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(body, bytes):
            return httpx.Response(status, headers={"Content-Length": str(len(body)), **headers}, content=body)
        return httpx.Response(status, headers=headers, json=body)


def _rest_world(answers: list[tuple[int, dict[str, str], Any]], fake_time: FakeTime) -> tuple[MagicMock, Transport]:
    transport = Transport(answers)
    c = make_mock_connector()
    ds = GitLabDataSource(MagicMock())
    ds.token = "token"
    ds._http_client = httpx.AsyncClient(transport=httpx.MockTransport(transport.handle))
    c.data_source = ds
    c.external_client = None
    _runtime(c, fake_time)
    return c, transport


def _record() -> MagicMock:
    record = MagicMock(spec=CodeFileRecord)
    record.id = "rec-1"
    record.record_type = RecordType.CODE_FILE.value
    record.record_name = "a.py"
    record.mime_type = "text/x-python"
    record.external_record_id = "ext-1"
    record.weburl = "https://gitlab.com/acme/big-repo/-/blob/HEAD/src/a.py"
    record.file_path = "src/a.py"
    record.external_record_group_id = "7-code-repository"
    record.commit_sha = None
    return record


def _helper(c: MagicMock) -> StreamingHelper:
    c.repos = ReposSync(c)
    return StreamingHelper(c)


def _spent(reset_in: float = 40.0) -> dict[str, str]:
    return {"RateLimit-Remaining": "0", "RateLimit-Reset": str(int(time.time() + reset_in))}


async def _indexing_stream(helper: StreamingHelper, record: MagicMock) -> bytes:
    with streaming_for_indexing():
        response = await helper.stream_record(record)
        return b"".join([chunk async for chunk in response.body_iterator])  # type: ignore[attr-defined]


class TestSpentQuota:
    async def test_spent_quota_pauses_connector(self, fake_time: FakeTime) -> None:
        """Quota spent, reset in 40 s: the 429 for indexing says it holds for the whole connector, no later than the reset."""
        c, transport = _rest_world([(429, _spent(40), {"message": "Retry later"})], fake_time)
        helper = _helper(c)
        try:
            with pytest.raises(HTTPException) as raised:
                await _indexing_stream(helper, _record())
        finally:
            c.runtime.shutdown()
            await c.data_source.aclose()

        exc = raised.value
        assert exc.status_code == 429
        assert exc.headers[SOURCE_PAUSED_SCOPE_HEADER] == SOURCE_PAUSED_SCOPE_CONNECTOR
        assert 1 <= int(exc.headers["Retry-After"]) <= 41

    async def test_a_paused_connector_sends_no_request_for_the_next_record(
        self, fake_time: FakeTime,
    ) -> None:
        """Until the reset every code file is answered with the pause at once: GitLab is not asked again."""
        c, transport = _rest_world([(429, _spent(40), {"message": "Retry later"})], fake_time)
        helper = _helper(c)
        try:
            with pytest.raises(HTTPException):
                await _indexing_stream(helper, _record())
            sent = len(transport.urls)
            for _ in range(5):
                with pytest.raises(HTTPException) as again:
                    await _indexing_stream(helper, _record())
                assert again.value.headers[SOURCE_PAUSED_SCOPE_HEADER] == SOURCE_PAUSED_SCOPE_CONNECTOR
        finally:
            c.runtime.shutdown()
            await c.data_source.aclose()

        assert len(transport.urls) == sent

    async def test_the_pause_ends_with_the_window(self, fake_time: FakeTime) -> None:
        c, transport = _rest_world([(429, _spent(40), {"message": "Retry later"})] * 2 + [(200, {"RateLimit-Remaining": "1999"}, _FILE)], fake_time)
        helper = _helper(c)
        try:
            with pytest.raises(HTTPException):
                await _indexing_stream(helper, _record())
            assert c.runtime.paused_for() is not None
            fake_time.now += 3600
            assert c.runtime.paused_for() is None
            body = await _indexing_stream(helper, _record())
        finally:
            c.runtime.shutdown()
            await c.data_source.aclose()

        assert body == b"print(1)\n"

    async def test_endpoint_429_is_record_only(self, fake_time: FakeTime) -> None:
        """A 429 while requests remain (one endpoint's limit) is retried for that record: no pause of the others."""
        c, transport = _rest_world(
            [(429, {"Retry-After": "300", "RateLimit-Remaining": "1500"}, {"message": "Retry later"})], fake_time,
        )
        helper = _helper(c)
        try:
            with pytest.raises(HTTPException) as raised:
                await _indexing_stream(helper, _record())
            assert c.runtime.paused_for() is None
            sent = len(transport.urls)
            with pytest.raises(HTTPException):          # the next record is still sent: nothing holds it
                await _indexing_stream(helper, _record())
        finally:
            c.runtime.shutdown()
            await c.data_source.aclose()

        assert raised.value.status_code == 429
        assert raised.value.headers["Retry-After"] == "300"
        assert SOURCE_PAUSED_SCOPE_HEADER not in raised.value.headers
        assert len(transport.urls) > sent

    async def test_user_stream_exempt(self, fake_time: FakeTime) -> None:
        """A person opening a file is never refused for the connector's spent quota: the request is sent."""
        c, transport = _rest_world([(200, {"RateLimit-Remaining": "1999"}, _FILE)], fake_time)
        c.runtime._quota_spent_until = fake_time.now + 600
        helper = _helper(c)
        try:
            response = await helper.stream_record(_record())
            body = b"".join([chunk async for chunk in response.body_iterator])  # type: ignore[attr-defined]
        finally:
            c.runtime.shutdown()
            await c.data_source.aclose()

        assert body == b"print(1)\n"
        assert len(transport.urls) == 1

    async def test_user_stream_429_carries_no_connector_pause(
        self, fake_time: FakeTime,
    ) -> None:
        c, _transport = _rest_world([(429, _spent(40), {"message": "Retry later"})], fake_time)
        helper = _helper(c)
        try:
            response = await helper.stream_record(_record())
            with pytest.raises(HTTPException) as raised:
                async for _ in response.body_iterator:  # type: ignore[attr-defined]
                    pass
        finally:
            c.runtime.shutdown()
            await c.data_source.aclose()

        assert raised.value.status_code == 429
        assert SOURCE_PAUSED_SCOPE_HEADER not in (raised.value.headers or {})

    @pytest.mark.parametrize("reset", [
        None, "soon", "", "-5", "inf", "-inf", "nan", "1e20", "1797448920000",
        str(int(time.time()) + 365 * 24 * 3600), str(int(time.time()) - 3600),
    ], ids=["none", "word", "empty", "past-5", "inf", "-inf", "nan", "1e20", "ms-epoch", "year-ahead", "hour-ago"])
    async def test_bad_reset_header(
        self, reset: str | None, fake_time: FakeTime,
    ) -> None:
        """No usable reset (missing, not a number, not finite, a millisecond epoch, a year away, in the past): the
        pause falls back to the default 60 s, never 0, negative, infinite or unbounded, and nothing raises."""
        headers = {"RateLimit-Remaining": "0"}
        if reset is not None:
            headers["RateLimit-Reset"] = reset
        c, _transport = _rest_world([(429, headers, {"message": "Retry later"})], fake_time)
        helper = _helper(c)
        try:
            with pytest.raises(HTTPException) as raised:
                await _indexing_stream(helper, _record())
            held_for = c.runtime.paused_for()
        finally:
            c.runtime.shutdown()
            await c.data_source.aclose()

        assert raised.value.headers[SOURCE_PAUSED_SCOPE_HEADER] == SOURCE_PAUSED_SCOPE_CONNECTOR
        assert 1 <= int(raised.value.headers["Retry-After"]) <= 60
        assert held_for is not None and 0 < held_for <= 61

    @pytest.mark.parametrize("retry_after", ["inf", "Infinity", "1e400", "1e20"])
    @pytest.mark.parametrize("remaining", [None, "0", "5"])
    @pytest.mark.parametrize("indexing", [True, False])
    async def test_an_absurd_retry_after_is_bounded(
        self, retry_after: str, remaining: str | None, indexing: bool, fake_time: FakeTime,
    ) -> None:
        """``Retry-After: inf`` (``1e400`` also parses to inf): indexing gets a bounded refusal (a pause 1..120 s, else at most
        an hour), a person a mapped one. Never an OverflowError, a pause past a window, or a wait the connector would sit out."""
        headers = {"Retry-After": retry_after}
        if remaining is not None:
            headers.update({"RateLimit-Remaining": remaining, "RateLimit-Reset": str(int(time.time() + 40))})
        c, _transport = _rest_world([(429, headers, {"message": "x"})], fake_time)
        helper = _helper(c)
        try:
            with pytest.raises((HTTPException, httpx.HTTPStatusError)) as raised:
                if indexing:
                    await _indexing_stream(helper, _record())
                else:
                    response = await helper.stream_record(_record())
                    b"".join([chunk async for chunk in response.body_iterator])  # type: ignore[attr-defined]
            paused = c.runtime.paused_for()
            sleeps = list(fake_time.waits)
        finally:
            c.runtime.shutdown()
            await c.data_source.aclose()

        exc = raised.value
        status = exc.status_code if isinstance(exc, HTTPException) else exc.response.status_code
        assert status == 429
        assert paused is None or paused <= 61
        if isinstance(exc, HTTPException) and exc.headers and "Retry-After" in exc.headers:
            # A pause is at most the pacing cap; a plain 429 passes the server's wait, never more than a window.
            assert 1 <= int(exc.headers["Retry-After"]) <= (120 if SOURCE_PAUSED_SCOPE_HEADER in exc.headers else 3600)
        assert all(w <= 120 for w in sleeps)

    async def test_the_pause_is_capped_at_the_pacing_limit(self, fake_time: FakeTime) -> None:
        """A window that ends in an hour is real (self-managed), but ``Retry-After`` never says more than 120 s: the
        indexer asks again then, and the connector holds it again if the quota is still spent."""
        c, _transport = _rest_world([(429, _spent(3600), {"message": "Retry later"})], fake_time)
        helper = _helper(c)
        try:
            with pytest.raises(HTTPException) as raised:
                await _indexing_stream(helper, _record())
        finally:
            c.runtime.shutdown()
            await c.data_source.aclose()

        assert int(raised.value.headers["Retry-After"]) == 120

    async def test_an_answer_with_requests_left_ends_the_pause(self, fake_time: FakeTime) -> None:
        """The pause is the last answer's word: a call that sees requests left (here, a person's read) lifts it."""
        c, transport = _rest_world(
            [(429, _spent(40), {"message": "Retry later"})] * 2
            + [(200, {"RateLimit-Remaining": "1999", "RateLimit-Reset": str(int(time.time() + 50))}, _FILE)], fake_time,
        )
        helper = _helper(c)
        try:
            with pytest.raises(HTTPException):
                await _indexing_stream(helper, _record())
            assert c.runtime.paused_for() is not None
            response = await helper.stream_record(_record())          # a person: sent, and answered with quota left
            assert b"".join([chunk async for chunk in response.body_iterator]) == _FILE  # type: ignore[attr-defined]
            lifted = c.runtime.paused_for()
            sent = len(transport.urls)
            body = await _indexing_stream(helper, _record())
        finally:
            c.runtime.shutdown()
            await c.data_source.aclose()

        assert lifted is None
        assert body == _FILE and len(transport.urls) == sent + 1

    async def test_an_attachment_429_with_nothing_left_arms_the_pause(self, fake_time: FakeTime) -> None:
        """An attachment is read outside the runtime; its spent-quota 429 holds the next record all the same."""
        from app.connectors.sources.gitlab.attachments import AttachmentsHelper

        c, transport = _rest_world([(429, _spent(40), {"message": "Retry later"})], fake_time)
        c.attachments = AttachmentsHelper(c)
        helper = _helper(c)
        attachment = MagicMock()
        attachment.id = "att-1"
        attachment.record_type = RecordType.FILE.value
        attachment.record_name = "spec.pdf"
        attachment.mime_type = "application/pdf"
        attachment.external_record_id = "ext-att"
        attachment.weburl = "https://gitlab.com/api/v4/projects/7/uploads/0123456789abcdef0123456789abcdef/spec.pdf"
        try:
            with pytest.raises(HTTPException) as raised:
                await _indexing_stream(helper, attachment)
            sent = len(transport.urls)
            with pytest.raises(HTTPException) as again:
                await _indexing_stream(helper, _record())
        finally:
            c.runtime.shutdown()
            await c.data_source.aclose()

        assert raised.value.status_code == 429, raised.value.detail
        assert raised.value.headers[SOURCE_PAUSED_SCOPE_HEADER] == SOURCE_PAUSED_SCOPE_CONNECTOR
        assert again.value.headers[SOURCE_PAUSED_SCOPE_HEADER] == SOURCE_PAUSED_SCOPE_CONNECTOR
        assert len(transport.urls) == sent


class TestRuntimeQuotaState:
    @pytest.mark.parametrize(("remaining", "reset_in", "expected"), [
        (0, 40.0, 40.0), (0, None, 60.0), (0, 0.0, 60.0), (0, -3.0, 60.0), (0, float("inf"), 60.0),
        (0, float("nan"), 60.0), (0, 1e20, 60.0), (0, 1.7e12, 60.0), (0, 3600.0, 3600.0),
        (1, 40.0, None), (None, 40.0, None), (500, 10.0, None),
    ])
    def test_only_an_answer_with_nothing_left_spends_the_quota(
        self, remaining: int | None, reset_in: float | None, expected: float | None,
    ) -> None:
        runtime = _bare_runtime()
        runtime._note_window(remaining, reset_in)
        if expected is None:
            assert runtime.paused_for() is None and runtime.paused_until() is None
        else:
            assert runtime.paused_for() == pytest.approx(expected)
            assert runtime.paused_until() == pytest.approx(time.time() + expected, abs=2)

    def test_an_answer_with_requests_left_lifts_it(self) -> None:
        runtime = _bare_runtime()
        runtime._note_window(0, 50.0)
        runtime._note_window(1000, 50.0)
        assert runtime.paused_for() is None

    def test_a_later_spent_answer_never_shortens_the_pause(self) -> None:
        runtime = _bare_runtime()
        runtime._note_window(0, 50.0)
        runtime._note_window(0, 5.0)
        assert runtime.paused_for() == pytest.approx(50.0)


def _bare_runtime() -> RuntimeHelper:
    from app.connectors.sources.gitlab.runtime import RuntimeHelper

    c = make_mock_connector()
    c.connector_id = "gitlab-conn-1"
    runtime = RuntimeHelper(c)
    runtime._monotonic = lambda: 1000.0
    return runtime
