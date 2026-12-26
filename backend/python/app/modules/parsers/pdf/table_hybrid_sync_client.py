"""The synchronous client of ``/table-structure`` for the parse worker (emit mode).

Same contract as the plain async client: one attempt per request, no retry, no loop on a 429, and nothing reported to the
resource governor's downstream feedback, the backpressure coordinator or the parse-class limiter. The worker calls it from
its own thread, so it uses ``httpx.Client``. An error text never carries the URL or any header.
"""
from __future__ import annotations

import contextvars
import json
import threading
from typing import Any

import httpx

from app.modules.parsers.pdf.table_hybrid_client import (
    CONNECT_TIMEOUT_S,
    BatchOutcome,
    outcome_of,
    request_headers,
    service_url,
)


class SyncTableClient:
    def __init__(
        self, base_url: str | None = None, transport: httpx.BaseTransport | None = None, *, token: str | None = None
    ) -> None:
        self._base_url = (base_url or service_url()).rstrip("/")
        self._transport = transport
        self._token = token  # the parse service token minted by the caller (``table_structure_token``)

    def post_batch(self, meta: dict[str, Any], files: dict[str, bytes], *, deadline_ms: int, timeout_s: float) -> BatchOutcome:
        """One request; the worker waits at most *timeout_s* for it, upload included.

        httpx bounds each read and each write, not the request: a service that takes the upload or sends the answer a
        little at a time would hold the worker for many timeouts. The request runs on its own thread and the worker
        stops waiting at *timeout_s*; that thread then ends at its next per-operation timeout and its answer is dropped.
        """
        result: list[BatchOutcome | BaseException] = []
        ctx = contextvars.copy_context()
        sender = threading.Thread(
            target=ctx.run, args=(self._post_into, result, meta, files, deadline_ms, timeout_s),
            name="table-structure-post", daemon=True,
        )
        sender.start()
        sender.join(timeout_s)
        if not result:
            return BatchOutcome("timeout")
        if isinstance(result[0], BaseException):
            raise result[0]
        return result[0]

    def _post_into(
        self, result: list[BatchOutcome | BaseException], meta: dict[str, Any], files: dict[str, bytes], deadline_ms: int,
        timeout_s: float,
    ) -> None:
        try:
            result.append(self._post(meta, files, deadline_ms, timeout_s))
        except BaseException as exc:  # handed to the waiting worker, which raises it as the async client would
            result.append(exc)

    def _post(self, meta: dict[str, Any], files: dict[str, bytes], deadline_ms: int, timeout_s: float) -> BatchOutcome:
        timeout = httpx.Timeout(timeout_s, connect=min(CONNECT_TIMEOUT_S, timeout_s))
        try:
            with httpx.Client(timeout=timeout, transport=self._transport) as http:
                resp = http.post(
                    f"{self._base_url}/table-structure",
                    data={"meta": json.dumps(meta, separators=(",", ":"))},
                    files={name: (f"{name}.png", data, "image/png") for name, data in files.items()},
                    headers=request_headers(deadline_ms, self._token),
                )
        except httpx.ConnectError:
            return BatchOutcome("service_down")
        except httpx.TimeoutException:
            return BatchOutcome("timeout")
        except httpx.HTTPError:
            return BatchOutcome("error")
        return outcome_of(resp)
