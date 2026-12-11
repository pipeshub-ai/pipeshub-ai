"""What an Atlassian toolset logs about an upstream error: its status and the body's shape, never the body.

A vendor answers some failures with a whole HTML page (Atlassian's sign-in page is hundreds of lines), and a short
JSON body can name a person (an email, an account). The logging contract never logs a request or response body
(docs/logging.md), so the log line carries the status, the body's content type and its length; the body itself goes
only to the agent, in the returned ``details``.
"""

from __future__ import annotations

from collections.abc import Mapping

# A content type is a short token (``text/html; charset=UTF-8``); anything longer is not one.
_CONTENT_TYPE_LIMIT = 100


def error_log_line(status: object, body: object, headers: object = None) -> str:
    """``HTTP error <status>`` with the body's content type (when the response names one) and length, on one line."""
    shape = [f"{len(str(body))} characters"]
    content_type = _content_type(headers)
    if content_type:
        shape.insert(0, content_type)
    return f"HTTP error {status} ({', '.join(shape)})"


def _content_type(headers: object) -> str | None:
    if not isinstance(headers, Mapping):
        return None
    value = next((v for k, v in headers.items() if isinstance(k, str) and k.lower() == "content-type"), None)
    if not isinstance(value, str):
        return None
    value = " ".join(value.split())
    return value if value and len(value) <= _CONTENT_TYPE_LIMIT else None
