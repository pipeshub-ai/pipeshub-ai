"""What an Atlassian toolset logs about an upstream error: its status and the error text's shape, never the text.

A vendor answers some failures with a whole HTML page (Atlassian's sign-in page is hundreds of lines), and a short
JSON body can name a person (an email, an account). The logging contract never logs a request or response body
(docs/logging.md), so the line is one static event with scalar fields: the status and its error class, the response's
media type (its ``type/subtype`` alone, when it is one) and the length of the error text the toolset read. That text
(the whole body, or the message a Data Center toolset took out of a JSON body) goes only to the agent, in the
returned ``details``.

The level is the error class's (``level_for``): an upstream 4xx or 5xx is WARNING, and a status that is not an error
(the toolset's own fault) is ERROR.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import TYPE_CHECKING

from app.utils.error_class import classify_error, level_for
from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    import logging

UPSTREAM_ERROR_EVENT = "atlassian.http_error"
# A media type's ``type/subtype`` (RFC 6838 restricted names), bounded: parameters such as ``name=`` or ``charset=``
# are dropped, since a header carries whatever the server wrote.
_MEDIA_TYPE = re.compile(r"[a-z0-9][a-z0-9!#$&^_.+-]{0,63}/[a-z0-9][a-z0-9!#$&^_.+-]{0,63}")


def log_upstream_error(
    logger: logging.Logger, toolset: str, status: object, error_text: object, headers: object = None,
) -> None:
    """The ``atlassian.http_error`` event for a failed call of ``toolset``: its status, media type and error text length."""
    error_class = classify_error(status) if isinstance(status, int) else "internal"
    log_event(
        logger, UPSTREAM_ERROR_EVENT, level=level_for(error_class),
        toolset=toolset, status=status, error_class=error_class, content_type=media_type(headers),
        error_text_chars=len(str(error_text)),
    )


def media_type(headers: object) -> str | None:
    """The response's ``Content-Type`` as ``type/subtype`` alone, lowercased; None when it names none."""
    if not isinstance(headers, Mapping):
        return None
    value = next((v for k, v in headers.items() if isinstance(k, str) and k.lower() == "content-type"), None)
    if not isinstance(value, str):
        return None
    match = _MEDIA_TYPE.fullmatch(value.split(";", 1)[0].strip().lower())
    return match.group(0) if match else None
