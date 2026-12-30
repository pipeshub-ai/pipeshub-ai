"""Which Qdrant client errors a search may retry.

Qdrant reports its own search timeout as gRPC DEADLINE_EXCEEDED / HTTP 408 and
an unavailable shard as UNAVAILABLE / 503 (``lib/storage/src/content_manager/
conversions.rs`` and ``src/actix/helpers.rs`` in qdrant/qdrant); the client
raises the same codes for its own deadline and for a dropped connection.

A read that times out on the replicas can come back wrapped instead: Qdrant
answers INTERNAL / HTTP 500, "1 of 1 read operations failed: Timeout error:
Operation 'retrieve' timed out after 15s", and only the text says it timed out.

A search that needs the server's release and could not read it (``ServerVersionUnknown``) is the store being out of reach too.
"""

from __future__ import annotations

import grpc  # type: ignore
import httpx
from qdrant_client.http.exceptions import (  # type: ignore
    ResponseHandlingException,
    UnexpectedResponse,
)

from app.services.vector_db.errors import ServerVersionUnknown
from app.services.vector_db.models import SearchFailureKind

_GRPC_TRANSIENT = {
    grpc.StatusCode.DEADLINE_EXCEEDED: SearchFailureKind.TIMEOUT,
    grpc.StatusCode.UNAVAILABLE: SearchFailureKind.UNAVAILABLE,
}

_HTTP_TRANSIENT = {
    408: SearchFailureKind.TIMEOUT,
    502: SearchFailureKind.UNAVAILABLE,
    503: SearchFailureKind.UNAVAILABLE,
    504: SearchFailureKind.TIMEOUT,
}

_HTTP_INTERNAL = 500
_WRAPPED_TIMEOUT = "Timeout error:"
_NO_IDF_MODIFIER = "requires a sparse vector with the `idf` modifier"


def classify_qdrant_search_error(error: BaseException) -> SearchFailureKind | None:
    if isinstance(error, ServerVersionUnknown):
        return SearchFailureKind.UNAVAILABLE
    if isinstance(error, grpc.aio.AioRpcError):
        if error.code() is grpc.StatusCode.INTERNAL and _WRAPPED_TIMEOUT in (error.details() or ""):
            return SearchFailureKind.TIMEOUT
        return _GRPC_TRANSIENT.get(error.code())
    if isinstance(error, UnexpectedResponse):
        if error.status_code == _HTTP_INTERNAL and _WRAPPED_TIMEOUT.encode() in (error.content or b""):
            return SearchFailureKind.TIMEOUT
        return _HTTP_TRANSIENT.get(error.status_code or 0)
    if isinstance(error, ResponseHandlingException):
        source = error.source
        if isinstance(source, httpx.TimeoutException):
            return SearchFailureKind.TIMEOUT
        if isinstance(source, httpx.NetworkError):
            return SearchFailureKind.UNAVAILABLE
    return None


def lacks_idf_modifier(error: BaseException) -> bool:
    """Whether Qdrant refused a search's IDF corpus because the collection's sparse vector counts no IDF."""
    if isinstance(error, grpc.aio.AioRpcError):
        return _NO_IDF_MODIFIER in (error.details() or "")
    return isinstance(error, UnexpectedResponse) and _NO_IDF_MODIFIER.encode() in (error.content or b"")
