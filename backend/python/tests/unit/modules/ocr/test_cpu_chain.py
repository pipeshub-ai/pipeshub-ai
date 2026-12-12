"""The CPU chain: OnnxTR for Latin pages, RapidOCR for other scripts, Tesseract when OnnxTR cannot run."""

from __future__ import annotations

import random
from typing import TYPE_CHECKING, Any

import pytest

from app.modules.ocr.cpu_chain import (
    CpuOcrProvider,
    _suspect,
    _word_script,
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
from app.modules.ocr.tesseract import DevanagariCheck
from tests.support.log_capture import (
    assert_event_absent,
    assert_not_logged,
    logged_line,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

LATIN_ID = OcrIdentity.of("cpu_local", "onnxtr", "t")
OTHER_ID = OcrIdentity.of("cpu_local", "rapidocr", "t")
FALLBACK_ID = OcrIdentity.of("cpu_local", "tesseract", "t")
DEV_ID = OcrIdentity.of("cpu_local", "tesseract-hindi", "t")


def _page(number: int, confidence: float, words: int = 5, text: str = "word") -> OcrPage:
    ws = [OcrWord(f"{text}{i}", (0.1 * i, 0.1, 0.1 * i + 0.05, 0.12), confidence) for i in range(words)]
    return OcrPage(number, (line_of(ws),))


class Engines:
    """Stands in for the parse-pool jobs: records which engine read which pages. The Hindi re-read goes to
    ``devanagari_calls`` (and reads no Devanagari unless given ``devanagari``), so ``calls`` keeps the Latin, CJK
    and fallback engines' order. Tesseract's check of the unsure lines (``checks``: the pages and their line boxes)
    finds Devanagari on the pages given a ``devanagari`` read, or on ``found``."""

    def __init__(
        self,
        latin_conf: dict[int, float] | None = None,
        down: set[str] | None = None,
        latin: dict[int, OcrPage] | None = None,
        other: dict[int, OcrPage] | None = None,
        devanagari: dict[int, OcrPage] | None = None,
        found: set[int] | None = None,
        unchecked: str | None = None,
        devanagari_failed: set[int] | None = None,
    ) -> None:
        self.calls: list[tuple[str, list[int]]] = []
        self.checks: list[tuple[list[int], dict]] = []
        self._found = set(devanagari or {}) if found is None else found
        self._unchecked = unchecked  # the check could not read any page, for this reason
        self.devanagari_calls: list[list[int]] = []
        self.timeouts: dict[str, float] = {}
        self._conf = latin_conf or {}
        self._down = down or set()
        self._read = {"onnxtr": latin or {}, "rapidocr": other or {}, "devanagari": devanagari or {}}
        self._dev_failed = devanagari_failed or set()  # pages the Hindi read returns as failed (a time-out)

    async def run(self, fn: Any, pdf: bytes, pages: Sequence[int], timeout_s: float, *extra: object) -> OcrResult:  # noqa: ANN401
        name = fn.__name__.removesuffix("_pages")
        self.timeouts[name] = timeout_s
        if name == "devanagari_found":
            self.checks.append((list(pages), dict(extra[0])))  # type: ignore[call-overload]
            if "devanagari" in self._down:
                raise OcrBackendError("devanagari down")
            if self._unchecked:
                return DevanagariCheck(list(pages), list(pages), self._unchecked)  # type: ignore[return-value]
            found = [n for n in pages if n in self._found]
            return DevanagariCheck(found, [], None)  # type: ignore[return-value]
        (self.devanagari_calls.append(list(pages)) if name == "devanagari" else self.calls.append((name, list(pages))))
        if name in self._down or (name == "devanagari" and "devanagari_read" in self._down):
            raise OcrBackendError(f"{name} down")
        if name == "devanagari" and "devanagari_disk" in self._down:
            raise OSError(28, "No space left on device")  # its page images could not be written
        identity = {"onnxtr": LATIN_ID, "rapidocr": OTHER_ID, "tesseract": FALLBACK_ID, "devanagari": DEV_ID}[name]
        conf = 0.95 if name != "onnxtr" else None
        read = self._read.get(name, {})
        lost = self._dev_failed if name == "devanagari" else set()
        return OcrResult(
            identity,
            tuple(read.get(n) or _page(n, conf or self._conf.get(n, 0.95), text=name) for n in pages if n not in lost),
            tuple(n for n in pages if n in lost),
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


@pytest.mark.parametrize("script", ["CYRILLIC", "GREEK", "ARABIC", "TAMIL", "BENGALI", "HANGUL"])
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
    engines = Engines(latin={1: _text_page(1, "RTECI 7i y1 H1S a LLETET", 0.5)}, other={1: _text_page(1, JAPANESE, 0.99)})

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


def test_a_page_the_reread_stopped_for_memory_keeps_that_reason() -> None:
    """The re-read names why it did not read a page (its memory budget): that cause is kept, not a guess from OnnxTR's
    read; a page it gave no reason for is still judged on OnnxTR's read."""
    base = OcrResult(LATIN_ID, (_page(1, 0.2), _page(2, 0.2)), ())
    reread = OcrResult(OTHER_ID, (), (1, 2), ((1, "memory_limit"),))

    out = merged(base, reread, OTHER_ID, 0.6, pages_reread=[1, 2])

    assert dict(out.unread) == {1: "memory_limit", 2: "low_confidence"}


def test_a_reread_replaces_its_pages_and_clears_them_from_the_failed_list() -> None:
    base = OcrResult(LATIN_ID, (_page(1, 0.9), _page(3, 0.2)), (2,))
    reread = OcrResult(OTHER_ID, (_page(2, 0.9, text="r"), _page(3, 0.9, text="r")))

    out = merged(base, reread, OTHER_ID)

    assert [p.page_number for p in out.pages] == [1, 2, 3]
    assert out.failed_pages == ()
    assert out.pages[1].text.startswith("r")  # a page only the re-read read
    # Page 3 OnnxTR read poorly (0.2): the more confident Latin re-read of its line, no shorter, takes it.
    assert out.pages[2].text.startswith("r")


def test_the_chain_identity_names_every_engine() -> None:
    identity = CpuOcrProvider(OcrLimits()).identity

    assert identity.backend == "cpu_local"
    assert {k for k, _ in identity.params} == {"latin", "other", "devanagari", "fallback"}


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



async def test_a_document_s_unread_pages_are_logged_once_with_their_reasons_and_counts_only(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The engine-level line: pages past the memory budget, past the deadline and failed with no reason, as counts,
    so a caller of ``recognize`` alone sees why pages were not read."""
    import logging

    class Partial(Engines):
        async def run(self, fn, pdf, pages, timeout_s, *extra):  # noqa: ANN202
            self.calls.append((fn.__name__.removesuffix("_pages"), list(pages)))
            return OcrResult(
                LATIN_ID, (_page(1, 0.95, text="secret"),), (2, 3, 4), ((2, "memory_limit"), (3, "timed_out")),
            )

    with caplog.at_level(logging.INFO, logger="app.modules.ocr.cpu_chain"):
        await _chain(Partial()).recognize(b"%PDF", [1, 2, 3, 4], timeout_s=60)

    line = logged_line(caplog.records, logging.WARNING, "ocr.engine_pages")
    assert line.levelno == logging.WARNING
    assert (line.pages, line.pages_read, line.page_reasons) == (4, 1, "memory_limit:1,not_read:1,timed_out:1")
    assert_not_logged(caplog.records, "secret")


async def test_a_page_the_renderer_refused_is_logged_as_a_loss(caplog: pytest.LogCaptureFixture) -> None:
    """A page past the render process's memory limit got past the pre-flight: a warning, so it is seen."""
    import logging

    class Refused(Engines):
        async def run(self, fn, pdf, pages, timeout_s, *extra):  # noqa: ANN202
            self.calls.append((fn.__name__.removesuffix("_pages"), list(pages)))
            return OcrResult(LATIN_ID, (_page(1, 0.95),), (2,), ((2, "image_too_large"),))

    with caplog.at_level(logging.INFO, logger="app.modules.ocr.cpu_chain"):
        await _chain(Refused()).recognize(b"%PDF", [1, 2], timeout_s=60)

    line = logged_line(caplog.records, logging.WARNING, "ocr.engine_pages")
    assert (line.levelno, line.page_reasons) == (logging.WARNING, "image_too_large:1")


async def test_a_page_pdfium_could_not_read_is_logged_as_a_loss(caplog: pytest.LogCaptureFixture) -> None:
    """A page the renderer named unreadable is as lost as one that failed with no reason: a warning, so it is seen."""
    import logging

    class Unreadable(Engines):
        async def run(self, fn, pdf, pages, timeout_s, *extra):  # noqa: ANN202
            self.calls.append((fn.__name__.removesuffix("_pages"), list(pages)))
            return OcrResult(LATIN_ID, (_page(1, 0.95),), (2,), ((2, "unreadable_page"),))

    with caplog.at_level(logging.INFO, logger="app.modules.ocr.cpu_chain"):
        await _chain(Unreadable()).recognize(b"%PDF", [1, 2], timeout_s=60)

    line = logged_line(caplog.records, logging.WARNING, "ocr.engine_pages")
    assert line.page_reasons == "unreadable_page:1"  # type: ignore[attr-defined]


async def test_a_document_read_whole_logs_no_page_line(caplog: pytest.LogCaptureFixture) -> None:
    import logging

    with caplog.at_level(logging.INFO, logger="app.modules.ocr.cpu_chain"):
        await _chain(Engines()).recognize(b"%PDF", [1, 2], timeout_s=60)

    assert_event_absent(caplog.records, "ocr.engine_pages")


def _lines_page(number: int, lines: list[list[tuple[str, float]]]) -> OcrPage:
    """A page whose lines are stacked down the page, each word with its confidence."""
    out = []
    for row, words in enumerate(lines):
        y = 0.1 + 0.05 * row
        out.append(line_of([OcrWord(t, (0.1 * i, y, 0.1 * i + 0.08, y + 0.02), c) for i, (t, c) in enumerate(words)]))
    return OcrPage(number, tuple(out))


LATIN_LINE = [("Pump", 1.0), ("station", 1.0), ("14", 1.0), ("maintenance", 1.0)]


# Hindi: OnnxTR's Latin recognizer reads a Devanagari line as low-confidence Latin; the Devanagari recognizer reads
# it, and reads the English lines of a bilingual page as Latin.
HINDI_LINE = [("भारत", 0.98), ("सरकार", 0.97), ("की", 0.99), ("अधिसूचना", 0.96)]
LATIN_READ_OF_HINDI = [("ergrfa", 0.31), ("%", 0.2), ("fagsife", 0.42), ("farenfetat", 0.28)]
ENGLISH_LINE = [("Ministry", 1.0), ("of", 1.0), ("Home", 1.0), ("Affairs", 1.0)]
ENGLISH_REREAD = [("Ministry", 0.97), ("of", 0.99), ("H0me", 0.81), ("Affairs", 0.96)]
BILINGUAL_LABEL = [("नाम", 0.95), ("/", 0.99), ("Name", 0.98)]
LATIN_READ_OF_LABEL = [("7T4", 0.38), ("/", 0.99), ("Name", 0.99)]
# A Japanese line as RapidOCR reads it and OnnxTR's low-confidence Latin read of it, word for word in the same places.
JAPANESE_LINE = [(w, 0.99) for w in JAPANESE.split()]
LATIN_READ_OF_JAPANESE = [(f"RT{i}", 0.4) for i in range(len(JAPANESE.split()))]


def _text(page: OcrPage) -> list[str]:
    return [line.text for line in page.lines]


async def test_a_scanned_hindi_page_is_read_by_the_devanagari_recognizer_line_by_line() -> None:
    engines = Engines(
        latin={1: _lines_page(1, [LATIN_READ_OF_HINDI, LATIN_READ_OF_HINDI])},
        devanagari={1: _lines_page(1, [HINDI_LINE, HINDI_LINE])},
    )

    result = await _chain(engines).recognize(b"%PDF", [1], timeout_s=60)

    assert (engines.calls, engines.devanagari_calls) == ([("onnxtr", [1])], [[1]])
    assert _text(result.pages[0]) == ["भारत सरकार की अधिसूचना"] * 2
    assert (result.unread, result.failed_pages) == ((), ())


async def test_the_english_lines_of_a_bilingual_page_keep_onnxtr_s_read() -> None:
    """Only the lines with Devanagari letters come from the re-read: the English line stays OnnxTR's, exact."""
    engines = Engines(
        latin={1: _lines_page(1, [ENGLISH_LINE, LATIN_READ_OF_HINDI, LATIN_READ_OF_LABEL])},
        devanagari={1: _lines_page(1, [ENGLISH_REREAD, HINDI_LINE, BILINGUAL_LABEL])},
    )

    result = await _chain(engines).recognize(b"%PDF", [1], timeout_s=60)

    assert _text(result.pages[0]) == ["Ministry of Home Affairs", "भारत सरकार की अधिसूचना", "नाम / Name"]
    assert engines.calls == [("onnxtr", [1])]
    assert result.unread == ()


async def test_a_hindi_text_layer_document_goes_to_the_devanagari_recognizer() -> None:
    engines = Engines(devanagari={1: _lines_page(1, [HINDI_LINE]), 2: _lines_page(2, [HINDI_LINE])})

    result = await _chain(engines).recognize(b"%PDF", [1, 2], timeout_s=60, script="DEVANAGARI")

    assert (engines.calls, engines.devanagari_calls) == ([], [[1, 2]])
    assert [p.text for p in result.pages] == ["भारत सरकार की अधिसूचना"] * 2


@pytest.mark.parametrize(("unchecked", "marked"), [(None, {1: "engine_unavailable"}), ("timeout", {})])
async def test_a_page_found_hindi_whose_hindi_read_fails_says_so(unchecked: str | None, marked: dict) -> None:
    """The check found Devanagari on the page, then the Hindi read failed: OnnxTR's text is kept, the page is partial,
    and RapidOCR does not take it. A page the check could not decide on is not known to hold Hindi: not marked."""
    lines = [LATIN_READ_OF_HINDI, ENGLISH_LINE]
    engines = Engines(latin={1: _lines_page(1, lines)}, found={1}, down={"devanagari_read"}, unchecked=unchecked)

    result = await _chain(engines).recognize(b"%PDF", [1], timeout_s=60)

    assert engines.devanagari_calls == [[1]]
    if marked:
        assert engines.calls == [("onnxtr", [1])]  # no RapidOCR re-read of the page
        assert result.pages == (_lines_page(1, lines),) and dict(result.unread) == marked
    else:
        assert "engine_unavailable" not in dict(result.unread).values()


async def test_a_hindi_table_whose_numbers_the_hindi_read_gives_is_not_marked() -> None:
    """A Hindi table row read right: its numbers come from the Hindi read at Tesseract's lower confidences (0.58,
    0.61), one replacing OnnxTR's misread between two Hindi words, one where OnnxTR read nothing. The page is read in
    full: only OnnxTR's own unsure numbers left beside the Hindi words mark a page."""
    row = [("क्रम", 0.95), ("1234", 0.58), ("संख्या", 0.93), ("5678", 0.61)]
    engines = Engines(
        latin={1: _lines_page(1, [LATIN_READ_OF_HINDI, [("Øe", 0.3), ("12E4", 0.4), ("la[;k", 0.35)],
                                  LATIN_READ_OF_HINDI, LATIN_READ_OF_HINDI])},
        devanagari={1: _lines_page(1, [HINDI_LINE, row, HINDI_LINE, HINDI_LINE])},
    )

    result = await _chain(engines).recognize(b"%PDF", [1], timeout_s=60)

    assert "क्रम 1234 संख्या 5678" in result.pages[0].text and dict(result.unread) == {}


async def test_a_full_disk_in_the_hindi_read_keeps_onnxtr_s_text_and_marks_the_page() -> None:
    """The Hindi read could not write its page images: OnnxTR's text is kept and the page is partial, not lost."""
    lines = [LATIN_READ_OF_HINDI, ENGLISH_LINE]
    engines = Engines(latin={1: _lines_page(1, lines)}, found={1}, down={"devanagari_disk"})

    result = await _chain(engines).recognize(b"%PDF", [1], timeout_s=60)

    assert result.pages == (_lines_page(1, lines),) and dict(result.unread) == {1: "tesseract_failed"}


async def test_a_full_disk_in_the_hindi_read_of_a_hindi_document_leaves_it_unread() -> None:
    engines = Engines(down={"devanagari_disk"})

    result = await _chain(engines).recognize(b"%PDF", [1, 2], timeout_s=60, script="DEVANAGARI")

    assert (result.pages, dict(result.unread)) == ((), {1: "tesseract_failed", 2: "tesseract_failed"})


async def test_a_page_found_hindi_that_the_hindi_read_returns_as_failed_says_so() -> None:
    """The Hindi read timed out on one page and read the other: the failed one keeps OnnxTR's text, partial, and is
    not handed to RapidOCR; the other is merged."""
    engines = Engines(
        latin={n: _lines_page(n, [LATIN_READ_OF_HINDI, ENGLISH_LINE]) for n in (1, 2)},
        devanagari={2: _lines_page(2, [HINDI_LINE, ENGLISH_LINE])}, found={1, 2}, devanagari_failed={1},
    )

    result = await _chain(engines).recognize(b"%PDF", [1, 2], timeout_s=60)

    assert dict(result.unread).get(1) == "engine_unavailable"
    assert ("rapidocr", [1]) not in engines.calls and "भारत" in result.pages[1].text


async def test_a_zero_run_line_kept_on_a_hindi_page_marks_it_partial() -> None:
    """A Hindi page that also holds a line OnnxTR read as zeros (Tamil, say) is partial, as on any other page."""
    zeros = [("000000000", 0.98), ("0000", 0.98)]
    engines = Engines(
        latin={1: _lines_page(1, [LATIN_READ_OF_HINDI, LATIN_READ_OF_HINDI, zeros])},
        devanagari={1: _lines_page(1, [HINDI_LINE, HINDI_LINE])},
    )

    result = await _chain(engines).recognize(b"%PDF", [1], timeout_s=60)

    assert "भारत" in result.pages[0].text and dict(result.unread) == {1: "unsupported_script"}


async def test_a_hindi_document_is_left_unread_not_read_as_english_when_its_recognizer_is_missing() -> None:
    engines = Engines(down={"devanagari"})

    result = await _chain(engines).recognize(b"%PDF", [1], timeout_s=60, script="DEVANAGARI")

    assert engines.calls == []
    assert (result.pages, dict(result.unread)) == ((), {1: "engine_unavailable"})


async def test_without_the_devanagari_recognizer_a_page_takes_today_s_route() -> None:
    engines = Engines(latin_conf={1: 0.3}, down={"devanagari"})

    await _chain(engines).recognize(b"%PDF", [1], timeout_s=60)

    assert engines.calls == [("onnxtr", [1]), ("rapidocr", [1])]


async def test_an_unsure_line_the_hindi_read_found_nothing_at_is_kept_and_the_page_partial() -> None:
    """Nothing is dropped: a stamp or a line in another script stays as OnnxTR read it, and the record says partial."""
    noise = [("~~", 0.12), ("'.", 0.2)]
    engines = Engines(
        latin={1: _lines_page(1, [LATIN_READ_OF_HINDI, ENGLISH_LINE, noise])},
        devanagari={1: _lines_page(1, [HINDI_LINE, ENGLISH_REREAD])},
    )

    result = await _chain(engines).recognize(b"%PDF", [1], timeout_s=60)

    assert _text(result.pages[0]) == ["भारत सरकार की अधिसूचना", "Ministry of Home Affairs", "~~ '."]
    assert dict(result.unread) == {1: "unsupported_script"}
    assert engines.calls == [("onnxtr", [1])]


async def test_a_hindi_page_read_in_part_stays_partial_when_another_page_goes_to_rapidocr() -> None:
    noise = [("~~", 0.12)]
    engines = Engines(
        latin={1: _lines_page(1, [LATIN_READ_OF_HINDI, noise]), 2: _lines_page(2, [LATIN_READ_OF_JAPANESE])},
        devanagari={1: _lines_page(1, [HINDI_LINE])},
        other={2: _lines_page(2, [JAPANESE_LINE])},
    )

    result = await _chain(engines).recognize(b"%PDF", [1, 2], timeout_s=60)

    assert engines.calls == [("onnxtr", [1, 2]), ("rapidocr", [2])]
    assert [p.text for p in result.pages] == ["भारत सरकार की अधिसूचना\n~~", JAPANESE]
    assert dict(result.unread) == {1: "unsupported_script"}


@pytest.mark.parametrize("confidence", [0.42, 0.79])
async def test_devanagari_the_recognizer_is_unsure_of_is_not_taken(confidence: float) -> None:
    """Other Indic scripts (Tamil, Bengali) read as low-confidence Devanagari: the page takes today's route."""
    unsure = [(t, confidence) for t, _ in HINDI_LINE]
    engines = Engines(latin={1: _lines_page(1, [LATIN_READ_OF_HINDI])}, devanagari={1: _lines_page(1, [unsure])})

    await _chain(engines).recognize(b"%PDF", [1], timeout_s=60)

    assert engines.calls == [("onnxtr", [1]), ("rapidocr", [1])]


@pytest.mark.parametrize(
    "heading", ["GitHub", "iPhone", "PostgreSQL", "OneDrive", "SharePoint", "JavaScript", "McDonald", "LinkedIn"]
)
@pytest.mark.parametrize("checked", [set(), {1}], ids=["check-finds-latin", "check-wrongly-finds-devanagari"])
async def test_latin_pages_with_names_lose_nothing_to_the_devanagari_reread(heading: str, checked: set[int]) -> None:
    """A degraded Latin page whose lines OnnxTR is unsure of: Tesseract's check reads Latin there and the Hindi read
    never runs; and should the check be wrong, the Hindi read finds no Devanagari, so every OnnxTR line stays as it
    was (the Latin loss once seen in look-alike routing must not come back through this path)."""
    lines = [[(heading, 0.62)], [("Approval", 0.7), ("account", 0.9), ("server", 0.88)], LATIN_LINE]
    reread = [[(heading.lower(), 0.6)], [("Appr", 0.5)], [("Pump", 0.9)]]
    engines = Engines(latin={1: _lines_page(1, lines)}, devanagari={1: _lines_page(1, reread)}, found=checked)
    chain = _chain(engines)

    latin = OcrResult(LATIN_ID, (_lines_page(1, lines),))
    out, hindi = await chain._devanagari(b"%PDF", latin, 0.85, lambda: 60.0)

    assert (out, hindi) == (latin, None)
    assert engines.devanagari_calls == ([[1]] if checked else [])


async def test_a_degraded_line_of_a_hindi_page_is_taken_where_a_lone_stray_line_is_not() -> None:
    """Measured: blurred, noisy 150 DPI Hindi lines read at 0.60-0.80; stray Devanagari on a Japanese page at 0.63."""
    degraded = [(t, 0.65) for t, _ in HINDI_LINE]
    hindi_page = _lines_page(1, [HINDI_LINE, HINDI_LINE, HINDI_LINE, degraded])
    stray_page = _lines_page(2, [degraded])
    engines = Engines(
        latin={1: _lines_page(1, [LATIN_READ_OF_HINDI] * 4), 2: _lines_page(2, [LATIN_READ_OF_JAPANESE])},
        devanagari={1: hindi_page, 2: stray_page},
        other={2: _lines_page(2, [JAPANESE_LINE])},
    )

    result = await _chain(engines).recognize(b"%PDF", [1, 2], timeout_s=60)

    assert _text(result.pages[0]) == ["भारत सरकार की अधिसूचना"] * 4
    assert result.pages[1].text == JAPANESE
    assert engines.calls == [("onnxtr", [1, 2]), ("rapidocr", [2])]


async def test_the_english_words_of_a_bilingual_line_keep_onnxtr_s_read_and_the_hindi_words_never_do() -> None:
    """Word by word: the words of the Hindi read without Devanagari give way to OnnxTR's; a Devanagari word takes the
    place of the less confident OnnxTR word under it."""
    hindi_read = [("नाम", 0.95), ("/", 0.99), ("Narne:", 0.7), ("रमेश", 0.93), ("SUGAR-", 0.8)]
    latin_read = [("a", 0.6), ("/", 0.99), ("Name:", 0.99), ("tHer", 0.2), ("SUGAR-1", 0.98)]
    engines = Engines(latin={1: _lines_page(1, [latin_read])}, devanagari={1: _lines_page(1, [hindi_read])})

    result = await _chain(engines).recognize(b"%PDF", [1], timeout_s=60)

    assert result.pages[0].text == "नाम / Name: रमेश SUGAR-1"


async def test_a_hindi_text_layer_document_keeps_a_page_tesseract_reads_at_its_usual_lower_confidence() -> None:
    """Tesseract read the eval kit's bilingual table pages at 0.78-0.80 overall: under OnnxTR's 0.85, still Hindi."""
    table = [[(t, 0.78) for t, _ in HINDI_LINE]] * 3
    engines = Engines(devanagari={1: _lines_page(1, table), 2: _lines_page(2, [[("डर", 0.4), ("a", 0.5)]])})

    result = await _chain(engines).recognize(b"%PDF", [1, 2], timeout_s=60, script="DEVANAGARI")

    assert [p.page_number for p in result.pages] == [1]
    assert dict(result.unread) == {2: "low_confidence"}


# OnnxTR's reads of Tamil, Bengali and Telugu scans (Noto Sans, 300 DPI), measured in the app image.
TAMIL_READ = [[("000000000", 0.945), ("0000", 0.945), ("000000000", 0.945)],
              [("DDDOOUUDD00000000", 0.85), ("000000", 0.85), ("000000000", 0.85)]]
BENGALI_READ = [[("0000000000", 0.983), ("0000000", 0.983), ("000000000", 0.983)]]


@pytest.mark.parametrize("read", [TAMIL_READ, BENGALI_READ], ids=["tamil", "bengali"])
async def test_a_page_in_an_indic_script_onnxtr_reads_as_zeros_is_marked_partial(read) -> None:
    """Its text is kept (nothing is dropped) but the record says the page was not read: not done."""
    engines = Engines(latin={1: _lines_page(1, read)})

    result = await _chain(engines).recognize(b"%PDF", [1], timeout_s=60)

    assert (len(result.pages), dict(result.unread)) == (1, {1: "unsupported_script"})


@pytest.mark.parametrize("line", [
    [("Account", 1.0), ("0000", 1.0), ("0000", 1.0), ("1234", 1.0)],
    [("Invoice", 1.0), ("INV-2026-0001", 1.0), ("total", 1.0), ("100000", 1.0)],
    [("0000000", 0.99)],
])
async def test_a_latin_line_with_zeros_is_kept(line) -> None:
    engines = Engines(latin={1: _lines_page(1, [LATIN_LINE, line])})

    result = await _chain(engines).recognize(b"%PDF", [1], timeout_s=60)

    assert (len(result.pages[0].lines), result.unread) == (2, ())


async def test_a_zero_line_on_an_english_page_makes_it_partial() -> None:
    engines = Engines(latin={1: _lines_page(1, [LATIN_LINE, TAMIL_READ[0]])})

    result = await _chain(engines).recognize(b"%PDF", [1], timeout_s=60)

    assert len(result.pages[0].lines) == 2
    assert dict(result.unread) == {1: "unsupported_script"}

async def test_a_hindi_label_line_does_not_repeat_the_value_onnxtr_read_beside_it() -> None:
    """A form row: OnnxTR reads the Hindi label as unsure Latin and the value box beside it confidently, as two lines;
    the Hindi read gives the row as one line. The value is kept once, as OnnxTR read it (measured: the date and the
    account and Aadhaar numbers of the eval kit's forms came out twice)."""
    label = OcrLine(
        (OcrWord("faia", (0.10, 0.20, 0.18, 0.22), 0.4), OcrWord("/", (0.19, 0.20, 0.2, 0.22), 0.99),
         OcrWord("Date", (0.21, 0.20, 0.27, 0.22), 0.99)), (0.10, 0.20, 0.27, 0.22),
    )
    value = line_of([OcrWord("05/12/2026", (0.45, 0.20, 0.60, 0.22), 0.99)])
    row = line_of([
        OcrWord("दिनांक", (0.10, 0.20, 0.18, 0.22), 0.93), OcrWord("/", (0.19, 0.20, 0.2, 0.22), 0.9),
        OcrWord("Date", (0.21, 0.20, 0.27, 0.22), 0.92), OcrWord("05/12/2026", (0.45, 0.20, 0.60, 0.22), 0.91),
    ])
    hindi = [line_of([OcrWord(t, (0.1, y, 0.3, y + 0.02), 0.95) for t, _ in HINDI_LINE]) for y in (0.3, 0.4)]
    engines = Engines(latin={1: OcrPage(1, (label, value))}, devanagari={1: OcrPage(1, (row, *hindi))})

    result = await _chain(engines).recognize(b"%PDF", [1], timeout_s=60)

    assert result.pages[0].text.split().count("05/12/2026") == 1
    assert result.pages[0].lines[0].text.startswith("दिनांक")


async def test_a_hindi_line_never_replaces_a_more_confident_onnxtr_line() -> None:
    """OnnxTR's read is kept: a Devanagari line replaces only the less confident OnnxTR lines in its place."""
    confident = [("Ministry", 0.99), ("of", 0.99), ("Home", 0.99), ("Affairs", 0.99)]
    unsure_hindi = [(t, 0.9) for t, _ in HINDI_LINE]
    engines = Engines(
        latin={1: _lines_page(1, [confident, LATIN_READ_OF_HINDI])},
        devanagari={1: _lines_page(1, [unsure_hindi, HINDI_LINE])},
    )

    result = await _chain(engines).recognize(b"%PDF", [1], timeout_s=60)

    assert "Ministry of Home Affairs" in _text(result.pages[0])


async def test_the_english_beside_a_hindi_label_is_kept_when_its_garbage_is_replaced() -> None:
    """Measured on a kit form: OnnxTR read "जन्म तिथि / Date of Birth" as one unsure line, Tesseract the Hindi part as
    a line of its own; replacing OnnxTR's whole line lost "Date of Birth". Only the Hindi words replace OnnxTR's."""
    own = OcrLine(
        (OcrWord("ra", (0.10, 0.2, 0.14, 0.22), 0.3), OcrWord("fafer", (0.15, 0.2, 0.2, 0.22), 0.3),
         OcrWord("/", (0.21, 0.2, 0.22, 0.22), 0.99), OcrWord("Date", (0.23, 0.2, 0.28, 0.22), 0.99),
         OcrWord("of", (0.29, 0.2, 0.31, 0.22), 0.99), OcrWord("Birth", (0.32, 0.2, 0.38, 0.22), 0.99)),
        (0.10, 0.2, 0.38, 0.22),
    )
    hindi = line_of([OcrWord("जन्म", (0.10, 0.2, 0.14, 0.22), 0.95), OcrWord("तिथि", (0.15, 0.2, 0.2, 0.22), 0.95)])
    more = [line_of([OcrWord(t, (0.1, y, 0.3, y + 0.02), 0.95) for t, _ in HINDI_LINE]) for y in (0.3, 0.4)]
    engines = Engines(latin={1: OcrPage(1, (own,))}, devanagari={1: OcrPage(1, (hindi, *more))})

    result = await _chain(engines).recognize(b"%PDF", [1], timeout_s=60)

    text = result.pages[0].text
    assert "जन्म तिथि / Date of Birth" in text and "fafer" not in text
    assert result.unread == ()


def test_a_cjk_label_beside_a_confident_value_replaces_the_garbage_and_never_repeats_the_value() -> None:
    """Word by word for every second-engine script: the re-read's line "契約番号 4471-20" covers OnnxTR's unsure label
    and its confident value. The CJK word takes the label's place; the re-read's "4471-20", Latin, is never used, so
    the value is kept once, as OnnxTR read it (a whole-line replacement repeated it)."""
    label = _line("RTEC1", (0.1, 0.1, 0.3, 0.12), 0.4)
    value = _line("4471-20", (0.5, 0.1, 0.7, 0.12), 0.99)
    reread = OcrLine(
        (OcrWord("契約番号", (0.1, 0.1, 0.3, 0.12), 0.97), OcrWord("4471-2O", (0.5, 0.1, 0.7, 0.12), 0.9)),
        (0.1, 0.1, 0.7, 0.12),
    )

    page, reason = merge_page(OcrPage(1, (label, value)), OcrPage(1, (reread,)))

    assert page.text == "契約番号\n4471-20" and reason is None


async def test_a_page_the_hindi_read_changes_nothing_on_takes_today_s_route_and_is_not_marked() -> None:
    """Measured on a degraded spec sheet: Tesseract read stray Devanagari over words OnnxTR read surely, so the merge
    kept OnnxTR's page as it was; the page must not be judged as a Hindi page (it was marked partial)."""
    sure = [("Specification", 0.99), ("sheet", 0.99), ("rev", 0.99), ("B", 0.99)]
    unsure = [("Noise", 0.6), ("40.dB", 0.5)]
    stray = [(t, 0.9) for t in ("डर", "कम", "नल", "सब")]
    engines = Engines(
        latin={1: _lines_page(1, [sure, unsure])}, devanagari={1: _lines_page(1, [stray])},
        other={1: _lines_page(1, [sure, unsure])},
    )

    result = await _chain(engines).recognize(b"%PDF", [1], timeout_s=60)

    assert result.pages[0].text == "Specification sheet rev B\nNoise 40.dB"
    assert engines.calls == [("onnxtr", [1]), ("rapidocr", [1])]


async def test_a_stray_two_letter_devanagari_read_on_an_english_page_is_not_added() -> None:
    """Measured on a degraded English spec sheet: Tesseract read "है है" in its graphics, which was added as a line and
    made the page partial. A page needs three Devanagari letters to be read as Hindi; one word ("सूचना") has them."""
    lines = [[("Specification", 0.99)], [("Noise", 0.6), ("40.dB", 0.5)]]
    stray = OcrPage(1, (line_of([OcrWord("है", (0.1, 0.5, 0.15, 0.52), 0.9), OcrWord("है", (0.2, 0.5, 0.25, 0.52), 0.9)]),))
    engines = Engines(latin={1: _lines_page(1, lines)}, devanagari={1: stray}, other={1: _lines_page(1, lines)})

    result = await _chain(engines).recognize(b"%PDF", [1], timeout_s=60)

    assert "है" not in result.pages[0].text


def test_symbols_of_a_garbage_line_give_way_to_the_cjk_read_over_them() -> None:
    """Measured on a Japanese scan: OnnxTR read "*" between two characters with a confidence over RapidOCR's; a symbol
    is not a word OnnxTR keeps, so the CJK line reads through (a letter or digit read surely would stay)."""
    first = OcrPage(1, (_line("RT * Ex", (0.1, 0.1, 0.4, 0.12), 0.3),))
    for word in first.lines[0].words:
        object.__setattr__(word, "confidence", 0.99 if word.text == "*" else 0.2)
    reread = OcrPage(1, (_line("第 三 条", (0.1, 0.1, 0.4, 0.12), 0.95),))

    page, _ = merge_page(first, reread)

    assert page.text == "第 三 条"


# Measured on generated adversarial scans (seed 20261221): OnnxTR's read of a Japanese line with a stray Latin glyph read
# more surely than RapidOCR read the line, and RapidOCR's read of it, word by word (text, confidence, box).
STRAY_GLYPHS = {
    "L": (
        [("a", 0.851, (0.114, 0.279, 0.13, 0.287)), ("HOTR", 0.398, (0.133, 0.275, 0.22, 0.29)),
         ("t", 0.641, (0.214, 0.277, 0.239, 0.289)), ("A", 0.905, (0.241, 0.279, 0.249, 0.285)),
         ("E", 0.567, (0.252, 0.277, 0.274, 0.288)), ("L", 1.0, (0.276, 0.277, 0.293, 0.287)),
         ("e", 0.818, (0.287, 0.278, 0.31, 0.289)), ("S", 0.378, (0.305, 0.28, 0.316, 0.288)),
         ("9", 0.94, (0.311, 0.279, 0.325, 0.288))],
        [("品", 1.0, (0.098, 0.273, 0.115, 0.291)), ("質", 0.999, (0.114, 0.273, 0.131, 0.291)),
         ("管", 1.0, (0.134, 0.273, 0.152, 0.291)), ("理", 1.0, (0.151, 0.273, 0.17, 0.291)),
         ("の", 1.0, (0.169, 0.273, 0.188, 0.291)), ("結", 1.0, (0.187, 0.273, 0.205, 0.291)),
         ("果", 0.999, (0.204, 0.273, 0.222, 0.292)), ("を", 1.0, (0.222, 0.273, 0.24, 0.292)),
         ("共", 1.0, (0.24, 0.273, 0.258, 0.292)), ("有", 0.999, (0.258, 0.273, 0.273, 0.292)),
         ("し", 1.0, (0.273, 0.273, 0.289, 0.292)), ("ま", 1.0, (0.293, 0.273, 0.311, 0.292)),
         ("す", 1.0, (0.31, 0.273, 0.329, 0.292))],
    ),
    "de": (
        [("ANECR", 0.271, (0.096, 0.24, 0.171, 0.259)), ("P9", 0.269, (0.189, 0.241, 0.231, 0.258)),
         ("E", 0.408, (0.225, 0.241, 0.247, 0.256)), ("HAORE", 0.169, (0.243, 0.242, 0.308, 0.258)),
         ("de", 0.961, (0.298, 0.242, 0.319, 0.257))],
        [("会", 1.0, (0.099, 0.241, 0.117, 0.259)), ("議", 1.0, (0.117, 0.241, 0.134, 0.259)),
         ("記", 0.999, (0.134, 0.241, 0.151, 0.259)), ("録", 0.967, (0.151, 0.241, 0.168, 0.259)),
         ("第", 0.52, (0.172, 0.241, 0.189, 0.259)), ("二", 1.0, (0.193, 0.241, 0.21, 0.259)),
         ("四", 1.0, (0.21, 0.241, 0.227, 0.259)), ("半", 1.0, (0.227, 0.241, 0.244, 0.259)),
         ("期", 1.0, (0.248, 0.241, 0.265, 0.259)), ("の", 1.0, (0.265, 0.241, 0.282, 0.259)),
         ("報", 1.0, (0.282, 0.241, 0.299, 0.259)), ("告", 1.0, (0.299, 0.241, 0.316, 0.259))],
    ),
    "N": (
        [("TR*t", 0.184, (0.102, 0.135, 0.17, 0.15)), ("N", 0.981, (0.169, 0.138, 0.183, 0.147))],
        [("東", 0.998, (0.099, 0.134, 0.116, 0.152)), ("京", 1.0, (0.116, 0.134, 0.132, 0.152)),
         ("本", 1.0, (0.132, 0.134, 0.149, 0.152)), ("社", 1.0, (0.149, 0.134, 0.165, 0.152)),
         ("と", 0.641, (0.169, 0.134, 0.181, 0.152))],
    ),
}


def _measured(words: list[tuple[str, float, tuple[float, float, float, float]]]) -> OcrLine:
    return line_of([OcrWord(text, box, confidence) for text, confidence, box in words])


@pytest.mark.parametrize("stray", sorted(STRAY_GLYPHS))
def test_a_stray_glyph_onnxtr_read_surely_under_a_cjk_character_gives_way(stray: str) -> None:
    """The re-read line is less confident than OnnxTR was of the stray word, but one of its characters lies over it:
    the word is OnnxTR's misread of that character."""
    own, reread = (_measured(words) for words in STRAY_GLYPHS[stray])

    page, _ = merge_page(OcrPage(1, (own,)), OcrPage(1, (reread,)))

    assert page.text == reread.text


@pytest.mark.parametrize(("over_pan", "expected"), [(0.92, "भारत सरकार"), (0.30, "भारत PAN")])
def test_a_sure_word_gives_way_to_a_glyph_word_only_when_that_word_beats_its_line(over_pan: float, expected: str) -> None:
    """A Devanagari word over a sure OnnxTR word replaces it when the word, not just its re-read line, is more
    confident than OnnxTR's line: an unsure Hindi word in a sure line does not take a sure English word."""
    own = _measured([("Hkkjr", 0.30, (0.10, 0.1, 0.20, 0.12)), ("PAN", 0.90, (0.22, 0.1, 0.30, 0.12))])  # line 0.60
    # the re-read line (0.645 or 0.95) beats OnnxTR's either way; its word over "PAN" does only at 0.92
    reread = _measured([("भारत", 0.99, (0.10, 0.1, 0.20, 0.12)), ("सरकार", over_pan, (0.22, 0.1, 0.30, 0.12))])

    page, _ = merge_page(OcrPage(1, (own,)), OcrPage(1, (reread,)), latin=False)

    assert page.text == expected


def test_a_glyph_word_with_no_confidence_does_not_take_a_sure_word() -> None:
    """Tesseract gives some words no confidence. Such a Devanagari word cannot show it beats OnnxTR's line, so a sure
    word under it stays (as under an unsure one), and the merge completes instead of failing."""
    own = _measured([("Hkkjr", 0.30, (0.10, 0.1, 0.20, 0.12)), ("PAN", 0.90, (0.22, 0.1, 0.30, 0.12))])  # line 0.60
    reread = line_of([
        OcrWord("भारत", (0.10, 0.1, 0.20, 0.12), 0.99),
        OcrWord("सरकार", (0.22, 0.1, 0.30, 0.12), None),
    ])

    page, _ = merge_page(OcrPage(1, (own,)), OcrPage(1, (reread,)), latin=False)

    assert page.text == "भारत PAN"


def test_a_stray_read_past_the_end_of_the_cjk_line_stays() -> None:
    """Measured: a stamp covered the end of the line, RapidOCR read up to it and OnnxTR read "C17 C" under it. Nothing
    the re-read did not read over is dropped."""
    own = _measured([("RMOERC", 0.287, (0.096, 0.178, 0.212, 0.199)), ("C17", 0.473, (0.22, 0.183, 0.246, 0.194)),
                     ("C", 0.993, (0.243, 0.184, 0.258, 0.194))])
    reread = _measured([("契", 1.0, (0.095, 0.18, 0.114, 0.201)), ("約", 0.997, (0.114, 0.18, 0.135, 0.201)),
                        ("の", 1.0, (0.135, 0.18, 0.151, 0.201)), ("更", 1.0, (0.151, 0.18, 0.168, 0.201)),
                        ("新", 1.0, (0.168, 0.18, 0.186, 0.201)), ("に", 0.998, (0.186, 0.18, 0.203, 0.201))])

    page, _ = merge_page(OcrPage(1, (own,)), OcrPage(1, (reread,)))

    assert page.text == "契 約 の 更 新 に C17 C"


def test_a_sure_english_word_in_a_hindi_line_stays_when_the_reread_reads_it_as_latin() -> None:
    """No Devanagari word of the re-read lies over it, so the line must beat the word too, and does not."""
    own = _measured([("tH", 0.3, (0.1, 0.1, 0.2, 0.12)), ("Python", 0.99, (0.22, 0.1, 0.35, 0.12)),
                     ("Hr", 0.3, (0.37, 0.1, 0.47, 0.12))])
    reread = _measured([("मैं", 0.9, (0.1, 0.1, 0.2, 0.12)), ("Pythom", 0.9, (0.22, 0.1, 0.35, 0.12)),
                        ("सीखता", 0.9, (0.37, 0.1, 0.47, 0.12))])

    page, _ = merge_page(OcrPage(1, (own,)), OcrPage(1, (reread,)), latin=False)

    assert page.text == "मैं Python सीखता"


def test_a_confident_latin_line_under_a_cjk_stamp_is_untouched() -> None:
    """Its stray glyphs are not replaceable: a confident line that is not suspect gives no word way, even to a
    character lying right over one."""
    own = _measured([("Shipment", 0.97, (0.1, 0.2, 0.25, 0.22)), ("reference", 0.96, (0.27, 0.2, 0.42, 0.22)),
                     ("PO-8812", 0.9, (0.44, 0.2, 0.56, 0.22)), ("approved", 0.95, (0.58, 0.2, 0.72, 0.22))])
    stamp = _measured([("承", 0.99, (0.42, 0.19, 0.48, 0.23)), ("認", 0.99, (0.48, 0.19, 0.54, 0.23)),
                       ("済", 0.99, (0.54, 0.19, 0.6, 0.23))])

    page, _ = merge_page(OcrPage(1, (own,)), OcrPage(1, (stamp,)))

    assert page.lines == (own,)


# --- Word merge: cases found by review (Devanagari digits, Latin the re-read read, words placed twice) ----------


def test_a_sure_english_word_between_two_hindi_words_stays_where_the_reread_read_latin() -> None:
    """'कृपया PAN दर्ज': the Hindi line beats OnnxTR's sure PAN, but the re-read read Latin there too (never used), so
    OnnxTR's PAN is the only read of it."""
    own = _measured([("-11H", 0.40, (0.10, 0.1, 0.20, 0.12)), ("PAN", 0.90, (0.22, 0.1, 0.30, 0.12)),
                     ("fEA", 0.40, (0.32, 0.1, 0.45, 0.12))])
    reread = _measured([("कृपया", 0.95, (0.10, 0.1, 0.20, 0.12)), ("PAN", 0.95, (0.22, 0.1, 0.30, 0.12)),
                        ("दर्ज", 0.95, (0.32, 0.1, 0.45, 0.12))])

    page, _ = merge_page(OcrPage(1, (own,)), OcrPage(1, (reread,)), latin=False)

    assert page.text == "कृपया PAN दर्ज"


def test_an_english_label_onnxtr_glued_to_the_hindi_value_is_kept() -> None:
    """A tight form row 'Name:राम कुमार': OnnxTR reads 'Name:XIH' as one word. The Hindi word lies over most of it,
    but the re-read's own 'Name:' lies over it too: the label is not lost."""
    own = _measured([("Name:XIH", 0.60, (0.10, 0.1, 0.30, 0.12)), ("g+AR", 0.40, (0.31, 0.1, 0.42, 0.12))])
    reread = _measured([("Name:", 0.93, (0.10, 0.1, 0.17, 0.12)), ("राम", 0.93, (0.18, 0.1, 0.30, 0.12)),
                        ("कुमार", 0.93, (0.31, 0.1, 0.42, 0.12))])

    page, _ = merge_page(OcrPage(1, (own,)), OcrPage(1, (reread,)), latin=False)

    assert page.text.startswith("Name:") and "कुमार" in page.text and "g+AR" not in page.text


def test_devanagari_digits_replace_onnxtr_s_sure_latin_misread_of_them() -> None:
    """'अनुच्छेद २१ में': OnnxTR reads २१ surely as "29" (6 of 8 real pages); a wrong number must not be indexed."""
    own = _measured([("3IJ-e", 0.40, (0.10, 0.1, 0.25, 0.12)), ("29", 0.97, (0.27, 0.1, 0.31, 0.12)),
                     ("ii", 0.40, (0.33, 0.1, 0.38, 0.12))])
    reread = _measured([("अनुच्छेद", 0.93, (0.10, 0.1, 0.25, 0.12)), ("२१", 0.93, (0.27, 0.1, 0.31, 0.12)),
                        ("में", 0.93, (0.33, 0.1, 0.38, 0.12))])

    page, _ = merge_page(OcrPage(1, (own,)), OcrPage(1, (reread,)), latin=False)

    assert page.text == "अनुच्छेद २१ में"


def test_latin_digits_onnxtr_read_surely_in_a_hindi_line_stay() -> None:
    own = _measured([("-11H", 0.40, (0.10, 0.1, 0.20, 0.12)), ("1,284.50", 0.99, (0.22, 0.1, 0.34, 0.12)),
                     ("fEA", 0.40, (0.36, 0.1, 0.45, 0.12))])
    reread = _measured([("कुल", 0.93, (0.10, 0.1, 0.20, 0.12)), ("1,28450", 0.93, (0.22, 0.1, 0.34, 0.12)),
                        ("राशि", 0.93, (0.36, 0.1, 0.45, 0.12))])

    page, _ = merge_page(OcrPage(1, (own,)), OcrPage(1, (reread,)), latin=False)

    assert page.text == "कुल 1,284.50 राशि"


def test_a_hindi_word_of_a_latin_line_the_latin_rule_added_is_not_placed_again() -> None:
    """On a poorly read page the Latin rule adds the re-read line 'क़ानून office Total Date' whole; its Hindi word also
    lies over an OnnxTR word another Hindi line replaces, and must not be placed there a second time."""
    own = _measured([("SITETR", 0.3, (0.10, 0.10, 0.28, 0.12)), ("-11H", 0.3, (0.30, 0.10, 0.40, 0.12))])
    hindi = _measured([("नाम", 0.95, (0.10, 0.10, 0.28, 0.12)), ("राशि", 0.95, (0.30, 0.10, 0.40, 0.12))])
    latin_line = _measured([("क़ानून", 0.95, (0.30, 0.105, 0.45, 0.125)), ("office", 0.95, (0.45, 0.105, 0.60, 0.125)),
                            ("Total", 0.95, (0.60, 0.105, 0.75, 0.125)), ("Date", 0.95, (0.75, 0.105, 0.90, 0.125))])

    page, _ = merge_page(OcrPage(1, (own,)), OcrPage(1, (hindi, latin_line)), latin=True)

    assert page.text.count("क़ानून") == 1, [line.text for line in page.lines]


def test_a_no_letter_word_of_a_cjk_line_is_its_own() -> None:
    """〇 has no letter: in a line in the script it is the line's, not OnnxTR's garbage under it."""
    own = _measured([("E", 0.3, (0.10, 0.1, 0.14, 0.12)), ("O", 0.3, (0.14, 0.1, 0.18, 0.12)),
                     ("F", 0.3, (0.18, 0.1, 0.22, 0.12))])
    reread = _measured([("第", 0.95, (0.10, 0.1, 0.14, 0.12)), ("〇", 0.95, (0.14, 0.1, 0.18, 0.12)),
                        ("条", 0.95, (0.18, 0.1, 0.22, 0.12))])

    page, _ = merge_page(OcrPage(1, (own,)), OcrPage(1, (reread,)))

    assert page.text == "第 〇 条"


def test_a_kana_over_a_kept_stray_read_joins_the_line_it_belongs_to() -> None:
    """OnnxTR read the last kana as a sure "C" on a line of its own; the re-read line that replaces the rest keeps the
    kana too (held), and OnnxTR's "C" stays (nothing dropped)."""
    own = _measured([("RT", 0.3, (0.10, 0.1, 0.20, 0.12)), ("Ex", 0.3, (0.20, 0.1, 0.30, 0.12))])
    stray = _measured([("C", 0.99, (0.30, 0.1, 0.34, 0.12))])
    reread = _measured([("あ", 0.95, (0.10, 0.1, 0.20, 0.12)), ("い", 0.95, (0.20, 0.1, 0.30, 0.12)),
                        ("て", 0.95, (0.30, 0.1, 0.34, 0.12))])

    page, _ = merge_page(OcrPage(1, (own, stray)), OcrPage(1, (reread,)))

    assert [line.text for line in page.lines] == ["あ い て", "C"]


def test_a_form_row_onnxtr_split_joins_the_line_that_keeps_its_value() -> None:
    """The label's own OnnxTR line is replaced whole; the re-read's words join the line that keeps OnnxTR's value."""
    label = _measured([("4ie", 0.3, (0.10, 0.1, 0.20, 0.12))])
    value = _measured([("fEA", 0.3, (0.30, 0.1, 0.40, 0.12)), ("12/03/2026", 0.99, (0.42, 0.1, 0.60, 0.12))])
    reread = _measured([("दिनांक", 0.95, (0.10, 0.1, 0.20, 0.12)), ("तिथि", 0.95, (0.30, 0.1, 0.40, 0.12)),
                        ("12/03/2026", 0.95, (0.42, 0.1, 0.60, 0.12))])

    page, _ = merge_page(OcrPage(1, (label, value)), OcrPage(1, (reread,)), latin=False)

    assert [line.text for line in page.lines] == ["दिनांक तिथि 12/03/2026"]


def test_a_word_between_two_replacing_script_words_that_neither_touches_stays() -> None:
    """The Hindi line's stretch covers "Rs." between its two words, but no re-read word lies over it: nothing takes
    its place, so it is kept."""
    own = _measured([("XIH", 0.3, (0.10, 0.1, 0.19, 0.12)), ("Rs.", 0.5, (0.20, 0.1, 0.28, 0.12)),
                     ("qkf", 0.3, (0.29, 0.1, 0.40, 0.12))])
    reread = _measured([("कुल", 0.95, (0.10, 0.1, 0.19, 0.12)), ("राशि", 0.95, (0.29, 0.1, 0.40, 0.12))])

    page, _ = merge_page(OcrPage(1, (own,)), OcrPage(1, (reread,)), latin=False)

    assert page.text == "कुल Rs. राशि"


def test_a_reread_word_onnxtr_kept_as_the_same_text_is_not_repeated() -> None:
    """OnnxTR split a row into a weak label and a sure "पटना"; the re-read reads both. The label is replaced, and the
    re-read's "पटना", which OnnxTR kept as it is, is not added again."""
    label = _measured([("lFkku", 0.3, (0.10, 0.1, 0.25, 0.12))])
    value = _measured([("पटना", 0.99, (0.40, 0.1, 0.55, 0.12))])
    reread = _measured([("स्थान", 0.95, (0.10, 0.1, 0.25, 0.12)), ("पटना", 0.95, (0.40, 0.1, 0.55, 0.12))])

    page, _ = merge_page(OcrPage(1, (label, value)), OcrPage(1, (reread,)), latin=False)

    assert page.text.split().count("पटना") == 1 and "स्थान" in page.text


def test_a_word_the_script_stretch_only_grazes_stays() -> None:
    """Under half of "Rs." lies under the Hindi word's stretch: it is not covered, so it stays."""
    own = _measured([("XIH", 0.3, (0.10, 0.1, 0.19, 0.12)), ("Rs.", 0.5, (0.19, 0.1, 0.29, 0.12))])
    reread = _measured([("राशि", 0.95, (0.10, 0.1, 0.22, 0.12))])

    page, _ = merge_page(OcrPage(1, (own,)), OcrPage(1, (reread,)), latin=False)

    assert page.text == "राशि Rs."


DEVA_POOL = ["नाम", "दिनांक", "मोबाइल", "कुल", "राशि", "कार्यालय", "पता", "विभाग", "सूचना", "क़ानून", "प्रमाण-पत्र", "२१"]
FORM_LATIN = ["Name", "Date", "Mobile", "PAN", "GST", "Total", "Rs.", "invoice", "office", "Email", "No."]
FORM_DIGITS = ["1,284.50", "4471", "12/03/2026", "110001", "#88", ":", "/"]
FORM_GARBAGE = ["-11H", "IRTA", "4ie", "SITETR", "RREAT", "fEA", "a", "T"]


@pytest.mark.parametrize("seed", range(77071000, 77071000 + 1000))
def test_the_word_merge_keeps_every_confident_line_and_places_no_word_twice(seed: int) -> None:
    """Random form pages: OnnxTR lines in Latin, digits, look-alikes and garbage; re-reads mixing Devanagari, CJK,
    Latin and digits, word by word, on the Hindi path and the CJK path."""
    rng = random.Random(seed)
    poor = rng.random() < 0.5
    first, rows = [], rng.randint(1, 7)
    for row in range(rows):
        columns = rng.choice([1, 1, 2, 3])
        for column in range(columns):
            x0 = 0.05 + column * (0.9 / columns)
            x1, y0 = x0 + rng.uniform(0.1, 0.9 / columns - 0.02), 0.05 + row * 0.035
            words = [rng.choice(rng.choice([FORM_LATIN, FORM_LATIN, FORM_DIGITS, FORM_GARBAGE, FORM_GARBAGE, ALIKE]))
                     for _ in range(rng.randint(1, 5))]
            base = rng.uniform(0.3, 0.84) if poor and rng.random() < 0.8 else rng.uniform(0.3, 0.99)
            step = (x1 - x0) / len(words)
            first.append(line_of([
                OcrWord(w, (x0 + i * step + 0.002, y0, x0 + (i + 1) * step - 0.002, y0 + 0.02),
                        min(1.0, max(0.05, base + rng.uniform(-0.25, 0.25))))
                for i, w in enumerate(words)
            ]))
    reread = []
    for _ in range(rng.randint(0, 9)):
        x0 = rng.uniform(0.0, 0.8)
        y0 = rng.choice([0.05 + rng.randrange(rows + 1) * 0.035, rng.uniform(0.03, 0.3)])
        pools = {"deva": [DEVA_POOL + FORM_DIGITS], "mixed": [DEVA_POOL, DEVA_POOL, FORM_LATIN, FORM_DIGITS],
                 "latin": [FORM_LATIN], "cjk": [CJK], "digits": [FORM_DIGITS]}
        pool = pools[rng.choice(["deva", "deva", "mixed", "mixed", "latin", "cjk", "digits"])]
        words = [rng.choice(rng.choice(pool)) for _ in range(rng.randint(1, 6))]
        reread.append(_box_line(words, x0, y0, min(1.0, x0 + rng.uniform(0.03, 0.9)),
                                y0 + rng.choice([0.02, 0.02, 0.02, 0.05]), rng.uniform(0.6, 1.0)))
    latin = rng.random() < 0.5

    out, _ = merge_page(_lines_of(first), _lines_of(reread), THRESHOLD, latin=latin)

    placed = [id(w) for line in out.lines for w in line.words]
    assert len(placed) == len(set(placed)), ("a word placed twice", [line.text for line in out.lines])
    for own in first:
        kept = sum(line is own for line in out.lines)
        assert kept <= 1, ("an OnnxTR line twice", own.text)
        if (own.confidence or 0.0) >= THRESHOLD and not _suspect(own):
            assert kept == 1, ("a confident line lost or changed", own.text)
    if not latin:
        reread_words = {id(w): w for line in reread for w in line.words}
        assert all(_word_script(reread_words[i]) != "LATIN" for i in placed if i in reread_words)


# --- Which pages the Hindi read gets, and its share of the deadline ----------------------------------------------

# OnnxTR's reads, measured: a Japanese line (capitals) and a Hindi line (lowercase: the headline and stems as f, r, t).
JAPANESE_READ = [("RMOERC", 0.29), ("C17", 0.47), ("HOTR", 0.4), ("TAOE", 0.42), ("LAHAOMEEE", 0.23)]
HINDI_READ = [("ergr", 0.5), ("fag", 0.4), ("farenfetat", 0.45), ("aeit", 0.5), ("sife", 0.4), ("fardft", 0.4)]


async def test_only_pages_with_an_unsure_line_are_checked_and_with_their_largest_unsure_lines() -> None:
    """A page OnnxTR read surely costs nothing; on an unsure page Tesseract reads its three largest unsure lines."""
    sizes = [0.10, 0.40, 0.25, 0.30, 0.05]
    unsure_lines = [_line(f"w{i}", (0.1, 0.1 + 0.05 * i, 0.1 + size, 0.12 + 0.05 * i), 0.4) for i, size in enumerate(sizes)]
    engines = Engines(latin={1: _lines_page(1, [LATIN_LINE]), 2: OcrPage(2, (*unsure_lines, _at(9, "Pump station")))})

    await _chain(engines).recognize(b"%PDF", [1, 2], timeout_s=60)

    ((pages, lines),) = engines.checks
    assert pages == [2]
    assert lines == {2: [unsure_lines[1].bbox, unsure_lines[3].bbox, unsure_lines[2].bbox]}


@pytest.mark.parametrize(("read", "found", "sent"), [
    ([HINDI_READ] * 4, set(), []),
    ([JAPANESE_READ] * 4, {1}, [[1]]),
], ids=["hindi-looking-letters-but-tesseract-reads-latin", "capitals-but-tesseract-reads-devanagari"])
async def test_tesseract_s_check_not_onnxtr_s_letters_decides_the_hindi_read(read, found, sent) -> None:
    """OnnxTR's misreads of a script shift with the font file, size and scanner: they never decide."""
    engines = Engines(latin={1: _lines_page(1, read)}, found=found)

    await _chain(engines).recognize(b"%PDF", [1], timeout_s=60)

    assert engines.devanagari_calls == sent


async def test_without_tesseract_s_hindi_model_the_check_reads_nothing_and_today_s_route_stands() -> None:
    engines = Engines(latin={1: _lines_page(1, [JAPANESE_READ] * 4)}, down={"devanagari"})

    await _chain(engines).recognize(b"%PDF", [1], timeout_s=60)

    assert engines.devanagari_calls == [] and engines.calls == [("onnxtr", [1]), ("rapidocr", [1])]


async def test_the_hindi_read_gets_its_pages_share_of_the_deadline() -> None:
    """One page may be Hindi, three are another script's: the Hindi read gets a quarter of the time left."""
    pages = {1: _lines_page(1, [HINDI_READ] * 4), **{n: _lines_page(n, [JAPANESE_READ] * 4) for n in (2, 3, 4)}}
    engines = Engines(latin=pages, found={1})

    await _chain(engines).recognize(b"%PDF", [1, 2, 3, 4], timeout_s=60)

    assert engines.devanagari_calls == [[1]]
    assert 13.0 <= engines.timeouts["devanagari"] <= 15.0
    assert engines.timeouts["rapidocr"] > 40.0


@pytest.mark.parametrize(("confidence", "unread"), [(0.95, {}), (0.82, {1: "low_confidence"})])
async def test_a_hindi_page_read_with_little_confidence_is_partial(confidence: float, unread: dict) -> None:
    """A Marathi page (Devanagari, read with the Hindi model) at a mean 0.845 read at 19.5 % CER: its text is kept but
    it does not pass as read. Hindi pages read at 0.93-0.96."""
    hindi = [[(w, confidence) for w, _ in HINDI_LINE]] * 4
    engines = Engines(latin={1: _lines_page(1, [LATIN_READ_OF_HINDI] * 4)}, devanagari={1: _lines_page(1, hindi)})

    result = await _chain(engines).recognize(b"%PDF", [1], timeout_s=60)

    assert "अधिसूचना" in result.pages[0].text
    assert dict(result.unread) == unread


async def test_pages_the_check_could_not_read_go_to_the_hindi_read_with_one_line_logged(caplog) -> None:
    """Unknown is not "no Devanagari"; the record of it is one warning per document, counts only."""
    engines = Engines(latin={n: _lines_page(n, [HINDI_READ] * 4) for n in (1, 2, 3)}, unchecked="timeout")

    with caplog.at_level("WARNING", logger="app.modules.ocr.cpu_chain"):
        await _chain(engines).recognize(b"%PDF", [1, 2, 3], timeout_s=60)

    assert engines.devanagari_calls == [[1, 2, 3]]
    lines = [r for r in caplog.records if r.getMessage() == "ocr.hindi_check_incomplete"]
    assert len(lines) == 1
    assert (lines[0].pages, lines[0].reason) == (3, "timeout")
    assert_not_logged(caplog.records, *(word for word, _ in HINDI_READ))


def test_an_unsure_word_left_beside_a_partial_hindi_replacement_marks_the_page() -> None:
    """The Hindi read replaced the start of a weak line but not its last word: the line holds Devanagari now, and
    the unsure word left marks the page partial. A sure English word beside Hindi does not."""
    from app.modules.ocr.cpu_chain import with_unsure_lines_marked

    mixed = line_of([OcrWord("भारत", (0.1, 0.1, 0.2, 0.12), 0.95), OcrWord("fagsife", (0.3, 0.1, 0.4, 0.12), 0.42)])
    sure = line_of([OcrWord("भारत", (0.1, 0.1, 0.2, 0.12), 0.95), OcrWord("Name", (0.3, 0.1, 0.4, 0.12), 0.98)])
    result = OcrResult(DEV_ID, (OcrPage(1, (mixed,)), OcrPage(2, (sure,))))
    onnxtr = {1: OcrPage(1, (line_of([mixed.words[1]]),)), 2: OcrPage(2, (line_of([sure.words[1]]),))}

    assert dict(with_unsure_lines_marked(result, 0.85, onnxtr).unread) == {1: "unsupported_script"}


def test_an_unsure_onnxtr_number_left_beside_a_partial_hindi_replacement_marks_the_page() -> None:
    """A number OnnxTR read unsurely (a Devanagari word it read as digits) that the Hindi read did not cover marks the
    page, as an unsure word does. The Hindi read's own digits, at Tesseract's lower confidences, and a number OnnxTR
    read surely do not."""
    from app.modules.ocr.cpu_chain import with_unsure_lines_marked

    hindi = OcrWord("भारत", (0.1, 0.1, 0.2, 0.12), 0.95)
    unsure = OcrWord("1234", (0.3, 0.1, 0.4, 0.12), 0.42)
    tesseract_digits = OcrWord("1234", (0.3, 0.1, 0.4, 0.12), 0.61)  # not one of OnnxTR's words
    sure = OcrWord("98765432", (0.3, 0.1, 0.4, 0.12), 0.97)
    weak = line_of([OcrWord("Hkkjr", (0.1, 0.1, 0.2, 0.12), 0.3), unsure])
    merged, _ = merge_page(OcrPage(1, (weak,)), OcrPage(1, (line_of([hindi]),)), latin=False)
    assert merged.text == "भारत 1234"  # the merge keeps OnnxTR's word it did not replace
    result = OcrResult(DEV_ID, (merged, *(OcrPage(n, (line_of([hindi, w]),)) for n, w in
                                          ((2, tesseract_digits), (3, sure)))))
    onnxtr = {1: OcrPage(1, (weak,)), 2: OcrPage(2, (line_of([unsure]),)), 3: OcrPage(3, (line_of([sure]),))}

    assert dict(with_unsure_lines_marked(result, 0.85, onnxtr).unread) == {1: "unsupported_script"}


@pytest.mark.parametrize(("other", "expected"), [
    ((), "4ie 12/03/2026"),
    # another word of the re-read line is placed: the refused word still does not join it over the value
    ((("foHkkx", 0.3, (0.70, 0.1, 0.90, 0.12)), ("विभाग", 0.95, (0.70, 0.1, 0.90, 0.12))), "4ie 12/03/2026 विभाग"),
], ids=["alone", "beside-a-placed-word"])
def test_a_label_s_reread_word_reaching_over_the_sure_value_is_not_printed_over_it(
    other: tuple[tuple[str, float, tuple[float, float, float, float]], ...], expected: str,
) -> None:
    """The Hindi word for a weak label stretches over most of the sure value beside it on the row: it is not put in
    (it would print over the value), and the label, which nothing replaces, stays."""
    row = _measured([("4ie", 0.3, (0.10, 0.1, 0.20, 0.12)), ("12/03/2026", 0.99, (0.20, 0.1, 0.60, 0.12)), *other[:1]])
    # over half the first word's width lies on the value
    reread = _measured([("दिनांक", 0.95, (0.10, 0.1, 0.32, 0.12)), *other[1:]])

    page, _ = merge_page(OcrPage(1, (row,)), OcrPage(1, (reread,)), latin=False)

    assert page.text == expected


async def test_a_zero_run_rapidocr_read_again_is_not_marked() -> None:
    """OnnxTR read a line as zeros at low confidence and RapidOCR read it: the page is not left marked for zeros."""
    engines = Engines(latin={1: _lines_page(1, [[("Pump", 0.95)], [("00000000", 0.5)]])},
                      other={1: _lines_page(1, [[("Pump", 0.95)], [("会議記録", 0.98)]])})

    result = await _chain(engines).recognize(b"%PDF", [1], timeout_s=60)

    assert ("rapidocr", [1]) in engines.calls
    assert "00000000" not in result.pages[0].text and "会議記録" in result.pages[0].text
    assert dict(result.unread).get(1) != "unsupported_script"
