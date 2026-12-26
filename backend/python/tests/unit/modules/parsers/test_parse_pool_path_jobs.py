"""A parse job for a spooled record carries the file's path, never its bytes.

The job is pickled to a worker process, so a 200 MB file used to be copied into the pipe and again in the worker.
Now the job is a few hundred bytes and the worker opens the record's file read-only.
"""
from __future__ import annotations

import logging
import os
import pickle
import stat
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import pytest

from app.modules.parsers import parse_pool
from app.modules.parsers.excel.excel_parser import ExcelParser
from app.modules.parsers.pdf import docling_processor
from app.modules.parsers.pdf.layout_pages import parse_pdf_layout, parse_pdf_layout_file
from app.modules.parsers.pdf.pdfplumber_opencv_processor import (
    PDFPlumberOpenCVProcessor,
)
from tests.support.log_capture import assert_not_logged
from tests.support.pdf_samples import text_pdf
from tests.unit.services.messaging.spool_support import spool  # noqa: F401

if TYPE_CHECKING:
    from collections.abc import Iterator

    from app.utils import spool as sp

BIG = 200 * 1024 * 1024
LIMIT = 4096


def big_handle(spool_: sp.RecordSpool) -> sp.SpoolHandle:
    """A handle over a 200 MB (sparse) file: nothing is written, so the test costs no disk and no memory."""
    handle = spool_.open_handle(BIG)
    os.truncate(handle.path, BIG)
    handle.size = BIG
    handle.close_writer()
    return handle


def handle_of(spool_: sp.RecordSpool, data: bytes) -> sp.SpoolHandle:
    handle = spool_.open_handle(len(data))
    handle.write(data)
    handle.close_writer()
    return handle


async def test_the_pdf_job_is_a_path_under_4_kib(spool) -> None:  # noqa: F811
    handle = big_handle(spool)
    seen: list[tuple[Any, tuple, dict]] = []

    async def spy(fn: Any, *args: Any, **kwargs: Any) -> list:  # noqa: ANN401
        seen.append((fn, args, kwargs))
        return []

    with patch.object(parse_pool, "submit", spy):
        await PDFPlumberOpenCVProcessor(logging.getLogger("t"), MagicMock()).parse_document("a.pdf", handle)

    fn, args, kwargs = seen[0]
    assert fn is parse_pdf_layout_file and args == (handle.path,)
    assert kwargs["size"] == BIG  # admission still prices the file by its size
    assert len(pickle.dumps((fn, args))) < LIMIT


async def test_the_workbook_job_is_a_path_under_4_kib(spool) -> None:  # noqa: F811
    handle = big_handle(spool)
    seen: list[tuple] = []

    def spy(fn: Any, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        seen.append((fn, args, kwargs))
        raise RuntimeError("stop after the job is made")

    with patch.object(parse_pool, "run_blocking", spy), pytest.raises(RuntimeError):
        ExcelParser(logging.getLogger("t"), MagicMock()).load_workbook_from_spool(handle)

    fn, args, kwargs = seen[0]
    assert args[0] == handle.path and kwargs["size"] == BIG
    assert len(pickle.dumps((fn, args))) < LIMIT


async def test_the_docling_job_is_a_path_under_4_kib(spool) -> None:  # noqa: F811
    handle = big_handle(spool)
    job = await docling_processor._job_input("a.docx", handle)
    assert isinstance(job, str) and job.endswith(".docx")
    assert os.stat(job).st_ino == os.stat(handle.path).st_ino  # a link to the same file, not a copy
    assert len(pickle.dumps((docling_processor._parse_document_file_in_worker, ("a.docx", job, None)))) < LIMIT
    handle.release()
    assert not os.path.exists(job)  # the link goes with the file


def test_a_job_made_from_bytes_still_carries_them() -> None:
    """Below the threshold nothing changes: the bytes are the job."""
    data = b"x" * 100_000
    assert len(pickle.dumps((parse_pdf_layout, (data,)))) > len(data)


@pytest.fixture
def pool(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv(parse_pool.WORKERS_ENV, "1")
    governor = MagicMock()
    governor.ceilings = SimpleNamespace(heavy=4)
    parse_pool.set_resource_governor(governor)
    try:
        yield
    finally:
        parse_pool.shutdown_parse_pool()
        parse_pool.set_resource_governor(None)


async def test_a_worker_opens_the_file_read_only_and_leaves_it(spool, pool) -> None:  # noqa: F811
    data = text_pdf(pages=2)
    handle = handle_of(spool, data)
    os.chmod(handle.path, stat.S_IRUSR)  # a worker that tried to write or truncate would fail
    before = os.stat(handle.path)
    pages = await parse_pool.submit(parse_pdf_layout_file, handle.path, label="t", size=handle.size)
    assert [p.page_number for p in pages] == [1, 2]
    after = os.stat(handle.path)
    assert (after.st_size, after.st_mtime_ns, after.st_ino) == (before.st_size, before.st_mtime_ns, before.st_ino)
    assert handle.read_bytes() == data
    assert [p.page_number for p in parse_pdf_layout(data)] == [1, 2]


async def test_a_timed_out_job_is_killed_before_the_file_goes(spool, pool) -> None:  # noqa: F811
    """The handler's ``finally`` releases the file after the job: the pool has killed the worker by then."""
    handle = handle_of(spool, text_pdf(pages=3))
    with pytest.raises(parse_pool.ParseWorkerError) as raised:
        await parse_pool.submit(time.sleep, 30, label="t", size=handle.size, timeout=0.5)
    assert raised.value.cause == "timed_out"
    handle.release()
    assert not os.path.exists(handle.path) and spool.reserved_bytes == 0


async def test_a_docling_job_on_a_file_system_that_cannot_link_reads_the_file_and_says_so_once(
    spool, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,  # noqa: F811
) -> None:
    """The hard link gives the library a name with the extension; without one the file is read into memory, which
    is the old path, and the process says so once rather than silently."""
    import errno
    import logging

    handle = handle_of(spool, b"PK\x03\x04 docx bytes")

    def cannot_link(_suffix: str) -> str:
        raise OSError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(handle, "link_as", cannot_link)
    monkeypatch.setattr(docling_processor, "_LINK_FALLBACK_SAID", False)
    with caplog.at_level(logging.WARNING):
        first = await docling_processor._job_input("a.docx", handle)
        second = await docling_processor._job_input("a.docx", handle)
    assert first == second == b"PK\x03\x04 docx bytes"
    # Once for two calls: no log_capture helper counts lines, so the count stays; the helper checks what the line holds.
    said = [r for r in caplog.records if "cannot hard-link" in r.getMessage()]
    assert len(said) == 1
    assert_not_logged(said, handle.path, os.path.basename(handle.path))
    handle.release()


def test_a_name_without_an_extension_gives_the_file_itself(spool) -> None:  # noqa: F811
    """A link onto the file's own name cannot be made: with nothing to add, the path is the file."""
    handle = handle_of(spool, b"content")
    try:
        assert handle.link_as("") == handle.path
    finally:
        handle.release()


async def test_the_pdf_class_inspection_job_is_a_path_under_4_kib(spool, monkeypatch) -> None:  # noqa: F811
    """The cost-class inspection of a spooled PDF sends the file's path to the inspect pool, as the parse does: this
    process never reads the file. Kills: reading the spool file into bytes for the inspection."""
    from app.modules.parse_engine import inspection
    from app.modules.parsers.pdf.pdf_inspection import PdfFacts, quick_facts

    handle = big_handle(spool)

    def no_read(*_a: object) -> bytes:
        raise AssertionError("the inspection read the spool file into memory")

    monkeypatch.setattr(handle, "read_bytes", no_read)
    seen: list[tuple[Any, tuple, dict]] = []

    async def spy(fn: Any, *args: Any, **kwargs: Any) -> PdfFacts:  # noqa: ANN401
        seen.append((fn, args, kwargs))
        return PdfFacts(3, False)

    with patch.object(parse_pool, "submit", spy):
        facts = await inspection.inspect_facts(handle, label="t", extension="pdf")

    fn, args, kwargs = seen[0]
    assert fn is quick_facts and args == (handle.path,)
    assert kwargs["size"] == BIG  # admission still prices the job by the file's size
    assert len(pickle.dumps((fn, args))) < LIMIT
    assert facts == inspection.InspectedFacts(pages=3, scanned=False)


async def test_a_spooled_pdf_has_the_class_facts_of_its_bytes(spool) -> None:  # noqa: F811
    from app.modules.parse_engine import inspection

    data = text_pdf()
    handle = handle_of(spool, data)
    try:
        from_file = await inspection.inspect_facts(handle, label="t", extension="pdf")
        from_bytes = await inspection.inspect_facts(data, label="t", extension="pdf")
        assert from_file == from_bytes and from_file.pages
    finally:
        handle.release()

