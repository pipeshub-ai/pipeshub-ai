"""A source refusing an item is an expected outcome: logged once at warning, its reason stored.

The stream route marks the answers it builds from the source's own status
(``SOURCE_REFUSAL_HEADER``); the indexer stores their detail as the record's
reason and logs them without a traceback. Anything else is still an error.
"""

import logging
from unittest.mock import AsyncMock, patch

import pytest

from app.config.constants.arangodb import CollectionNames, EventTypes, ProgressStatus
from app.connectors.core.base.error.stream_errors import (
    SOURCE_OUTAGE_HEADER,
    SOURCE_REFUSAL_HEADER,
    internal_service_status,
    map_source_status,
    to_internal_service_error,
    to_stream_error,
)
from app.exceptions.indexing_exceptions import DocumentProcessingError
from app.services.messaging.error_classifier import (
    MessageErrorClassifier,
    MessageErrorType,
    is_source_refusal,
)
from app.services.messaging.kafka.handlers import record as record_module
from app.utils import user_errors
from app.utils.api_call import ApiCallError, _source_reason
from app.utils.url_fetcher import UnresolvableHostError
from tests.unit.attempt_start import attempt_start_via
from tests.unit.services.messaging.test_record_handler import (
    _collect_events,
    _make_handler,
)

WEB_400 = (
    "The page returned an error (400 Bad Request). Check the URL is correct and publicly "
    "reachable, then sync again."
)


def _refusal(status: int = 422, reason: str = WEB_400) -> ApiCallError:
    return ApiCallError(f"API call failed with status {status}", status_code=status, source_reason=reason)


def _wrapped(inner: Exception) -> Exception:
    """As the handler re-raises a download failure (``raise Exception(...) from e``)."""
    try:
        raise Exception(str(inner)) from inner
    except Exception as wrapped:
        return wrapped


class TestSourceReasonFromResponse:
    def test_marked_answer_carries_its_detail(self) -> None:
        assert _source_reason({SOURCE_REFUSAL_HEADER: "1"}, '{"detail": "%s"}' % WEB_400) == WEB_400

    def test_unmarked_answer_carries_none(self) -> None:
        # The route's own 404s ("Record not found", ids) are not written for people.
        assert _source_reason({}, '{"detail": "Record not found"}') is None

    def test_marked_answer_without_json_detail_carries_none(self) -> None:
        assert _source_reason({SOURCE_REFUSAL_HEADER: "1"}, "<html>oops</html>") is None


class TestMapSourceStatusMarksRefusals:
    @pytest.mark.parametrize("status", [400, 401, 403, 404, 410, 429])
    def test_every_refusal_is_marked(self, status: int) -> None:
        assert map_source_status(status, connector="Drive").headers[SOURCE_REFUSAL_HEADER] == "1"

    @pytest.mark.parametrize("status", [408, 500, 502, 503, 504])
    def test_an_outage_at_the_source_is_marked_as_one_not_as_a_refusal(self, status: int) -> None:
        assert map_source_status(status, connector="Drive").headers == {SOURCE_OUTAGE_HEADER: "1"}

    @pytest.mark.parametrize("failure", [TimeoutError(), ConnectionError("refused"), UnresolvableHostError("no such host")])
    def test_a_source_that_never_answered_is_marked_only_when_it_is_named(self, failure: Exception) -> None:
        assert to_stream_error(failure, connector="Drive").headers == {SOURCE_OUTAGE_HEADER: "1"}
        # The route's own catch-all names no connector: a graph or config store can fail there too.
        assert not to_stream_error(failure).headers

    @pytest.mark.parametrize("status", [500, 502, 503, 504])
    def test_a_failure_of_pipeshubs_own_storage_is_not_marked(self, status: int) -> None:
        assert not internal_service_status(status).headers
        assert not to_internal_service_error(ApiCallError("storage down", status_code=status)).headers

    def test_an_outage_keeps_the_connectors_own_words(self) -> None:
        exc = map_source_status(503, connector="Web", reason="The page returned an error.")
        assert (exc.status_code, exc.detail) == (502, "The page returned an error.")
        assert exc.headers == {SOURCE_OUTAGE_HEADER: "1"}

    @pytest.mark.parametrize("status", [None, "400", 200, 302, 999])
    def test_no_usable_status_is_not_marked(self, status: object) -> None:
        assert not (map_source_status(status, connector="Drive").headers or {})  # type: ignore[arg-type]

    def test_other_connectors_keep_their_messages(self) -> None:
        exc = map_source_status(400, connector="Drive")
        assert exc.status_code == 422
        assert exc.detail == "This item cannot be downloaded from Drive in its current format."

    def test_a_reason_replaces_the_generic_message_but_not_the_status(self) -> None:
        exc = map_source_status(400, connector="Robots.txt", reason=WEB_400)
        assert (exc.status_code, exc.detail) == (422, WEB_400)

    def test_retry_after_is_kept_alongside_the_mark(self) -> None:
        exc = map_source_status(429, connector="Drive", retry_after="7")
        assert exc.headers == {SOURCE_REFUSAL_HEADER: "1", "Retry-After": "7"}


class TestClassification:
    def test_a_wrapped_refusal_is_a_refusal(self) -> None:
        assert is_source_refusal(_wrapped(_refusal()))

    def test_a_refusal_re_raised_from_another_failure_is_not(self) -> None:
        try:
            raise _wrapped(_refusal()) from RuntimeError("status write failed")
        except Exception as mixed:
            assert not is_source_refusal(mixed)

    def test_an_unmarked_api_error_is_not(self) -> None:
        assert not is_source_refusal(_wrapped(ApiCallError("boom", status_code=422)))
        assert not is_source_refusal(RuntimeError("boom"))
        assert not is_source_refusal(None)

    def test_a_refused_item_is_still_failed_on_its_first_attempt(self) -> None:
        assert MessageErrorClassifier.classify_by_exception(_wrapped(_refusal())) == MessageErrorType.TERMINAL

    def test_the_stored_reason_is_the_sources(self) -> None:
        assert user_errors.to_user_reason(_wrapped(_refusal())) == WEB_400

    def test_an_unmarked_failure_keeps_the_generic_reason(self) -> None:
        exc = _wrapped(ApiCallError("API call failed with status 422", status_code=422))
        assert user_errors.to_user_reason(exc) == user_errors.GENERIC_FAILURE


class TestSourceOutageReason:
    """A source that was down on every try is named in the reason; nothing else about the failure changes."""

    @staticmethod
    def _outage(status: int = 502) -> ApiCallError:
        return ApiCallError(f"API call failed with status {status}", status_code=status, source_outage=True)

    @pytest.mark.parametrize("status", [502, 504])
    def test_it_is_still_retried_and_is_not_a_refusal(self, status: int) -> None:
        exc = _wrapped(self._outage(status))
        assert MessageErrorClassifier.classify_by_exception(exc) == MessageErrorType.TRANSIENT
        assert not is_source_refusal(exc)

    @pytest.mark.asyncio
    async def test_the_failed_record_names_the_source_and_a_step_that_works(self) -> None:
        _, updates = await TestHandlerLogging()._fail_download(
            self._outage(), is_final=True, record_fields={"connectorId": "c1", "connectorName": "GITLAB"},
            connector={"name": "Engineering GitLab", "isActive": True},
        )
        assert updates["indexingStatus"] == ProgressStatus.FAILED.value
        assert updates["reason"] == (
            "PipesHub couldn't get this file from Engineering GitLab, which could not be reached or did not respond "
            "properly, so it isn't searchable. Reindex the whole repository from the knowledge hub later; if it "
            "keeps failing, ask your admin for help."
        )

    @pytest.mark.asyncio
    async def test_a_failed_refresh_does_not_say_the_earlier_copy_left_search(self) -> None:
        _, updates = await TestHandlerLogging()._fail_download(
            self._outage(), is_final=True, record_fields={"connectorId": "c1", "connectorName": "GITLAB", "hasIndexedCopy": True},
            connector={"name": "Engineering GitLab", "isActive": True},
        )
        assert updates["indexingStatus"] == ProgressStatus.FAILED.value
        assert "so search still uses the copy indexed earlier. Reindex the whole repository" in updates["reason"]
        assert "isn't searchable" not in updates["reason"]

    @pytest.mark.asyncio
    async def test_an_unmarked_502_does_not_blame_the_source(self) -> None:
        # PipesHub's storage or a proxy answered it, not the source.
        _, updates = await TestHandlerLogging()._fail_download(
            ApiCallError("API call failed with status 502", status_code=502), is_final=True,
        )
        assert updates["reason"] == user_errors.GENERIC_FAILURE


class TestHandlerLogging:
    async def _fail_download(
        self, error: Exception, *, update_node=None, is_final: bool = False, record_fields: dict | None = None,
        connector: dict | None = None,
    ) -> tuple[logging.Logger, dict | None]:
        # A real logger: lines written through log_failure/log_event never reach a mock's .error/.warning.
        logger = logging.getLogger("test.p6.source_refusal")
        handler = _make_handler(logger=logger)
        gp = handler.event_processor.graph_provider
        record = {"_key": "r1", "virtualRecordId": "vr1", "origin": "CONNECTOR", "recordType": "FILE",
                  "indexingStatus": ProgressStatus.NOT_STARTED.value, "mimeType": "text/html", **(record_fields or {})}
        gp.get_document = AsyncMock(
            side_effect=lambda _key, collection, *_a, **_k: (
                connector if connector is not None and collection == CollectionNames.APPS.value else record
            ),
        )
        gp.update_node = update_node or AsyncMock(return_value=True)
        gp.write_attempt_start = attempt_start_via(gp)
        handler._propagate_primary_failure_to_queued_duplicates = AsyncMock()
        handler._trigger_next_queued_duplicate = AsyncMock()
        payload = {"recordId": "r1", "virtualRecordId": "vr1", "orgId": "org-1",
                   "mimeType": "text/html", "extension": "html", "is_final_failure": is_final}
        handler.config_service.get_config = AsyncMock(return_value={"connectors": {"endpoint": "http://c"}})
        with patch.object(record_module, "generate_jwt", new_callable=AsyncMock, return_value="t"), \
             patch.object(record_module, "make_api_call", new_callable=AsyncMock, side_effect=error):
            with pytest.raises(Exception) as raised:  # the handler re-raises (or wraps) for the consumer
                await _collect_events(handler, EventTypes.NEW_RECORD.value, payload)
        # The injected download error itself, or the cause the handler wrapped it in, reached the caller.
        chain, link = [], raised.value
        while link is not None:
            chain.append(link)
            link = link.__cause__
        assert error in chain
        updates = gp.update_node.call_args.args[2] if gp.update_node.await_count else None
        return logger, updates

    @pytest.mark.asyncio
    async def test_a_refusal_is_left_to_the_consumers_end_line(self, caplog) -> None:
        # The handler stores the reason; the consumer's index.end says it once (reason=source_refused, at WARNING).
        with caplog.at_level(logging.DEBUG, logger="test.p6.source_refusal"):
            _, updates = await self._fail_download(_refusal())
        assert [r.getMessage() for r in caplog.records if r.levelno >= logging.INFO] == []
        assert updates["indexingStatus"] == ProgressStatus.FAILED.value
        assert updates["reason"] == WEB_400

    @pytest.mark.asyncio
    async def test_an_unexpected_failure_reaches_the_consumer_unlogged(self, caplog) -> None:
        boom = ApiCallError("API call failed with status 422", status_code=422)
        with caplog.at_level(logging.DEBUG, logger="test.p6.source_refusal"):
            _, updates = await self._fail_download(boom)
        assert [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING] == []

    @pytest.mark.asyncio
    async def test_a_failed_status_write_does_not_repeat_the_records_content_error(self, caplog) -> None:
        name = "Payroll-Jane-Doe.pdf"

        async def update_node(_key, _collection, updates) -> bool:
            if updates.get("indexingStatus") == ProgressStatus.FAILED.value:
                raise ConnectionError("graph down")  # raised while the record's error unwinds: that error is its context
            return True

        with caplog.at_level(logging.DEBUG, logger="test.p6.source_refusal"):
            await self._fail_download(
                DocumentProcessingError(f"Failed to process document: {name}"), update_node=AsyncMock(side_effect=update_node),
            )
        (failed,) = [r for r in caplog.records if r.getMessage() == "index.status_write_failed"]
        assert (failed.levelno, failed.error_type) == (logging.WARNING, "ConnectionError")
        assert all(name not in r.getMessage() + str(vars(r)) for r in caplog.records)
