"""The hash of a spooled file runs in a worker thread, in pieces, and equals the hash of its bytes."""
from __future__ import annotations

import asyncio
import hashlib
import os
import threading
import tracemalloc
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules.pipeline.fingerprint import content_revision, content_revision_of_file
from app.utils import spool as sp
from tests.support.office_samples import PLAIN_BY_EXTENSION
from tests.unit.events.test_events import (
    _drain,
    _make_event_payload,
    _make_event_processor,
    _mock_processor_gen,
)
from tests.unit.events.test_spooled_input_parity import CASES, handle_of
from tests.unit.services.messaging.spool_support import spool  # noqa: F401


async def test_hashing_a_spooled_record_does_not_block_the_loop(spool, monkeypatch) -> None:  # noqa: F811
    """A handshake, not a timing ratio: the first hash of the record blocks its thread until a callback that the
    event loop runs releases it. If the hash ran on the loop's own thread the callback could never run while it
    waits, so the wait would time out. Holds on any CPU speed.
    Kills: hashing the file on the event loop (``spool.hash_file`` / ``content_revision_of_file`` called directly)."""
    handle = handle_of(spool, os.urandom(4096))
    loop = asyncio.get_running_loop()
    main_thread = threading.get_ident()
    released = threading.Event()
    seen: dict[str, object] = {}
    real_hash_path = sp.hash_path

    def loop_callback() -> None:
        seen["callback_ran_during_hash"] = True
        released.set()

    def hash_path(path, factory=hashlib.sha256) -> str:
        if "thread" not in seen:  # the first hash of the event only
            seen["thread"] = threading.get_ident()
            loop.call_soon_threadsafe(loop_callback)
            seen["released"] = released.wait(5)  # a deadline: a blocked loop fails here instead of hanging
        return real_hash_path(path, factory)

    monkeypatch.setattr(sp, "hash_path", hash_path)

    ep, _l, processor, graph = _make_event_processor()
    graph.get_document.return_value = {"_key": "rec-1", "recordType": "FILE"}
    event = _make_event_payload(extension="docx", mime_type=CASES["docx"][1], buffer=None)
    processor.process_docx_document = MagicMock(side_effect=_mock_processor_gen)
    with patch.object(ep, "_find_duplicate_records", AsyncMock(return_value=[])):
        await _drain(ep.on_event(event, spool_handle=handle))
    assert seen.get("thread") not in (None, main_thread), "the hash did not run in a worker thread"
    assert seen.get("released") is True and seen.get("callback_ran_during_hash") is True, "the loop was blocked"


async def test_the_hashes_equal_those_of_the_bytes(spool) -> None:  # noqa: F811
    ep, *_ = _make_event_processor()
    shapes = {
        "binary": (os.urandom(3 * 1024 * 1024 + 17), None, None),
        "docx": (PLAIN_BY_EXTENSION["docx"](), None, None),
        "html": (b"<html><body><script>x</script><p>text</p></body></html>", "text/html", None),
        "confluence": (b"<p id='a'>text</p>", None, "CONFLUENCE_PAGE"),
        "json object": (b'{"b": 1, "a": [1, 2]}', None, None),
        "json blocks": (b'{"blocks": [{"data": "x"}], "block_groups": []}', None, None),
        "utf16 json": ('{"a": 1}'.encode("utf-16"), None, None),
        "bom json": (b'\xef\xbb\xbf{"a": 1}', None, None),
        "json array": (b"[1, 2, 3]", None, None),
        # past any fixed probe: the object starts after more space than one read of the head holds
        "json after long space": (b" " * 200_000 + b'{"b": 1, "a": 2}', None, None),
        "only space": (b" \n\t" * 50_000, None, None),
    }
    for name, (data, mime, record_type) in shapes.items():
        handle = handle_of(spool, data)
        assert content_revision_of_file(handle.path) == content_revision(data), name
        assert await ep._spooled_md5(handle, record_type, mime) == ep._hash_for_dedup(data, record_type, mime), name
        handle.release()


def test_a_hash_holds_no_whole_file_buffer(spool) -> None:  # noqa: F811
    handle = spool.open_handle(64 * 1024 * 1024)
    os.truncate(handle.path, 64 * 1024 * 1024)
    handle.size = 64 * 1024 * 1024
    handle.close_writer()
    tracemalloc.start()
    try:
        content_revision_of_file(handle.path)
        handle.hash_file(hashlib.md5)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 8 * 1024 * 1024


@pytest.mark.parametrize("size", [1, sp.HASH_CHUNK_BYTES - 1, sp.HASH_CHUNK_BYTES, sp.HASH_CHUNK_BYTES + 1])
def test_pieces_of_every_boundary_size_hash_like_the_bytes(spool, size: int) -> None:  # noqa: F811
    data = os.urandom(size)
    handle = handle_of(spool, data)
    assert handle.hash_file(hashlib.md5) == hashlib.md5(data).hexdigest()


async def test_a_repository_file_is_hashed_as_its_bytes_whether_spooled_or_not(spool) -> None:  # noqa: F811
    """Two repository files that differ in any byte never share a hash, on the spool path as on the bytes path."""
    ep, *_ = _make_event_processor()
    pairs = [
        (b"<html><script>a(1)</script><p>x</p></html>\n", b"<html><script>b(2)</script><p>x</p></html>\n", "text/html"),
        (b'{"a": 1, "b": 2}\n', b'{"b": 2, "a": 1}\n', "application/json"),
    ]
    for first, second, mime in pairs:
        hashes = []
        for data in (first, second):
            handle = handle_of(spool, data)
            spooled = await ep._spooled_md5(handle, "FILE", mime, "GITHUB")
            assert spooled == ep._hash_for_dedup(data, "FILE", mime, "GITHUB")
            hashes.append(spooled)
            handle.release()
        assert hashes[0] != hashes[1]
    empty = handle_of(spool, b"")
    assert await ep._spooled_md5(empty, "FILE", "text/plain", "GITHUB") is None
    empty.release()


async def test_a_whitespace_only_repository_file_hashes_alike_spooled_or_not(spool) -> None:  # noqa: F811
    ep, *_ = _make_event_processor()
    for data in (b" \n\t" * 50_000, b"\n"):
        handle = handle_of(spool, data)
        assert await ep._spooled_md5(handle, "FILE", "text/plain", "GITLAB") == ep._hash_for_dedup(data, "FILE", "text/plain", "GITLAB")
        handle.release()
