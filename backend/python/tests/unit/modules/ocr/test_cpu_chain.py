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

    def __init__(
        self,
        latin_conf: dict[int, float] | None = None,
        down: set[str] | None = None,
        latin: dict[int, OcrPage] | None = None,
        other: dict[int, OcrPage] | None = None,
    ) -> None:
        self.calls: list[tuple[str, list[int]]] = []
        self._conf = latin_conf or {}
        self._down = down or set()
        self._read = {"onnxtr": latin or {}, "rapidocr": other or {}}

    async def run(self, fn: Any, pdf: bytes, pages: Sequence[int], timeout_s: float, *extra: object) -> OcrResult:  # noqa: ANN401
        name = fn.__name__.removesuffix("_pages")
        self.calls.append((name, list(pages)))
        if name in self._down:
            raise OcrBackendError(f"{name} down")
        identity = {"onnxtr": LATIN_ID, "rapidocr": OTHER_ID, "tesseract": FALLBACK_ID}[name]
        conf = 0.95 if name != "onnxtr" else None
        read = self._read.get(name, {})
        return OcrResult(
            identity, tuple(read.get(n) or _page(n, conf or self._conf.get(n, 0.95), text=name) for n in pages)
        )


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


async def test_a_document_whose_text_layer_is_cjk_goes_to_rapidocr() -> None:
    engines = Engines()

    result = await _chain(engines).recognize(b"%PDF", [1, 2], timeout_s=60, script="CJK")

    assert engines.calls == [("rapidocr", [1, 2])]
    assert result.identity == OTHER_ID


@pytest.mark.parametrize("script", ["CYRILLIC", "GREEK", "ARABIC", "DEVANAGARI", "HANGUL"])
async def test_a_document_in_a_script_no_engine_reads_is_left_unread(script: str) -> None:
    """Its own text layer says no installed engine reads it: reading would index garbage as text."""
    engines = Engines()

    result = await _chain(engines).recognize(b"%PDF", [1, 2], timeout_s=60, script=script)

    assert engines.calls == []
    assert (result.pages, result.failed_pages) == ((), (1, 2))
    assert dict(result.unread) == {1: "unsupported_script", 2: "unsupported_script"}


async def test_tesseract_reads_when_onnxtr_cannot_run() -> None:
    engines = Engines(down={"onnxtr"})

    result = await _chain(engines).recognize(b"%PDF", [1], timeout_s=60)

    assert engines.calls == [("onnxtr", [1]), ("tesseract", [1])]
    assert result.identity == FALLBACK_ID


async def test_tesseract_reads_other_scripts_when_rapidocr_cannot_run() -> None:
    engines = Engines(down={"rapidocr"})

    await _chain(engines).recognize(b"%PDF", [1], timeout_s=60, script="CJK")

    assert engines.calls == [("rapidocr", [1]), ("tesseract", [1])]


async def test_a_low_confidence_latin_read_is_left_unread_when_rapidocr_cannot_reread() -> None:
    engines = Engines(latin_conf={1: 0.2, 2: 0.97}, down={"rapidocr"})

    result = await _chain(engines).recognize(b"%PDF", [1, 2], timeout_s=60)

    assert [p.page_number for p in result.pages] == [2]
    assert dict(result.unread) == {1: "low_confidence"}
    assert result.failed_pages == (1,)


def _text_page(number: int, text: str, confidence: float) -> OcrPage:
    ws = [OcrWord(w, (0.01 * i, 0.1, 0.01 * i + 0.01, 0.12), confidence) for i, w in enumerate(text.split())]
    return OcrPage(number, (line_of(ws),))


GREEK = "Ημερολόγιο συντήρησης αντλιοστασίου Επιθεωρητής Ελένη Παππά τρίτη Μαρτίου"
JAPANESE = "保守記録 ポンプ場 第十四号 点検者 山田花子 圧力低下のため弁を交換しました"
LATIN_READ_OF_CYRILLIC = "XKypHan 06cnyKHBaHHR HacoCHOi CTaHLMM MHcnekToP MpMHa Nlerpo"


async def test_a_page_rapidocr_reads_in_a_script_no_engine_knows_is_left_unread() -> None:
    engines = Engines(latin_conf={1: 0.37}, other={1: _text_page(1, GREEK, 0.95)})

    result = await _chain(engines).recognize(b"%PDF", [1], timeout_s=60)

    assert result.pages == ()
    assert dict(result.unread) == {1: "unsupported_script"}


async def test_a_page_rapidocr_finds_almost_no_letters_on_is_left_unread() -> None:
    """Neither engine knows the script: OnnxTR saw letters it could not read, RapidOCR almost none."""
    engines = Engines(latin={1: _text_page(1, LATIN_READ_OF_CYRILLIC, 0.64)}, other={1: _text_page(1, ",", 0.97)})

    result = await _chain(engines).recognize(b"%PDF", [1], timeout_s=60)

    assert engines.calls == [("onnxtr", [1]), ("rapidocr", [1])]
    assert dict(result.unread) == {1: "unsupported_script"}


async def test_a_page_both_engines_read_with_low_confidence_is_left_unread() -> None:
    engines = Engines(latin_conf={1: 0.4}, other={1: _page(1, 0.5, text="blurred")})

    result = await _chain(engines).recognize(b"%PDF", [1], timeout_s=60)

    assert dict(result.unread) == {1: "low_confidence"}


async def test_a_japanese_page_rapidocr_reads_well_is_kept() -> None:
    engines = Engines(latin={1: _text_page(1, "RTECI 7i y1 H1S a RE LLETET", 0.5)}, other={1: _text_page(1, JAPANESE, 0.99)})

    result = await _chain(engines).recognize(b"%PDF", [1], timeout_s=60)

    assert (result.pages[0].text, result.unread, result.failed_pages) == (JAPANESE, (), ())


async def test_a_one_word_page_is_routed_by_its_confidence() -> None:
    """A short page in another script reads as one or two low-confidence Latin words: it goes to RapidOCR too."""
    engines = Engines(latin={1: _text_page(1, "RTIIR", 0.24)}, other={1: _text_page(1, "保守記録", 0.99)})

    result = await _chain(engines).recognize(b"%PDF", [1], timeout_s=60)

    assert engines.calls == [("onnxtr", [1]), ("rapidocr", [1])]
    assert result.pages[0].text == "保守記録"


def test_confidence_is_read_from_a_page_with_any_words() -> None:
    sparse = _page(1, 0.1, words=1)
    read = OcrResult(LATIN_ID, (sparse, OcrPage(2, ()), _page(3, 0.59), _page(4, 0.6)))

    assert mean_confidence(sparse) == pytest.approx(0.1)
    assert mean_confidence(OcrPage(2, ())) is None
    assert pages_in_other_scripts(read, 0.6) == [1, 3]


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


async def test_engine_jobs_run_in_a_parse_worker_charged_as_ocr(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.modules.parsers import parse_pool
    from app.services.resource_governor.kinds import ParseKind

    kinds: list[object] = []

    async def submit(fn: Any, *args: Any, kind: object = None, **_: Any) -> OcrResult:  # noqa: ANN401
        kinds.append(kind)
        return OcrResult(LATIN_ID, (_page(1, 0.99),))

    monkeypatch.setattr(parse_pool, "submit", submit)
    await CpuOcrProvider(OcrLimits()).recognize(b"%PDF", [1], timeout_s=60)

    assert kinds == [ParseKind.OCR]


def _lines_page(number: int, lines: list[list[tuple[str, float]]]) -> OcrPage:
    """A page whose lines are stacked down the page, each word with its confidence."""
    out = []
    for row, words in enumerate(lines):
        y = 0.1 + 0.05 * row
        out.append(line_of([OcrWord(t, (0.1 * i, y, 0.1 * i + 0.08, y + 0.02), c) for i, (t, c) in enumerate(words)]))
    return OcrPage(number, tuple(out))


# What the real engines returned for one-line scans (OnnxTR, then RapidOCR), measured in the app image.
CYRILLIC_WORD = [[("XKypHan", 0.96)]]  # "Журнал": Latin look-alikes, read with high confidence
CYRILLIC_TWO_WORDS = [[("XKypHan", 0.96), ("CTaHLMM", 0.801)]]
JAPANESE_WORD = [[("RTIIR", 0.243)]]  # "保守記録"; RapidOCR found no text on this page at all
LATIN_LINE = [("Pump", 1.0), ("station", 1.0), ("14", 1.0), ("maintenance", 1.0)]
CYRILLIC_LINE = [("XKypHan", 0.967), ("o6cnyxuBaHMa", 0.339), ("HacocHOi", 0.571), ("CTaHLMM", 0.582)]
GREEK_LINE_REREAD = [("ε", 0.566), ("λι", 0.98), ("τ", 0.977), ("σ", 0.999), ("ατλιτασι", 0.765)]


@pytest.mark.parametrize("latin", [CYRILLIC_WORD, CYRILLIC_TWO_WORDS], ids=["one-word", "two-words"])
async def test_a_short_cyrillic_page_read_as_confident_look_alikes_is_not_indexed(latin) -> None:
    engines = Engines(latin={1: _lines_page(1, latin)}, other={1: OcrPage(1, ())})

    result = await _chain(engines).recognize(b"%PDF", [1], timeout_s=60)

    assert engines.calls == [("onnxtr", [1]), ("rapidocr", [1])]
    assert result.pages == () and result.failed_pages == (1,)
    assert dict(result.unread) == {1: "low_confidence"}


async def test_a_one_word_japanese_page_the_reread_finds_nothing_on_is_not_called_an_unsupported_script() -> None:
    """Japanese is a script the chain reads; a re-read that found no text says nothing about the script."""
    engines = Engines(latin={1: _lines_page(1, JAPANESE_WORD)}, other={1: OcrPage(1, ())})

    result = await _chain(engines).recognize(b"%PDF", [1], timeout_s=60)

    assert dict(result.unread) == {1: "low_confidence"}


async def test_a_page_whose_cyrillic_line_the_reread_dropped_is_kept_and_marked_partial() -> None:
    engines = Engines(
        latin={1: _lines_page(1, [LATIN_LINE, CYRILLIC_LINE])}, other={1: _lines_page(1, [LATIN_LINE])},
    )

    result = await _chain(engines).recognize(b"%PDF", [1], timeout_s=60)

    assert [p.text for p in result.pages] == ["Pump station 14 maintenance"]
    assert result.failed_pages == ()
    assert dict(result.unread) == {1: "unsupported_script"}


async def test_a_line_the_reread_gives_in_a_script_no_engine_reads_is_dropped_and_the_page_partial() -> None:
    latin_greek = [LATIN_LINE, [("Huepoloyto", 0.364), ("ouvrononç", 0.462), ("aVr/LOGTaGIOU", 0.281)]]
    engines = Engines(
        latin={1: _lines_page(1, latin_greek)}, other={1: _lines_page(1, [LATIN_LINE, GREEK_LINE_REREAD])},
    )

    result = await _chain(engines).recognize(b"%PDF", [1], timeout_s=60)

    assert [p.text for p in result.pages] == ["Pump station 14 maintenance"]
    assert dict(result.unread) == {1: "unsupported_script"}


async def test_a_look_alike_line_is_not_indexed_when_rapidocr_cannot_reread() -> None:
    engines = Engines(latin={1: _lines_page(1, [LATIN_LINE, CYRILLIC_TWO_WORDS[0]])}, down={"rapidocr"})

    result = await _chain(engines).recognize(b"%PDF", [1], timeout_s=60)

    assert [p.text for p in result.pages] == ["Pump station 14 maintenance"]
    assert dict(result.unread) == {1: "unsupported_script"}


@pytest.mark.parametrize("words", [["Invoice"], ["Invoice", "total"], ["iPhone", "case", "for", "sale"]])
async def test_latin_text_with_a_name_like_iphone_stays_with_onnxtr(words: list[str]) -> None:
    engines = Engines(latin={1: _lines_page(1, [[(w, 1.0) for w in words]])})

    result = await _chain(engines).recognize(b"%PDF", [1], timeout_s=60)

    assert engines.calls == [("onnxtr", [1])]
    assert (result.pages[0].text, result.unread) == (" ".join(words), ())


async def test_a_one_word_latin_name_sent_to_rapidocr_is_kept_when_it_reads_it() -> None:
    engines = Engines(latin={1: _lines_page(1, [[("iPhone", 0.99)]])}, other={1: _lines_page(1, [[("iPhone", 0.99)]])})

    result = await _chain(engines).recognize(b"%PDF", [1], timeout_s=60)

    assert (result.pages[0].text, result.unread) == ("iPhone", ())


def test_a_reread_keeps_the_reason_of_a_page_the_first_engine_could_not_read() -> None:
    base = OcrResult(LATIN_ID, (_page(1, 0.95), _page(2, 0.3)), (3,), ((3, "out_of_memory"),))

    out = merged(base, OcrResult(OTHER_ID, (_page(2, 0.95),)), LATIN_ID)

    assert (out.failed_pages, out.unread) == ((3,), ((3, "out_of_memory"),))
