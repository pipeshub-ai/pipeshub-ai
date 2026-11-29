"""The hash of a spooled file runs in a worker thread, in pieces (S17, H14), and equals the hash of its bytes."""
from __future__ import annotations

import asyncio
import hashlib
import os
import time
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

BIG = 192 * 1024 * 1024


async def lag_probe(stop: asyncio.Event) -> list[float]:
    """How late a 5 ms timer fires: a loop that is blocked shows it."""
    lags: list[float] = []
    while not stop.is_set():
        t0 = time.perf_counter()
        await asyncio.sleep(0.005)
        lags.append(time.perf_counter() - t0 - 0.005)
    return lags


async def test_hashing_a_spooled_record_does_not_block_the_loop(spool) -> None:  # noqa: F811
    handle = spool.open_handle(BIG)
    os.truncate(handle.path, BIG)  # 192 MiB of zeros, sparse
    handle.size = BIG
    handle.close_writer()
    # Cost of one hash of this file, for scale: the loop must stay free for far less than this.
    t0 = time.perf_counter()
    sp.hash_path(handle.path, hashlib.sha256)
    one_hash = time.perf_counter() - t0
    assert one_hash > 0.15, "the file is too small for this host to show a blocked loop"

    ep, _l, processor, graph = _make_event_processor()
    graph.get_document.return_value = {"_key": "rec-1", "recordType": "FILE"}
    event = _make_event_payload(extension="docx", mime_type=CASES["docx"][1], buffer=None)
    processor.process_docx_document = MagicMock(side_effect=_mock_processor_gen)
    stop = asyncio.Event()
    probe = asyncio.create_task(lag_probe(stop))
    await asyncio.sleep(0.05)
    with patch.object(ep, "_find_duplicate_records", AsyncMock(return_value=[])):
        await _drain(ep.on_event(event, spool_handle=handle))
    stop.set()
    lags = sorted(await probe)
    assert len(lags) > 10  # the probe ran while the event worked
    assert lags[-1] < one_hash / 3, f"the loop stalled {lags[-1]:.3f}s; one hash of the file takes {one_hash:.3f}s"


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
