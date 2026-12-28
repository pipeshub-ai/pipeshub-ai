"""Unit tests for message error classifier."""
import asyncio
import json
from unittest.mock import MagicMock

import pytest

from app.exceptions.indexing_exceptions import (
    BlockContainerValidationError,
    ChunkingError,
    DocumentProcessingError,
    EmbeddingError,
    ExtractionError,
    IndexingError,
    ProcessingError,
    VectorStoreError,
)
from app.services.messaging.error_classifier import (
    MessageErrorClassifier,
    MessageErrorType,
    _classify_aiohttp_transport_error,
    _get_root_cause,
    _is_retryable_status,
    _iter_exception_chain,
    extract_status_code,
    format_exception_chain,
)
from tests.support.raised import raised_from


class TestHttpStatusCodeClassification:
    """Test HTTP status code classification."""

    def test_classify_by_http_status_non_retryable_400(self):
        """Test that 400 Bad Request is terminal."""
        result = MessageErrorClassifier.classify_by_http_status(400)
        assert result == MessageErrorType.TERMINAL

    def test_classify_by_http_status_non_retryable_401(self):
        """Test that 401 Unauthorized is terminal."""
        result = MessageErrorClassifier.classify_by_http_status(401)
        assert result == MessageErrorType.TERMINAL

    def test_classify_by_http_status_non_retryable_403(self):
        """Test that 403 Forbidden is terminal."""
        result = MessageErrorClassifier.classify_by_http_status(403)
        assert result == MessageErrorType.TERMINAL

    def test_classify_by_http_status_non_retryable_404(self):
        """Test that 404 Not Found is terminal."""
        result = MessageErrorClassifier.classify_by_http_status(404)
        assert result == MessageErrorType.TERMINAL

    def test_classify_by_http_status_non_retryable_413(self):
        """Test that 413 Payload Too Large is terminal."""
        result = MessageErrorClassifier.classify_by_http_status(413)
        assert result == MessageErrorType.TERMINAL

    def test_classify_by_http_status_non_retryable_422(self):
        """Test that 422 Unprocessable Entity is terminal."""
        result = MessageErrorClassifier.classify_by_http_status(422)
        assert result == MessageErrorType.TERMINAL

    def test_classify_by_http_status_retryable_408(self):
        """Test that 408 Request Timeout is transient."""
        result = MessageErrorClassifier.classify_by_http_status(408)
        assert result == MessageErrorType.TRANSIENT

    def test_classify_by_http_status_retryable_409(self) -> None:
        """Test that 409 (connector unusable until reconnected) is transient."""
        result = MessageErrorClassifier.classify_by_http_status(409)
        assert result == MessageErrorType.TRANSIENT

    def test_classify_by_http_status_retryable_429(self):
        """Test that 429 Too Many Requests is transient."""
        result = MessageErrorClassifier.classify_by_http_status(429)
        assert result == MessageErrorType.TRANSIENT

    def test_classify_by_http_status_retryable_500(self):
        """Test that 500 Internal Server Error is transient."""
        result = MessageErrorClassifier.classify_by_http_status(500)
        assert result == MessageErrorType.TRANSIENT

    def test_classify_by_http_status_retryable_502(self):
        """Test that 502 Bad Gateway is transient."""
        result = MessageErrorClassifier.classify_by_http_status(502)
        assert result == MessageErrorType.TRANSIENT

    def test_classify_by_http_status_retryable_503(self):
        """Test that 503 Service Unavailable is transient."""
        result = MessageErrorClassifier.classify_by_http_status(503)
        assert result == MessageErrorType.TRANSIENT

    def test_classify_by_http_status_retryable_504(self):
        """Test that 504 Gateway Timeout is transient."""
        result = MessageErrorClassifier.classify_by_http_status(504)
        assert result == MessageErrorType.TRANSIENT

    def test_classify_by_http_status_retryable_520(self):
        """Test that 520 Cloudflare error is transient."""
        result = MessageErrorClassifier.classify_by_http_status(520)
        assert result == MessageErrorType.TRANSIENT

    def test_classify_by_http_status_unknown_5xx(self):
        """Test that unknown 5xx errors are transient."""
        result = MessageErrorClassifier.classify_by_http_status(599)
        assert result == MessageErrorType.TRANSIENT

    def test_is_retryable_status_function(self):
        """Test the _is_retryable_status helper function."""
        assert _is_retryable_status(429) is True
        assert _is_retryable_status(503) is True
        assert _is_retryable_status(400) is False
        assert _is_retryable_status(404) is False


class TestStatusCodeExtraction:
    """Test HTTP status code extraction from various exception types."""

    def test_extract_status_code_from_status_code_attr(self):
        """Test extraction from exception with status_code attribute."""
        exc = Exception("API error")
        exc.status_code = 503
        assert extract_status_code(exc) == 503

    def test_extract_status_code_from_status_attr(self):
        """Test extraction from exception with status attribute."""
        exc = Exception("API error")
        exc.status = 429
        assert extract_status_code(exc) == 429

    def test_extract_status_code_from_response_status_code(self):
        """Test extraction from exception with response.status_code (httpx style)."""
        exc = Exception("HTTP error")
        exc.response = MagicMock()
        exc.response.status_code = 502
        assert extract_status_code(exc) == 502

    def test_extract_status_code_from_code_attr(self):
        """Test extraction from aiohttp ClientResponseError status."""
        try:
            import aiohttp

            exc = aiohttp.ClientResponseError(
                request_info=MagicMock(),
                history=(),
                status=504,
                message="Gateway Timeout",
            )
            assert extract_status_code(exc) == 504
        except ImportError:
            pytest.skip("aiohttp not available")

    def test_extract_status_code_from_boto_response(self):
        """Test extraction from boto3-style response dict."""
        exc = Exception("AWS error")
        exc.response = {
            "Error": {"Code": "ServiceUnavailable"},
            "ResponseMetadata": {"HTTPStatusCode": 503},
        }
        assert extract_status_code(exc) == 503

    def test_extract_status_code_returns_none_when_missing(self):
        """Test that None is returned when no status code is available."""
        exc = Exception("Generic error")
        assert extract_status_code(exc) is None

    def test_extract_status_code_ignores_string_status(self):
        """Google-style string .status must not be treated as an HTTP code."""
        exc = Exception("Quota exceeded")
        exc.status = "RESOURCE_EXHAUSTED"
        exc.code = 429
        assert extract_status_code(exc) == 429

    def test_extract_status_code_string_status_alone_returns_none(self):
        """String-only .status is ignored so classify does not TypeError."""
        exc = Exception("Quota exceeded")
        exc.status = "RESOURCE_EXHAUSTED"
        assert extract_status_code(exc) is None


class TestExceptionWithStatusCode:
    """Test exceptions that contain HTTP status codes."""

    def test_exception_with_retryable_status_code(self):
        """Test exception with retryable status code is transient."""
        exc = Exception("Service unavailable")
        exc.status_code = 503
        result = MessageErrorClassifier.classify_by_exception(exc)
        assert result == MessageErrorType.TRANSIENT

    def test_exception_with_non_retryable_status_code(self):
        """Test exception with non-retryable status code is terminal."""
        exc = Exception("Not found")
        exc.status_code = 404
        result = MessageErrorClassifier.classify_by_exception(exc)
        assert result == MessageErrorType.TERMINAL

    def test_classify_never_raises_on_unexpected_status_shape(self):
        """Classifier bugs must return TRANSIENT so consumers can capped-retry."""
        exc = Exception("unexpected shape")
        exc.status_code = "RESOURCE_EXHAUSTED"
        result = MessageErrorClassifier.classify_by_exception(exc)
        assert result == MessageErrorType.TRANSIENT

    def test_google_resource_exhausted_is_transient_not_typeerror(self):
        """Gemini ClientError: string .status + int .code=429 → TRANSIENT."""
        exc = Exception("You exceeded your current quota")
        exc.status = "RESOURCE_EXHAUSTED"
        exc.code = 429
        result = MessageErrorClassifier.classify_by_exception(exc)
        assert result == MessageErrorType.TRANSIENT

    def test_wrapped_google_resource_exhausted_is_transient(self):
        """IndexingError wrapping Gemini 429 must classify as TRANSIENT."""
        cause = Exception("You exceeded your current quota")
        cause.status = "RESOURCE_EXHAUSTED"
        cause.code = 429
        wrapped = IndexingError(
            "Failed to get embedding model: " + str(cause),
            details={"error": str(cause)},
        )
        wrapped.__cause__ = cause
        result = MessageErrorClassifier.classify_by_exception(wrapped)
        assert result == MessageErrorType.TRANSIENT

    def test_exception_with_rate_limit_status_code(self):
        """Test exception with 429 rate limit status code is transient."""
        exc = Exception("Rate limited")
        exc.status_code = 429
        result = MessageErrorClassifier.classify_by_exception(exc)
        assert result == MessageErrorType.TRANSIENT


class TestMessageErrorClassifier:
    """Test suite for MessageErrorClassifier.
    
    Classification is based on:
    1. HTTP status codes in exceptions
    2. Exception type
    """

    def test_classify_by_exception_json_decode_error(self):
        """Test that JSON decode errors are classified as terminal."""
        exc = json.JSONDecodeError("Bad JSON", "", 0)
        result = MessageErrorClassifier.classify_by_exception(exc)
        assert result == MessageErrorType.TERMINAL

    def test_classify_by_exception_pydantic_validation_error(self):
        """Test that Pydantic validation errors are classified as terminal."""
        try:
            from pydantic import BaseModel, ValidationError

            class TestModel(BaseModel):
                required_field: str

            try:
                TestModel(wrong_field="value")
            except ValidationError as e:
                result = MessageErrorClassifier.classify_by_exception(e)
                assert result == MessageErrorType.TERMINAL
        except ImportError:
            pytest.skip("Pydantic not available")

    def test_classify_by_exception_document_processing_error(self):
        """Test that DocumentProcessingError is classified as terminal."""
        exc = DocumentProcessingError("Failed to process document")
        result = MessageErrorClassifier.classify_by_exception(exc)
        assert result == MessageErrorType.TERMINAL

    def test_classify_by_exception_chunking_error(self):
        """Test that ChunkingError is classified as terminal."""
        exc = ChunkingError("Chunking failed")
        result = MessageErrorClassifier.classify_by_exception(exc)
        assert result == MessageErrorType.TERMINAL

    def test_classify_by_exception_extraction_error(self):
        """Test that ExtractionError is classified as terminal."""
        exc = ExtractionError("Extraction failed")
        result = MessageErrorClassifier.classify_by_exception(exc)
        assert result == MessageErrorType.TERMINAL

    def test_classify_by_exception_processing_error(self):
        """Test that ProcessingError is classified as terminal."""
        exc = ProcessingError("Processing failed")
        result = MessageErrorClassifier.classify_by_exception(exc)
        assert result == MessageErrorType.TERMINAL

    def test_classify_by_exception_block_container_validation_error(self):
        """Test that BlockContainerValidationError is classified as terminal."""
        mock_error = MagicMock()
        mock_error.location = "test"
        mock_error.code = "TEST"
        mock_error.message = "Test error"
        exc = BlockContainerValidationError([mock_error])
        result = MessageErrorClassifier.classify_by_exception(exc)
        assert result == MessageErrorType.TERMINAL

    def test_classify_by_exception_timeout_error(self):
        """Test that timeout errors are classified as transient."""
        exc = TimeoutError("Request timeout")
        result = MessageErrorClassifier.classify_by_exception(exc)
        assert result == MessageErrorType.TRANSIENT

    def test_classify_by_exception_asyncio_timeout(self):
        """Test that asyncio timeout errors are classified as transient."""
        exc = asyncio.TimeoutError()
        result = MessageErrorClassifier.classify_by_exception(exc)
        assert result == MessageErrorType.TRANSIENT

    def test_classify_by_exception_connection_error(self):
        """Test that connection errors are classified as transient."""
        exc = ConnectionError("Connection refused")
        result = MessageErrorClassifier.classify_by_exception(exc)
        assert result == MessageErrorType.TRANSIENT

    def test_classify_by_exception_os_error(self):
        """Test that OS errors are classified as transient."""
        exc = OSError("Network unreachable")
        result = MessageErrorClassifier.classify_by_exception(exc)
        assert result == MessageErrorType.TRANSIENT

    def test_classify_by_exception_indexing_error_base(self):
        """Test that base IndexingError is classified as transient."""
        exc = IndexingError("Processing failed", record_id="record_123")
        result = MessageErrorClassifier.classify_by_exception(exc)
        assert result == MessageErrorType.TRANSIENT

    def test_classify_by_exception_embedding_error(self):
        """Test that EmbeddingError is classified as transient."""
        exc = EmbeddingError("Embedding failed")
        result = MessageErrorClassifier.classify_by_exception(exc)
        assert result == MessageErrorType.TRANSIENT

    def test_classify_by_exception_vector_store_error(self):
        """Test that VectorStoreError is classified as transient."""
        exc = VectorStoreError("Qdrant connection failed")
        result = MessageErrorClassifier.classify_by_exception(exc)
        assert result == MessageErrorType.TRANSIENT

    def test_classify_by_exception_unknown_error(self):
        """Test that unknown errors default to transient."""
        exc = RuntimeError("Unknown error")
        result = MessageErrorClassifier.classify_by_exception(exc)
        assert result == MessageErrorType.TRANSIENT


class TestParsingClientErrorClassification:
    """Test classification of ParsingClient structured errors.

    PARSE_BACKPRESSURE means the parsing service is saturated but healthy
    (its admission gate timed out) — retryable, and must never be confused
    with a genuine content-parsing failure. Every other ParseErrorCode is a
    content-level failure that will fail identically on retry.
    """

    def test_parse_backpressure_is_transient(self):
        from app.services.parsing.client import ParsingClientError
        from app.services.parsing.interface import ParseErrorCode

        exc = ParsingClientError(
            code=ParseErrorCode.PARSE_BACKPRESSURE,
            message="ParsingService parse is backpressured",
            details={"retry_after": 5.0},
        )
        result = MessageErrorClassifier.classify_by_exception(exc)
        assert result == MessageErrorType.TRANSIENT

    def test_parse_failed_is_terminal(self):
        from app.services.parsing.client import ParsingClientError
        from app.services.parsing.interface import ParseErrorCode

        exc = ParsingClientError(
            code=ParseErrorCode.PARSE_FAILED,
            message="Docling crashed",
        )
        result = MessageErrorClassifier.classify_by_exception(exc)
        assert result == MessageErrorType.TERMINAL

    def test_unsupported_format_is_terminal(self):
        from app.services.parsing.client import ParsingClientError
        from app.services.parsing.interface import ParseErrorCode

        exc = ParsingClientError(
            code=ParseErrorCode.UNSUPPORTED_FORMAT,
            message="No parser for .xyz",
        )
        result = MessageErrorClassifier.classify_by_exception(exc)
        assert result == MessageErrorType.TERMINAL

    def test_wrapped_parse_backpressure_is_transient(self):
        """The consumer wraps handler exceptions in a generic Exception —
        classification must still find PARSE_BACKPRESSURE via __cause__."""
        from app.services.parsing.client import ParsingClientError
        from app.services.parsing.interface import ParseErrorCode

        original = ParsingClientError(
            code=ParseErrorCode.PARSE_BACKPRESSURE,
            message="ParsingService parse is backpressured",
        )
        wrapped = Exception(str(original))
        wrapped.__cause__ = original

        result = MessageErrorClassifier.classify_by_exception(wrapped)
        assert result == MessageErrorType.TRANSIENT


class TestServiceAuthRefusedClassification:
    """A refused service token is a deployment fault, so the record is retried;
    a 401/403 from any other origin stays terminal."""

    @pytest.mark.parametrize("status_code", [401, 403])
    def test_refused_service_token_is_transient(self, status_code):
        from app.services.base_client import ServiceAuthRefusedError

        exc = ServiceAuthRefusedError(
            f"ParsingService parse was refused with status {status_code}",
            status_code=status_code,
            service_name="ParsingService",
        )
        assert MessageErrorClassifier.classify_by_exception(exc) == MessageErrorType.TRANSIENT

    def test_wrapped_refused_service_token_is_transient(self):
        from app.services.base_client import ServiceAuthRefusedError

        original = ServiceAuthRefusedError("refused", status_code=401)
        wrapped = Exception(str(original))
        wrapped.__cause__ = original

        assert MessageErrorClassifier.classify_by_exception(wrapped) == MessageErrorType.TRANSIENT

    @pytest.mark.parametrize("status_code", [401, 403])
    def test_other_service_call_error_with_auth_status_stays_terminal(self, status_code):
        from app.services.base_client import ServiceCallError

        exc = ServiceCallError("refused elsewhere", status_code=status_code)
        assert MessageErrorClassifier.classify_by_exception(exc) == MessageErrorType.TERMINAL

    @pytest.mark.parametrize("status_code", [401, 403])
    def test_auth_status_from_a_connector_source_stays_terminal(self, status_code):
        class _SourceApiError(Exception):
            def __init__(self, status_code: int) -> None:
                super().__init__("source refused the credentials")
                self.status_code = status_code

        exc = _SourceApiError(status_code)
        assert MessageErrorClassifier.classify_by_exception(exc) == MessageErrorType.TERMINAL


class TestEntityLookupUnavailableClassification:
    """A resolver lookup that could not run is retried whatever the store
    answered: the record's content is fine."""

    @pytest.mark.parametrize("status_code", [400, 404, 503])
    def test_deferred_lookup_is_transient_whatever_the_root(self, status_code) -> None:
        from app.exceptions.indexing_exceptions import EntityLookupUnavailableError

        class _StoreError(Exception):
            def __init__(self) -> None:
                super().__init__("vector store refused the search")
                self.status_code = status_code

        exc = EntityLookupUnavailableError("lookup could not run")
        exc.__cause__ = _StoreError()
        assert MessageErrorClassifier.classify_by_exception(exc) == MessageErrorType.TRANSIENT

    def test_a_deliberate_stop_still_wins(self) -> None:
        from app.exceptions.indexing_exceptions import EntityLookupUnavailableError
        from app.exceptions.non_retryable import NonRetryableError

        exc = NonRetryableError("stop")
        exc.__cause__ = EntityLookupUnavailableError("lookup could not run")
        assert MessageErrorClassifier.classify_by_exception(exc) == MessageErrorType.TERMINAL


class TestOpenAIErrors:
    """Test classification of OpenAI API errors."""

    def test_openai_api_connection_error(self):
        """Test that OpenAI connection errors are transient."""
        try:
            import openai

            exc = openai.APIConnectionError(request=MagicMock())
            result = MessageErrorClassifier.classify_by_exception(exc)
            assert result == MessageErrorType.TRANSIENT
        except ImportError:
            pytest.skip("OpenAI not available")

    def test_openai_api_timeout_error(self):
        """Test that OpenAI timeout errors are transient."""
        try:
            import openai

            exc = openai.APITimeoutError(request=MagicMock())
            result = MessageErrorClassifier.classify_by_exception(exc)
            assert result == MessageErrorType.TRANSIENT
        except ImportError:
            pytest.skip("OpenAI not available")

    def test_openai_rate_limit_error(self):
        """Test that OpenAI rate limit errors are transient."""
        try:
            import openai

            mock_response = MagicMock()
            mock_response.status_code = 429
            exc = openai.RateLimitError(
                message="Rate limit exceeded",
                response=mock_response,
                body=None,
            )
            result = MessageErrorClassifier.classify_by_exception(exc)
            assert result == MessageErrorType.TRANSIENT
        except ImportError:
            pytest.skip("OpenAI not available")

    def test_openai_empty_balance_is_terminal_although_it_is_a_429(self) -> None:
        """A 429 that says the account is out of credit fails the same way on every redelivery."""
        import httpx
        import openai

        from app.exceptions.indexing_exceptions import EmbeddingError

        exc = openai.RateLimitError(
            "Error code: 429",
            response=httpx.Response(429, request=httpx.Request("POST", "http://x/v1/embeddings")),
            body={"error": {"message": "no credit", "type": "insufficient_quota", "code": "insufficient_quota"}},
        )
        assert MessageErrorClassifier.classify_by_exception(exc) == MessageErrorType.TERMINAL
        wrapped = EmbeddingError("Dense embedding failed")
        wrapped.__cause__ = exc
        assert MessageErrorClassifier.classify_by_exception(wrapped) == MessageErrorType.TERMINAL

    def test_openai_auth_error(self):
        """Test that OpenAI auth errors are terminal."""
        try:
            import openai

            mock_response = MagicMock()
            mock_response.status_code = 401
            exc = openai.AuthenticationError(
                message="Invalid API key",
                response=mock_response,
                body=None,
            )
            result = MessageErrorClassifier.classify_by_exception(exc)
            assert result == MessageErrorType.TERMINAL
        except ImportError:
            pytest.skip("OpenAI not available")


class TestAiohttpErrors:
    """Test classification of aiohttp errors."""

    def test_aiohttp_client_connection_error(self):
        """Test that aiohttp connection errors are transient."""
        try:
            import aiohttp

            exc = aiohttp.ClientConnectionError("Connection refused")
            result = MessageErrorClassifier.classify_by_exception(exc)
            assert result == MessageErrorType.TRANSIENT
        except ImportError:
            pytest.skip("aiohttp not available")

    def test_aiohttp_server_disconnected_error(self):
        """Test that aiohttp server disconnect errors are transient."""
        try:
            import aiohttp

            exc = aiohttp.ServerDisconnectedError("Server disconnected")
            result = MessageErrorClassifier.classify_by_exception(exc)
            assert result == MessageErrorType.TRANSIENT
        except ImportError:
            pytest.skip("aiohttp not available")

    def test_aiohttp_client_response_error_retryable(self):
        """Test that aiohttp response errors with retryable status are transient."""
        try:
            import aiohttp

            exc = aiohttp.ClientResponseError(
                request_info=MagicMock(),
                history=(),
                status=503,
                message="Service Unavailable",
            )
            result = MessageErrorClassifier.classify_by_exception(exc)
            assert result == MessageErrorType.TRANSIENT
        except ImportError:
            pytest.skip("aiohttp not available")

    def test_aiohttp_client_response_error_non_retryable(self):
        """Test that aiohttp response errors with non-retryable status are terminal."""
        try:
            import aiohttp

            exc = aiohttp.ClientResponseError(
                request_info=MagicMock(),
                history=(),
                status=404,
                message="Not Found",
            )
            result = MessageErrorClassifier.classify_by_exception(exc)
            assert result == MessageErrorType.TERMINAL
        except ImportError:
            pytest.skip("aiohttp not available")


class TestHttpxErrors:
    """Test classification of httpx errors."""

    def test_httpx_connect_error(self):
        """Test that httpx connection errors are transient."""
        try:
            import httpx

            exc = httpx.ConnectError("Connection refused")
            result = MessageErrorClassifier.classify_by_exception(exc)
            assert result == MessageErrorType.TRANSIENT
        except ImportError:
            pytest.skip("httpx not available")

    def test_httpx_timeout_error(self):
        """Test that httpx timeout errors are transient."""
        try:
            import httpx

            exc = httpx.TimeoutException("Request timed out")
            result = MessageErrorClassifier.classify_by_exception(exc)
            assert result == MessageErrorType.TRANSIENT
        except ImportError:
            pytest.skip("httpx not available")

    def test_httpx_read_error(self):
        """Test that httpx read errors are transient."""
        try:
            import httpx

            exc = httpx.ReadError("Read failed")
            result = MessageErrorClassifier.classify_by_exception(exc)
            assert result == MessageErrorType.TRANSIENT
        except ImportError:
            pytest.skip("httpx not available")

    def test_httpx_http_status_error_retryable(self):
        """Test that httpx status errors with retryable status are transient."""
        try:
            import httpx

            mock_request = MagicMock()
            mock_response = MagicMock()
            mock_response.status_code = 502
            exc = httpx.HTTPStatusError(
                "Bad Gateway",
                request=mock_request,
                response=mock_response,
            )
            result = MessageErrorClassifier.classify_by_exception(exc)
            assert result == MessageErrorType.TRANSIENT
        except ImportError:
            pytest.skip("httpx not available")

    def test_httpx_http_status_error_non_retryable(self):
        """Test that httpx status errors with non-retryable status are terminal."""
        try:
            import httpx

            mock_request = MagicMock()
            mock_response = MagicMock()
            mock_response.status_code = 400
            exc = httpx.HTTPStatusError(
                "Bad Request",
                request=mock_request,
                response=mock_response,
            )
            result = MessageErrorClassifier.classify_by_exception(exc)
            assert result == MessageErrorType.TERMINAL
        except ImportError:
            pytest.skip("httpx not available")


class TestBoto3Errors:
    """Test classification of boto3/botocore errors."""

    def test_boto_no_credentials_error(self):
        """Test that boto NoCredentialsError is terminal."""
        try:
            from botocore.exceptions import NoCredentialsError

            exc = NoCredentialsError()
            result = MessageErrorClassifier.classify_by_exception(exc)
            assert result == MessageErrorType.TERMINAL
        except ImportError:
            pytest.skip("botocore not available")

    def test_boto_endpoint_connection_error(self):
        """Test that boto endpoint connection errors are transient."""
        try:
            from botocore.exceptions import EndpointConnectionError

            exc = EndpointConnectionError(endpoint_url="https://example.com")
            result = MessageErrorClassifier.classify_by_exception(exc)
            assert result == MessageErrorType.TRANSIENT
        except ImportError:
            pytest.skip("botocore not available")

    def test_boto_client_error_with_http_status(self):
        """Test boto ClientError classification based on HTTP status."""
        try:
            from botocore.exceptions import ClientError

            exc = ClientError(
                error_response={
                    "Error": {"Code": "ServiceUnavailable"},
                    "ResponseMetadata": {"HTTPStatusCode": 503},
                },
                operation_name="PutObject",
            )
            result = MessageErrorClassifier.classify_by_exception(exc)
            assert result == MessageErrorType.TRANSIENT
        except ImportError:
            pytest.skip("botocore not available")

    @pytest.mark.parametrize(
        ("code", "operation"),
        [
            ("RequestTimeout", "GetObject"),
            ("RequestTimeoutException", "InvokeModel"),
            ("PriorRequestNotComplete", "PutBucketPolicy"),
            ("Throttling", "AssumeRole"),
            ("ThrottlingException", "InvokeModel"),
            ("ThrottledException", "InvokeModel"),
            ("RequestThrottled", "GetObject"),
            ("RequestThrottledException", "AssumeRole"),
            ("TooManyRequestsException", "InvokeModel"),
            ("ProvisionedThroughputExceededException", "Query"),
            ("TransactionInProgressException", "ExecuteStatement"),
            ("RequestLimitExceeded", "DescribeInstances"),
            ("BandwidthLimitExceeded", "GetObject"),
            ("SlowDown", "PutObject"),
            ("EC2ThrottledException", "DescribeVolumes"),
            ("IDPCommunicationError", "AssumeRoleWithWebIdentity"),
        ],
    )
    def test_boto_client_error_http_400_retryable_codes_are_transient(
        self, code: str, operation: str,
    ) -> None:
        """AWS throttling and socket-timeout ClientErrors with HTTP 400 must retry."""
        from botocore.exceptions import ClientError

        exc = ClientError(
            error_response={
                "Error": {"Code": code, "Message": "Transient AWS condition"},
                "ResponseMetadata": {"HTTPStatusCode": 400},
            },
            operation_name=operation,
        )
        assert extract_status_code(exc) == 400
        assert MessageErrorClassifier.classify_by_exception(exc) == MessageErrorType.TRANSIENT
        assert (
            MessageErrorClassifier.classify_by_exception(
                raised_from(IndexingError("Indexing step failed"), exc)
            )
            == MessageErrorType.TRANSIENT
        )
        # Processor's plain DocumentProcessingError catch-all must also treat AWS outages as transient.
        assert (
            MessageErrorClassifier.classify_by_exception(
                raised_from(DocumentProcessingError("Failed to process document"), exc)
            )
            == MessageErrorType.TRANSIENT
        )

    @pytest.mark.parametrize(
        ("code", "status", "operation"),
        [
            ("ValidationException", 400, "InvokeModel"),
            ("ExpiredTokenException", 400, "AssumeRole"),
            ("MalformedPolicyDocument", 400, "AssumeRole"),
            ("LimitExceededException", 400, "CreateSecret"),
            ("AccessDeniedException", 403, "InvokeModel"),
            ("AccessDenied", 403, "GetObject"),
            ("NoSuchKey", 404, "GetObject"),
            ("ResourceNotFoundException", 404, "InvokeModel"),
        ],
    )
    def test_boto_client_error_non_retryable_codes_stay_terminal(
        self, code: str, status: int, operation: str,
    ) -> None:
        """Non-retryable AWS ClientErrors (validation, auth, hard quota, not-found) stay terminal."""
        from botocore.exceptions import ClientError

        exc = ClientError(
            error_response={
                "Error": {"Code": code, "Message": "Permanent AWS refusal"},
                "ResponseMetadata": {"HTTPStatusCode": status},
            },
            operation_name=operation,
        )
        assert MessageErrorClassifier.classify_by_exception(exc) == MessageErrorType.TERMINAL
        assert (
            MessageErrorClassifier.classify_by_exception(
                raised_from(DocumentProcessingError("Failed to process document"), exc)
            )
            == MessageErrorType.TERMINAL
        )

    def test_boto_throttle_under_deliberate_verdict_or_context_stays_terminal(self) -> None:
        """NonRetryableError, DocumentProcessingError subclasses, and implicit __context__ stay terminal."""
        from botocore.exceptions import ClientError

        from app.exceptions.indexing_exceptions import ProviderRateLimitedTooLongError
        from app.exceptions.non_retryable import NonRetryableError

        throttle = ClientError(
            error_response={
                "Error": {"Code": "Throttling", "Message": "Rate exceeded"},
                "ResponseMetadata": {"HTTPStatusCode": 400},
            },
            operation_name="AssumeRole",
        )
        assert (
            MessageErrorClassifier.classify_by_exception(
                raised_from(NonRetryableError("stop"), throttle)
            )
            == MessageErrorType.TERMINAL
        )
        assert (
            MessageErrorClassifier.classify_by_exception(
                raised_from(ProviderRateLimitedTooLongError("rate limited too long"), throttle)
            )
            == MessageErrorType.TERMINAL
        )
        try:
            try:
                raise throttle
            except ClientError:
                raise DocumentProcessingError("fallback parser rejected file")  # noqa: B904
        except DocumentProcessingError as context_only:
            assert MessageErrorClassifier.classify_by_exception(context_only) == MessageErrorType.TERMINAL

    def test_boto_client_config_errors_are_terminal(self) -> None:
        """Local botocore configuration and parameter validation errors stay terminal bare and wrapped."""
        from botocore.exceptions import (
            NoRegionError,
            ParamValidationError,
            PartialCredentialsError,
            ProfileNotFound,
        )

        for err in (
            PartialCredentialsError(provider="env", cred_var="AWS_SECRET_ACCESS_KEY"),
            ParamValidationError(report="Invalid type for parameter Bucket"),
            ProfileNotFound(profile="missing"),
            NoRegionError(),
        ):
            assert MessageErrorClassifier.classify_by_exception(err) == MessageErrorType.TERMINAL
            assert (
                MessageErrorClassifier.classify_by_exception(
                    raised_from(DocumentProcessingError("Failed to process document"), err)
                )
                == MessageErrorType.TERMINAL
            )

    def test_boto_http_client_transport_errors_are_transient(self) -> None:
        """ConnectionClosedError, ReadTimeoutError and ConnectTimeoutError retry even under Processor catch-all."""
        from botocore.exceptions import (
            ConnectionClosedError,
            ConnectTimeoutError,
            ReadTimeoutError,
        )

        for err in (
            ConnectionClosedError(endpoint_url="https://s3.amazonaws.com"),
            ReadTimeoutError(endpoint_url="https://bedrock-runtime.us-east-1.amazonaws.com"),
            ConnectTimeoutError(endpoint_url="https://sts.amazonaws.com"),
        ):
            assert MessageErrorClassifier.classify_by_exception(err) == MessageErrorType.TRANSIENT
            assert (
                MessageErrorClassifier.classify_by_exception(
                    raised_from(DocumentProcessingError("Failed to process document"), err)
                )
                == MessageErrorType.TRANSIENT
            )

    @pytest.mark.parametrize("status", [408, 409, 429, 500, 501, 502, 503, 504, 505, 520])
    def test_boto_client_error_outage_statuses_under_processor_catch_all(self, status: int) -> None:
        """AWS ClientError with 408/409/429/500/501/502/503/504/505/520 stays transient both bare and under Processor catch-all."""
        from botocore.exceptions import ClientError

        exc = ClientError(
            error_response={
                "Error": {"Code": "InternalServerException", "Message": "AWS service error"},
                "ResponseMetadata": {"HTTPStatusCode": status},
            },
            operation_name="InvokeModel",
        )
        assert MessageErrorClassifier.classify_by_exception(exc) == MessageErrorType.TRANSIENT
        assert (
            MessageErrorClassifier.classify_by_exception(
                raised_from(DocumentProcessingError("Failed to process document"), exc)
            )
            == MessageErrorType.TRANSIENT
        )


class TestRootCauseExtraction:
    """Test the _get_root_cause helper function."""

    def test_get_root_cause_simple_exception(self):
        """Test that a simple exception returns itself."""
        exc = ValueError("test error")
        root = _get_root_cause(exc)
        assert root is exc

    def test_get_root_cause_walks_cause_chain(self):
        """Test that __cause__ chain is walked correctly."""
        original = ValueError("original")
        wrapped = RuntimeError("wrapped")
        wrapped.__cause__ = original

        root = _get_root_cause(wrapped)
        assert root is original

    def test_get_root_cause_multiple_levels(self):
        """Test that multiple levels of __cause__ are walked."""
        deepest = ValueError("deepest")
        middle = RuntimeError("middle")
        middle.__cause__ = deepest
        outer = Exception("outer")
        outer.__cause__ = middle

        root = _get_root_cause(outer)
        assert root is deepest

    def test_get_root_cause_walks_context_chain(self):
        """Test that __context__ chain is walked when __cause__ is absent."""
        original = ValueError("original")
        wrapped = RuntimeError("wrapped")
        wrapped.__context__ = original

        root = _get_root_cause(wrapped)
        assert root is original

    def test_get_root_cause_prefers_cause_over_context(self):
        """Test that __cause__ is preferred over __context__."""
        cause_exc = ValueError("cause")
        context_exc = RuntimeError("context")
        wrapped = Exception("wrapped")
        wrapped.__cause__ = cause_exc
        wrapped.__context__ = context_exc

        root = _get_root_cause(wrapped)
        assert root is cause_exc

    def test_get_root_cause_handles_circular_reference(self):
        """Test that circular references don't cause infinite loops."""
        exc1 = ValueError("exc1")
        exc2 = RuntimeError("exc2")
        exc1.__cause__ = exc2
        exc2.__cause__ = exc1  # Circular reference

        # Should not hang and should return one of them
        root = _get_root_cause(exc1)
        assert root in (exc1, exc2)


class TestSubprocessErrors:
    """Test classification of subprocess errors."""

    def test_subprocess_called_process_error_terminal(self):
        """Test that subprocess.CalledProcessError is terminal."""
        import subprocess

        exc = subprocess.CalledProcessError(
            returncode=127,
            cmd=["libreoffice", "--convert-to", "docx"],
            output=b"command not found",
        )
        result = MessageErrorClassifier.classify_by_exception(exc)
        assert result == MessageErrorType.TERMINAL

    def test_subprocess_timeout_expired_terminal(self):
        """Test that subprocess.TimeoutExpired is terminal."""
        import subprocess

        exc = subprocess.TimeoutExpired(
            cmd=["long_running_command"],
            timeout=30,
        )
        result = MessageErrorClassifier.classify_by_exception(exc)
        assert result == MessageErrorType.TERMINAL

    def test_file_not_found_error_terminal(self):
        """Test that FileNotFoundError is terminal."""
        exc = FileNotFoundError("No such file or directory: '/path/to/file'")
        result = MessageErrorClassifier.classify_by_exception(exc)
        assert result == MessageErrorType.TERMINAL


class TestWrappedExceptionClassification:
    """Test that wrapped exceptions are correctly classified by their root cause."""

    def test_wrapped_subprocess_error_classified_as_terminal(self):
        """Test wrapped subprocess error is classified by root cause."""
        import subprocess

        # Simulate the pattern in record.py where exceptions are wrapped
        original = subprocess.CalledProcessError(
            returncode=127,
            cmd=["libreoffice"],
            output=b"command not found",
        )
        wrapped = Exception("Processing failed")
        wrapped.__cause__ = original

        result = MessageErrorClassifier.classify_by_exception(wrapped)
        assert result == MessageErrorType.TERMINAL

    def test_wrapped_file_not_found_classified_as_terminal(self):
        """Test wrapped FileNotFoundError is classified by root cause."""
        original = FileNotFoundError("dependency.so not found")
        wrapped = Exception("Failed to load module")
        wrapped.__cause__ = original

        result = MessageErrorClassifier.classify_by_exception(wrapped)
        assert result == MessageErrorType.TERMINAL

    def test_wrapped_processing_error_classified_as_terminal(self):
        """Test wrapped DocumentProcessingError is classified by root cause."""
        original = DocumentProcessingError("Parsing failed")
        wrapped = Exception("Operation failed")
        wrapped.__cause__ = original

        result = MessageErrorClassifier.classify_by_exception(wrapped)
        assert result == MessageErrorType.TERMINAL

    def test_wrapped_timeout_error_classified_as_transient(self):
        """Test wrapped timeout error is classified by root cause."""
        original = TimeoutError("Request timed out")
        wrapped = Exception("Request failed")
        wrapped.__cause__ = original

        result = MessageErrorClassifier.classify_by_exception(wrapped)
        assert result == MessageErrorType.TRANSIENT

    def test_wrapped_connection_error_classified_as_transient(self):
        """Test wrapped connection error is classified by root cause."""
        original = ConnectionError("Connection refused")
        wrapped = Exception("Network error")
        wrapped.__cause__ = original

        result = MessageErrorClassifier.classify_by_exception(wrapped)
        assert result == MessageErrorType.TRANSIENT

    def test_deeply_nested_exception_classification(self):
        """Test classification with multiple levels of wrapping."""
        import subprocess

        # Deepest level: subprocess error (terminal)
        deepest = subprocess.CalledProcessError(
            returncode=1,
            cmd=["libreoffice"],
        )
        # Middle level: generic exception
        middle = RuntimeError("Conversion failed")
        middle.__cause__ = deepest
        # Outer level: another generic exception
        outer = Exception("Processing failed")
        outer.__cause__ = middle

        result = MessageErrorClassifier.classify_by_exception(outer)
        assert result == MessageErrorType.TERMINAL

    def test_client_payload_error_with_transfer_encoding_in_chain(self):
        """ClientPayloadError must be transient even when root is TransferEncodingError."""
        try:
            import aiohttp
            from aiohttp.http_exceptions import TransferEncodingError
        except ImportError:
            pytest.skip("aiohttp not available")

        try:
            raise TransferEncodingError(
                message="Not enough data to satisfy transfer length header."
            )
        except TransferEncodingError as te:
            try:
                raise aiohttp.ClientPayloadError(
                    "Response payload is not completed"
                ) from te
            except aiohttp.ClientPayloadError as cpe:
                wrapped = Exception(str(cpe))
                wrapped.__cause__ = cpe
                result = MessageErrorClassifier.classify_by_exception(wrapped)
                assert result == MessageErrorType.TRANSIENT


class TestChainTerminalClassification:
    """Test that terminal exceptions in chains are detected correctly."""

    def test_document_processing_error_in_deep_chain(self):
        """Test DocumentProcessingError buried under double Exception wrap is TERMINAL."""
        # Innermost: DocumentProcessingError (terminal)
        doc_error = DocumentProcessingError(
            "SVG conversion dependency missing: cairosvg is not installed"
        )
        # Middle: wrapped in generic Exception
        middle = Exception("Failed to convert SVG to PNG")
        middle.__cause__ = doc_error
        # Outer: wrapped again in generic Exception
        outer = Exception("Error processing image: Failed to convert SVG to PNG")
        outer.__cause__ = middle

        result = MessageErrorClassifier.classify_by_exception(outer)
        assert result == MessageErrorType.TERMINAL

    def test_module_not_found_error_in_chain(self):
        """Test ModuleNotFoundError in middle of chain is TERMINAL."""
        # Reproduce pre-fix SVG chain: generic Exception at root but ModuleNotFoundError in middle
        module_error = ModuleNotFoundError("No module named 'cairosvg'")
        generic = Exception("import from cairosvg failed")
        generic.__cause__ = module_error
        outer = Exception("SVG to PNG conversion failed")
        outer.__cause__ = generic

        result = MessageErrorClassifier.classify_by_exception(outer)
        assert result == MessageErrorType.TERMINAL

    def test_import_error_in_chain(self):
        """Test ImportError in chain is TERMINAL."""
        import_error = ImportError("cannot import name 'svg2png' from 'cairosvg'")
        wrapper = Exception("Dependency load failed")
        wrapper.__cause__ = import_error

        result = MessageErrorClassifier.classify_by_exception(wrapper)
        assert result == MessageErrorType.TERMINAL

    def test_processing_error_before_api_error_500(self):
        """Test DocumentProcessingError in chain before ApiCallError 500 is TERMINAL."""
        # This tests ordering: processing failures must win over infrastructure errors
        # Create an API error with 500 status (transient)
        api_error = Exception("API call failed")
        api_error.status_code = 500

        # Wrap it in DocumentProcessingError (terminal)
        doc_error = DocumentProcessingError(
            "Failed to parse document",
            details={"error": str(api_error)},
        )
        doc_error.__cause__ = api_error

        # The classifier should find DocumentProcessingError in the chain first
        result = MessageErrorClassifier.classify_by_exception(doc_error)
        assert result == MessageErrorType.TERMINAL

    def test_subprocess_called_process_error_in_chain(self):
        """Test subprocess.CalledProcessError in chain is TERMINAL."""
        import subprocess

        # LibreOffice conversion failure
        subprocess_error = subprocess.CalledProcessError(
            returncode=127,
            cmd=["libreoffice", "--convert-to", "docx"],
        )
        wrapper = Exception("Document conversion failed")
        wrapper.__cause__ = subprocess_error

        result = MessageErrorClassifier.classify_by_exception(wrapper)
        assert result == MessageErrorType.TERMINAL

    def test_pydantic_validation_error_in_chain(self):
        """Test Pydantic ValidationError in chain is TERMINAL."""
        try:
            from pydantic import BaseModel, ValidationError

            class TestModel(BaseModel):
                required_field: str

            try:
                TestModel(wrong_field="value")
            except ValidationError as val_error:
                wrapper = Exception("Message validation failed")
                wrapper.__cause__ = val_error

                result = MessageErrorClassifier.classify_by_exception(wrapper)
                assert result == MessageErrorType.TERMINAL
        except ImportError:
            pytest.skip("Pydantic not available")

    def test_json_decode_error_in_chain(self):
        """Test JSONDecodeError in chain is TERMINAL."""
        json_error = json.JSONDecodeError("Expecting value", "", 0)
        wrapper = Exception("Failed to parse response")
        wrapper.__cause__ = json_error

        result = MessageErrorClassifier.classify_by_exception(wrapper)
        assert result == MessageErrorType.TERMINAL


class TestMessageErrorType:
    """Tests for MessageErrorType constants."""

    def test_error_types_exist(self):
        """Test that expected error types exist."""
        assert MessageErrorType.TERMINAL == "terminal"
        assert MessageErrorType.TRANSIENT == "transient"

    def test_no_handled_type(self):
        """Test that HANDLED type no longer exists."""
        assert not hasattr(MessageErrorType, "HANDLED")


class TestIterExceptionChain:
    """Test the _iter_exception_chain utility function."""

    def test_iter_simple_exception(self):
        """Test that a simple exception yields itself."""
        exc = ValueError("test error")
        chain = list(_iter_exception_chain(exc))
        assert len(chain) == 1
        assert chain[0] is exc

    def test_iter_exception_with_cause(self):
        """Test that __cause__ chain is iterated correctly."""
        original = ValueError("original")
        wrapped = RuntimeError("wrapped")
        wrapped.__cause__ = original

        chain = list(_iter_exception_chain(wrapped))
        assert len(chain) == 2
        assert chain[0] is wrapped
        assert chain[1] is original

    def test_iter_exception_with_context(self):
        """Test that __context__ chain is iterated when __cause__ is absent."""
        original = ValueError("original")
        wrapped = RuntimeError("wrapped")
        wrapped.__context__ = original

        chain = list(_iter_exception_chain(wrapped))
        assert len(chain) == 2
        assert chain[0] is wrapped
        assert chain[1] is original

    def test_iter_multiple_levels(self):
        """Test iteration with multiple levels of exception chaining."""
        deepest = ValueError("deepest")
        middle = RuntimeError("middle")
        middle.__cause__ = deepest
        outer = Exception("outer")
        outer.__cause__ = middle

        chain = list(_iter_exception_chain(outer))
        assert len(chain) == 3
        assert chain[0] is outer
        assert chain[1] is middle
        assert chain[2] is deepest

    def test_iter_prefers_cause_over_context(self):
        """Test that __cause__ is preferred over __context__."""
        cause_exc = ValueError("cause")
        context_exc = RuntimeError("context")
        wrapped = Exception("wrapped")
        wrapped.__cause__ = cause_exc
        wrapped.__context__ = context_exc

        chain = list(_iter_exception_chain(wrapped))
        assert len(chain) == 2
        assert chain[0] is wrapped
        assert chain[1] is cause_exc

    def test_iter_handles_circular_reference(self):
        """Test that circular references don't cause infinite loops."""
        exc1 = ValueError("exc1")
        exc2 = RuntimeError("exc2")
        exc1.__cause__ = exc2
        exc2.__cause__ = exc1

        chain = list(_iter_exception_chain(exc1))
        assert len(chain) == 2
        assert chain[0] is exc1
        assert chain[1] is exc2


class TestFormatExceptionChain:
    """Test the format_exception_chain utility function."""

    def test_format_single_exception(self):
        """Test formatting a simple exception."""
        exc = ValueError("test error")
        formatted = format_exception_chain(exc)
        assert "ValueError: test error" in formatted
        assert "Caused by" not in formatted

    def test_format_two_level_chain(self):
        """Test formatting a two-level exception chain."""
        original = ValueError("original error")
        wrapped = RuntimeError("wrapped error")
        wrapped.__cause__ = original

        formatted = format_exception_chain(wrapped)
        assert "RuntimeError: wrapped error" in formatted
        assert "Caused by: ValueError: original error" in formatted

    def test_format_three_level_chain(self):
        """Test formatting a three-level exception chain."""
        deepest = ValueError("deepest")
        middle = RuntimeError("middle")
        middle.__cause__ = deepest
        outer = Exception("outer")
        outer.__cause__ = middle

        formatted = format_exception_chain(outer)
        lines = formatted.split("\n")
        assert len(lines) == 3
        assert "Exception: outer" in lines[0]
        assert "Caused by: RuntimeError: middle" in lines[1]
        assert "Caused by: ValueError: deepest" in lines[2]

    def test_format_indentation(self):
        """Test that nested exceptions have proper indentation."""
        original = ValueError("original")
        wrapped = RuntimeError("wrapped")
        wrapped.__cause__ = original

        formatted = format_exception_chain(wrapped)
        lines = formatted.split("\n")
        assert not lines[0].startswith(" ")
        assert lines[1].startswith("   ")

    def test_format_with_context(self):
        """Test formatting when using __context__ instead of __cause__."""
        original = ValueError("original")
        wrapped = RuntimeError("wrapped")
        wrapped.__context__ = original

        formatted = format_exception_chain(wrapped)
        assert "RuntimeError: wrapped" in formatted
        assert "Caused by: ValueError: original" in formatted


class TestClassifyAiohttpTransportError:
    """Test the _classify_aiohttp_transport_error utility function."""

    def test_client_connection_error_is_transient(self):
        """Test that ClientConnectionError is classified as transient."""
        try:
            import aiohttp

            exc = aiohttp.ClientConnectionError("Connection refused")
            result = _classify_aiohttp_transport_error(exc)
            assert result == MessageErrorType.TRANSIENT
        except ImportError:
            pytest.skip("aiohttp not available")

    def test_server_disconnected_error_is_transient(self):
        """Test that ServerDisconnectedError is classified as transient."""
        try:
            import aiohttp

            exc = aiohttp.ServerDisconnectedError("Server disconnected")
            result = _classify_aiohttp_transport_error(exc)
            assert result == MessageErrorType.TRANSIENT
        except ImportError:
            pytest.skip("aiohttp not available")

    def test_server_timeout_error_is_transient(self):
        """Test that ServerTimeoutError is classified as transient."""
        try:
            import aiohttp

            exc = aiohttp.ServerTimeoutError("Server timeout")
            result = _classify_aiohttp_transport_error(exc)
            assert result == MessageErrorType.TRANSIENT
        except ImportError:
            pytest.skip("aiohttp not available")

    def test_client_payload_error_is_transient(self):
        """Test that ClientPayloadError is classified as transient."""
        try:
            import aiohttp

            exc = aiohttp.ClientPayloadError("Payload error")
            result = _classify_aiohttp_transport_error(exc)
            assert result == MessageErrorType.TRANSIENT
        except ImportError:
            pytest.skip("aiohttp not available")

    def test_non_transport_error_returns_none(self):
        """Test that non-transport aiohttp errors return None."""
        try:
            import aiohttp

            exc = aiohttp.ClientResponseError(
                request_info=MagicMock(),
                history=(),
                status=404,
                message="Not Found",
            )
            result = _classify_aiohttp_transport_error(exc)
            assert result is None
        except ImportError:
            pytest.skip("aiohttp not available")

    def test_non_aiohttp_error_returns_none(self):
        """Test that non-aiohttp errors return None."""
        exc = ValueError("Not an aiohttp error")
        result = _classify_aiohttp_transport_error(exc)
        assert result is None


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


def test_a_final_error_is_terminal() -> None:
    from app.exceptions.non_retryable import NonRetryableError
    from app.services.messaging.error_classifier import (
        MessageErrorClassifier,
        MessageErrorType,
    )

    class Final(NonRetryableError):
        pass

    assert MessageErrorClassifier.classify_by_exception(Final("stop")) == MessageErrorType.TERMINAL


def test_a_final_error_raised_from_a_connection_error_is_terminal() -> None:
    import aiohttp

    from app.exceptions.non_retryable import NonRetryableError
    from app.services.messaging.error_classifier import (
        MessageErrorClassifier,
        MessageErrorType,
    )

    class Final(NonRetryableError):
        pass

    try:
        try:
            raise aiohttp.ClientConnectionError("refused")
        except aiohttp.ClientConnectionError as cause:
            raise Final("stop") from cause
    except Final as exc:
        assert MessageErrorClassifier.classify_by_exception(exc) == MessageErrorType.TERMINAL


class TestARecordsSchemaRefusalIsTransient:
    """A records write refused by a schema narrower than ours aborts its transaction, nothing is kept, and the next delivery
    finds the schema wide: the consumer must retry it, not mark the record FAILED on its first delivery. The store's own answer
    is a 400, which alone reads as terminal."""

    @staticmethod
    def _refusal(shape: str) -> Exception:
        from app.exceptions.graph_db_exceptions import RecordSchemaNarrowError
        from app.services.graph_db.arango.arango_http_client import ArangoQueryError

        body = '{"error":true,"errorNum":1620,"errorMessage":"Document does not match the record schema."}'
        causes = {
            "aql": ArangoQueryError("Query failed", 400, body),
            "document patch": Exception(f"Failed to update document (status=400): {body}"),
            "batch insert": Exception("Batch insert failed with 1 error(s): Item 0: [1620] Document does not match the record schema."),
        }
        try:
            raise RecordSchemaNarrowError("the records schema refused a write in transaction 1; it was aborted") from causes[shape]
        except RecordSchemaNarrowError as error:
            return error

    @pytest.mark.parametrize("shape", ["aql", "document patch", "batch insert"])
    def test_it_is_transient_whatever_the_store_answered(self, shape: str) -> None:
        assert MessageErrorClassifier.classify_by_exception(self._refusal(shape)) == MessageErrorType.TRANSIENT

    def test_it_is_transient_when_wrapped_by_a_stage(self) -> None:
        from app.exceptions.indexing_exceptions import IndexingError

        outer = IndexingError("write failed")
        outer.__cause__ = self._refusal("aql")
        assert MessageErrorClassifier.classify_by_exception(outer) == MessageErrorType.TRANSIENT

    def test_the_stores_bare_400_is_still_terminal(self) -> None:
        """The control: without the exception type in the chain, a 400 stays terminal (a data refusal is permanent)."""
        from app.services.graph_db.arango.arango_http_client import ArangoQueryError

        bare = ArangoQueryError("Query failed", 400, '{"errorNum":1620}')
        assert MessageErrorClassifier.classify_by_exception(bare) == MessageErrorType.TERMINAL


class TestWorkerDeathRetryIsReadFromExplicitCausesOnly:
    @staticmethod
    def _wrap(inner: BaseException) -> DocumentProcessingError:
        try:
            raise DocumentProcessingError("Failed to process document") from inner
        except DocumentProcessingError as wrapped:
            return wrapped

    def test_a_retried_death_that_caused_the_failure_is_transient(self) -> None:
        from app.modules.parsers.parse_pool import ParseWorkerError

        killed = ParseWorkerError("killed", "crashed", retrying=True)
        assert MessageErrorClassifier.classify_by_exception(self._wrap(killed)) == MessageErrorType.TRANSIENT

    def test_a_terminal_error_raised_while_a_death_was_handled_stays_terminal(self) -> None:
        from app.modules.parsers.parse_pool import ParseWorkerError
        from app.services.parsing.interface import ParseError, ParseErrorCode

        try:
            try:
                raise ParseWorkerError("killed", "crashed", retrying=True)
            except ParseError:
                raise ParseError(ParseErrorCode.PARSE_FAILED, "OCR found no text")  # noqa: B904
        except ParseError as later:
            wrapped = self._wrap(later)

        assert MessageErrorClassifier.classify_by_exception(wrapped) == MessageErrorType.TERMINAL

    def test_a_second_death_raised_while_the_first_was_handled_stays_terminal(self) -> None:
        from app.modules.parsers.parse_pool import ParseWorkerError
        from app.services.parsing.interface import ParseError

        try:
            try:
                raise ParseWorkerError("killed", "crashed", retrying=True)
            except ParseError:
                raise ParseWorkerError("too large", "crashed")  # noqa: B904
        except ParseError as later:
            wrapped = self._wrap(later)

        assert MessageErrorClassifier.classify_by_exception(wrapped) == MessageErrorType.TERMINAL


def test_a_body_larger_than_the_whole_spool_budget_is_terminal() -> None:
    """A retry would download the same body to the same refusal; the room for it never comes."""
    from app.utils.spool import SpoolBodyTooLarge

    assert MessageErrorClassifier.classify_by_exception(
        SpoolBodyTooLarge("the body is larger than the spool budget")
    ) == MessageErrorType.TERMINAL


class TestAModelOutageUnderTheProcessorCatchAllIsTransient:
    """Rule 0c4: the processor wraps errors it never inspected in a plain DocumentProcessingError, which says only where
    the error was caught. A model provider that could not serve (LLMUnavailableError) under it is retried; a verdict
    raised from the outage, and every other cause, keeps the wrapper's TERMINAL."""

    @staticmethod
    def _wrap(inner: BaseException) -> DocumentProcessingError:
        return raised_from(DocumentProcessingError("Failed to process document"), inner)

    @pytest.mark.parametrize(
        "kwargs",
        [{}, {"sent": False}, {"chargeable": True, "charged": 1}],
        ids=["timed_out", "circuit_open_nothing_sent", "chargeable"],
    )
    def test_a_provider_outage_is_transient(self, kwargs: dict) -> None:
        """Every way the gateway reports an outage, including its open circuit (gateway.py, sent=False)."""
        from app.services.llm_gateway.gateway import ProviderUnavailableError

        outage = ProviderUnavailableError("p could not serve the call", provider="p", **kwargs)
        assert MessageErrorClassifier.classify_by_exception(self._wrap(outage)) == MessageErrorType.TRANSIENT

    def test_a_content_error_stays_terminal_when_the_outage_type_cannot_be_imported(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Rule 0c4's lazy import failing falls through to the content-error rule, not to the TRANSIENT fallback."""
        import sys

        monkeypatch.setitem(sys.modules, "app.utils.llm", None)  # makes the import raise ImportError
        wrapped = self._wrap(ValueError("not a PDF"))
        assert MessageErrorClassifier.classify_by_exception(wrapped) == MessageErrorType.TERMINAL

    def test_a_rate_limit_that_could_not_be_handed_back_is_transient(self) -> None:
        """record.py: it "stays an ordinary failure, counted by its attempts", not a verdict on the first one."""
        from app.services.llm_gateway.gateway import RateLimited

        limited = RateLimited("model busy", provider="p", retry_after=600.0)
        assert MessageErrorClassifier.classify_by_exception(self._wrap(limited)) == MessageErrorType.TRANSIENT

    def test_the_base_outage_type_is_transient(self) -> None:
        """The processor's catch-all wraps require_placement's LLMUnavailableError (an unreadable placement rule)."""
        from app.utils.llm import PLACEMENT_UNREADABLE, LLMUnavailableError

        unreadable = raised_from(
            DocumentProcessingError("Failed to process document"), LLMUnavailableError(PLACEMENT_UNREADABLE)
        )
        assert MessageErrorClassifier.classify_by_exception(unreadable) == MessageErrorType.TRANSIENT

    def test_a_verdict_raised_from_the_outage_stays_terminal(self) -> None:
        """ProviderRateLimitedTooLongError (a subclass) is record.py's deliberate end after the wall-time limit."""
        from app.exceptions.indexing_exceptions import ProviderRateLimitedTooLongError
        from app.services.llm_gateway.gateway import RateLimited

        wrapped = self._wrap(RateLimited("model busy", provider="p", retry_after=600.0))
        for cause in (wrapped, wrapped.__cause__):
            too_long = raised_from(ProviderRateLimitedTooLongError("rate limited for over 6 hours"), cause)
            assert MessageErrorClassifier.classify_by_exception(too_long) == MessageErrorType.TERMINAL

    def test_out_of_credit_behind_a_provider_outage_stays_terminal(self) -> None:
        """A chat model's empty balance reaches here as the gateway's outage: rule 0c3 runs first."""
        import httpx
        import openai

        from app.services.llm_gateway.gateway import ProviderUnavailableError

        empty = openai.RateLimitError(
            "Error code: 429",
            response=httpx.Response(429, request=httpx.Request("POST", "http://x/v1/chat/completions")),
            body={"error": {"message": "no credit", "type": "insufficient_quota", "code": "insufficient_quota"}},
        )
        outage = raised_from(ProviderUnavailableError("p could not serve the call", provider="p"), empty)
        assert MessageErrorClassifier.classify_by_exception(self._wrap(outage)) == MessageErrorType.TERMINAL

    def test_a_deliberate_stop_under_an_outage_stays_terminal(self) -> None:
        from app.exceptions.non_retryable import NonRetryableError
        from app.services.llm_gateway.gateway import ProviderUnavailableError

        outage = raised_from(ProviderUnavailableError("p could not serve", provider="p"), NonRetryableError("no"))
        assert MessageErrorClassifier.classify_by_exception(self._wrap(outage)) == MessageErrorType.TERMINAL

    def test_a_content_error_raised_while_handling_an_outage_stays_terminal(self) -> None:
        """A fallback that read the file after the model failed and found it unreadable: its own verdict (context only)."""
        from app.services.llm_gateway.gateway import ProviderUnavailableError

        try:
            try:
                raise ProviderUnavailableError("p could not serve the call", provider="p")
            except ProviderUnavailableError:
                raise DocumentProcessingError("the fallback parser could not read the file")  # noqa: B904
        except DocumentProcessingError as later:
            assert MessageErrorClassifier.classify_by_exception(later) == MessageErrorType.TERMINAL

    def test_a_bare_timeout_under_the_wrapper_stays_terminal(self) -> None:
        """The shape of LibreOffice's "conversion timed out" verdict: only a model outage's own type says retry."""
        assert MessageErrorClassifier.classify_by_exception(self._wrap(TimeoutError())) == MessageErrorType.TERMINAL


def _store_outages() -> list:
    """One outage of each of PipesHub's own stores, built by the code that raises it where that is cheap."""
    from neo4j.exceptions import (
        ConnectionAcquisitionTimeoutError,
        Neo4jError,
        ServiceUnavailable,
        SessionExpired,
    )

    from app.core.db.errors import CommitOutcomeUnknown, PoolTimeout, TooManyConnections
    from app.core.db.pool import connect_failure
    from app.exceptions.graph_db_exceptions import (
        GraphUnavailableError,
        Neo4jUnavailableError,
    )
    from app.modules.transformers.blob_storage import (
        StorageLookupUnavailableError,
        _storage_status_error,
    )

    return [
        pytest.param(StorageLookupUnavailableError("Storage answered 503 for document d-1"), id="storage_lookup"),
        pytest.param(_storage_status_error(503, "Failed to upload record"), id="storage_503"),
        pytest.param(_storage_status_error(502, "Failed to upload record"), id="storage_502"),
        pytest.param(raised_from(Neo4jUnavailableError("Neo4j reconnection failed"), ServiceUnavailable("x")), id="neo4j_down"),
        pytest.param(ServiceUnavailable("Unable to retrieve routing information"), id="neo4j_service_unavailable"),
        pytest.param(SessionExpired("connection lost"), id="neo4j_session_expired"),
        pytest.param(ConnectionAcquisitionTimeoutError("pool exhausted"), id="neo4j_pool_exhausted"),
        pytest.param(Neo4jError._hydrate_neo4j(code="Neo.ClientError.Cluster.NotALeader", message="not a leader"),
                     id="neo4j_not_a_leader"),
        pytest.param(Neo4jError._hydrate_neo4j(code="Neo.ClientError.General.ForbiddenOnReadOnlyDatabase",
                                               message="read-only"), id="neo4j_read_only_member"),
        pytest.param(GraphUnavailableError("Could not read records/r-1: ArangoDB answered 503"), id="arango_503"),
        pytest.param(connect_failure(ConnectionRefusedError(111, "Connection refused")), id="postgres_cannot_connect"),
        pytest.param(TooManyConnections(), id="postgres_too_many_connections"),
        pytest.param(PoolTimeout("no pooled connection became free in time"), id="postgres_pool_timeout"),
        pytest.param(CommitOutcomeUnknown("connection lost after COMMIT was sent"), id="postgres_commit_unknown"),
    ]


def _verdicts_that_stay() -> list:
    from neo4j.exceptions import Neo4jError, ResultConsumedError, ServiceUnavailable

    from app.core.db.errors import DbTimeout
    from app.exceptions.graph_db_exceptions import (
        GraphMemoryLimitError,
        GraphQueryError,
    )
    from app.exceptions.indexing_exceptions import ProviderRateLimitedTooLongError
    from app.modules.parsers.parse_pool import ParseWorkerError
    from app.modules.transformers.blob_storage import (
        StorageLookupUnavailableError,
        _storage_status_error,
    )

    memory_pool = "Neo.TransientError.General.MemoryPoolOutOfMemoryError"  # transient by name, refused the same way again
    return [
        pytest.param(ParseWorkerError("worker died", "crashed"), id="worker_death"),
        pytest.param(Neo4jError._hydrate_neo4j(code=memory_pool, message="m"), id="neo4j_transient_raw"),
        pytest.param(ResultConsumedError(object(), "the result was consumed"), id="neo4j_result_consumed"),
        pytest.param(_storage_status_error(500, "Failed to upload record"), id="storage_500"),
        pytest.param(BrokenPipeError(), id="broken_pipe"),
        pytest.param(GraphMemoryLimitError("too large", operation="bulk", size=10), id="graph_memory_limit"),
        pytest.param(GraphQueryError("Could not read records/r-1: ArangoDB answered 404"), id="graph_query_error"),
        pytest.param(RuntimeError("event loop is closed"), id="runtime_error"),
        pytest.param(DbTimeout("canceling statement due to statement timeout"), id="postgres_statement_timeout"),
        pytest.param(raised_from(ValueError("unreadable page"), StorageLookupUnavailableError("x")), id="outage_below_content"),
        pytest.param(raised_from(ProviderRateLimitedTooLongError("gave up"), ServiceUnavailable("x")), id="verdict_over_outage"),
    ]


class TestAStoreOutageUnderTheProcessorCatchAllIsTransient:
    """Rule 0c4 for PipesHub's own stores: blob storage, Neo4j, ArangoDB and PostgreSQL. An outage the processor's
    catch-all wrapped is retried, as it is unwrapped; a content error, a verdict subclass, or an error that can be about
    the file keeps the wrapper's TERMINAL."""

    @staticmethod
    def _wrap(inner: BaseException, message: str = "Failed to process document") -> DocumentProcessingError:
        return raised_from(DocumentProcessingError(f"{message}: {inner}"), inner)

    @pytest.mark.parametrize("outage", _store_outages())
    def test_a_store_outage_is_transient(self, outage: BaseException) -> None:
        assert MessageErrorClassifier.classify_by_exception(outage) == MessageErrorType.TRANSIENT
        assert MessageErrorClassifier.classify_by_exception(self._wrap(outage)) == MessageErrorType.TRANSIENT

    def test_a_record_status_write_that_hit_a_graph_outage_is_transient(self) -> None:
        from neo4j.exceptions import ServiceUnavailable

        failed = self._wrap(ServiceUnavailable("down"), "Error updating record status")
        assert MessageErrorClassifier.classify_by_exception(failed) == MessageErrorType.TRANSIENT

    async def test_a_storage_lookup_that_hit_a_graph_outage_is_transient(self) -> None:
        import logging
        from unittest.mock import AsyncMock, patch

        from neo4j.exceptions import ServiceUnavailable

        from app.modules.transformers.blob_storage import (
            BlobStorage,
            StorageLookupUnavailableError,
        )

        storage = BlobStorage(logging.getLogger("store-outage"), MagicMock(), graph_provider=MagicMock())
        with patch.object(storage, "get_document_id_by_virtual_record_id", AsyncMock(side_effect=ServiceUnavailable("x"))):
            with pytest.raises(StorageLookupUnavailableError) as lookup:
                await storage.get_actual_content_path("org-1", "vr-1")
        assert MessageErrorClassifier.classify_by_exception(self._wrap(lookup.value)) == MessageErrorType.TRANSIENT

    @pytest.mark.parametrize("cause", _verdicts_that_stay())
    def test_a_cause_that_can_be_about_the_file_stays_terminal(self, cause: BaseException) -> None:
        assert MessageErrorClassifier.classify_by_exception(self._wrap(cause)) == MessageErrorType.TERMINAL

    def test_an_outage_only_as_context_stays_terminal(self) -> None:
        from neo4j.exceptions import ServiceUnavailable

        try:
            try:
                raise ServiceUnavailable("down")
            except ServiceUnavailable:
                raise DocumentProcessingError("the fallback parser could not read the file")  # noqa: B904
        except DocumentProcessingError as later:
            assert MessageErrorClassifier.classify_by_exception(later) == MessageErrorType.TERMINAL
