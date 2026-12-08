"""The PDFs the page OCR tests use hold the pages they plan, and the committed copies match the generator."""
from __future__ import annotations

import io
from pathlib import Path

import pdfplumber
import pytest

from app.modules.parsers.pdf import pdf_inspection as pi
from app.modules.parsers.pdf.untrusted_pdf import ocr_sample_pages
from app.services.parsing.providers.smart_pdf_parser import _detect_needs_ocr
from tests.unit.modules.parsers import page_ocr_fixtures as fx

COMMITTED = Path(__file__).resolve().parents[6] / "integration-tests" / "parsers" / "fixtures"


@pytest.fixture(scope="module")
def built() -> dict[str, bytes]:
    return {
        "outlined_40": fx.outlined_40(),
        "text_only_40": fx.text_only_40(),
        "small_12": fx.small_12(),
    }


@pytest.mark.parametrize(
    ("name", "planned"),
    [("outlined_40", fx.OUTLINED_40_PAGES), ("text_only_40", []), ("small_12", fx.SMALL_12_PAGES)],
)
def test_every_fixture_reaches_the_text_layer_route(built: dict[str, bytes], name: str, planned: list[int]) -> None:
    """Both whole-document detectors say "not scanned", so the fixture is parsed by the text-layer parser.

    Head-only pin: it calls ``textless_pages(...).selected``, a result the previous tuple return did not have. Mutation it must
    catch: ``_plan_outlined_40`` making pages 11-40 textless, so the detectors vote "scanned".
    """
    content = built[name]
    assert pi.detect_ocr(content, ocr_sample_pages()) is False
    assert _detect_needs_ocr(content)[0] is False
    scan = pi.textless_pages(content, 25)
    assert scan.selected == planned
    assert scan.over_cap == [] and scan.uninspectable == [] and scan.counted


def test_the_planned_pages_of_the_large_fixtures_are_off_both_sample_sets() -> None:
    """Head-only pin (B-F0): it needs the generator, which base does not have.

    Mutations it must catch: ``textless_pages_off_the_samples`` choosing from every page (ignoring the samples); and
    ``planned_big`` planning a different count. The sample sets are recomputed here from the detectors themselves, so a
    generator whose own notion of "sampled" is wrong cannot pass.
    """
    from app.modules.parsers.pdf.untrusted_pdf import ocr_sample_pages
    from app.services.parsing.providers.smart_pdf_parser import (
        _OCR_SAMPLE_PAGES,
        _sample_page_indices,
    )

    for name, expected in (("image_100", 25), ("long_3000", 25), ("many_candidates_400", 200)):
        total, textless = fx.planned_big(name)
        assert len(textless) == expected == len(set(textless))
        sampled = {i + 1 for i in _sample_page_indices(total, min(_OCR_SAMPLE_PAGES, total))}
        sampled |= {i + 1 for i in pi.sample_page_indices(total, ocr_sample_pages())}
        assert len(sampled) >= 2, "the detectors sample something"
        assert not set(textless) & sampled, name
        assert all(1 <= n <= total for n in textless)


def test_the_small_fixture_orders_pages_by_how_much_they_draw() -> None:
    scan = pi.textless_pages(fx.small_12(), 2)
    assert scan.selected == [8, 10] and scan.over_cap == [3, 5]


# Head-only pin. Mutations it must catch: the generator's dense glyph count changed (``_GLYPHS`` DENSE 100 to 101,
# which changes the drawn-path count), or a committed PDF regenerated from another plan.
def _structure(content: bytes) -> list[tuple[int, int, float]]:
    out = []
    with pdfplumber.open(io.BytesIO(content)) as pdf:
        counts = pi.text_layer_char_counts(content) or []
        for page, chars in zip(pdf.pages, counts, strict=True):
            drawn = pi.drawn_content(page)
            out.append((chars, drawn.paths, round(pi.image_share(drawn), 2)))
    return out


@pytest.mark.parametrize(("name", "make"), [("outlined_40", fx.outlined_40), ("scanned_5", fx.scanned_5)])
def test_committed_journey_fixtures_match_the_generator(name: str, make) -> None:
    committed = (COMMITTED / f"{name}.pdf").read_bytes()
    assert _structure(committed) == _structure(make()), (
        f"{name}.pdf differs from the generator; rebuild with: "
        f"python -m tests.unit.modules.parsers.page_ocr_fixtures {COMMITTED}"
    )
