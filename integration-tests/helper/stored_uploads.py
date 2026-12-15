"""Chat attachments a test stored, removed when the test ends, including those a background upload stores.

A test that sends an upload from a worker thread (to measure another request while that one is running) can fail
before it waits for the worker: the other request raises, or an assertion fails first. Teardown cannot rely on the
process living on after it: pytest-xdist kills a worker process 10 s after its session ends. So every background
upload runs against a wall-clock deadline (``start`` hands it one; ``post_by_deadline`` keeps it), and ``close`` waits
for each worker until that deadline plus a short grace before it removes what was registered. By then the worker has
either registered its answer or given up and closed its connection.

A ``requests`` timeout is no such deadline: the read timeout bounds each gap between bytes, so a reply that keeps
dripping never reaches it. ``post_by_deadline`` shuts the connection's socket down at the deadline, which ends a
blocked send or read at once, wherever the request is.

One case stays uncovered: the server finished the upload, but the client reached its deadline before the reply was
read. The upload route removes what it stored when the client leaves while it is still running, not after it is
done, and no route lists a user's uploads to find it by.
"""

from __future__ import annotations

import logging
import socket
import threading
import time
from typing import TYPE_CHECKING, Any

import requests
from requests.adapters import HTTPAdapter

if TYPE_CHECKING:
    from collections.abc import Callable

logger = logging.getLogger(__name__)

# How long ``close`` waits past a worker's deadline: the worker still registers its answer after the request.
GRACE_S = 5.0
_CHUNK = 64 * 1024


class DeadlineExceeded(requests.Timeout):
    """The request was cut off at its deadline."""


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


class _Sockets:
    """The sockets one request opened; ``expire`` shuts them down and any opened later."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._socks: list[socket.socket] = []
        self.expired = False

    def add(self, sock: socket.socket) -> None:
        with self._lock:
            self._socks.append(sock)
            expired = self.expired
        if expired:
            _shut(sock)

    def expire(self) -> None:
        with self._lock:
            self.expired = True
            socks = list(self._socks)
        for sock in socks:
            _shut(sock)


def _shut(sock: socket.socket) -> None:
    try:
        # The plain socket's shutdown, also for TLS: SSLSocket.shutdown drops the TLS state under the reading thread.
        socket.socket.shutdown(sock, socket.SHUT_RDWR)
    except OSError:
        pass


class _WatchedAdapter(HTTPAdapter):
    def __init__(self, sockets: _Sockets) -> None:
        super().__init__(max_retries=0)
        self._sockets = sockets

    def get_connection_with_tls_context(self, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 - urllib3's pool
        pool = super().get_connection_with_tls_context(*args, **kwargs)
        base = pool.ConnectionCls
        if not getattr(base, "_watched", False):
            sockets = self._sockets

            class Watched(base):  # type: ignore[valid-type, misc]
                _watched = True

                def connect(self) -> None:
                    super().connect()
                    sockets.add(self.sock)

            pool.ConnectionCls = Watched
        return pool


def post_by_deadline(
    url: str, *, deadline: float, connect_timeout_s: float = 10.0, **kwargs: Any,  # noqa: ANN401 - requests' own
) -> requests.Response:
    """POST ``url`` and read the whole reply, or raise ``DeadlineExceeded``, by ``deadline`` (``time.monotonic()``).

    At the deadline the connection is shut down wherever the request is (sending the body, waiting for the reply or
    reading it), so the server sees the client leave.
    """
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise DeadlineExceeded("the deadline passed before the request was sent")
    sockets = _Sockets()
    timer = threading.Timer(remaining, sockets.expire)
    timer.daemon = True
    timer.start()
    try:
        with requests.Session() as session:
            adapter = _WatchedAdapter(sockets)
            session.mount("http://", adapter)
            session.mount("https://", adapter)
            try:
                resp = session.post(
                    url, stream=True, timeout=(min(connect_timeout_s, remaining), remaining), **kwargs,
                )
                try:
                    content = bytearray()
                    for chunk in resp.iter_content(_CHUNK):
                        content += chunk
                        if time.monotonic() >= deadline:
                            sockets.expire()
                            break
                finally:
                    resp.close()
            except (requests.RequestException, OSError) as exc:
                # The socket timeouts are capped at the time left, so one may fire just before the shutdown does.
                if sockets.expired or time.monotonic() >= deadline:
                    raise DeadlineExceeded(f"no complete reply within the deadline: {exc}") from exc
                raise
            # A reply with no length ends at the shutdown without an error.
            if sockets.expired:
                raise DeadlineExceeded("no complete reply within the deadline")
    finally:
        timer.cancel()
    resp._content = bytes(content)
    resp._content_consumed = True
    return resp


class PendingUpload:
    """An upload sent from a worker thread. ``wait`` returns its answer, or None if it raised or has not answered."""

    def __init__(self, thread: threading.Thread, deadline: float, grace_s: float = GRACE_S) -> None:
        self.thread = thread
        self.deadline = deadline
        self.grace_s = grace_s
        self.response: requests.Response | None = None
        self.error: Exception | None = None

    def wait(self, timeout: float | None = None) -> requests.Response | None:
        """Wait ``timeout`` seconds, or by default until the deadline plus the grace."""
        if timeout is None:
            timeout = max(0.0, self.deadline + self.grace_s - time.monotonic())
        self.thread.join(timeout=timeout)
        return self.response


class StoredUploads:
    """Attachments a test stored, removed by ``close``.

    ``grace_s`` is how long ``close`` waits for a worker past its deadline.
    """

    def __init__(self, delete: Callable[[str, Any], None], *, grace_s: float = GRACE_S) -> None:
        self._delete = delete
        self._grace_s = grace_s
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

    def start(
        self, request: Callable[[float], requests.Response], *, within_s: float, owner: Any = None,  # noqa: ANN401
    ) -> PendingUpload:
        """Send ``request(deadline)`` from a worker that registers its answer itself, before anything reads it.

        ``request`` must answer or give up by ``deadline``, ``within_s`` from now (``post_by_deadline`` does).
        """

        def run() -> None:
            try:
                resp = request(pending.deadline)
                self.add(resp, owner)
            except Exception as exc:  # noqa: BLE001 - kept for the test to report; the thread has no caller
                pending.error = exc
                return
            pending.response = resp

        # Not a daemon: in a plain pytest run, a request that overran its deadline still registers before exit.
        thread = threading.Thread(target=run, daemon=False, name="stored-upload")
        pending = PendingUpload(thread, time.monotonic() + within_s, self._grace_s)
        with self._lock:
            if self._closed:
                raise RuntimeError("StoredUploads is closed")
            self._workers.append(pending)
        thread.start()
        return pending

    def close(self) -> None:
        with self._lock:
            workers = list(self._workers)
        for pending in workers:
            pending.wait()
        still_running = sum(pending.thread.is_alive() for pending in workers)
        if still_running:
            logger.warning(
                "stored_uploads.close: %d upload(s) still running past their deadline; each removes its own upload "
                "if it answers", still_running,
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
