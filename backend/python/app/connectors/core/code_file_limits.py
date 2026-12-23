"""The content-indexing ceiling for code files, and what a file above it is told.

Shared by the code hosts (GitHub, GitLab): a file over the ceiling keeps its record, visible and findable by name, with
content indexing off and one reason, whether its size was known at sync or only at download.
"""

from __future__ import annotations

from fastapi import HTTPException

from app.config.constants.http_status_code import HttpStatusCode
from app.connectors.core.base.error.stream_errors import SOURCE_REFUSAL_HEADER

CODE_FILE_MAX_SIZE_BYTES = 5 * 1024 * 1024  # 5 MB


def too_large_reason(size: int | None = None) -> str:
    """The reason a file over the content limit is not indexed: the same words whether the size was known at sync or only
    at download. Shown to people, so it holds no path or repository name. ``None``: the size is not known, only that the
    file is larger than the limit (a download stopped past it, or a file the host left out of a size-filtered fetch)."""
    if size is None:
        return (
            f"File is over {CODE_FILE_MAX_SIZE_BYTES} bytes, above the {CODE_FILE_MAX_SIZE_BYTES}-byte "
            "content-indexing limit; metadata synced, content not indexed"
        )
    return (
        f"File is {size} bytes, above the {CODE_FILE_MAX_SIZE_BYTES}-byte "
        "content-indexing limit; metadata synced, content not indexed"
    )


def oversized_file(size: int | None = None) -> HTTPException:
    """413 for a file over the limit, found at download.

    Marked as the source's refusal so indexing stores this detail as the reason: the record ends AUTO_INDEX_OFF, as it
    would have at sync had the size been known then, and stays searchable by name.
    """
    return HTTPException(
        status_code=HttpStatusCode.PAYLOAD_TOO_LARGE.value,
        detail=too_large_reason(size),
        headers={SOURCE_REFUSAL_HEADER: "1"},
    )
