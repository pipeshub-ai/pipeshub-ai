"""The OCR contract every backend produces and every consumer reads: pages, lines and words with boxes.

Boxes are ``(x0, y0, x1, y1)`` normalised to 0..1 of the page as displayed (its rotation applied), with the origin at
the top-left corner, so a result does not depend on the resolution a backend rendered the page at. A backend that
reads text but gives no positions (a vision model) marks its page ``box_source="estimated"``: its line boxes are bands
down the page, good enough for a searchable layer and a page citation, not for a highlight.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Final, Literal, cast

from harness_core.contracts.canonical_json import canonical_digest

Box = tuple[float, float, float, float]
Backend = Literal["cpu_local", "gpu_local", "api"]
BoxSource = Literal["native", "estimated"]

BACKENDS: Final[tuple[Backend, ...]] = ("cpu_local", "gpu_local", "api")
_BOX_SOURCES: Final[tuple[BoxSource, ...]] = ("native", "estimated")
SCHEMA_VERSION: Final = 1
# Why a page was not read when the engine job's memory budget (``OCR_MEMORY_MB``) stopped it.
MEMORY_LIMIT: Final = "memory_limit"
# Why a page was not read when the job's deadline passed before it.
TIMED_OUT: Final = "timed_out"


class InvalidOcrResult(ValueError):
    """A stored or received result does not follow the contract."""


def normalized_box(x0: float, y0: float, x1: float, y1: float) -> Box:
    """The box with its corners ordered and clamped to the page. Raises on a value that is not a finite number."""
    values = (float(x0), float(y0), float(x1), float(y1))
    if not all(math.isfinite(v) for v in values):
        raise InvalidOcrResult("box coordinates must be finite numbers")
    a, b, c, d = (min(max(v, 0.0), 1.0) for v in values)
    return (min(a, c), min(b, d), max(a, c), max(b, d))


def union_box(boxes: list[Box] | tuple[Box, ...]) -> Box:
    if not boxes:
        raise InvalidOcrResult("a line needs at least one word")
    return (min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes))


@dataclass(frozen=True)
class OcrWord:
    text: str
    bbox: Box
    # 0..1, or None when the backend gives none.
    confidence: float | None = None
    # A BCP-47 or Tesseract language tag the backend read the word as, or None.
    language: str | None = None


@dataclass(frozen=True)
class OcrLine:
    words: tuple[OcrWord, ...]
    bbox: Box
    language: str | None = None

    @property
    def text(self) -> str:
        return " ".join(w.text for w in self.words)

    @property
    def confidence(self) -> float | None:
        known = [w.confidence for w in self.words if w.confidence is not None]
        return sum(known) / len(known) if known else None


@dataclass(frozen=True)
class OcrPage:
    # 1-based number of the page in the source PDF.
    page_number: int
    lines: tuple[OcrLine, ...]
    box_source: BoxSource = "native"
    language: str | None = None

    @property
    def text(self) -> str:
        return "\n".join(line.text for line in self.lines)

    @property
    def words(self) -> tuple[OcrWord, ...]:
        return tuple(w for line in self.lines for w in line.words)


@dataclass(frozen=True)
class OcrIdentity:
    """What produced a result. Part of any key a derived file is stored under, so a change of engine, version or
    parameter never reuses another engine's boxes."""

    backend: Backend
    engine: str
    version: str
    params: tuple[tuple[str, str], ...] = ()

    @property
    def digest(self) -> str:
        return canonical_digest(self.to_json())

    def to_json(self) -> dict[str, Any]:
        return {"backend": self.backend, "engine": self.engine, "version": self.version, "params": dict(self.params)}

    @staticmethod
    def of(backend: Backend, engine: str, version: str, **params: object) -> OcrIdentity:
        return OcrIdentity(backend, engine, version, tuple(sorted((k, str(v)) for k, v in params.items())))


@dataclass(frozen=True)
class OcrResult:
    identity: OcrIdentity
    pages: tuple[OcrPage, ...]
    # Pages the backend was asked for and could not read (a page time-out), 1-based.
    failed_pages: tuple[int, ...] = field(default=())
    # Why some of ``failed_pages`` were not read, when the backend knows ("unsupported_script", "low_confidence"); a
    # page also in ``pages`` was read in part.
    unread: tuple[tuple[int, str], ...] = field(default=())

    def page(self, page_number: int) -> OcrPage | None:
        return next((p for p in self.pages if p.page_number == page_number), None)

    def to_json(self) -> dict[str, Any]:
        return {
            "schemaVersion": SCHEMA_VERSION,
            "identity": self.identity.to_json(),
            "failedPages": list(self.failed_pages),
            "pages": [
                {
                    "pageNumber": p.page_number,
                    "boxSource": p.box_source,
                    "language": p.language,
                    "lines": [
                        {
                            "bbox": list(line.bbox),
                            "language": line.language,
                            "words": [
                                {"text": w.text, "bbox": list(w.bbox), "confidence": w.confidence, "language": w.language}
                                for w in line.words
                            ],
                        }
                        for line in p.lines
                    ],
                }
                for p in self.pages
            ],
        }

    @staticmethod
    def from_json(data: object) -> OcrResult:
        """Parse and validate a result; raises ``InvalidOcrResult`` on anything outside the contract."""
        try:
            doc = cast("dict[str, Any]", data)
            if doc["schemaVersion"] != SCHEMA_VERSION:
                raise InvalidOcrResult("unknown OCR result schema version")
            ident = doc["identity"]
            if ident["backend"] not in BACKENDS:
                raise InvalidOcrResult("unknown OCR backend")
            identity = OcrIdentity(
                ident["backend"], str(ident["engine"]), str(ident["version"]),
                tuple(sorted((str(k), str(v)) for k, v in dict(ident["params"]).items())),
            )
            pages = []
            for raw in doc["pages"]:
                if raw["boxSource"] not in _BOX_SOURCES:
                    raise InvalidOcrResult("unknown box source")
                number = raw["pageNumber"]
                if not isinstance(number, int) or isinstance(number, bool) or number < 1:
                    raise InvalidOcrResult("page numbers are 1-based integers")
                lines = []
                for raw_line in raw["lines"]:
                    words = tuple(
                        OcrWord(
                            str(w["text"]),
                            normalized_box(*w["bbox"]),
                            None if w.get("confidence") is None else float(w["confidence"]),
                            w.get("language"),
                        )
                        for w in raw_line["words"]
                    )
                    if words:
                        lines.append(OcrLine(words, normalized_box(*raw_line["bbox"]), raw_line.get("language")))
                pages.append(OcrPage(number, tuple(lines), raw["boxSource"], raw.get("language")))
            return OcrResult(identity, tuple(pages), tuple(int(n) for n in doc.get("failedPages", [])))
        except InvalidOcrResult:
            raise
        except (KeyError, TypeError, ValueError) as exc:
            raise InvalidOcrResult("OCR result does not follow the contract") from exc


def line_of(words: list[OcrWord], language: str | None = None) -> OcrLine:
    return OcrLine(tuple(words), union_box([w.bbox for w in words]), language)


# The height of an estimated line, as a share of the page: about a 14 pt line on an A4 page.
ESTIMATED_LINE_HEIGHT: Final = 0.02


def estimated_page(page_number: int, text_lines: list[str], language: str | None = None) -> OcrPage:
    """A page from text with no positions: each line a band of the page, its words spread along it in proportion
    to their length. Searchable and citable by page; not a highlight."""
    lines = [t.split() for t in text_lines if t.split()]
    if not lines:
        return OcrPage(page_number, (), "estimated", language)
    margin, band = 0.04, 0.92 / len(lines)
    out: list[OcrLine] = []
    for index, tokens in enumerate(lines):
        top = margin + index * band
        # A line is as tall as a line of text, however few there are: a band of most of the page made each word a
        # tall, narrow box, and the layer writer drew a single line of three or more words as no text at all.
        bottom = top + min(band * 0.8, ESTIMATED_LINE_HEIGHT)
        total = sum(len(t) + 1 for t in tokens)
        x, words = margin, []
        for token in tokens:
            width = 0.92 * (len(token) + 1) / total
            words.append(OcrWord(token, normalized_box(x, top, x + width * 0.95, bottom), None, language))
            x += width
        out.append(line_of(words, language))
    return OcrPage(page_number, tuple(out), "estimated", language)
