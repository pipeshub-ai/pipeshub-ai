"""A fake Azure Document Intelligence client and a scanned PDF, for tests of the routes that read scanned pages.

``install`` replaces the SDK's ``DocumentAnalysisClient`` so that nothing leaves the test; ``FakeAzureClient.calls``
records each ``begin_analyze_document`` (model, byte length, page list).
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pypdfium2

LINES = ("Invoice 1042", "Total due 77.50 EUR")


def scanned_pdf(pages: int = 2) -> bytes:
    """A PDF of ``pages`` blank pages (no text layer), as a scan is."""
    import io

    document = pypdfium2.PdfDocument.new()
    for _ in range(pages):
        document.new_page(200, 200)
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _point(x: float, y: float) -> Any:  # noqa: ANN401
    return SimpleNamespace(x=x, y=y)


def analysis_page(number: int, lines: tuple[str, ...] = LINES) -> Any:  # noqa: ANN401
    """One analysed page of a 10 x 10 inch sheet, one line per text, one word per line word."""
    text_lines, words, offset = [], [], 0
    for row, text in enumerate(lines):
        span = SimpleNamespace(offset=offset, length=len(text))
        box = [_point(1, row + 1), _point(9, row + 1), _point(9, row + 1.5), _point(1, row + 1.5)]
        text_lines.append(SimpleNamespace(spans=[span], polygon=box, content=text))
        at = offset
        for word in text.split(" "):
            words.append(SimpleNamespace(
                content=word, polygon=box, confidence=0.99, span=SimpleNamespace(offset=at, length=len(word)),
            ))
            at += len(word) + 1
        offset += len(text) + 1
    return SimpleNamespace(page_number=number, width=10.0, height=10.0, lines=text_lines, words=words)


def pages_of(spec: str) -> list[int]:
    """The page numbers of an Azure ``pages`` argument ("1-3,7")."""
    out: list[int] = []
    for piece in spec.split(","):
        first, _, last = piece.partition("-")
        out.extend(range(int(first), int(last or first) + 1))
    return out


class FakeAzureClient:
    calls: list[dict[str, Any]] = []

    def __init__(self, endpoint: str, credential: Any) -> None:  # noqa: ANN401
        self.endpoint = endpoint

    async def __aenter__(self) -> FakeAzureClient:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def begin_analyze_document(self, model: str, document: bytes, pages: str) -> Any:  # noqa: ANN401
        wanted = pages_of(pages)
        type(self).calls.append(
            {"model": model, "bytes": len(document), "pages": wanted, "spec": pages, "endpoint": self.endpoint}
        )

        async def result() -> Any:  # noqa: ANN401
            return SimpleNamespace(pages=[analysis_page(n) for n in wanted])

        return SimpleNamespace(result=result)


def install(monkeypatch: Any) -> type[FakeAzureClient]:  # noqa: ANN401
    """Make every Azure client the code builds a ``FakeAzureClient`` (its calls start empty)."""
    FakeAzureClient.calls = []
    monkeypatch.setattr("azure.ai.formrecognizer.aio.DocumentAnalysisClient", FakeAzureClient)
    return FakeAzureClient


AZURE_MODELS = {
    "ocr": [{"provider": "azureDI", "configuration": {"endpoint": "https://di.example.test", "apiKey": "k-1"}}],
    "llm": [],
}
EXPECTED_MARKDOWN = "\n".join(LINES)
