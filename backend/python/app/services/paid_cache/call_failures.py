"""Paid-result storage calls that failed, counted where the pod that makes them can serve the count.

The paid-result cache is optional, so its transport failures are kept from the indexing brake (see
``NodePaidResultStore``); this count is what replaces that signal. It is a plain in-process counter, not a plug-in's
metric: a parsing pod's ``/metrics`` (``app.services.parsing.load.render_metrics``) renders it, whether or not a
plug-in counts the ``paid_result.storage_call.failed`` event there.
"""

from __future__ import annotations

import threading

import aiohttp

#: connect: no connection was made. timeout: the call or a read outlasted its limit. disconnect: the transfer broke after
#: it started, either the connection dropped (the server closed it, a reset) or the body did not arrive intact (cut short,
#: malformed chunked encoding or compression): in each case the reply could not be used.
REASONS = ("connect", "timeout", "disconnect")

_lock = threading.Lock()
_counts: dict[str, int] = dict.fromkeys(REASONS, 0)


def reason_for(error: BaseException) -> str | None:
    """The failure kind a transport error is counted as, or None for an error that is not transport."""
    if isinstance(error, aiohttp.ClientConnectorError):  # before ClientOSError, which it extends
        return "connect"
    if isinstance(error, TimeoutError):  # asyncio.TimeoutError is TimeoutError since 3.11
        return "timeout"
    if isinstance(error, (aiohttp.ServerDisconnectedError, aiohttp.ClientOSError, aiohttp.ClientPayloadError)):
        return "disconnect"
    return None


def record(error: BaseException) -> None:
    reason = reason_for(error)
    if reason is None:
        return
    with _lock:
        _counts[reason] += 1


def snapshot() -> dict[str, int]:
    with _lock:
        return dict(_counts)


def reset() -> None:
    with _lock:
        for reason in _counts:
            _counts[reason] = 0
