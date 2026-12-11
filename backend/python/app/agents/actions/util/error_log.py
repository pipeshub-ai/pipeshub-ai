"""Upstream error bodies, cut down for a log line.

A vendor answers some failures with a whole HTML page (Atlassian's sign-in page is hundreds of lines). The
toolsets already cut what they return to the agent; ``clip_for_log`` cuts what they log the same way, on one line.
"""

from __future__ import annotations

ERROR_LOG_LIMIT = 500


def clip_for_log(text: object, limit: int = ERROR_LOG_LIMIT) -> str:
    """``text`` on one line, at most ``limit`` characters, with a note of how much was left out."""
    flat = " ".join(str(text).split())
    if len(flat) <= limit:
        return flat
    return f"{flat[:limit]}… ({len(flat) - limit} more characters)"
