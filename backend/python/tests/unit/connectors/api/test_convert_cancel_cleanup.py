"""The upload-to-PDF conversion removes its temp folder however the request ends, cancellation included."""

import asyncio
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.config.constants.arangodb import MimeTypes
from app.connectors.api.router import get_record_stream

_ROUTER = "app.connectors.api.router"


def _request() -> MagicMock:
    req = MagicMock()
    req.query_params = {"from": "pptx", "to": MimeTypes.PDF.value}
    return req


def _upload() -> MagicMock:
    upload = MagicMock()
    upload.filename = "slides.pptx"
    upload.read = AsyncMock(side_effect=[b"pptx-bytes", b""])
    upload.close = AsyncMock()
    return upload


@pytest.fixture
def temp_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    return tmp_path


async def test_a_cancelled_conversion_leaves_no_folder(temp_root: Path) -> None:
    started = asyncio.Event()

    async def hang(*_a, **_k) -> str:
        started.set()
        await asyncio.sleep(60)
        return ""

    with patch(f"{_ROUTER}.libreoffice_to_pdf", hang):
        task = asyncio.create_task(get_record_stream(_request(), _upload()))
        await asyncio.wait_for(started.wait(), timeout=5)
        assert [p.name[:14] for p in temp_root.iterdir() if p.is_dir()] == ["pipeshub-conv-"]
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert list(temp_root.iterdir()) == []


async def test_a_failed_conversion_leaves_no_folder(temp_root: Path) -> None:
    with patch(f"{_ROUTER}.libreoffice_to_pdf", AsyncMock(side_effect=RuntimeError("soffice crashed"))), pytest.raises(HTTPException):
        await get_record_stream(_request(), _upload())

    assert list(temp_root.iterdir()) == []


async def test_the_folder_goes_once_the_pdf_is_streamed(temp_root: Path) -> None:
    async def convert(src: str, outdir: str, **_k) -> str:
        pdf = Path(outdir) / "out.pdf"
        pdf.write_bytes(b"%PDF-1.4")
        return str(pdf)

    with patch(f"{_ROUTER}.libreoffice_to_pdf", convert):
        response = await get_record_stream(_request(), _upload())
        assert any(p.name.startswith("pipeshub-conv-") for p in temp_root.iterdir())
        body = b"".join([chunk async for chunk in response.body_iterator])

    assert body == b"%PDF-1.4"
    assert list(temp_root.iterdir()) == []


async def test_a_file_over_the_limit_is_refused_and_removed(temp_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(f"{_ROUTER}.CONVERT_MAX_UPLOAD_BYTES", 8)
    convert = AsyncMock()
    with patch(f"{_ROUTER}.libreoffice_to_pdf", convert), pytest.raises(HTTPException) as refused:
        await get_record_stream(_request(), _upload())  # 10 bytes

    assert refused.value.status_code == 413
    convert.assert_not_awaited()
    assert list(temp_root.iterdir()) == []


def test_the_service_refuses_an_oversized_request_before_it_reads_it() -> None:
    from app.api.middlewares.body_limit import BodyLimitMiddleware
    from app.connectors.api.router import CONVERT_BUFFER_PATH, CONVERT_MAX_UPLOAD_BYTES
    from app.connectors_main import app

    limits = [m.kwargs["limits"] for m in app.user_middleware if m.cls is BodyLimitMiddleware]
    assert limits and limits[0][CONVERT_BUFFER_PATH] > CONVERT_MAX_UPLOAD_BYTES
    assert CONVERT_BUFFER_PATH in {getattr(r, "path", None) for r in app.routes}
