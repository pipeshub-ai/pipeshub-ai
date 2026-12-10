"""The CPU chain: OnnxTR for Latin pages, RapidOCR for other scripts, Tesseract when OnnxTR cannot run."""

from __future__ import annotations

import random
from typing import TYPE_CHECKING, Any

import pytest

from app.modules.ocr.cpu_chain import (
    CpuOcrProvider,
    _suspect,
    line_script,
    looks_alike,
    mean_confidence,
    merge_page,
    merged,
    pages_in_other_scripts,
)
from app.modules.ocr.limits import OcrLimits
from app.modules.ocr.provider import OcrBackendError
from app.modules.ocr.result import (
    OcrIdentity,
    OcrLine,
    OcrPage,
    OcrResult,
    OcrWord,
    line_of,
)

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
    # Page 2 OnnxTR read poorly: each of its low-confidence lines takes the more confident, no shorter Latin re-read.
    assert [p.text.split()[0] for p in result.pages] == ["onnxtr0", "rapidocr0", "onnxtr0"]
    assert result.unread == () and result.failed_pages == ()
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


async def test_a_low_confidence_latin_read_is_kept_and_partial_when_rapidocr_cannot_reread() -> None:
    engines = Engines(latin_conf={1: 0.2, 2: 0.97}, down={"rapidocr"})

    result = await _chain(engines).recognize(b"%PDF", [1, 2], timeout_s=60)

    # Nothing is dropped: the page keeps OnnxTR's text and is listed as partly read.
    assert [p.page_number for p in result.pages] == [1, 2]
    assert dict(result.unread) == {1: "low_confidence"}
    assert result.failed_pages == ()


def _text_page(number: int, text: str, confidence: float) -> OcrPage:
    ws = [OcrWord(w, (0.01 * i, 0.1, 0.01 * i + 0.01, 0.12), confidence) for i, w in enumerate(text.split())]
    return OcrPage(number, (line_of(ws),))


GREEK = "Ημερολόγιο συντήρησης αντλιοστασίου Επιθεωρητής Ελένη Παππά τρίτη Μαρτίου"
JAPANESE = "保守記録 ポンプ場 第十四号 点検者 山田花子 圧力低下のため弁を交換しました"
LATIN_READ_OF_CYRILLIC = "XKypHan 06cnyKHBaHHR HacoCHOi CTaHLMM MHcnekToP MpMHa Nlerpo"


async def test_a_page_rapidocr_reads_in_a_script_no_engine_knows_keeps_its_text_and_is_partial() -> None:
    engines = Engines(latin_conf={1: 0.37}, other={1: _text_page(1, GREEK, 0.95)})

    result = await _chain(engines).recognize(b"%PDF", [1], timeout_s=60)

    # The Greek re-read is never added; OnnxTR's text stays, and the page is listed as partly read.
    assert result.pages[0].text.startswith("onnxtr0")
    assert dict(result.unread) == {1: "unsupported_script"}


async def test_a_page_rapidocr_finds_almost_no_letters_on_keeps_its_text_and_is_partial() -> None:
    """Neither engine knows the script: OnnxTR saw letters it could not read, RapidOCR almost none."""
    engines = Engines(latin={1: _text_page(1, LATIN_READ_OF_CYRILLIC, 0.64)}, other={1: _text_page(1, ",", 0.97)})

    result = await _chain(engines).recognize(b"%PDF", [1], timeout_s=60)

    assert engines.calls == [("onnxtr", [1]), ("rapidocr", [1])]
    assert dict(result.unread) == {1: "unsupported_script"}


async def test_a_page_both_engines_read_with_low_confidence_keeps_its_text_and_is_partial() -> None:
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
    assert out.pages[1].text.startswith("r")  # a page only the re-read read
    # Page 3 OnnxTR read poorly (0.2): the more confident Latin re-read of its line, no shorter, takes it.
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



# --- The routing contract: the second engine may never remove or replace Latin text ---------------------------

LATIN_TOKENS = [
    "JavaScript", "PowerPoint", "YouTube", "iPhone", "McDonald", "LinkedIn", "PayPal", "GitHub", "WordPress",
    "SharePoint", "OneDrive", "PostgreSQL", "eBay", "getUserById", "setTimeout", "innerHTML", "MongoDB", "DynamoDB",
    "OpenSearch", "MySQL", "WiFi", "eSIM", "iOS", "macOS", "iCloud", "DeVries", "MacArthur", "XMLHttpRequest",
    "JSONDecodeError", "IOError", "OAuth", "dB", "pH", "mL", "kV", "kWh", "MiB", "GiB", "KiB", "IgG", "IgM", "HbA1c",
    "SARS-CoV-2", "GmbH", "NaN", "IntelliJ", "LaTeX", "IoT", "PhD", "SaaS", "x86_64", "A4B", "2ndFloor", "3rdParty",
    "4thQuarter", "1stFloor", "KMnO4", "H2SO4", "4kVideo", "5gModem",
]
CYRILLIC_READS = ["XKypHan", "XKypHan CTaHLMM", "XKypHan 06cnyKHBaHHR HacoCHOi CTaHLMM", "XKypHan o6cnyxuBaHMa HacocHOi CTaHLMM"]


def _words(text: str, confidence: float = 0.98) -> list[OcrWord]:
    return [OcrWord(w, (0.05 * i, 0.1, 0.05 * i + 0.04, 0.12), confidence) for i, w in enumerate(text.split())]


def _line(text: str, box: tuple[float, float, float, float], confidence: float = 0.98) -> OcrLine:
    x0, y0, x1, y1 = box
    parts = text.split()
    step = (x1 - x0) / max(1, len(parts))
    return line_of([OcrWord(w, (x0 + i * step, y0, x0 + (i + 1) * step, y1), confidence) for i, w in enumerate(parts)])


def _at(row: int, text: str, confidence: float = 0.98, left: float = 0.1, right: float = 0.9) -> OcrLine:
    return _line(text, (left, 0.1 + 0.05 * row, right, 0.12 + 0.05 * row), confidence)


@pytest.mark.parametrize("token", LATIN_TOKENS)
def test_names_units_and_identifiers_are_never_look_alikes(token: str) -> None:
    assert not looks_alike(_words(token))
    assert not looks_alike(_words(f"Noise 40 {token}"))


@pytest.mark.parametrize("line", CYRILLIC_READS)
def test_onnxtr_reads_of_cyrillic_are_look_alikes(line: str) -> None:
    assert looks_alike(_words(line))


def test_a_latin_reread_never_replaces_onnxtr_lines_on_a_page_read_well() -> None:
    """A page OnnxTR read with a high mean confidence: RapidOCR's Latin read is never used, even line by line."""
    first = OcrPage(1, (_at(0, "GitHub"), _at(1, "Approval account server agenda meeting"), _at(2, "40 dB", 0.7)))
    other = OcrPage(1, (_at(0, "GitHub"), _at(1, "Approval account server agenda meeting"), _at(2, "40 dB", 0.99)))

    page, reason = merge_page(first, other)

    assert page is first and reason is None


def test_on_a_page_read_poorly_a_better_latin_line_takes_only_a_low_confidence_line() -> None:
    """Mean confidence under the threshold: a more confident, no shorter Latin re-read line replaces a low-confidence
    line; a confident line is never touched, and a shorter read ("da meeting") never stands in for more words."""
    first = OcrPage(1, (
        _at(0, "GitHub", 0.99), _at(1, "Approval account server agenda meeting", 0.5), _at(2, "2,b48.22 5,49b.81", 0.4),
    ))
    reread = OcrPage(1, (_at(0, "GitHub", 0.999), _at(1, "da meeting", 0.99), _at(2, "2,648.22 5,496.81", 0.95)))

    page, _ = merge_page(first, reread)

    assert page.text == "GitHub\nApproval account server agenda meeting\n2,648.22 5,496.81"
    assert page.lines[0] is first.lines[0]


@pytest.mark.parametrize("seed", range(30))
def test_random_latin_rereads_never_touch_a_confident_line(seed: int) -> None:
    import random

    rng = random.Random(seed)
    vocab = ["pump", "40", "dB", "pH", "7.4", "1,284.50", "12/03/2026", "GitHub", "IoT", "Total", "Ilse", "Varga"]
    rows = rng.randint(1, 8)
    first = OcrPage(1, tuple(
        _at(r, " ".join(rng.choice(vocab) for _ in range(rng.randint(1, 5))), rng.random(),
            left=rng.choice((0.05, 0.5)), right=rng.choice((0.45, 0.95))) for r in range(rows)
    ))
    reread = OcrPage(1, tuple(
        _at(rng.randrange(rows + 2), " ".join(rng.choice(vocab) for _ in range(rng.randint(1, 5))), rng.random())
        for _ in range(rng.randint(0, 8))
    ))

    page, _ = merge_page(first, reread)

    if (mean_confidence(first) or 0.0) >= 0.85:
        assert page.text == first.text
    for own in first.lines:
        if (own.confidence or 0.0) >= 0.85:
            assert sum(line is own for line in page.lines) == 1, own.text


def test_a_more_confident_cjk_line_replaces_the_onnxtr_lines_its_box_overlaps() -> None:
    first = OcrPage(1, (_at(0, "Contract terms"), _at(1, "RTECI 7i", 0.4, right=0.5), _at(1, "LLEETET", 0.5, left=0.5)))
    reread = OcrPage(1, (_at(0, "Contract terms"), _at(1, "契約書 第三条 支払条件", 0.99)))

    page, reason = merge_page(first, reread)

    assert page.text == "Contract terms\n契約書 第三条 支払条件" and reason is None


def test_a_cjk_line_less_confident_than_the_onnxtr_line_it_overlaps_changes_nothing() -> None:
    first = OcrPage(1, (_at(0, "Tokyo office 2026", 0.99),))

    page, _ = merge_page(first, OcrPage(1, (_at(0, "東京 事務所", 0.6),)))

    assert page is first


def test_a_cjk_line_in_the_other_column_replaces_nothing_there() -> None:
    """Matched in x and y: a CJK line in the right column never takes the left column's line on its baseline."""
    first = OcrPage(1, (_at(0, "Pump valve", 0.5, right=0.45), _at(1, "Server storage", 0.99, right=0.45)))
    reread = OcrPage(1, (_at(0, "契約書 第三条", 0.99, left=0.55, right=0.95),))

    page, _ = merge_page(first, reread)

    assert page.text == "Pump valve\n契約書 第三条\nServer storage"


def test_a_cjk_line_with_no_onnxtr_line_is_added_in_reading_order() -> None:
    first = OcrPage(1, (_at(0, "Invoice 4471"), _at(3, "Total 1,541.40")))
    reread = OcrPage(1, (_at(1, "納品は 末日 まで", 0.99), _at(0, "Invoice 4471", 0.99)))

    page, reason = merge_page(first, reread)

    assert page.text == "Invoice 4471\n納品は 末日 まで\nTotal 1,541.40" and reason is None


def test_a_reread_line_in_a_script_no_engine_reads_is_never_added_and_marks_the_page() -> None:
    first = OcrPage(1, (_at(0, "Pump station 14 maintenance"), _at(1, "Huepoloyto ouvrononç", 0.4)))
    reread = OcrPage(1, (_at(0, "Pump station 14 maintenance"), _at(1, "ε λι τ σ ατλιτασι", 0.8)))

    page, reason = merge_page(first, reread)

    assert page is first and reason == "unsupported_script"


def test_a_look_alike_line_the_reread_found_nothing_for_is_kept_and_marks_the_page() -> None:
    first = OcrPage(1, (_at(0, "Pump station 14 maintenance"), _at(1, "XKypHan o6cnyxuBaHMa HacocHOi CTaHLMM", 0.6)))

    page, reason = merge_page(first, OcrPage(1, (_at(0, "Pump station 14 maintenance"),)))

    assert page is first and reason == "unsupported_script"


@pytest.mark.parametrize(
    ("lines", "reason"),
    [
        ([[("XKypHan", 0.96)]], "unsupported_script"),  # one word, read as confident look-alikes; nothing re-read
        ([[("Pump", 1.0), ("station", 1.0)], [("XKypHan", 0.967), ("o6cnyxuBaHMa", 0.339)]], "unsupported_script"),
    ],
    ids=["one-word-cyrillic", "latin-and-cyrillic"],
)
async def test_a_page_with_cyrillic_keeps_all_onnxtr_text_and_is_partial(lines, reason: str) -> None:
    first = OcrPage(1, tuple(_at(r, " ".join(w for w, _ in line), sum(c for _, c in line) / len(line)) for r, line in enumerate(lines)))
    engines = Engines(latin={1: first}, other={1: OcrPage(1, ())})

    result = await _chain(engines).recognize(b"%PDF", [1], timeout_s=60)

    assert engines.calls == [("onnxtr", [1]), ("rapidocr", [1])]
    assert result.pages[0].text == first.text
    assert dict(result.unread) == {1: reason} and result.failed_pages == ()



async def test_a_line_with_one_look_alike_word_the_reread_found_nothing_for_marks_the_page() -> None:
    """A confident page with a Russian line OnnxTR read as mostly plain Latin ("OTYêT O nposepke 06opyRosaHMR"): it is
    re-read because of the one look-alike word, keeps all its text, and is partial."""
    first = OcrPage(1, (_at(0, "Quarterly service report for station 9"), _at(1, "OTYêT O nposepke 06opyRosaHMR")))
    engines = Engines(latin={1: first}, other={1: OcrPage(1, (_at(0, "Quarterly service report for station 9"),))})

    result = await _chain(engines).recognize(b"%PDF", [1], timeout_s=60)

    assert engines.calls == [("onnxtr", [1]), ("rapidocr", [1])]
    assert result.pages[0].text == first.text
    assert dict(result.unread) == {1: "unsupported_script"}


@pytest.mark.parametrize("token", LATIN_TOKENS)
def test_a_latin_page_with_a_name_or_unit_is_not_re_read(token: str) -> None:
    page = OcrPage(1, (_at(0, f"Noise 40 {token} at the station"),))
    assert pages_in_other_scripts(OcrResult(LATIN_ID, (page,)), 0.85) == []


# --- The invariant against random and hand-built layouts ------------------------------------------------------

THRESHOLD = 0.85
LATIN = ["pump", "valve", "report", "budget", "invoice", "order", "term", "Tokyo", "office", "1,284.50", "4471"]
CJK = ["注文", "請求書", "会議記録", "担当者", "承認済", "東京"]
CYRILLIC = ["Журнал", "станции", "отчёт"]
ALIKE = ["XKypHan", "CTaHLMM", "06cnyKH"]


def _box_line(words: list[str], x0: float, y0: float, x1: float, y1: float, confidence: float) -> OcrLine:
    step = (x1 - x0) / max(1, len(words))
    return OcrLine(
        tuple(OcrWord(w, (x0 + i * step, y0, x0 + (i + 1) * step, y1), confidence) for i, w in enumerate(words)),
        (x0, y0, x1, y1),
    )


def _lines_of(lines: list[OcrLine]) -> OcrPage:
    return OcrPage(1, tuple(lines))


def _protected(line: OcrLine) -> bool:
    return line_script(line) == "LATIN" and (line.confidence or 0.0) >= THRESHOLD and not _suspect(line)


@pytest.mark.parametrize("seed", range(20261219, 20261219 + 2000))
def test_no_confident_latin_line_is_ever_removed_replaced_or_duplicated(seed: int) -> None:
    rng = random.Random(seed)
    first = []
    for row in range(rng.randint(1, 6)):
        columns = rng.choice([1, 1, 2, 3])
        for column in range(columns):
            x0 = 0.05 + column * (0.9 / columns)
            x1 = x0 + rng.uniform(0.1, 0.9 / columns - 0.02)
            y0 = 0.05 + row * 0.04
            pool = rng.choice([LATIN, LATIN, LATIN, ALIKE, CJK])
            words = [rng.choice(pool) for _ in range(rng.randint(1, 4))]
            first.append(_box_line(words, x0, y0, x1, y0 + 0.02, rng.uniform(0.3, 0.99)))
    reread = []
    for _ in range(rng.randint(0, 8)):
        x0, y0 = rng.uniform(0.0, 0.8), rng.uniform(0.03, 0.3)
        width, height = rng.uniform(0.02, 0.9), rng.choice([0.02, 0.02, 0.05, 0.12])
        pool = rng.choice([LATIN, CJK, CJK, CYRILLIC])
        words = [rng.choice(pool) for _ in range(rng.randint(1, 3))]
        reread.append(_box_line(words, x0, y0, min(1.0, x0 + width), y0 + height, rng.uniform(0.3, 1.0)))

    out, _ = merge_page(_lines_of(first), _lines_of(reread), THRESHOLD)

    for own in first:
        kept = sum(line is own for line in out.lines)
        assert kept <= 1, ("an OnnxTR line twice", own.text)
        if _protected(own):
            assert kept == 1, ("a confident Latin line removed", own.text, [line.text for line in out.lines])


def test_an_inline_cjk_word_does_not_replace_its_latin_line() -> None:
    own = _box_line(["Order", "注文", "4471", "shipped", "to", "Osaka"], 0.1, 0.1, 0.8, 0.12, 0.88)
    word = _box_line(["注文"], 0.21, 0.1, 0.28, 0.12, 0.99)  # the re-read boxes the CJK word on its own

    out, _ = merge_page(_lines_of([own]), _lines_of([word]), THRESHOLD)

    assert out.lines == (own,)


def test_a_cjk_stamp_over_two_latin_lines_removes_neither() -> None:
    a = _box_line(["Approval", "signature", "owner"], 0.1, 0.10, 0.7, 0.12, 0.9)
    b = _box_line(["Payment", "term", "deadline"], 0.1, 0.13, 0.7, 0.15, 0.9)
    stamp = _box_line(["承認済"], 0.05, 0.09, 0.75, 0.16, 0.97)  # a large seal drawn across both

    out, _ = merge_page(_lines_of([a, b]), _lines_of([stamp]), THRESHOLD)

    assert a in out.lines and b in out.lines


def test_a_tall_cjk_box_replaces_only_the_weak_line_it_covers() -> None:
    weak = _box_line(["XKypHan"], 0.1, 0.10, 0.6, 0.12, 0.5)
    strong = _box_line(["Payment", "term", "net", "30"], 0.1, 0.125, 0.6, 0.145, 0.95)
    tall = _box_line(["会議記録", "担当者"], 0.1, 0.10, 0.6, 0.15, 0.97)

    out, _ = merge_page(_lines_of([weak, strong]), _lines_of([tall]), THRESHOLD)

    assert [line.text for line in out.lines] == ["会議記録 担当者", "Payment term net 30"]


def test_a_cjk_line_as_confident_as_the_weak_line_replaces_nothing() -> None:
    weak = _box_line(["RTECI", "7i"], 0.1, 0.1, 0.6, 0.12, 0.7)

    out, _ = merge_page(_lines_of([weak]), _lines_of([_box_line(["契約書"], 0.1, 0.1, 0.6, 0.12, 0.7)]), THRESHOLD)

    assert out.lines == (weak,)


def test_a_weak_line_more_confident_than_the_cjk_line_stays() -> None:
    """Of two weak lines a CJK line covers, only the one it is more confident than goes."""
    a = _box_line(["RTECI"], 0.1, 0.10, 0.6, 0.12, 0.4)
    b = _box_line(["LLEETET"], 0.1, 0.125, 0.6, 0.145, 0.8)
    tall = _box_line(["会議記録"], 0.1, 0.10, 0.6, 0.15, 0.6)

    out, _ = merge_page(_lines_of([a, b]), _lines_of([tall]), THRESHOLD)

    assert [line.text for line in out.lines] == ["会議記録", "LLEETET"]


def test_pieces_of_a_line_inside_the_cjk_line_are_one_line_with_it() -> None:
    """OnnxTR splits a CJK line it cannot read into narrow pieces: each lies inside the CJK line's box, with an IoU
    under 0.3, and is replaced."""
    pieces = [_box_line([text], 0.1 + 0.2 * i, 0.1, 0.25 + 0.2 * i, 0.12, 0.4) for i, text in enumerate(["RT", "EC", "I7", "iy"])]
    whole = _box_line(["契約書", "第三条"], 0.1, 0.1, 0.9, 0.12, 0.99)

    out, _ = merge_page(_lines_of(pieces), _lines_of([whole]), THRESHOLD)

    assert [line.text for line in out.lines] == ["契約書 第三条"]


def test_boxes_that_barely_overlap_are_two_lines() -> None:
    """IoU 0.1 and no box mostly inside the other: the CJK line is a line of its own, added, not a replacement."""
    own = _box_line(["RTECI"], 0.1, 0.10, 0.5, 0.12, 0.4)
    other = _box_line(["会議記録"], 0.3, 0.11, 0.8, 0.13, 0.99)

    out, _ = merge_page(_lines_of([own]), _lines_of([other]), THRESHOLD)

    assert own in out.lines


def test_a_cjk_line_added_on_a_two_column_page_follows_its_own_column() -> None:
    left = [_box_line(["pump", "valve"], 0.05, 0.1 + i * 0.03, 0.4, 0.12 + i * 0.03, 0.97) for i in range(4)]
    right = [_box_line(["report", "term"], 0.55, 0.1 + i * 0.03, 0.9, 0.12 + i * 0.03, 0.97) for i in range(3)]
    added = _box_line(["会議記録"], 0.55, 0.19, 0.9, 0.21, 0.99)  # the right column's 4th line, which OnnxTR missed

    out, _ = merge_page(_lines_of(left + right), _lines_of([added]), THRESHOLD)

    order = [line.text for line in out.lines]
    assert order == ["pump valve"] * 4 + ["report term"] * 3 + ["会議記録"]


def test_a_cjk_line_added_mid_column_goes_into_its_own_column() -> None:
    left = [_box_line(["pump", "valve", str(i)], 0.05, 0.1 + i * 0.03, 0.4, 0.12 + i * 0.03, 0.97) for i in range(8)]
    right = [_box_line(["report", "term", str(i)], 0.55, 0.1 + i * 0.03, 0.9, 0.12 + i * 0.03, 0.97) for i in (0, 1, 2, 4, 5)]
    added = _box_line(["会議記録"], 0.55, 0.19, 0.9, 0.21, 0.99)  # the right column's line 3, which OnnxTR missed

    out, _ = merge_page(_lines_of(left + right), _lines_of([added]), THRESHOLD)

    order = [line.text for line in out.lines]
    assert order[order.index("会議記録") - 1:order.index("会議記録") + 2] == ["report term 2", "会議記録", "report term 4"]


async def test_an_unreadable_latin_scan_keeps_its_text_and_says_low_confidence() -> None:
    """Noise OnnxTR read as Latin and the re-read could barely read: a poor scan, not another script."""
    noise = _lines_of([_box_line(["a", "ces"], 0.1, 0.1, 0.5, 0.12, 0.3), _box_line(["att", "A", "à"], 0.1, 0.15, 0.5, 0.17, 0.25)])
    engines = Engines(latin={1: noise}, other={1: _lines_of([_box_line([","], 0.1, 0.1, 0.12, 0.12, 0.9)])})

    result = await _chain(engines).recognize(b"%PDF", [1], timeout_s=60)

    assert result.pages[0].text == noise.text
    assert dict(result.unread) == {1: "low_confidence"}


async def test_a_look_alike_page_the_reread_could_not_run_on_says_unsupported_script() -> None:
    alike = _lines_of([_box_line(["XKypHan", "CTaHLMM"], 0.1, 0.1, 0.6, 0.12, 0.96)])
    engines = Engines(latin={1: alike}, down={"rapidocr"})

    result = await _chain(engines).recognize(b"%PDF", [1], timeout_s=60)

    assert result.pages[0].text == alike.text
    assert dict(result.unread) == {1: "unsupported_script"}


def test_on_a_page_read_poorly_a_latin_line_only_as_confident_replaces_nothing() -> None:
    first = OcrPage(1, (_at(0, "Approval account server", 0.6), _at(1, "Payment storage delivery", 0.5)))
    reread = OcrPage(1, (_at(0, "Approval account sewer", 0.6), _at(1, "Payment storage delivery", 0.5)))

    page, _ = merge_page(first, reread)

    assert page is first
