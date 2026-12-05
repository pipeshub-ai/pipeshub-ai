"""The CPU chain: OnnxTR for Latin pages, RapidOCR for other scripts, Tesseract when OnnxTR cannot run."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from app.modules.ocr.cpu_chain import (
    CpuOcrProvider,
    mean_confidence,
    merged,
    pages_in_other_scripts,
)
from app.modules.ocr.limits import OcrLimits
from app.modules.ocr.provider import OcrBackendError
from app.modules.ocr.result import OcrIdentity, OcrPage, OcrResult, OcrWord, line_of

if TYPE_CHECKING:
    from collections.abc import Sequence

LATIN_ID = OcrIdentity.of("cpu_local", "onnxtr", "t")
OTHER_ID = OcrIdentity.of("cpu_local", "rapidocr", "t")
FALLBACK_ID = OcrIdentity.of("cpu_local", "tesseract", "t")


def _page(number: int, confidence: float, words: int = 5, text: str = "word") -> OcrPage:
    ws = [OcrWord(f"{text}{i}", (0.1 * i, 0.1, 0.1 * i + 0.05, 0.12), confidence) for i in range(words)]
    return OcrPage(number, (line_of(ws),))


class Engines:
    """Stands in for the parse-pool jobs: records which engine read which pages."""

    def __init__(self, latin_conf: dict[int, float] | None = None, down: set[str] | None = None) -> None:
        self.calls: list[tuple[str, list[int]]] = []
        self._conf = latin_conf or {}
        self._down = down or set()

    async def run(self, fn: Any, pdf: bytes, pages: Sequence[int], timeout_s: float, *extra: object) -> OcrResult:  # noqa: ANN401
        name = fn.__name__.removesuffix("_pages")
        self.calls.append((name, list(pages)))
        if name in self._down:
            raise OcrBackendError(f"{name} down")
        identity = {"onnxtr": LATIN_ID, "rapidocr": OTHER_ID, "tesseract": FALLBACK_ID}[name]
        conf = 0.95 if name != "onnxtr" else None
        return OcrResult(identity, tuple(_page(n, conf or self._conf.get(n, 0.95), text=name) for n in pages))


def _chain(engines: Engines) -> CpuOcrProvider:
    chain = CpuOcrProvider(OcrLimits())
    chain._run = engines.run  # type: ignore[method-assign]
    return chain


async def test_latin_pages_are_read_by_onnxtr_alone() -> None:
    engines = Engines()

    result = await _chain(engines).recognize(b"%PDF", [1, 2], timeout_s=60, script="LATIN")

    assert engines.calls == [("onnxtr", [1, 2])]
    assert result.identity == LATIN_ID


async def test_a_scan_with_no_text_layer_starts_with_onnxtr() -> None:
    engines = Engines()

    await _chain(engines).recognize(b"%PDF", [1], timeout_s=60, script=None)

    assert engines.calls == [("onnxtr", [1])]


async def test_a_page_onnxtr_reads_with_low_confidence_is_read_again_by_rapidocr() -> None:
    engines = Engines(latin_conf={2: 0.31})

    result = await _chain(engines).recognize(b"%PDF", [1, 2, 3], timeout_s=60)

    assert engines.calls == [("onnxtr", [1, 2, 3]), ("rapidocr", [2])]
    assert [p.text.split()[0] for p in result.pages] == ["onnxtr0", "rapidocr0", "onnxtr0"]
    assert result.identity.engine == "cpu-chain"


@pytest.mark.parametrize("script", ["CJK", "CYRILLIC", "ARABIC", "HANGUL"])
async def test_a_document_whose_text_layer_is_in_another_script_goes_to_rapidocr(script: str) -> None:
    engines = Engines()

    result = await _chain(engines).recognize(b"%PDF", [1, 2], timeout_s=60, script=script)

    assert engines.calls == [("rapidocr", [1, 2])]
    assert result.identity == OTHER_ID


async def test_tesseract_reads_when_onnxtr_cannot_run() -> None:
    engines = Engines(down={"onnxtr"})

    result = await _chain(engines).recognize(b"%PDF", [1], timeout_s=60)

    assert engines.calls == [("onnxtr", [1]), ("tesseract", [1])]
    assert result.identity == FALLBACK_ID


async def test_tesseract_reads_other_scripts_when_rapidocr_cannot_run() -> None:
    engines = Engines(down={"rapidocr"})

    await _chain(engines).recognize(b"%PDF", [1], timeout_s=60, script="CJK")

    assert engines.calls == [("rapidocr", [1]), ("tesseract", [1])]


async def test_the_latin_read_stands_when_rapidocr_cannot_reread() -> None:
    engines = Engines(latin_conf={1: 0.2}, down={"rapidocr"})

    result = await _chain(engines).recognize(b"%PDF", [1], timeout_s=60)

    assert result.identity == LATIN_ID
    assert result.pages[0].text.startswith("onnxtr")


def test_confidence_says_nothing_about_a_page_with_too_few_words() -> None:
    sparse = _page(1, 0.1, words=2)
    full = _page(2, 0.1, words=3)
    read = OcrResult(LATIN_ID, (sparse, full, _page(3, 0.59), _page(4, 0.6)))

    assert mean_confidence(sparse) is None
    assert pages_in_other_scripts(read, 0.6) == [2, 3]


def test_a_reread_replaces_its_pages_and_clears_them_from_the_failed_list() -> None:
    base = OcrResult(LATIN_ID, (_page(1, 0.9), _page(3, 0.2)), (2,))
    reread = OcrResult(OTHER_ID, (_page(2, 0.9, text="r"), _page(3, 0.9, text="r")))

    out = merged(base, reread, OTHER_ID)

    assert [p.page_number for p in out.pages] == [1, 2, 3]
    assert out.failed_pages == ()
    assert out.pages[2].text.startswith("r")


def test_the_chain_identity_names_all_three_engines() -> None:
    identity = CpuOcrProvider(OcrLimits()).identity

    assert identity.backend == "cpu_local"
    assert {k for k, _ in identity.params} == {"latin", "other", "fallback"}
