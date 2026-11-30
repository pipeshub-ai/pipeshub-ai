"""A chat .docx read by ``docx_to_blocks``, the function the Docling worker runs, on real documents."""
from __future__ import annotations

import contextlib
import dataclasses
import errno
import io
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from app.models.blocks import BlockType
from app.modules.parsers.chat_docling import DocumentRefused, docx_to_blocks
from app.services.chat_attachments.documents import CAPS
from tests.unit.modules.parsers.real_files.samples import make_docx

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

pytestmark = [pytest.mark.real_docling, pytest.mark.timeout(180)]


def _texts(container: object) -> list[str]:
    return [
        b.data if b.type == BlockType.TEXT else b.data["row_natural_language_text"]
        for b in container.blocks  # type: ignore[attr-defined]
        if b.type in (BlockType.TEXT, BlockType.TABLE_ROW)
    ]


def test_a_document_s_text_and_table_reach_the_blocks_without_an_llm_call() -> None:
    document = make_docx("Plan", ["The codename is MAGENTA-HERON."], table=[["Region", "Code"], ["North", "TANGERINE-8820"]])

    with patch("app.utils.converters.docling_doc_to_blocks.enrich_tables",
               side_effect=AssertionError("table enrichment called an LLM")), patch(
        "app.utils.converters.docling_doc_to_blocks.indexing_llm_or_none",
        side_effect=AssertionError("an LLM was asked for during an upload"),
    ):
        container = docx_to_blocks(document, CAPS)

    texts = _texts(container)
    assert any("MAGENTA-HERON" in t for t in texts)
    assert any("TANGERINE-8820" in t for t in texts if "North" in t)


def test_pictures_past_the_cap_keep_their_place_as_text() -> None:
    import docx
    from PIL import Image

    document = docx.Document()
    for i in range(3):
        picture = io.BytesIO()
        Image.new("RGB", (40, 30), (i * 60, 0, 0)).save(picture, "PNG")
        document.add_picture(io.BytesIO(picture.getvalue()))
    out = io.BytesIO()
    document.save(out)

    container = docx_to_blocks(out.getvalue(), dataclasses.replace(CAPS, max_pictures=1))

    assert sum(1 for b in container.blocks if b.type == BlockType.IMAGE) == 1
    assert sum(1 for t in _texts(container) if t.startswith("[picture")) == 2


@pytest.mark.parametrize(
    ("content", "reason"),
    [(b"not a zip", "not_document"), (b"PK\x03\x04 truncated", "not_document")],
)
def test_bytes_that_are_not_a_document_are_refused(content: bytes, reason: str) -> None:
    with pytest.raises(DocumentRefused) as refused:
        docx_to_blocks(content, CAPS)

    assert refused.value.reason == reason


def test_a_deck_named_docx_is_not_a_document() -> None:
    from tests.support.presentation_decks import text_deck

    with pytest.raises(DocumentRefused) as refused:
        docx_to_blocks(text_deck(1), CAPS)

    assert refused.value.reason == "not_document"


def test_a_cold_worker_imports_docling_and_builds_its_converter_before_the_memory_limit(tmp_path: Path) -> None:
    """Under the limit, Docling's imports (torch among them) would be charged to the first document on a cold worker,
    and an import refused memory raises OSError (ENOMEM), not MemoryError."""
    import subprocess
    import sys

    document = tmp_path / "plan.docx"
    document.write_bytes(make_docx("Plan", ["A line."]))
    script = (
        "import sys\n"
        "from app.modules.parsers import chat_docling\n"
        "from app.services.chat_attachments.documents import CAPS\n"
        "readers = ('docling.datamodel.base_models', 'docling.document_converter',\n"
        "           'app.modules.parsers.pdf.docling_processor', 'app.utils.converters.docling_doc_to_blocks')\n"
        "from app.modules.parsers.pdf import docling_processor\n"
        "built = []\n"
        "real = docling_processor._get_converter\n"
        "def counted():\n"
        "    built.append(1)\n"
        "    return real()\n"
        "docling_processor._get_converter = counted\n"
        "from app.modules.parsers.excel import workbook_model\n"
        "cold = None\n"
        "def recorded(limit_bytes):\n"
        "    global cold\n"
        "    cold = [m for m in readers if m not in sys.modules] + (['converter not built'] if not built else [])\n"
        "    return None, None\n"
        "workbook_model._enforce_growth_limit = recorded\n"
        "chat_docling.docx_to_blocks(open(sys.argv[1], 'rb').read(), CAPS)\n"
        "print('the limit was never set' if cold is None else sorted(cold))\n"
    )
    out = subprocess.run([sys.executable, "-c", script, str(document)], capture_output=True, text=True, timeout=170, check=True)

    assert out.stdout.strip().splitlines()[-1] == "[]"


@pytest.mark.parametrize(
    "failure",
    [OSError(errno.ENOMEM, "Cannot allocate memory"), ValueError("a half-built table"), "near the limit"],
)
def test_a_document_that_runs_out_of_memory_is_a_memory_error_not_malformed(
    failure: BaseException | str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """libxml2 and python-docx report a refused allocation as their own errors; at the limit, that is the limit."""
    from app.modules.parsers import chat_docling
    from app.modules.parsers.pdf import docling_processor

    near = failure == "near the limit"
    error = ValueError("unreadable") if near else failure

    @contextlib.contextmanager
    def limited(_limit_bytes: int) -> Iterator[Callable[[], bool]]:
        yield lambda: near

    class Converter:
        def convert(self, *_a: object, **_k: object) -> None:
            raise error

    monkeypatch.setattr(chat_docling, "_memory_limited", limited, raising=False)
    def converter() -> Converter:
        return Converter()

    converter.cache_clear = lambda: None  # type: ignore[attr-defined]  # the real one is an lru_cache
    monkeypatch.setattr(docling_processor, "_get_converter", converter)

    if isinstance(failure, ValueError):
        with pytest.raises(DocumentRefused) as refused:
            docx_to_blocks(make_docx("Plan", ["A line."]), CAPS)
        assert refused.value.reason == "malformed"
    else:
        with pytest.raises(MemoryError):
            docx_to_blocks(make_docx("Plan", ["A line."]), CAPS)


def test_a_zip64_record_is_refused_before_zipfile_parses_the_directory_it_points_at() -> None:
    """The same bound as a deck's: the classic end record's size field can claim a tiny directory while a ZIP64
    record, which zipfile prefers, points at a huge one."""
    import struct

    from app.modules.parsers.chat_docling import package_check

    document = bytearray(make_docx("Plan", ["A line."]))
    end = document.rfind(b"PK\x05\x06")
    hostile = bytes(document[:end]) + b"PK\x06\x07" + struct.pack("<IQI", 0, 0, 1) + bytes(document[end:])

    with pytest.raises(DocumentRefused) as refused:
        package_check(hostile, CAPS)

    assert refused.value.reason == "too_complex"


def test_a_zip_of_a_version_python_cannot_read_is_refused() -> None:
    from app.modules.parsers.chat_docling import package_check

    document = bytearray(make_docx("Plan", ["A line."]))
    at = document.find(b"PK\x01\x02")
    while at >= 0:
        document[at + 6] = 99
        at = document.find(b"PK\x01\x02", at + 4)

    with pytest.raises(DocumentRefused) as refused:
        package_check(bytes(document), CAPS)

    assert refused.value.reason == "malformed"
