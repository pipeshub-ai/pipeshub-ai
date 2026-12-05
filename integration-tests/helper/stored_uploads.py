"""Chat attachments a test stored, removed when the test ends, including those a background upload stores.

A test that sends an upload from a worker thread (to measure another request while that one is running) can fail
before it waits for the worker: the other request raises, or an assertion fails first. ``close`` therefore joins every
worker ``start`` launched, within one bounded wait, before it removes what was registered. A ``requests`` timeout is
not a wall-clock deadline, so a worker can outlast that wait; it then removes its own upload when the answer arrives.
The worker is not a daemon, so interpreter shutdown waits for it rather than killing it between the server storing
the upload and the worker removing it. The wait is still bounded: the reply is a small JSON body, so it takes at most
the connect timeout plus the read timeout plus the time to read that body.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

    import requests

logger = logging.getLogger(__name__)


def record_ids(resp: requests.Response | None) -> list[str]:
    """The attachments a 200 upload stored, read without trusting the body's shape."""
    if resp is None or resp.status_code != 200:
        return []
    try:
        body = resp.json()
    except ValueError:
        return []
    items = body.get("attachments") if isinstance(body, dict) else None
    if not isinstance(items, list):
        return []
    return [
        item["recordId"] for item in items
        if isinstance(item, dict) and isinstance(item.get("recordId"), str)
    ]


class PendingUpload:
    """An upload sent from a worker thread. ``wait`` returns its answer, or None if it raised or has not answered."""

    def __init__(self, thread: threading.Thread) -> None:
        self.thread = thread
        self.response: requests.Response | None = None
        self.error: Exception | None = None

    def wait(self, timeout: float) -> requests.Response | None:
        self.thread.join(timeout=timeout)
        return self.response


class StoredUploads:
    """Attachments a test stored, removed by ``close``.

    ``join_timeout_s`` bounds how long ``close`` waits for all outstanding workers together; set it a little above
    the workers' own request timeout, so a worker normally finishes (answered or timed out) before it returns.
    """

    def __init__(self, delete: Callable[[str, Any], None], *, join_timeout_s: float) -> None:
        self._delete = delete
        self._join_timeout_s = join_timeout_s
        self._lock = threading.Lock()
        self._items: list[tuple[str, Any]] = []
        self._workers: list[PendingUpload] = []
        self._closed = False

    def add(self, resp: requests.Response | None, owner: Any = None) -> None:  # noqa: ANN401 - the deleter's own
        ids = record_ids(resp)
        with self._lock:
            if not self._closed:
                self._items.extend((record_id, owner) for record_id in ids)
                return
        self._remove([(record_id, owner) for record_id in ids])

    def start(self, request: Callable[[], requests.Response], owner: Any = None) -> PendingUpload:  # noqa: ANN401
        """Send ``request`` from a worker that registers its answer itself, before anything reads it."""

        def run() -> None:
            try:
                resp = request()
                self.add(resp, owner)
            except Exception as exc:  # noqa: BLE001 - kept for the test to report; the thread has no caller
                pending.error = exc
                return
            pending.response = resp

        pending = PendingUpload(threading.Thread(target=run, daemon=False, name="stored-upload"))
        with self._lock:
            if self._closed:
                raise RuntimeError("StoredUploads is closed")
            self._workers.append(pending)
        pending.thread.start()
        return pending

    def close(self) -> None:
        with self._lock:
            workers = list(self._workers)
        deadline = time.monotonic() + self._join_timeout_s
        for pending in workers:
            pending.thread.join(timeout=max(0.0, deadline - time.monotonic()))
        still_running = sum(pending.thread.is_alive() for pending in workers)
        if still_running:
            logger.warning(
                "stored_uploads.close: %d upload(s) still running after %.0fs; each removes its own upload when "
                "it answers", still_running, self._join_timeout_s,
            )
        with self._lock:
            self._closed = True
            items, self._items = self._items, []
        self._remove(items)

    def _remove(self, items: list[tuple[str, Any]]) -> None:
        # Best effort: a cleanup failure must not hide the test's own.
        for record_id, owner in items:
            try:
                self._delete(record_id, owner)
            except Exception:  # noqa: BLE001, S112 - cleanup only
                continue
