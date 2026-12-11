"""Upstream error bodies, cut down for a log line.

A vendor answers some failures with a whole HTML page (Atlassian's sign-in page is hundreds of lines). The
toolsets already cut what they return to the agent; ``clip_for_log`` cuts what they log the same way, on one line.
It masks credentials in the whole body before it cuts: the log's own redaction matches whole values, so a secret the
cut split would otherwise keep its first part.
"""

from __future__ import annotations

from app.utils.log_redaction import redact_secrets_in_text

ERROR_LOG_LIMIT = 500


def clip_for_log(text: object, limit: int = ERROR_LOG_LIMIT) -> str:
    """``text`` with credentials masked, on one line, at most ``limit`` characters, with a note of how much was left
    out."""
    flat = " ".join(redact_secrets_in_text(str(text)).split())
    if len(flat) <= limit:
        return flat
    return f"{flat[:limit]}… ({len(flat) - limit} more characters)"
