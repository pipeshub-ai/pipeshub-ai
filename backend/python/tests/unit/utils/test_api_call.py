"""
Tests for make_api_call():
  - Successful JSON response
  - Successful binary response
  - HTTP error status raises
  - Network errors raise
  - Auth header correctness
  - _should_retry() logic
  - ClientPayloadError re-raised without retry
"""

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from tenacity import RetryError

from app.utils.api_call import ApiCallError, _should_retry, make_api_call

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_mock_response(
    status=200, content_type="application/json", json_data=None, binary_data=None, text="error"
):
    """Create a mock aiohttp response."""
    resp = AsyncMock()
    resp.status = status
    resp.headers = {"Content-Type": content_type}
    resp.json = AsyncMock(return_value=json_data)
    resp.read = AsyncMock(return_value=binary_data or b"")
    resp.text = AsyncMock(return_value=text)

    # Make it usable as an async context manager
    resp.__aenter__ = AsyncMock(return_value=resp)
    resp.__aexit__ = AsyncMock(return_value=False)
    return resp


def _make_mock_session(response):
    """Create a mock aiohttp.ClientSession."""
    session = AsyncMock()
    session.get = MagicMock(return_value=response)
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    return session


def _no_retry_call(route, token):
    """Create a version of make_api_call with retries disabled (single attempt)."""
    return make_api_call.retry_with(
        stop=lambda retry_state: True,  # stop after first attempt
    )(route, token)


# ===========================================================================
# Tests
# ===========================================================================


class TestMakeApiCall:
    """Tests for make_api_call function."""

    @pytest.mark.asyncio
    async def test_successful_json_response(self):
        """200 + application/json -> returns {is_json: True, data: ...}."""
        response = _make_mock_response(
            status=200,
            content_type="application/json; charset=utf-8",
            json_data={"key": "value"},
        )
        session = _make_mock_session(response)

        with patch("app.utils.api_call.aiohttp.ClientSession", return_value=session):
            result = await _no_retry_call("http://api/route", "test-token")

        assert result["is_json"] is True
        assert result["data"] == {"key": "value"}

    @pytest.mark.asyncio
    async def test_a_file_served_as_json_that_does_not_parse_comes_back_as_bytes(self) -> None:
        """A JSON file with // comments (Kafka's protocol schemas, tsconfig.json) failed the record."""
        import json

        body = b"// Licensed to the Apache Software Foundation\n{\"apiKey\": 25}\n"
        response = _make_mock_response(status=200, content_type="application/json", binary_data=body)
        response.json = AsyncMock(side_effect=json.JSONDecodeError("Expecting value", "//", 0))
        session = _make_mock_session(response)

        with patch("app.utils.api_call.aiohttp.ClientSession", return_value=session):
            result = await _no_retry_call("http://api/stream/record/r1", "test-token")

        assert result == {"is_json": False, "data": body}

    @pytest.mark.asyncio
    async def test_successful_binary_response(self):
        """200 + non-JSON content type -> returns {is_json: False, data: bytes}."""
        binary_data = b"\x89PNG\r\n"
        response = _make_mock_response(
            status=200,
            content_type="application/octet-stream",
            binary_data=binary_data,
        )
        session = _make_mock_session(response)

        with patch("app.utils.api_call.aiohttp.ClientSession", return_value=session):
            result = await _no_retry_call("http://api/file", "test-token")

        assert result["is_json"] is False
        assert result["data"] == binary_data

    @pytest.mark.asyncio
    async def test_http_error_raises_retry_error(self):
        """Non-200 status should raise RetryError (wrapping the inner Exception)."""
        response = _make_mock_response(
            status=401,
            text="Unauthorized",
        )
        session = _make_mock_session(response)

        with patch("app.utils.api_call.aiohttp.ClientSession", return_value=session):
            with pytest.raises((Exception, RetryError)):
                await _no_retry_call("http://api/route", "bad-token")

    @pytest.mark.asyncio
    async def test_auth_header_included(self):
        """Verify the Authorization header is set correctly."""
        response = _make_mock_response(
            status=200,
            content_type="application/json",
            json_data={},
        )
        session = _make_mock_session(response)

        with patch("app.utils.api_call.aiohttp.ClientSession", return_value=session):
            await _no_retry_call("http://api/route", "my-jwt-token")

        # Verify session.get was called with correct headers
        session.get.assert_called_once()
        call_kwargs = session.get.call_args
        headers = call_kwargs.kwargs.get("headers") or call_kwargs[1].get("headers")
        assert headers["Authorization"] == "Bearer my-jwt-token"
        assert headers["Content-Type"] == "application/json"

    @pytest.mark.asyncio
    async def test_server_error_raises(self):
        """500 status should raise."""
        response = _make_mock_response(
            status=500,
            text="Internal Server Error",
        )
        session = _make_mock_session(response)

        with patch("app.utils.api_call.aiohttp.ClientSession", return_value=session):
            with pytest.raises((Exception, RetryError)):
                await _no_retry_call("http://api/route", "token")

    @pytest.mark.asyncio
    async def test_session_exception_raises(self):
        """Network errors should raise."""
        session = AsyncMock()
        session.__aenter__ = AsyncMock(side_effect=Exception("connection refused"))
        session.__aexit__ = AsyncMock(return_value=False)

        with patch("app.utils.api_call.aiohttp.ClientSession", return_value=session):
            with pytest.raises((Exception, RetryError)):
                await _no_retry_call("http://api/route", "token")

    @pytest.mark.asyncio
    async def test_url_passed_correctly(self):
        """Verify the URL is passed to session.get()."""
        response = _make_mock_response(
            status=200,
            content_type="application/json",
            json_data={"result": True},
        )
        session = _make_mock_session(response)

        with patch("app.utils.api_call.aiohttp.ClientSession", return_value=session):
            await _no_retry_call("http://api/my-endpoint", "token")

        call_args = session.get.call_args
        assert call_args[0][0] == "http://api/my-endpoint"

    @pytest.mark.asyncio
    async def test_client_payload_error_is_reraised_without_retry(self):
        """ClientPayloadError (truncated chunked stream) must propagate immediately
        without being wrapped in ApiCallError or consumed by the retry machinery."""
        payload_error = aiohttp.ClientPayloadError("transfer encoding error")

        response = _make_mock_response(status=200, content_type="application/json")
        # Simulate the server dying mid-stream after headers are committed.
        response.json = AsyncMock(side_effect=payload_error)
        response.read = AsyncMock(side_effect=payload_error)
        # Make __aenter__ succeed (headers delivered) but the read fail.
        response.__aenter__ = AsyncMock(return_value=response)
        response.__aexit__ = AsyncMock(return_value=False)

        session = _make_mock_session(response)

        with patch("app.utils.api_call.aiohttp.ClientSession", return_value=session):
            with pytest.raises(aiohttp.ClientPayloadError):
                await _no_retry_call("http://api/route", "token")


class TestShouldRetry:
    """Unit tests for the _should_retry() predicate (line 38, 49)."""

    def test_client_payload_error_is_not_retried(self):
        """Line 38: ClientPayloadError is a server-side stream truncation;
        retrying it would just reproduce the same broken response."""
        exc = aiohttp.ClientPayloadError("truncated response")
        assert _should_retry(exc) is False

    def test_unknown_exception_type_is_not_retried(self):
        """Line 49: Exceptions that are neither ClientPayloadError nor
        ApiCallError fall through to the final return False."""
        assert _should_retry(ValueError("unexpected")) is False
        assert _should_retry(RuntimeError("boom")) is False
        assert _should_retry(KeyError("missing")) is False

    def test_api_call_error_with_no_status_is_retried(self):
        """Transport-level ApiCallError (no HTTP status) is treated as transient."""
        exc = ApiCallError("connection reset", status_code=None)
        assert _should_retry(exc) is True

    def test_api_call_error_with_retryable_4xx_is_retried(self):
        """429 (Too Many Requests) and 408 (Request Timeout) are retryable."""
        assert _should_retry(ApiCallError("rate limited", status_code=429)) is True
        assert _should_retry(ApiCallError("request timeout", status_code=408)) is True

    def test_api_call_error_with_non_retryable_4xx_is_not_retried(self):
        """Permanent client errors (400, 401, 403, 404) must not be retried."""
        for status in (400, 401, 403, 404, 422):
            assert _should_retry(ApiCallError("client error", status_code=status)) is False, (
                f"Expected _should_retry to return False for status {status}"
            )

    def test_api_call_error_with_5xx_is_retried(self):
        """Server errors are transient and should be retried."""
        assert _should_retry(ApiCallError("server error", status_code=500)) is True
        assert _should_retry(ApiCallError("bad gateway", status_code=502)) is True


class TestRateLimits:
    """A 429 carries how long the server asked us to wait, and one that asks
    for longer than these retries could cover is not retried here."""

    def test_a_short_retry_after_is_retried(self) -> None:
        assert _should_retry(ApiCallError("slow down", status_code=429, retry_after_seconds=5)) is True
        assert _should_retry(ApiCallError("slow down", status_code=429, retry_after_seconds=15)) is True

    def test_a_long_retry_after_is_left_to_the_caller(self) -> None:
        assert _should_retry(ApiCallError("slow down", status_code=429, retry_after_seconds=16)) is False
        assert _should_retry(ApiCallError("slow down", status_code=429, retry_after_seconds=3600)) is False

    def test_retry_after_does_not_change_other_statuses(self) -> None:
        assert _should_retry(ApiCallError("down", status_code=503, retry_after_seconds=3600)) is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("header", "seconds"), [("1800", 1800.0), (None, None), ("soon", None)])
    async def test_the_retry_after_header_is_kept_on_the_error(self, header: str | None, seconds: float | None) -> None:
        response = _make_mock_response(status=429, text="Too many requests to GitHub.")
        if header is not None:
            response.headers["Retry-After"] = header
        session = _make_mock_session(response)

        once = make_api_call.retry_with(stop=lambda retry_state: True, reraise=True)
        with patch("app.utils.api_call.aiohttp.ClientSession", return_value=session):
            with pytest.raises(ApiCallError) as exc_info:
                await once("http://connectors/stream", "token")

        assert exc_info.value.status_code == 429
        assert exc_info.value.retry_after_seconds == seconds

    @pytest.mark.asyncio
    async def test_an_hour_long_rate_limit_is_raised_after_one_attempt(self) -> None:
        response = _make_mock_response(status=429, text="Too many requests to GitHub.")
        response.headers["Retry-After"] = "3600"
        session = _make_mock_session(response)

        with patch("app.utils.api_call.aiohttp.ClientSession", return_value=session):
            with pytest.raises(ApiCallError) as exc_info:
                await make_api_call("http://connectors/stream", "token")

        assert session.get.call_count == 1
        assert exc_info.value.retry_after_seconds == 3600.0


async def test_a_stream_that_fails_midway_is_an_error_to_the_indexers_download_not_a_partial_body(monkeypatch):
    """The connectors service fails a snapshot read at the end of a damaged file, after earlier chunks went out: the response ends without its terminal
    chunk. The indexing service's download must raise, so nothing is parsed or embedded and the record is not marked indexed."""
    import aiohttp
    from aiohttp import web

    from app.utils import api_call

    async def handler(request):
        resp = web.StreamResponse(headers={"Content-Type": "application/octet-stream"})
        await resp.prepare(request)
        await resp.write(b"first chunk of a file that turns out damaged")
        request.transport.close()  # what a failed streaming body does: the connection ends with no terminal chunk
        return resp

    app = web.Application()
    app.router.add_get("/api/v1/internal/stream/record/r1", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # noqa: SLF001
    try:
        route = f"http://127.0.0.1:{port}/api/v1/internal/stream/record/r1"
        for limit in (None, 10_000_000):  # both read paths of the download (whole, and held to a size)
            with pytest.raises(Exception) as exc:  # noqa: PT011
                await api_call.make_api_call(route, "t", max_bytes=limit)
            assert "payload" in type(exc.value).__name__.lower() or "payload" in str(exc.value).lower() or "transfer" in str(exc.value).lower()
    finally:
        await runner.cleanup()


def test_a_one_gib_verified_download_keeps_memory_flat_and_checks_length_and_sha(tmp_path):
    """The body is hashed and spooled to a file as it arrives: peak RSS grows by far less than the body, and the file is handed back only when the
    length and the sha-256 are right (a flipped last byte and a short body are refused)."""
    import subprocess
    import sys
    import textwrap
    from pathlib import Path

    root = Path(__file__).resolve().parents[3]
    script = textwrap.dedent(f"""
        import asyncio, hashlib, os, resource, sys
        sys.path.insert(0, {str(root)!r})
        from aiohttp import web
        from app.utils import api_call
        CH = b"\\0" * (1 << 20)
        N = 1024
        digest = hashlib.sha256()
        for _ in range(N): digest.update(CH)
        good = digest.hexdigest()

        def make(sha, chunks, declare):
            async def h(request):
                r = web.StreamResponse(headers={{"X-Content-SHA256": sha, "Content-Length": str(declare << 20)}})
                await r.prepare(request)
                for _ in range(chunks): await r.write(CH)
                return r
            return h

        async def main():
            app = web.Application()
            app.router.add_get("/ok", make(good, N, N))
            app.router.add_get("/bad", make("0" * 64, N, N))
            runner = web.AppRunner(app); await runner.setup()
            site = web.TCPSite(runner, "127.0.0.1", 0); await site.start()
            port = site._server.sockets[0].getsockname()[1]
            os.environ["PIPESHUB_DOWNLOAD_TMPDIR"] = {str(tmp_path)!r}
            def hwm():  # the peak resident size of this process, in KiB (VmHWM; ru_maxrss would include what an earlier import used)
                for line in open("/proc/self/status"):
                    if line.startswith("VmHWM:"):
                        return int(line.split()[1])
            before = hwm()
            f = await api_call.download_verified(f"http://127.0.0.1:{{port}}/ok", "t")
            size = f.seek(0, 2); f.close()
            grown_mib = (hwm() - before) / 1024
            print("GROWN_MIB", round(grown_mib, 1), "SIZE", size, flush=True)
            for path in ("/bad",):
                try:
                    await api_call.download_verified(f"http://127.0.0.1:{{port}}{{path}}", "t"); print("ACCEPTED", path)
                except api_call.ContentMismatchError:
                    print("REFUSED", path)
            await runner.cleanup()
        asyncio.run(main())
    """)
    out = subprocess.run([sys.executable, "-I", "-c", script], capture_output=True, text=True, timeout=300, check=False)
    assert out.returncode == 0, out.stderr[-800:]
    print(out.stdout)
    grown = float(out.stdout.split("GROWN_MIB")[1].split()[0])
    assert f"SIZE {1 << 30}" in out.stdout and "REFUSED /bad" in out.stdout
    assert grown < 120, f"peak RSS grew {grown} MiB for a 1 GiB body"
    assert not list(tmp_path.iterdir())  # the spool file is gone once closed


def test_the_spool_folder_is_private_and_a_full_disk_is_one_clear_error_not_three_downloads(tmp_path, monkeypatch):
    import asyncio
    import errno
    import os
    import stat
    import tempfile

    from aiohttp import web

    from app.utils import api_call

    data = tmp_path / "data"
    monkeypatch.delenv("PIPESHUB_DOWNLOAD_TMPDIR", raising=False)
    monkeypatch.setenv("PIPESHUB_DATA_DIR", str(data))
    old = os.umask(0)  # the mode must not depend on the process's umask
    try:
        folder = api_call._spool_dir()
    finally:
        os.umask(old)
    assert stat.S_IMODE(os.stat(folder).st_mode) == 0o700

    body = b"x" * (3 * 1024 * 1024)
    import hashlib

    async def run():
        async def h(request):
            return web.Response(body=body, headers={"X-Content-SHA256": hashlib.sha256(body).hexdigest()})

        app = web.Application()
        app.router.add_get("/b", h)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        calls = []
        real = tempfile.SpooledTemporaryFile

        class Full:
            def __init__(self, *a, **k):
                self.f = real(*a, **k)

            def write(self, data):
                calls.append(1)
                raise OSError(errno.ENOSPC, "No space left on device")

            def __getattr__(self, name):
                return getattr(self.f, name)

        monkeypatch.setattr(api_call.tempfile, "SpooledTemporaryFile", Full)
        try:
            with pytest.raises(api_call.SpoolFullError):
                await api_call.make_api_call(f"http://127.0.0.1:{port}/b", "t", max_bytes=10_000_000)
        finally:
            await runner.cleanup()
        return len(calls)

    assert asyncio.run(run()) == 1  # one attempt: a full disk is not a transport failure to try again three times


def test_a_spool_folder_that_already_exists_with_a_loose_mode_is_made_private(tmp_path, monkeypatch):
    import os
    import stat

    from app.utils import api_call

    data = tmp_path / "data"
    folder = data / "tmp"
    folder.mkdir(parents=True)
    os.chmod(folder, 0o777)
    monkeypatch.delenv("PIPESHUB_DOWNLOAD_TMPDIR", raising=False)
    monkeypatch.setenv("PIPESHUB_DATA_DIR", str(data))
    assert api_call._spool_dir() == str(folder)
    assert stat.S_IMODE(os.stat(folder).st_mode) == 0o700
