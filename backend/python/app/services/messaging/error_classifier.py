"""Message error classification for selective retry logic.

Classifies errors into two categories:
- TERMINAL: Don't retry, ACK immediately (bad message, parsing failure, etc.)
- TRANSIENT: Retry up to max_attempts (network, timeout, API unavailable)

Classification is based purely on exception type, not on database status.
Processing-based failures (parsing, chunking, extraction) are TERMINAL because
retrying will produce the same result. Infrastructure failures (network, API
unavailable, rate limits) are TRANSIENT because they may succeed on retry.

HTTP Status Code Classification:
- Non-retryable (4xx client errors): 400, 401, 403, 404, 413, 422
- Retryable (transient/server errors): 408, 429, 500, 502, 503, 504
"""
import asyncio
import json
from typing import Optional

from app.exceptions.graph_db_exceptions import (
    GraphUnavailableError,
    Neo4jUnavailableError,
    RecordSchemaNarrowError,
)
from app.exceptions.indexing_exceptions import (
    BlockContainerValidationError,
    ChunkingError,
    DocumentProcessingError,
    EntityLookupUnavailableError,
    ExtractionError,
    IndexingError,
    ProcessingError,
    ProviderRateLimitedTooLongError,
    RecordDeletedError,
    SupersededRun,
)
from app.exceptions.non_retryable import NonRetryableError
from app.utils.api_call import ApiCallError

# Import aiohttp at module level for efficiency (cached in sys.modules)
try:
    import aiohttp
    AIOHTTP_AVAILABLE = True
except ImportError:
    AIOHTTP_AVAILABLE = False


# The content could not be processed: a retry fails the same way.
CONTENT_ERRORS = (
    DocumentProcessingError,
    ChunkingError,
    ExtractionError,
    ProcessingError,
    BlockContainerValidationError,
)


class MessageErrorType:
    """Error type constants for classification."""

    TERMINAL = "terminal"  # Don't retry, ACK immediately
    TRANSIENT = "transient"  # Retry up to max_attempts


# HTTP status codes that indicate permanent client errors - do not retry
_NON_RETRYABLE_HTTP_STATUSES = frozenset({
    400,  # Bad Request - malformed request
    401,  # Unauthorized - auth config issue
    403,  # Forbidden - permission denied
    404,  # Not Found - resource doesn't exist
    413,  # Payload Too Large - content too large
    422,  # Unprocessable Entity - validation failure
})

# HTTP status codes that indicate transient errors - worth retrying
_RETRYABLE_HTTP_STATUSES = frozenset({
    408,  # Request Timeout
    409,  # Connector unusable (expired/revoked token) - retryable once reconnected
    429,  # Too Many Requests (rate limit)
    500,  # Internal Server Error
    502,  # Bad Gateway
    503,  # Service Unavailable
    504,  # Gateway Timeout
    520,  # Cloudflare network error
})

# Canonical retryable AWS Error.Code values (from botocore.retries.standard
# TransientRetryableChecker / ThrottledRetryableChecker and RetryIDPCommunicationError),
# excluding LimitExceededException which AWS services also use for hard account quotas.
# Several AWS protocols (S3 rest-xml RequestTimeout, STS query Throttling /
# IDPCommunicationError, AWS JSON-RPC front-doors) return these with HTTP 400.
_AWS_RETRYABLE_ERROR_CODES = frozenset({
    "BandwidthLimitExceeded",
    "EC2ThrottledException",
    "IDPCommunicationError",
    "PriorRequestNotComplete",
    "ProvisionedThroughputExceededException",
    "RequestLimitExceeded",
    "RequestThrottled",
    "RequestThrottledException",
    "RequestTimeout",
    "RequestTimeoutException",
    "SlowDown",
    "ThrottledException",
    "Throttling",
    "ThrottlingException",
    "TooManyRequestsException",
    "TransactionInProgressException",
})


def extract_status_code(exc: Exception) -> Optional[int]:
    """Extract HTTP status code from various exception types.

    Supports:
    - ApiCallError (from app.utils.api_call)
    - httpx.HTTPStatusError
    - aiohttp.ClientResponseError
    - openai.APIStatusError
    - botocore.exceptions.ClientError
    - Generic exceptions with status_code attribute
    """
    # Check for status_code attribute (ApiCallError, generic)
    if hasattr(exc, "status_code") and exc.status_code is not None:
        return exc.status_code

    # Int status only — Google ClientError uses string reasons like "RESOURCE_EXHAUSTED"
    if hasattr(exc, "status") and isinstance(exc.status, int):
        return exc.status

    # google.genai ClientError: numeric .code (429) with string .status
    if hasattr(exc, "code") and isinstance(exc.code, int) and 100 <= exc.code <= 599:
        return exc.code

    # httpx.HTTPStatusError
    if hasattr(exc, "response") and hasattr(exc.response, "status_code"):
        return exc.response.status_code

    # aiohttp.ClientResponseError only — .code on parser errors is not HTTP status
    try:
        import aiohttp

        if isinstance(exc, aiohttp.ClientResponseError):
            return exc.status
    except ImportError:
        pass

    # botocore.exceptions.ClientError
    if hasattr(exc, "response"):
        response = exc.response
        if isinstance(response, dict):
            # AWS errors keep Code under Error and HTTPStatusCode in ResponseMetadata
            metadata = response.get("ResponseMetadata", {})
            if isinstance(metadata, dict):
                http_status = metadata.get("HTTPStatusCode")
                if isinstance(http_status, int) and not isinstance(http_status, bool):
                    return http_status

    return None


def _is_retryable_status(status_code: int) -> bool:
    """Check if an HTTP status code should be retried."""
    if status_code in _NON_RETRYABLE_HTTP_STATUSES:
        return False
    return status_code in _RETRYABLE_HTTP_STATUSES or status_code >= 500


def _get_root_cause(exc: Exception) -> Exception:
    """Walk the exception chain to find the root cause.
    
    When exceptions are wrapped (e.g., `raise Exception(...) from e`),
    the original exception is preserved in __cause__ or __context__.
    This function walks the chain to find the deepest original exception.
    
    Args:
        exc: The exception to inspect
        
    Returns:
        The root cause exception (or exc itself if no chain exists)
    """
    root = exc
    for current in _iter_exception_chain(exc):
        if isinstance(current, Exception):
            root = current
    return root


def _iter_exception_chain(exc: Exception):
    """Yield exception and each linked cause/context in order."""
    current: Optional[BaseException] = exc
    visited: set[int] = set()
    while current is not None and id(current) not in visited:
        visited.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def format_exception_chain(exc: Exception) -> str:
    """Format the full exception chain as a string for logging.
    
    Returns a multi-line string showing the exception chain from outer to root cause:
    "ExceptionType: message
     └─ Caused by: CauseType: cause message
        └─ Caused by: RootType: root message"
    
    Args:
        exc: The exception to format
        
    Returns:
        Formatted string showing the exception chain
    """
    chain_parts = []
    for i, e in enumerate(_iter_exception_chain(exc)):
        exc_type = type(e).__name__
        exc_msg = str(e)
        if i == 0:
            chain_parts.append(f"{exc_type}: {exc_msg}")
        else:
            indent = "   " * i
            chain_parts.append(f"{indent}└─ Caused by: {exc_type}: {exc_msg}")
    return "\n".join(chain_parts)


def is_source_refusal(exc: BaseException | None) -> bool:
    """Whether ``exc`` is a source refusing the item (the stream route's
    ``SOURCE_REFUSAL_HEADER`` answer): an expected per-record outcome, not a fault in
    PipesHub. The record's ``index.end`` says ``reason=source_refused`` at WARNING."""
    if exc is None:
        return False
    # The refusal must be what the chain ends in: a refusal re-raised from another
    # failure (a status write that failed) is that failure, and stays an error.
    root = _get_root_cause(exc)
    return isinstance(root, ApiCallError) and bool(root.source_reason)


def is_record_deleted(exc: BaseException | None) -> bool:
    """Whether ``exc`` is the record having been deleted while it was being indexed."""
    return isinstance(_cause_of(exc), RecordDeletedError)


def is_superseded_run(exc: BaseException | None) -> bool:
    """Whether ``exc`` is a run whose record a newer change took over (``SupersededRun``)."""
    return isinstance(_cause_of(exc), SupersededRun)


def _cause_of(exc: BaseException | None) -> BaseException | None:
    # Explicit causes only: an unrelated error raised while the deletion was
    # propagating (in a ``finally``) carries it as ``__context__``, and is a fault.
    seen: set[int] = set()
    while exc is not None and exc.__cause__ is not None and id(exc) not in seen:
        seen.add(id(exc))
        exc = exc.__cause__
    return exc


def is_expected_outcome(exc: BaseException | None) -> bool:
    """Whether ``exc`` ends a record the way nobody needs to act on (the source
    refused it, or it was deleted while it was being indexed): written once, on the
    record's ``index.end``, below error level, not as a fault."""
    return is_source_refusal(exc) or is_record_deleted(exc) or bool(getattr(exc, "expected_outcome", False))


def is_budget_refusal(exc: BaseException, *, this_link_only: bool = False) -> bool:
    """Whether the model gateway refused a call in ``exc``'s chain for budget (HTTP 402, or another status by gateway
    version).

    Only the provider's own error object is read (``policy_error_from_exception``), or an error of ours that says so
    (``budget_refusal``: the extraction service's answer to a refused call). ``this_link_only`` reads ``exc`` alone, not its
    causes. An exception that merely quotes such a body
    (a parse error echoing a document, a failure reason built from an earlier one) is not a refusal.
    """
    from app.services.model_identity.errors import (
        GatewayPolicyKind,
        policy_error_from_exception,
    )

    # Explicit causes only (``raise ... from``): a failure raised while a refusal was being handled carries it as its
    # implicit context, and may be a bug of ours that must not be waited on as a spent budget.
    links: list[BaseException] = [exc]
    while not this_link_only and links[-1].__cause__ is not None and len(links) < 50:
        links.append(links[-1].__cause__)
    if any(getattr(link, "budget_refusal", False) is True for link in links):
        return True
    hit = policy_error_from_exception(
        exc, provider_errors_only=True, this_link_only=this_link_only, causes_only=True
    )
    return hit is not None and hit.kind is GatewayPolicyKind.BUDGET


def _classify_aiohttp_transport_error(exc: Exception) -> Optional[str]:
    """Return TRANSIENT if exc is an aiohttp transport-layer error.
    
    Uses module-level cached import for efficiency.
    """
    if not AIOHTTP_AVAILABLE:
        return None

    if isinstance(
        exc,
        (
            aiohttp.ClientConnectionError,
            aiohttp.ServerDisconnectedError,
            aiohttp.ServerTimeoutError,
            aiohttp.ClientPayloadError,
        ),
    ):
        return MessageErrorType.TRANSIENT
    return None


def _aws_client_error_code(exc: BaseException) -> Optional[str]:
    """Return ``response["Error"]["Code"]`` from a botocore ClientError, if present."""
    response = getattr(exc, "response", None)
    if not isinstance(response, dict):
        return None
    error = response.get("Error")
    if not isinstance(error, dict):
        return None
    code = error.get("Code")
    return code if isinstance(code, str) and code else None


def _is_boto_outage(exc: Optional[BaseException]) -> bool:
    """Whether ``exc`` is a botocore transport, throttling or availability outage (never a fault of the file)."""
    if exc is None:
        return False
    try:
        from botocore.exceptions import (
            ClientError,
            EndpointConnectionError,
            HTTPClientError,
        )
        from botocore.exceptions import (
            ConnectionError as BotoConnectionError,
        )
    except ImportError:
        return False

    if isinstance(exc, (BotoConnectionError, EndpointConnectionError, HTTPClientError)):
        return True
    if isinstance(exc, ClientError):
        if _aws_client_error_code(exc) in _AWS_RETRYABLE_ERROR_CODES:
            return True
        status = extract_status_code(exc)
        return status is not None and _is_retryable_status(status)
    return False


def _classify_boto_error(exc: Exception) -> Optional[str]:
    """Classify a root botocore exception before generic HTTP status rules."""
    try:
        from botocore.exceptions import (
            ClientError,
            EndpointConnectionError,
            HTTPClientError,
            InvalidRegionError,
            NoCredentialsError,
            NoRegionError,
            ParamValidationError,
            PartialCredentialsError,
            ProfileNotFound,
            UnknownRegionError,
        )
        from botocore.exceptions import (
            ConnectionError as BotoConnectionError,
        )
    except ImportError:
        return None

    if isinstance(
        exc,
        (
            NoCredentialsError,
            NoRegionError,
            PartialCredentialsError,
            ParamValidationError,
            ProfileNotFound,
            InvalidRegionError,
            UnknownRegionError,
        ),
    ):
        return MessageErrorType.TERMINAL

    if isinstance(exc, (BotoConnectionError, EndpointConnectionError, HTTPClientError)):
        return MessageErrorType.TRANSIENT

    if isinstance(exc, ClientError):
        if _aws_client_error_code(exc) in _AWS_RETRYABLE_ERROR_CODES:
            return MessageErrorType.TRANSIENT
        http_status = extract_status_code(exc)
        if http_status is not None:
            return MessageErrorClassifier.classify_by_http_status(http_status)
        return MessageErrorType.TRANSIENT

    return None


def _outage_types() -> tuple[type[BaseException], ...]:
    """Errors that only say a model provider or one of PipesHub's own stores could not serve: never what a file holds."""
    from neo4j.exceptions import (
        ConnectionAcquisitionTimeoutError,
        ForbiddenOnReadOnlyDatabase,
        NotALeader,
        ServiceUnavailable,
        SessionExpired,
    )

    from app.connectors.core.registry.filters import FilterSettingsUnavailableError
    from app.core.db.errors import CommitOutcomeUnknown, ConnectionLost, PoolTimeout
    from app.modules.transformers.blob_storage import (
        StorageLookupUnavailableError,
        TransientStorageError,
    )
    from app.utils.llm import LLMUnavailableError

    return (
        LLMUnavailableError,
        StorageLookupUnavailableError, TransientStorageError,
        GraphUnavailableError, Neo4jUnavailableError, ServiceUnavailable, SessionExpired, ConnectionAcquisitionTimeoutError,
        NotALeader, ForbiddenOnReadOnlyDatabase,  # a leader election: the statement was refused before it ran
        ConnectionLost, PoolTimeout, CommitOutcomeUnknown,
        FilterSettingsUnavailableError,  # a connector's settings unreadable just now (the generated-code switch, read per file)
    )


class MessageErrorClassifier:
    """Classifies message processing errors to determine retry behavior.

    Classification is based on:
    1. HTTP status codes (for API errors)
    2. Exception type

    TERMINAL errors:
    - Content/parsing failures that will always fail on retry
    - Client errors (4xx except 408/429)
    - Authentication/authorization failures
    - Invalid data format errors

    TRANSIENT errors:
    - Network/connection failures
    - Timeouts
    - Rate limits (429)
    - Server errors (5xx)
    - Service unavailability
    """

    @staticmethod
    def classify_by_http_status(status_code: int) -> str:
        """Classify based on HTTP status code.

        Args:
            status_code: HTTP status code

        Returns:
            MessageErrorType constant
        """
        if _is_retryable_status(status_code):
            return MessageErrorType.TRANSIENT
        return MessageErrorType.TERMINAL

    @staticmethod
    def classify_by_exception(exc: Exception) -> str:
        """Classify based on exception type and embedded HTTP status codes.

        Args:
            exc: The exception raised during message processing

        Returns:
            MessageErrorType constant indicating how to handle the error

        Classification rules:
        0. Walk exception chain to find root cause (handles wrapped exceptions)
        0b2. ServiceAuthRefusedError = TRANSIENT (an internal service refused
            our service token: a deployment fault, not a document fault)
        0c2. A parse worker killed under memory pressure, first time for its record = TRANSIENT
        0c3. A provider account out of credit = TERMINAL
        0c4. A plain DocumentProcessingError raised from a model or store outage = TRANSIENT
            (an outage under the processor's catch-all, not a fault in the file)
        0c. ParsingClientError(PARSE_BACKPRESSURE) = TRANSIENT (saturated, not
            failed); every other ParsingClientError code = TERMINAL
        1. Extract HTTP status code if available and classify by status
        2. JSON and UTF-8 decode errors = TERMINAL (bad message format)
        3. Pydantic ValidationError = TERMINAL (invalid schema)
        4. Subprocess errors (CalledProcessError, TimeoutExpired) = TERMINAL
        5. FileNotFoundError = TERMINAL (missing dependency/file)
        6. DocumentProcessingError = TERMINAL (content parsing failed)
        7. ChunkingError = TERMINAL (content chunking failed)
        8. ExtractionError = TERMINAL (content extraction failed)
        9. ProcessingError = TERMINAL (generic processing failure)
        10. BlockContainerValidationError = TERMINAL (validation failure)
        10b. RecordDeletedError = TERMINAL (the record is gone; a retry finds the same)
        11. Timeout/network errors = TRANSIENT (infrastructure issue)
        12. OpenAI API errors = check type (rate limit, connection = TRANSIENT)
        13. aiohttp/httpx transport errors = TRANSIENT
        14. AWS credential errors = TERMINAL
        15. Other IndexingError = TRANSIENT (may be infra-related)
        16. Unknown errors = TRANSIENT (safe default for retry)
        """
        try:
            return MessageErrorClassifier._classify_by_exception_impl(exc)
        except Exception:
            # Never raise — consumers must reach capped retry/ACK
            return MessageErrorType.TRANSIENT

    @staticmethod
    def _classify_by_exception_impl(exc: Exception) -> str:
        # 0. Walk the exception chain to find the root cause
        # This handles cases where exceptions are wrapped (e.g., `raise Exception(...) from e`)
        root_exc = _get_root_cause(exc)
        chain = list(_iter_exception_chain(exc))

        # 0a. A deliberate stop wins over the transport error it was raised from.
        if any(isinstance(chain_exc, NonRetryableError) for chain_exc in chain):
            return MessageErrorType.TERMINAL

        # 0a2. An entity lookup that could not run says nothing about the
        # document, whatever the store answered (a 4xx root would otherwise
        # mark an already searchable record FAILED on its first delivery).
        if any(isinstance(chain_exc, EntityLookupUnavailableError) for chain_exc in chain):
            return MessageErrorType.TRANSIENT

        # 0a3. The records schema was narrower than this process's and the transaction was aborted with nothing kept:
        # the next delivery finds the schema wide. Its root is the store's 400, which would otherwise read as terminal.
        if any(isinstance(chain_exc, RecordSchemaNarrowError) for chain_exc in chain):
            return MessageErrorType.TRANSIENT

        # 0a4. The model gateway refused for budget (HTTP 402, or another status by version). The budget resets or is
        # raised, so the job waits and is retried with back-off; it is not the document's fault, and wrapping it in a
        # store or extraction error must not change that.
        # The wall that ended the waiting wraps the refusal it ended on: that record is failed, not waited for again.
        if is_budget_refusal(exc) and not any(isinstance(link, ProviderRateLimitedTooLongError) for link in chain):
            return MessageErrorType.TRANSIENT

        # 0b. Scan full chain for aiohttp transport errors before HTTP status rules.
        # ClientPayloadError may wrap TransferEncodingError whose .code is not HTTP status.
        for chain_exc in chain:
            aiohttp_result = _classify_aiohttp_transport_error(chain_exc)
            if aiohttp_result is not None:
                return aiohttp_result

        # 0b2. An internal service refused this process's own service token.
        # Every record would be refused alike until the deployment is fixed
        # (secret mismatch, services upgraded out of order), so it is retried
        # rather than read as a client error by the HTTP status rule below.
        try:
            from app.services.base_client import ServiceAuthRefusedError

            if any(isinstance(chain_exc, ServiceAuthRefusedError) for chain_exc in chain):
                return MessageErrorType.TRANSIENT
        except ImportError:
            pass

        # 0b3. A stored record that could not be read from its signed URL: an
        # expired or skewed signature answers 403 like a retired document, and
        # only the reader (which re-looks-up first) can tell them apart.
        try:
            from app.modules.transformers.blob_storage import SignedUrlReadError

            if any(isinstance(chain_exc, SignedUrlReadError) for chain_exc in chain):
                return MessageErrorType.TRANSIENT
        except ImportError:
            pass

        # 0c. Parsing-service structured errors: PARSE_BACKPRESSURE means the
        # service is saturated but healthy (admission gate timed out) and
        # must be retried, never treated as a content failure or bubbled up
        # to open a circuit breaker. Every other ParseErrorCode is a
        # content-level failure that will fail identically on retry.
        try:
            from app.services.parsing.client import ParsingClientError
            from app.services.parsing.interface import ParseErrorCode

            # The wall that ended the waiting wraps the refusal it ended on: that record is failed, not waited for again.
            walled = any(isinstance(link, ProviderRateLimitedTooLongError) for link in chain)
            for chain_exc in () if walled else chain:
                if isinstance(chain_exc, ParsingClientError):
                    if chain_exc.code == ParseErrorCode.PARSE_BACKPRESSURE:
                        return MessageErrorType.TRANSIENT
                    return MessageErrorType.TERMINAL
        except ImportError:
            pass

        # 0c'. A deletion counts only through explicit causes: a cleanup fault raised
        # while it propagates carries it as __context__ and must stay retryable.
        if is_record_deleted(exc):
            return MessageErrorType.TERMINAL

        # 0c2. A parse worker the kernel killed under memory pressure, the first time for this record: the file
        # may not be what used the memory, so it is retried. It is wrapped by the processor's
        # DocumentProcessingError, which rule 0d below would read as the file's fault. A second death of the
        # record's worker carries no flag and is terminal as before. Explicit causes only, like 0c'.
        from app.modules.parsers.worker_deaths import is_retrying_death

        if is_retrying_death(exc):
            return MessageErrorType.TRANSIENT

        # 0c3. A provider account that is out of credit answers 429 like a rate
        # limit (OpenAI's insufficient_quota), but no redelivery refills it: the
        # record fails with that reason instead of spending its retries. Before 0c4:
        # a chat model's empty balance reaches here as an LLMUnavailableError.
        try:
            from app.utils.embedding_retry import is_quota_exhausted

            if is_quota_exhausted(exc):
                return MessageErrorType.TERMINAL
        except ImportError:
            pass

        # 0c4. A model provider or one of PipesHub's own stores that could not serve, under the processor's
        # catch-all DocumentProcessingError (which says only where it was caught, and which 0d would read as
        # the file's fault). Exact type: a subclass raised from the outage is a verdict.
        if type(exc) is DocumentProcessingError:
            if _is_boto_outage(exc.__cause__):
                return MessageErrorType.TRANSIENT
            try:  # lazy, and only for the wrapper: app.utils.llm is heavy
                if isinstance(exc.__cause__, _outage_types()):
                    return MessageErrorType.TRANSIENT
            except ImportError:
                pass

        # 0d. Scan full chain for terminal exception types before HTTP status rules.
        # Processing failures must win over incidental infrastructure errors deeper in the chain.
        # A wrapped DocumentProcessingError must be caught before an ApiCallError 500.
        for chain_exc in chain:
            # Subprocess errors (lazy import)
            try:
                import subprocess
                if isinstance(chain_exc, (subprocess.CalledProcessError, subprocess.TimeoutExpired)):
                    return MessageErrorType.TERMINAL
            except ImportError:
                pass

            # Terminal IndexingError subtypes and import/file errors
            if isinstance(
                chain_exc,
                (
                    *CONTENT_ERRORS,
                    NonRetryableError,
                    ImportError,
                    ModuleNotFoundError,
                    FileNotFoundError,
                ),
            ):
                return MessageErrorType.TERMINAL

            # Pydantic ValidationError in chain
            try:
                from pydantic import ValidationError as PydanticValidationError
                if isinstance(chain_exc, PydanticValidationError):
                    return MessageErrorType.TERMINAL
            except ImportError:
                pass

            # JSON decode errors in chain
            if isinstance(chain_exc, json.JSONDecodeError):
                return MessageErrorType.TERMINAL

        # 0e. Undecodable bytes read the same on every delivery, so a retry can
        # only repeat the failure. Only the raised error and its explicit
        # `raise ... from` causes count: handlers often try an encoding, catch
        # the UnicodeDecodeError and fall back, and a network error raised
        # during that fallback must stay retryable.
        # A cause chain can loop (asyncpg server errors are their own __cause__),
        # and an unguarded walk never returns, which blocks the whole event loop.
        cause: Optional[BaseException] = exc
        seen: set[int] = set()
        while cause is not None and id(cause) not in seen:
            seen.add(id(cause))
            if isinstance(cause, UnicodeDecodeError):
                return MessageErrorType.TERMINAL
            cause = cause.__cause__

        # 0f. AWS/botocore errors: check canonical retryable Error.Code values
        # before Step 1, because AWS returns HTTP 400 for S3 RequestTimeout,
        # STS Throttling / IDPCommunicationError, and JSON-RPC throttling.
        boto_result = _classify_boto_error(root_exc)
        if boto_result is not None:
            return boto_result

        # 1. Check for HTTP status code in exception
        status_code = extract_status_code(root_exc)
        if status_code is not None:
            return MessageErrorClassifier.classify_by_http_status(status_code)

        # 2. JSON parsing errors = terminal (bad message format)
        if isinstance(root_exc, json.JSONDecodeError):
            return MessageErrorType.TERMINAL

        # 3. Pydantic validation errors = terminal (message doesn't match schema)
        try:
            from pydantic import ValidationError as PydanticValidationError

            if isinstance(root_exc, PydanticValidationError):
                return MessageErrorType.TERMINAL
        except ImportError:
            pass

        # 4-5. Subprocess errors and missing files = terminal (missing dependency/config)
        try:
            import subprocess

            if isinstance(root_exc, (subprocess.CalledProcessError, subprocess.TimeoutExpired)):
                return MessageErrorType.TERMINAL
        except ImportError:
            pass

        if isinstance(root_exc, FileNotFoundError):
            return MessageErrorType.TERMINAL

        # 6-10. Processing/content-based errors = terminal (will always fail on retry)
        # These are checked BEFORE the generic IndexingError check
        if isinstance(root_exc, CONTENT_ERRORS):
            return MessageErrorType.TERMINAL

        # 11. Timeout/network = transient (infrastructure)
        if isinstance(root_exc, (TimeoutError, asyncio.TimeoutError, ConnectionError, OSError)):
            return MessageErrorType.TRANSIENT

        # 12. OpenAI API errors
        try:
            import openai

            # Rate limits and connection errors are transient
            if isinstance(
                root_exc,
                (
                    openai.APIConnectionError,
                    openai.APITimeoutError,
                    openai.RateLimitError,
                ),
            ):
                return MessageErrorType.TRANSIENT

            # Auth errors are terminal (config issue)
            if isinstance(root_exc, openai.AuthenticationError):
                return MessageErrorType.TERMINAL

            # Other API status errors - check the status code
            if isinstance(root_exc, openai.APIStatusError):
                return MessageErrorClassifier.classify_by_http_status(root_exc.status_code)
        except ImportError:
            pass

        # 13. aiohttp ClientResponseError has status code
        try:
            import aiohttp

            if isinstance(root_exc, aiohttp.ClientResponseError):
                return MessageErrorClassifier.classify_by_http_status(root_exc.status)
        except ImportError:
            pass

        # 13b. httpx transport errors = transient
        try:
            import httpx

            if isinstance(
                root_exc,
                (
                    httpx.ConnectError,
                    httpx.TimeoutException,
                    httpx.ReadError,
                    httpx.WriteError,
                    httpx.RemoteProtocolError,
                    httpx.PoolTimeout,
                ),
            ):
                return MessageErrorType.TRANSIENT

            # httpx HTTPStatusError has response with status_code
            if isinstance(root_exc, httpx.HTTPStatusError):
                return MessageErrorClassifier.classify_by_http_status(
                    root_exc.response.status_code
                )
        except ImportError:
            pass

        # 14. Other IndexingError subtypes (EmbeddingError, VectorStoreError, etc.)
        # are treated as transient since they may be infra-related
        if isinstance(root_exc, IndexingError):
            return MessageErrorType.TRANSIENT

        # 15. Default: assume transient (safer to retry than to drop)
        return MessageErrorType.TRANSIENT
