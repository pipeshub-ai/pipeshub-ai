"""Tests for stream-record error mapping.

Covers the two guarantees this change exists for:
  1. a source failure reaches the client as its own status, not a blanket 500
     or a hardcoded 404;
  2. that status is still settable when the connector calls the source lazily
     inside the stream body.
"""

import asyncio
from collections.abc import AsyncGenerator

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient

from app.connectors.core.base.error.stream_errors import (
    SOURCE_OUTAGE_HEADER,
    SOURCE_REFUSAL_HEADER,
    connection_failure,
    connector_not_ready,
    extract_source_status,
    is_source_outage,
    map_source_status,
    not_downloadable,
    not_found_at_source,
    outage_status_for,
    raise_for_stream_fetch,
    to_internal_service_error,
    to_stream_error,
)
from app.utils.streaming import create_stream_record_response, start_streaming_response


class TestMapSourceStatus:
    @pytest.mark.parametrize(
        ("source_status", "expected"),
        [
            (401, 409),  # reconnect — deliberately NOT 401, see below
            (403, 403),
            (404, 404),
            (410, 404),
            (429, 429),
            (400, 422),
            (500, 502),
            (503, 502),
            (504, 504),
        ],
    )
    def test_status_mapping(self, source_status: int, expected: int) -> None:
        assert map_source_status(source_status, connector="Acme").status_code == expected

    def test_source_401_never_surfaces_as_401(self) -> None:
        """A 401 from us makes the frontend interceptor refresh-then-logout, so a
        dead *connector* token must not be reported as our session expiring."""
        err = map_source_status(401, connector="Google Drive")
        assert err.status_code == 409
        assert "Reconnect" in err.detail

    def test_rate_limit_forwards_retry_after(self) -> None:
        assert map_source_status(429, connector="Slack", retry_after="30").headers == {
            SOURCE_REFUSAL_HEADER: "1", "Retry-After": "30"
        }

    def test_retry_after_ignored_for_other_statuses(self) -> None:
        assert "Retry-After" not in map_source_status(404, connector="Slack", retry_after="30").headers

    @pytest.mark.parametrize("status", [None, "403", object(), True])
    def test_unusable_status_falls_back_to_500(self, status: object) -> None:
        """SDKs hand back all sorts of things; the error path must not itself raise."""
        err = map_source_status(status, connector="Acme")  # type: ignore[arg-type]
        assert err.status_code == 500

    def test_message_reads_without_a_connector_name(self) -> None:
        assert "the source" in map_source_status(404).detail


class TestRaiseForStreamFetch:
    def test_success_with_payload_returns(self) -> None:
        raise_for_stream_fetch(
            success=True, has_payload=True, connector="Acme"
        )

    def test_success_empty_payload_is_404(self) -> None:
        with pytest.raises(HTTPException) as exc_info:
            raise_for_stream_fetch(
                success=True, has_payload=False, connector="Acme"
            )
        assert exc_info.value.status_code == 404
        assert "no longer exists" in exc_info.value.detail

    def test_failure_with_status_is_mapped(self) -> None:
        with pytest.raises(HTTPException) as exc_info:
            raise_for_stream_fetch(
                success=False,
                has_payload=False,
                connector="Acme",
                status=403,
            )
        assert exc_info.value.status_code == 403

    @pytest.mark.parametrize("retry_after", [1800, "1800"])
    def test_rate_limit_carries_retry_after(self, retry_after: int | str) -> None:
        with pytest.raises(HTTPException) as exc_info:
            raise_for_stream_fetch(
                success=False,
                has_payload=False,
                connector="GitHub",
                status=429,
                retry_after=retry_after,
            )
        assert exc_info.value.status_code == 429
        assert exc_info.value.headers == {SOURCE_REFUSAL_HEADER: "1", "Retry-After": "1800"}

    def test_failure_without_status_raises_runtime_error(self) -> None:
        """No proven status must not invent a 404 — to_stream_error maps this to 500."""
        with pytest.raises(RuntimeError, match="rate limited"):
            raise_for_stream_fetch(
                success=False,
                has_payload=False,
                connector="Acme",
                message="rate limited",
            )


class TestToStreamError:
    def test_refresh_token_invalid_means_reconnect(self) -> None:
        class RefreshTokenInvalidError(Exception):
            pass

        err = to_stream_error(RefreshTokenInvalidError("dead"), connector="Dropbox")
        assert err.status_code == 409

    def test_connector_init_error_keeps_its_user_facing_message(self) -> None:
        class ConnectorInitError(Exception):
            pass

        err = to_stream_error(ConnectorInitError("Missing client secret"))
        assert err.status_code == 409
        assert err.detail == "Missing client secret"

    def test_api_call_error_uses_its_status(self) -> None:
        from app.utils.api_call import ApiCallError

        assert to_stream_error(ApiCallError("nope", status_code=404)).status_code == 404

    def test_timeout_maps_to_gateway_timeout(self) -> None:
        assert to_stream_error(asyncio.TimeoutError()).status_code == 504

    def test_existing_http_exception_passes_through(self) -> None:
        original = HTTPException(status_code=418, detail="teapot")
        assert to_stream_error(original) is original

    @pytest.mark.parametrize(
        ("headers", "retry_after"),
        [({"X-RateLimit-Remaining": "0"}, None), ({"Retry-After": "60"}, "60")],
    )
    def test_github_style_rate_limited_403_is_429(self, headers: dict, retry_after: str | None) -> None:
        """GitHub rate-limits with 403; read as 403 it fails the record as "access denied"."""
        import httpx

        request = httpx.Request("GET", "https://github.com/user-attachments/files/1/a.pdf")
        response = httpx.Response(403, headers=headers, request=request)
        exc = httpx.HTTPStatusError("403", request=request, response=response)

        err = to_stream_error(exc, connector="GitHub")
        assert err.status_code == 429
        assert (err.headers or {}).get("Retry-After") == retry_after

    def test_plain_403_stays_forbidden(self) -> None:
        import httpx

        request = httpx.Request("GET", "https://github.com/user-attachments/files/1/a.pdf")
        response = httpx.Response(403, headers={"X-RateLimit-Remaining": "4999"}, request=request)
        exc = httpx.HTTPStatusError("403", request=request, response=response)

        assert to_stream_error(exc, connector="GitHub").status_code == 403

    def test_unknown_error_does_not_leak_the_message(self) -> None:
        """Exception text can carry tokens, signed URLs and internal hostnames."""
        err = to_stream_error(RuntimeError("token=sk-secret host=internal.local"))
        assert err.status_code == 500
        assert "sk-secret" not in err.detail
        assert "internal.local" not in err.detail


class TestExtractSourceStatus:
    """Each SDK hides the status somewhere different; connectors rely on this
    so they don't each need their own translation."""

    def test_googleapiclient_shape(self) -> None:
        class Resp:
            status = 403

        class HttpError(Exception):
            resp = Resp()

        assert extract_source_status(HttpError()) == 403

    def test_msgraph_shape(self) -> None:
        class ODataError(Exception):
            response_status_code = 401

        assert to_stream_error(ODataError()).status_code == 409

    def test_box_shape(self) -> None:
        class Info:
            status_code = 404

        class BoxAPIError(Exception):
            response_info = Info()

        assert extract_source_status(BoxAPIError()) == 404

    def test_botocore_shape(self) -> None:
        class BotoError(Exception):
            response = {"ResponseMetadata": {"HTTPStatusCode": 429}}

        assert extract_source_status(BotoError()) == 429

    def test_no_status_available(self) -> None:
        assert extract_source_status(RuntimeError("boom")) is None

    def test_bogus_status_is_rejected(self) -> None:
        class Weird(Exception):
            status_code = 9999

        assert extract_source_status(Weird()) is None


class TestSmallHelpers:
    def test_connector_not_ready_is_409_not_404(self) -> None:
        """An uninitialised connector must not be reported as a missing file."""
        assert connector_not_ready("Box").status_code == 409

    def test_not_found_at_source(self) -> None:
        assert not_found_at_source("Box").status_code == 404

    def test_not_downloadable(self) -> None:
        assert not_downloadable("nope", connector="Drive").status_code == 422


def _app(make_response) -> FastAPI:
    app = FastAPI()

    @app.get("/stream")
    async def _stream():  # noqa: ANN202
        return await start_streaming_response(make_response())

    return app


class TestStartStreamingResponse:
    def test_failure_on_first_chunk_still_sets_the_status(self) -> None:
        """Starlette commits http.response.start before asking for a chunk, so
        without the prefetch this returns 200 + an empty body."""

        async def failing() -> AsyncGenerator[bytes, None]:
            raise map_source_status(403, connector="Slack")
            yield b""  # pragma: no cover - unreachable

        with TestClient(_app(lambda: create_stream_record_response(failing(), "f.txt"))) as c:
            resp = c.get("/stream")

        assert resp.status_code == 403
        assert "Slack" in resp.json()["detail"]

    def test_successful_stream_is_unchanged(self) -> None:
        async def ok() -> AsyncGenerator[bytes, None]:
            yield b"hello "
            yield b"world"

        with TestClient(_app(lambda: create_stream_record_response(ok(), "f.txt"))) as c:
            resp = c.get("/stream")

        assert resp.status_code == 200
        assert resp.content == b"hello world"
        assert 'filename="f.txt"' in resp.headers["content-disposition"]

    def test_empty_stream_is_unchanged(self) -> None:
        async def empty() -> AsyncGenerator[bytes, None]:
            return
            yield b""  # pragma: no cover - unreachable

        with TestClient(_app(lambda: create_stream_record_response(empty(), "f.txt"))) as c:
            resp = c.get("/stream")

        assert resp.status_code == 200
        assert resp.content == b""

    @pytest.mark.asyncio
    async def test_only_one_chunk_is_consumed_eagerly(self) -> None:
        pulled = []

        async def counting() -> AsyncGenerator[bytes, None]:
            for i in range(3):
                pulled.append(i)
                yield str(i).encode()

        response = StreamingResponse(counting())
        await start_streaming_response(response)
        assert pulled == [0], "the rest of the stream must stay lazy"

        collected = [chunk async for chunk in response.body_iterator]
        assert b"".join(collected) == b"012"


class TestNonErrorStatusIsNoSignal:
    """A sub-400 status on an exception says nothing about the failure.

    Slack is the live case: `SlackApiError` carries the *200* response because
    the failure rides in the JSON body. Reading that 200 as the outcome used to
    classify every Slack error as 422 "cannot be downloaded".
    """

    @pytest.mark.parametrize("status", [200, 204, 302])
    def test_map_source_status_rejects_non_error(self, status) -> None:
        assert map_source_status(status).status_code == 500

    @pytest.mark.parametrize("status", [200, 204, 302])
    def test_extract_source_status_ignores_non_error(self, status) -> None:
        class Exc(Exception):
            status_code = status

        assert extract_source_status(Exc()) is None

    def test_slack_body_error_is_not_downloadable_claim(self) -> None:
        slack_sdk = pytest.importorskip("slack_sdk.errors")

        class Resp:
            status_code = 200

        assert to_stream_error(slack_sdk.SlackApiError("bad", Resp())).status_code == 500


class TestRequestTimeout:
    def test_source_408_is_a_timeout(self) -> None:
        assert map_source_status(408).status_code == 504


class TestSdkShapes:
    def test_google_refresh_error_is_reconnect(self) -> None:
        exceptions = pytest.importorskip("google.auth.exceptions")
        mapped = to_stream_error(exceptions.RefreshError("revoked"), connector="Drive")
        assert mapped.status_code == 409
        assert "Reconnect" in mapped.detail

    @pytest.mark.parametrize(("name", "expected"), [("NotFound", 404), ("Forbidden", 403)])
    def test_google_api_core_uses_code(self, name, expected) -> None:
        exceptions = pytest.importorskip("google.api_core.exceptions")
        exc = getattr(exceptions, name)("nope")
        assert to_stream_error(exc, connector="GCS").status_code == expected

    def test_dropbox_api_error_not_found(self) -> None:
        pytest.importorskip("dropbox")
        from dropbox.exceptions import ApiError
        from dropbox.files import GetTemporaryLinkError
        from dropbox.files import LookupError as DbxLookupError

        exc = ApiError("rid", GetTemporaryLinkError("path", DbxLookupError("not_found")), "m", None)
        assert to_stream_error(exc, connector="Dropbox").status_code == 404

    def test_retry_error_is_unwrapped(self) -> None:
        """tenacity wraps the last failure unless `reraise=True`, which
        `utils/api_call.py` does not pass — so a retried 429 arrives opaque."""
        tenacity = pytest.importorskip("tenacity")
        from app.utils.api_call import ApiCallError

        with pytest.raises(tenacity.RetryError) as caught:
            for attempt in tenacity.Retrying(stop=tenacity.stop_after_attempt(1)):
                with attempt:
                    raise ApiCallError("rate limited", 429)

        assert to_stream_error(caught.value, connector="Storage").status_code == 429

    def test_retry_after_is_carried_off_the_exception(self) -> None:
        httpx = pytest.importorskip("httpx")
        request = httpx.Request("GET", "https://example.test/f")
        response = httpx.Response(429, headers={"Retry-After": "30"}, request=request)
        mapped = to_stream_error(
            httpx.HTTPStatusError("429", request=request, response=response), connector="X"
        )
        assert mapped.status_code == 429
        assert mapped.headers["Retry-After"] == "30"

    def test_retry_after_is_read_off_a_box_style_response_info(self) -> None:
        class _Info:
            status_code = 429
            headers = {"retry-after": "45"}

        class _BoxApiError(Exception):
            response_info = _Info()

        mapped = to_stream_error(_BoxApiError("429"), connector="Box")
        assert mapped.status_code == 429
        assert mapped.headers["Retry-After"] == "45"

    def test_response_headers_still_win_over_response_info(self) -> None:
        class _Headers:
            headers = {"Retry-After": "10"}

        class _Exc(Exception):
            status_code = 429
            response = _Headers()
            response_info = type("_Info", (), {"headers": {"Retry-After": "99"}})()

        assert to_stream_error(_Exc("429"), connector="X").headers["Retry-After"] == "10"

    def test_retry_after_is_read_off_a_graph_sdk_error(self) -> None:
        """The Graph SDK (kiota) raises ``APIError``/``ODataError`` with the headers on ``response_headers``."""
        from kiota_abstractions.api_error import APIError

        error = APIError(message="throttled", response_status_code=429, response_headers={"Retry-After": "7"})

        mapped = to_stream_error(error, connector="SharePoint")
        assert (mapped.status_code, mapped.headers["Retry-After"]) == (429, "7")


class TestInternalServiceError:
    """Our own storage service has no connector to reconnect."""

    @pytest.mark.parametrize(("status", "expected"), [(401, 502), (403, 502), (500, 502), (404, 404)])
    def test_auth_failure_is_not_a_reconnect_prompt(self, status, expected) -> None:
        from app.utils.api_call import ApiCallError

        mapped = to_internal_service_error(ApiCallError("boom", status))
        assert mapped.status_code == expected
        assert "Connector Settings" not in mapped.detail


class TestStartStreamingResponseReleasesSource:
    @pytest.mark.asyncio
    async def test_source_is_closed_when_download_is_abandoned(self) -> None:
        """Starlette never closes `body_iterator`, so an abandoned download
        would otherwise hold the connector's HTTP session until GC."""
        closed = []

        async def source() -> AsyncGenerator[bytes, None]:
            try:
                for i in range(3):
                    yield f"chunk{i}".encode()
            finally:
                closed.append(True)

        response = await start_streaming_response(StreamingResponse(source()))
        assert await response.body_iterator.__anext__() == b"chunk0"
        await response.body_iterator.aclose()
        assert closed == [True]

    @pytest.mark.asyncio
    async def test_source_is_closed_when_first_chunk_raises(self) -> None:
        closed = []

        async def source() -> AsyncGenerator[bytes, None]:
            try:
                raise RuntimeError("boom")
                yield b""  # noqa: unreachable — marks this an async generator
            finally:
                closed.append(True)

        with pytest.raises(RuntimeError):
            await start_streaming_response(StreamingResponse(source()))
        assert closed == [True]

    @pytest.mark.asyncio
    async def test_sync_iterable_body_has_no_aclose(self) -> None:
        """Starlette wraps a sync iterable in `iterate_in_threadpool`, which
        has no `aclose` — priming must not assume one."""
        response = await start_streaming_response(StreamingResponse(iter([b"a", b"b"])))
        assert [chunk async for chunk in response.body_iterator] == [b"a", b"b"]

    @pytest.mark.asyncio
    async def test_str_chunks_survive_priming(self) -> None:
        async def source() -> AsyncGenerator[str, None]:
            yield "hello"

        response = await start_streaming_response(StreamingResponse(source()))
        assert [chunk async for chunk in response.body_iterator] == ["hello"]


class TestTransportFailures:
    """DNS/TLS/refused/reset carry no status, and used to collapse into 500 —
    which is the dominant failure mode for self-hosted sources."""

    @pytest.mark.parametrize(
        "exc",
        [
            ConnectionRefusedError("refused"),
            ConnectionResetError("reset"),
            __import__("socket").gaierror("dns"),
            __import__("ssl").SSLError("handshake"),
        ],
        ids=["refused", "reset", "dns", "tls"],
    )
    def test_unreachable_source_is_502(self, exc) -> None:
        mapped = to_stream_error(exc, connector="Nextcloud")
        assert mapped.status_code == 502
        assert "Could not reach Nextcloud" in mapped.detail

    def test_aiohttp_disconnect_is_502(self) -> None:
        aiohttp = pytest.importorskip("aiohttp")
        assert to_stream_error(aiohttp.ServerDisconnectedError()).status_code == 502

    def test_httpx_connect_error_is_502(self) -> None:
        httpx = pytest.importorskip("httpx")
        assert to_stream_error(httpx.ConnectError("refused")).status_code == 502


class TestOutOfRangeStatus:
    @pytest.mark.parametrize("status", [600, 999, 10**9, -1, 0])
    def test_garbage_status_does_not_claim_the_source_is_down(self, status) -> None:
        assert map_source_status(status, connector="X").status_code == 500


# A CR/LF inside the header value, built at runtime so the escape cannot be
# mangled by an editor or a tool rewriting line endings.
_CRLF_INJECTION = "5" + chr(13) + chr(10) + "X-Injected: 1"


class TestRetryAfterIsSanitized:
    """The value is upstream-controlled and goes straight onto a response
    header; several sources here are tenant-configured self-hosted endpoints."""

    @staticmethod
    def _exc(headers):
        class _Response:
            def __init__(self, h) -> None:
                self.headers = h

        class _Exc(Exception):
            def __init__(self, h) -> None:
                self.response = _Response(h)
                self.status_code = 429

        return _Exc(headers)

    def test_plain_delta_seconds_is_relayed(self) -> None:
        mapped = to_stream_error(self._exc({"Retry-After": "30"}), connector="X")
        assert mapped.status_code == 429
        assert mapped.headers["Retry-After"] == "30"

    @pytest.mark.parametrize(
        "value",
        [_CRLF_INJECTION, ["5", "10"], "soon", "Wed, 21 Oct 2026 07:28:00 GMT"],
        ids=["crlf", "list", "words", "http-date"],
    )
    def test_non_numeric_values_are_dropped(self, value) -> None:
        mapped = to_stream_error(self._exc({"Retry-After": value}), connector="X")
        assert mapped.status_code == 429
        assert not mapped.headers or "Retry-After" not in mapped.headers

    @pytest.mark.parametrize(("seconds", "expected"), [(30.0, "30"), (0.2, "1"), (29.01, "30"), (7, "7")])
    def test_api_call_error_seconds_are_relayed_as_whole_seconds_rounded_up(self, seconds, expected) -> None:
        from app.utils.api_call import ApiCallError

        mapped = to_stream_error(ApiCallError("429", status_code=429, retry_after_seconds=seconds), connector="X")
        assert (mapped.status_code, mapped.headers["Retry-After"]) == (429, expected)

    @pytest.mark.parametrize("seconds", [None, 0.0, -5.0, float("nan"), float("inf"), True, "30"])
    def test_api_call_error_seconds_that_are_not_a_positive_number_are_dropped(self, seconds) -> None:
        from app.utils.api_call import ApiCallError

        mapped = to_stream_error(ApiCallError("429", status_code=429, retry_after_seconds=seconds), connector="X")
        assert mapped.status_code == 429
        assert "Retry-After" not in mapped.headers

    def test_a_raw_header_keeps_its_validation_over_parsed_seconds(self) -> None:
        exc = self._exc({"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"})
        exc.retry_after_seconds = 30.0
        assert "Retry-After" not in (to_stream_error(exc, connector="X").headers or {})


class TestRaiseForStreamFetchOrdering:
    """An error status outranks a `success` flag.

    A GraphQL client sets `success` from the body's `errors` key alone, so a
    401 whose body has no `errors` arrives as success=True with no payload.
    Reporting that as "deleted" is the lie this module exists to stop.
    """

    def test_error_status_beats_a_lying_success_flag(self) -> None:
        with pytest.raises(HTTPException) as caught:
            raise_for_stream_fetch(
                success=True, has_payload=False, connector="Linear", status=401
            )
        assert caught.value.status_code == 409

    def test_genuine_empty_payload_is_still_404(self) -> None:
        with pytest.raises(HTTPException) as caught:
            raise_for_stream_fetch(success=True, has_payload=False, connector="Linear")
        assert caught.value.status_code == 404

    def test_statusless_failure_stays_unclassified(self) -> None:
        with pytest.raises(RuntimeError):
            raise_for_stream_fetch(success=False, has_payload=False, connector="Linear")


def _httpx_status(status: int, headers: dict[str, str] | None = None) -> Exception:
    import httpx

    request = httpx.Request("GET", "https://vendor.example/api")
    response = httpx.Response(status, headers=headers or {}, request=request)
    return httpx.HTTPStatusError(f"HTTP {status}", request=request, response=response)


class TestConnectionFailure:
    """The stream mapping for a route that calls the source but reads no item (toggle, filter options)."""

    def test_nothing_to_map(self) -> None:
        assert connection_failure(None) is None

    def test_an_answer_already_chosen_is_left_to_the_caller(self) -> None:
        assert connection_failure(HTTPException(409, "x")) is None

    @pytest.mark.parametrize(
        ("source_status", "expected"),
        [(401, 409), (429, 429), (500, 502), (503, 502), (408, 504), (504, 504)],
    )
    def test_connection_level_answers_are_kept(self, source_status: int, expected: int) -> None:
        assert connection_failure(_httpx_status(source_status), connector="Acme").status_code == expected

    @pytest.mark.parametrize("source_status", [404, 410, 400, 422])
    def test_item_worded_answers_are_dropped(self, source_status: int) -> None:
        """"This item no longer exists" / "cannot be downloaded" are wrong where no item was asked for."""
        assert connection_failure(_httpx_status(source_status), connector="Acme") is None

    def test_unclassified_error_is_dropped(self) -> None:
        assert connection_failure(RuntimeError("token=sk-secret"), connector="Acme") is None

    def test_403_is_about_the_account_not_an_item(self) -> None:
        mapped = connection_failure(_httpx_status(403), connector="Acme Wiki")
        assert mapped is not None and mapped.status_code == 403
        assert mapped.detail == (
            "Access was denied by Acme Wiki. The account PipesHub uses for this connector "
            "may not have the permissions it needs."
        )
        assert mapped.headers == {SOURCE_REFUSAL_HEADER: "1"}

    def test_rate_limited_403_is_still_429(self) -> None:
        mapped = connection_failure(_httpx_status(403, {"X-RateLimit-Remaining": "0"}), connector="GitHub")
        assert mapped is not None and mapped.status_code == 429

    def test_a_message_written_for_people_is_kept(self) -> None:
        from app.sources.client.http.address_guard import AddressNotAllowedError

        mapped = connection_failure(AddressNotAllowedError("Could not find a server named 'x'."))
        assert mapped is not None and (mapped.status_code, mapped.detail) == (409, "Could not find a server named 'x'.")


class TestOutageStatusFor:
    """A connector's own sentence, raised from an outage, keeps its words and takes the outage's status."""

    @staticmethod
    def _wrapped(cause: BaseException | None) -> Exception:
        error = RuntimeError("Couldn't reach Confluence at https://acme.example. Check the site URL.")
        error.__cause__ = cause
        return error

    def test_rate_limit_keeps_the_words_and_retry_after(self) -> None:
        mapped = outage_status_for(self._wrapped(_httpx_status(429, {"Retry-After": "12"})))
        assert mapped is not None
        assert (mapped.status_code, mapped.detail) == (
            429, "Couldn't reach Confluence at https://acme.example. Check the site URL."
        )
        assert mapped.headers["Retry-After"] == "12"

    @pytest.mark.parametrize(("cause", "expected"), [(503, 502), (504, 504)])
    def test_outage_status(self, cause: int, expected: int) -> None:
        mapped = outage_status_for(self._wrapped(_httpx_status(cause)))
        assert mapped is not None and mapped.status_code == expected
        # The text may quote the network (a host, an address): not marked, so the gateway keeps it off the screen.
        assert SOURCE_OUTAGE_HEADER not in (mapped.headers or {})

    def test_only_a_text_we_wrote_is_marked_for_the_reader(self) -> None:
        from app.connectors.core.base.connector.connector_service import (
            ReaderWrittenInitError,
        )

        ours = ReaderWrittenInitError("Confluence did not answer. Try again in a few minutes.")
        ours.__cause__ = _httpx_status(503)
        mapped = outage_status_for(ours)
        assert mapped is not None and mapped.headers == {SOURCE_OUTAGE_HEADER: "1"}

    @pytest.mark.parametrize("cause", [401, 403, 404])
    def test_a_refusal_is_not_an_outage(self, cause: int) -> None:
        assert outage_status_for(self._wrapped(_httpx_status(cause))) is None

    def test_no_cause(self) -> None:
        assert outage_status_for(self._wrapped(None)) is None

    def test_a_refused_host_is_not_an_outage(self) -> None:
        """A personal database connector pointed at a private host: the client wraps the guard's
        refusal in a ConnectionError, which read as an outage (502, then a 500 "try again")."""
        from app.utils.url_fetcher import HostCheckError

        connect = ConnectionError("Failed to connect to PostgreSQL")
        connect.__cause__ = HostCheckError("10.0.0.5 is not a public server address.")
        assert outage_status_for(self._wrapped(connect)) is None

    def test_only_the_explicit_cause_counts(self) -> None:
        error = self._wrapped(None)
        error.__context__ = _httpx_status(503)
        assert outage_status_for(error) is None


class TestIsSourceOutage:
    """A failed connection test that says nothing about the credentials: re-raised instead of answering False."""

    @pytest.mark.parametrize("source_status", [429, 500, 502, 503, 504, 408])
    def test_rate_limit_server_error_and_timeout_status(self, source_status: int) -> None:
        assert is_source_outage(_httpx_status(source_status))

    @pytest.mark.parametrize(
        "error",
        [asyncio.TimeoutError(), ConnectionRefusedError(111, "refused"), _httpx_status(403, {"X-RateLimit-Remaining": "0"})],
        ids=["timeout", "unreachable", "rate-limited-403"],
    )
    def test_no_status_or_a_rate_limited_403(self, error: BaseException) -> None:
        assert is_source_outage(error)

    def test_a_status_on_the_house_error(self) -> None:
        from app.utils.api_call import ApiCallError

        assert is_source_outage(ApiCallError("listing spaces returned 503", status_code=503))
        assert not is_source_outage(ApiCallError("listing spaces returned 401", status_code=401))
        assert not is_source_outage(ApiCallError("no response", status_code=None))

    @pytest.mark.parametrize("source_status", [400, 401, 403, 404, 422])
    def test_a_refusal_or_an_item_answer_is_not_an_outage(self, source_status: int) -> None:
        assert not is_source_outage(_httpx_status(source_status))

    def test_words_written_for_people_and_bugs_are_not_an_outage(self) -> None:
        from app.connectors.core.base.connector.connector_service import (
            ConnectorInitError,
        )

        assert not is_source_outage(ConnectorInitError("Check the site URL."))
        assert not is_source_outage(HTTPException(503, "x"))
        assert not is_source_outage(KeyError("token-abc"))


class TestStreamResponseContentType:
    """The response header never carries a source's raw, possibly folded, MIME type."""

    async def _chunks(self) -> AsyncGenerator[bytes, None]:
        yield b"x"

    def test_folded_mime_type_becomes_a_legal_header(self) -> None:
        from app.utils.streaming import create_stream_record_response

        response = create_stream_record_response(
            self._chunks(), "sample.lic", mime_type="text/plain;\r\n name=sample.lic; charset=utf-8"
        )
        content_type = response.headers["content-type"]
        assert "\r" not in content_type and "\n" not in content_type
        assert content_type.startswith("text/plain")

    def test_a_declared_charset_reaches_the_header(self) -> None:
        from app.utils.streaming import create_stream_record_response

        # Without it the server would declare these ISO-8859-1 bytes as UTF-8.
        response = create_stream_record_response(
            self._chunks(), "a.txt", mime_type="text/plain;\r\n name=a.txt; charset=iso-8859-1"
        )
        assert response.headers["content-type"] == "text/plain; charset=iso-8859-1"

    def test_unusable_mime_type_falls_back_to_octet_stream(self) -> None:
        from app.utils.streaming import create_stream_record_response

        response = create_stream_record_response(self._chunks(), "f", mime_type="\r\n")
        assert response.headers["content-type"] == "application/octet-stream"
