"""Tests for StoredUploads: every chat attachment a test stored is removed, including a background upload's."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import requests
from helper.stored_uploads import DeadlineExceeded, StoredUploads, post_by_deadline, record_ids

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[1]
# Each byte of a dripping reply comes well inside the read timeout, so only a wall-clock deadline ends it.
_DRIP_EVERY_S = 0.1
_DRIP_FOR_S = 30.0
_UNREAD_CHUNK = 1024 * 1024


def _answered(*record_ids: str) -> requests.Response:
    resp = requests.Response()
    resp.status_code = 200
    resp._content = json.dumps({"attachments": [{"recordId": r} for r in record_ids]}).encode()
    return resp


def _body(body: object) -> requests.Response:
    resp = requests.Response()
    resp.status_code = 200
    resp._content = json.dumps(body).encode()
    return resp


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    left: dict[str, threading.Event]


class _Handler(BaseHTTPRequestHandler):
    server: _Server

    def log_message(self, *_args: Any) -> None:  # noqa: ANN401 - BaseHTTPRequestHandler's own
        pass

    def _read_body(self) -> None:
        self.rfile.read(int(self.headers.get("Content-Length") or 0))

    def _drip(self, data: bytes) -> None:
        ends = time.monotonic() + _DRIP_FOR_S
        try:
            while time.monotonic() < ends:
                self.wfile.write(data)
                self.wfile.flush()
                time.sleep(_DRIP_EVERY_S)
        except OSError:
            self.server.left[self.path].set()

    def do_POST(self) -> None:
        if self.path == "/answer":
            self._read_body()
            body = json.dumps({"attachments": [{"recordId": "deck"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/drip-body":
            self._read_body()
            self.send_response(200)
            self.send_header("Content-Length", "1000000")
            self.end_headers()
            self._drip(b" ")
        elif self.path == "/drip-headers":
            self._read_body()
            self.wfile.write(b"HTTP/1.1 200 OK\r\nX-Slow: ")
            self._drip(b"a")
        elif self.path == "/unread":
            # Reads the body far slower than it is sent, so the upload stays blocked in send past its deadline.
            try:
                while self.connection.recv(_UNREAD_CHUNK):
                    time.sleep(_DRIP_EVERY_S)
            except OSError:
                pass
            self.server.left["/unread"].set()


@pytest.fixture
def server() -> Iterator[_Server]:
    srv = _Server(("127.0.0.1", 0), _Handler)
    srv.left = {path: threading.Event() for path in ("/drip-body", "/drip-headers", "/unread")}
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()


def _url(srv: _Server, path: str) -> str:
    return f"http://127.0.0.1:{srv.server_address[1]}{path}"


@pytest.mark.parametrize("attachments", [1, "rec-1", {"recordId": "rec-1"}, None, True])
def test_an_attachments_value_that_is_not_a_list_stores_nothing(attachments: object) -> None:
    assert record_ids(_body({"attachments": attachments})) == []


def test_usable_ids_are_still_read_from_a_list_with_bad_items() -> None:
    body = {"attachments": [{"recordId": "a"}, 1, None, {"recordId": 2}, {}, "b", {"recordId": "c"}]}
    assert record_ids(_body(body)) == ["a", "c"]


@pytest.mark.parametrize(
    ("path", "body"),
    [("/drip-body", b"x"), ("/drip-headers", b"x"), ("/unread", b"x" * (64 * 1024 * 1024))],
    ids=["dripping-body", "dripping-headers", "body-never-read"],
)
def test_a_request_ends_by_its_deadline_and_the_server_sees_the_client_leave(
    server: _Server, path: str, body: bytes,
) -> None:
    started = time.monotonic()
    with pytest.raises(DeadlineExceeded):
        post_by_deadline(_url(server, path), deadline=started + 1.0, data=body)
    assert time.monotonic() - started < 1.5
    assert server.left[path].wait(5)


def test_a_reply_inside_the_deadline_is_returned_whole(server: _Server) -> None:
    resp = post_by_deadline(_url(server, "/answer"), deadline=time.monotonic() + 10, data=b"deck")
    assert resp.status_code == 200
    assert record_ids(resp) == ["deck"]


def test_a_deadline_already_passed_sends_nothing(server: _Server) -> None:
    with pytest.raises(DeadlineExceeded):
        post_by_deadline(_url(server, "/answer"), deadline=time.monotonic() - 1)


def test_teardown_outlasts_a_dripping_deck_and_its_worker_has_ended(server: _Server) -> None:
    stored = StoredUploads(lambda _record_id, _owner: None, grace_s=1)
    deck = stored.start(lambda deadline: post_by_deadline(_url(server, "/drip-body"), deadline=deadline), within_s=1)

    started = time.monotonic()
    stored.close()
    assert time.monotonic() - started < 2.5
    assert not deck.thread.is_alive()
    assert isinstance(deck.error, DeadlineExceeded)


def test_the_upload_worker_is_not_a_daemon() -> None:
    stored = StoredUploads(lambda _record_id, _owner: None, grace_s=1)
    deck = stored.start(lambda _deadline: _answered("deck"), within_s=1)
    assert deck.thread.daemon is False
    stored.close()


@pytest.fixture
def thread_errors(monkeypatch: pytest.MonkeyPatch) -> list[BaseException | None]:
    """Exceptions that escaped a thread unhandled."""
    escaped: list[BaseException | None] = []
    monkeypatch.setattr(threading, "excepthook", lambda args: escaped.append(args.exc_value))
    return escaped


def test_a_worker_answered_with_a_malformed_body_finishes_without_an_error(
    thread_errors: list[BaseException | None],
) -> None:
    deleted: list[str] = []
    stored = StoredUploads(lambda record_id, _owner: deleted.append(record_id), grace_s=1)
    malformed = _body({"attachments": 1})

    deck = stored.start(lambda _deadline: malformed, within_s=5)
    assert deck.wait(timeout=5) is malformed
    assert deck.error is None
    stored.close()
    assert deleted == []
    assert thread_errors == []


class _BodyRaises(requests.Response):
    def json(self, **_kwargs: Any) -> Any:  # noqa: ANN401 - matches requests.Response.json
        raise RuntimeError("body could not be read")


def test_an_exception_after_the_request_is_kept_in_the_error_not_left_unhandled(
    thread_errors: list[BaseException | None],
) -> None:
    resp = _BodyRaises()
    resp.status_code = 200
    stored = StoredUploads(lambda _record_id, _owner: None, grace_s=1)

    deck = stored.start(lambda _deadline: resp, within_s=5)
    assert deck.wait(timeout=5) is None
    assert isinstance(deck.error, RuntimeError)
    assert thread_errors == []
    stored.close()


def test_an_upload_answered_after_the_test_ended_is_still_removed() -> None:
    deleted: list[tuple[str, Any]] = []
    stored = StoredUploads(lambda record_id, owner: deleted.append((record_id, owner)))

    stored.add(_answered("early"), owner="second")
    assert deleted == []
    stored.close()
    assert deleted == [("early", "second")]

    stored.add(_answered("late"))
    assert deleted == [("early", "second"), ("late", None)]

    failed = requests.Response()
    failed.status_code = 503
    failed._content = b'{"attachments": [{"recordId": "never"}]}'
    stored.add(failed)
    stored.add(None)
    assert deleted == [("early", "second"), ("late", None)]


def test_teardown_waits_for_a_pending_deck_when_the_csv_request_raised() -> None:
    deleted: list[str] = []
    stored = StoredUploads(lambda record_id, _owner: deleted.append(record_id), grace_s=1)
    answer = threading.Event()

    def deck_upload(_deadline: float) -> requests.Response:
        assert answer.wait(10)
        return _answered("deck")

    def csv_upload() -> requests.Response:
        raise requests.Timeout("the CSV upload timed out")

    deck = stored.start(deck_upload, within_s=10)
    with pytest.raises(requests.Timeout):
        csv_upload()
    assert deck.thread.is_alive()

    # The deck answers only once teardown has started; close must still see its upload.
    threading.Timer(0.3, answer.set).start()
    stored.close()
    assert not deck.thread.is_alive()
    assert deleted == ["deck"]


def test_teardown_waits_only_until_the_deadline_and_its_grace() -> None:
    deleted: list[str] = []
    stored = StoredUploads(lambda record_id, _owner: deleted.append(record_id), grace_s=0.1)
    answer = threading.Event()
    deck = stored.start(lambda _deadline: (answer.wait(10), _answered("slow"))[1], within_s=0.1)

    started = time.monotonic()
    stored.close()
    assert time.monotonic() - started < 2
    assert deleted == []

    answer.set()
    deck.wait(timeout=10)
    assert deleted == ["slow"]


def test_a_worker_whose_request_raised_stores_nothing_and_keeps_the_error() -> None:
    deleted: list[str] = []
    stored = StoredUploads(lambda record_id, _owner: deleted.append(record_id), grace_s=1)

    def fails(_deadline: float) -> requests.Response:
        raise requests.ConnectionError("refused")

    deck = stored.start(fails, within_s=5)
    assert deck.wait(timeout=5) is None
    assert isinstance(deck.error, requests.ConnectionError)
    stored.close()
    assert deleted == []


_INNER_HELPERS = """
    import json
    import os
    import time

    import pytest
    import requests
    from helper.stored_uploads import StoredUploads, post_by_deadline

    LOG = {log!r}

    def note(line):
        with open(LOG, "a", encoding="utf-8") as out:
            out.write(os.environ.get("PYTEST_XDIST_WORKER", "main") + " " + line + "\\n")

    def answered(record_id):
        resp = requests.Response()
        resp.status_code = 200
        resp._content = json.dumps({{"attachments": [{{"recordId": record_id}}]}}).encode()
        return resp

    def delete(record_id, owner):
        note("deleted " + record_id)
"""

_INNER_CONFTEST = """
    import os

    def pytest_unconfigure(config):
        with open({log!r}, "a", encoding="utf-8") as out:
            out.write(os.environ.get("PYTEST_XDIST_WORKER", "main") + " session-ended\\n")
"""


def _run_inner(tmp_path: Path, log: Path, tests: str, *args: str) -> subprocess.CompletedProcess[str]:
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (tmp_path / "conftest.py").write_text(textwrap.dedent(_INNER_CONFTEST.format(log=str(log))), encoding="utf-8")
    (tmp_path / "test_inner.py").write_text(
        textwrap.dedent(_INNER_HELPERS.format(log=str(log))) + textwrap.dedent(tests), encoding="utf-8",
    )
    # An outer xdist run's worker name would otherwise leak into the inner process's.
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_XDIST_", "PYTEST_CURRENT_TEST"))}
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(_ROOT), os.environ.get("PYTHONPATH")]))
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-c", str(tmp_path / "pytest.ini"),
         *args, str(tmp_path / "test_inner.py")],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120, check=False,
    )


def _events(log: Path) -> dict[str, list[str]]:
    """Each process's log lines, in order."""
    by_process: dict[str, list[str]] = {}
    for line in log.read_text(encoding="utf-8").splitlines():
        process, _, event = line.partition(" ")
        by_process.setdefault(process, []).append(event)
    return by_process


def test_a_pending_deck_is_removed_before_pytest_exits_when_the_csv_request_raised(tmp_path: Path) -> None:
    """The case the integration test meets: its CSV request raises while the deck worker is still waiting."""
    log = tmp_path / "events.txt"
    result = _run_inner(tmp_path, log, """
        import threading

        class TestUpload:
            @pytest.fixture(autouse=True)
            def _setup(self):
                self.stored = StoredUploads(delete)
                yield
                self.stored.close()

            def test_csv_raises(self):
                answer = threading.Event()
                self.stored.start(lambda _deadline: (answer.wait(30), answered("deck"))[1], within_s=30)
                threading.Timer(0.5, answer.set).start()
                raise requests.Timeout("the CSV upload timed out")
    """)
    assert "1 failed" in result.stdout, result.stdout[-2000:] + result.stderr[-2000:]
    assert "Timeout" in result.stdout
    assert _events(log) == {"main": ["deleted deck", "session-ended"]}


def test_a_deck_that_overruns_its_deadline_is_removed_before_a_plain_pytest_process_exits(tmp_path: Path) -> None:
    """A request that does not keep its deadline still registers its upload before a plain pytest process exits.

    Its answer is held back until ``pytest_unconfigure`` has written ``session-ended``.
    """
    log = tmp_path / "events.txt"
    result = _run_inner(tmp_path, log, """
        def after_the_session():
            ends = time.monotonic() + 30
            while time.monotonic() < ends:
                if "session-ended" in open(LOG, encoding="utf-8").read():
                    # Past interpreter shutdown, so a daemon worker would be gone before it answered.
                    time.sleep(0.5)
                    return answered("deck")
                time.sleep(0.01)
            raise AssertionError("the session never ended")

        class TestUpload:
            @pytest.fixture(autouse=True)
            def _setup(self):
                self.stored = StoredUploads(delete, grace_s=0.1)
                yield
                self.stored.close()

            def test_csv_raises(self):
                open(LOG, "a").close()
                self.stored.start(lambda _deadline: after_the_session(), within_s=0.1)
                raise requests.Timeout("the CSV upload timed out")
    """)
    assert "1 failed" in result.stdout, result.stdout[-2000:] + result.stderr[-2000:]
    assert _events(log) == {"main": ["session-ended", "deleted deck"]}


def test_under_xdist_every_deck_worker_ends_before_its_session_does(tmp_path: Path, server: _Server) -> None:
    """``-n 2`` as CI runs it: xdist kills a worker process 10 s after its session ends, so nothing may be left."""
    pytest.importorskip("xdist")
    log = tmp_path / "events.txt"
    result = _run_inner(tmp_path, log, f"""
        BASE = {_url(server, "")!r}

        class TestUpload:
            @pytest.fixture(autouse=True)
            def _setup(self):
                self.stored = StoredUploads(delete, grace_s=1)
                yield
                self.stored.close()

            def _deck(self, path):
                def send(deadline):
                    try:
                        return post_by_deadline(BASE + path, deadline=deadline, data=b"deck")
                    finally:
                        note("request-ended " + path)
                self.stored.start(send, within_s=1.5)

            def test_a_deck_that_answers(self):
                self._deck("/answer")
                raise requests.Timeout("the CSV upload timed out")

            def test_a_deck_that_drips(self):
                self._deck("/drip-body")
                raise requests.Timeout("the CSV upload timed out")
    """, "-n", "2")
    assert "2 failed" in result.stdout, result.stdout[-2000:] + result.stderr[-2000:]
    workers = {name: events for name, events in _events(log).items() if name.startswith("gw")}
    seen = [event for events in workers.values() for event in events]
    assert sorted(e for e in seen if e != "session-ended") == [
        "deleted deck", "request-ended /answer", "request-ended /drip-body",
    ]
    for events in workers.values():
        assert events[-1] == "session-ended", workers
