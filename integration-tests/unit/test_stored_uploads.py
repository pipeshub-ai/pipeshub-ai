"""Tests for StoredUploads: every chat attachment a test stored is removed, including a background upload's."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path
from typing import Any

import pytest
import requests
from helper.stored_uploads import StoredUploads

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[1]


def _answered(*record_ids: str) -> requests.Response:
    resp = requests.Response()
    resp.status_code = 200
    resp._content = json.dumps({"attachments": [{"recordId": r} for r in record_ids]}).encode()
    return resp


def test_an_upload_answered_after_the_test_ended_is_still_removed() -> None:
    deleted: list[tuple[str, Any]] = []
    stored = StoredUploads(lambda record_id, owner: deleted.append((record_id, owner)), join_timeout_s=1)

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
    stored = StoredUploads(lambda record_id, _owner: deleted.append(record_id), join_timeout_s=10)
    answer = threading.Event()

    def deck_upload() -> requests.Response:
        assert answer.wait(10)
        return _answered("deck")

    def csv_upload() -> requests.Response:
        raise requests.Timeout("the CSV upload timed out")

    deck = stored.start(deck_upload)
    with pytest.raises(requests.Timeout):
        csv_upload()
    assert deck.thread.is_alive()

    # The deck answers only once teardown has started; close must still see its upload.
    threading.Timer(0.3, answer.set).start()
    stored.close()
    assert not deck.thread.is_alive()
    assert deleted == ["deck"]


def test_teardown_waits_only_as_long_as_it_was_told() -> None:
    deleted: list[str] = []
    stored = StoredUploads(lambda record_id, _owner: deleted.append(record_id), join_timeout_s=0.2)
    answer = threading.Event()
    deck = stored.start(lambda: (answer.wait(10), _answered("slow"))[1])

    started = time.monotonic()
    stored.close()
    assert time.monotonic() - started < 2
    assert deleted == []

    answer.set()
    deck.wait(timeout=10)
    assert deleted == ["slow"]


def test_a_worker_whose_request_raised_stores_nothing_and_keeps_the_error() -> None:
    deleted: list[str] = []
    stored = StoredUploads(lambda record_id, _owner: deleted.append(record_id), join_timeout_s=5)

    def fails() -> requests.Response:
        raise requests.ConnectionError("refused")

    deck = stored.start(fails)
    assert deck.wait(timeout=5) is None
    assert isinstance(deck.error, requests.ConnectionError)
    stored.close()
    assert deleted == []


def test_a_pending_deck_is_removed_before_pytest_exits_when_the_csv_request_raised(tmp_path: Path) -> None:
    """The case the integration test meets: its CSV request raises while the daemon deck worker is still waiting.

    Run in a pytest process of its own, with the class fixture's teardown as the integration test has it, so that a
    worker left running when that process exits would be lost, and its upload with it.
    """
    log = tmp_path / "deleted.txt"
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (tmp_path / "test_inner.py").write_text(textwrap.dedent(f"""
        import json
        import threading

        import pytest
        import requests
        from helper.stored_uploads import StoredUploads

        def answered(record_id):
            resp = requests.Response()
            resp.status_code = 200
            resp._content = json.dumps({{"attachments": [{{"recordId": record_id}}]}}).encode()
            return resp

        def delete(record_id, owner):
            with open({str(log)!r}, "a", encoding="utf-8") as out:
                out.write(record_id + "\\n")

        class TestUpload:
            @pytest.fixture(autouse=True)
            def _setup(self):
                self.stored = StoredUploads(delete, join_timeout_s=30)
                yield
                self.stored.close()

            def test_csv_raises(self):
                answer = threading.Event()
                self.stored.start(lambda: (answer.wait(30), answered("deck"))[1])
                threading.Timer(0.5, answer.set).start()
                raise requests.Timeout("the CSV upload timed out")
    """), encoding="utf-8")

    env = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, [str(_ROOT), os.environ.get("PYTHONPATH")]))}
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-c", str(tmp_path / "pytest.ini"),
         str(tmp_path / "test_inner.py")],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=120, check=False,
    )
    assert "1 failed" in result.stdout, result.stdout[-2000:] + result.stderr[-2000:]
    assert "Timeout" in result.stdout
    assert log.read_text(encoding="utf-8").split() == ["deck"]
