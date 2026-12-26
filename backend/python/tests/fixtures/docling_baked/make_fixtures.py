"""Builds the PDFs the offline first-parse checks use. They are committed; run this only to change them.

    python tests/fixtures/docling_baked/make_fixtures.py [OUT_DIR]

Output is deterministic for a reportlab version (fixed seeds, ``invariant`` mode).
"""
from __future__ import annotations

import random
import sys
from pathlib import Path

from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table

WORDS = "alpha beta gamma delta parse index vector shard record budget throughput latency".split()


def build(path: Path, pages: int, seed: int, *, tables: int = 1, rotate: int = 0) -> None:
    rng = random.Random(seed)
    styles = getSampleStyleSheet()
    elements: list = []
    for page in range(pages):
        elements.append(Paragraph(f"Section {page + 1}: synthetic report seed {seed}", styles["Heading1"]))
        elements.extend(Paragraph(" ".join(rng.choice(WORDS) for _ in range(90)), styles["BodyText"]) for _ in range(4))
        for _ in range(tables):
            elements.append(Spacer(1, 8))
            rows = [["id", "name", "qty", "price"]]
            rows += [[str(i), rng.choice(WORDS), str(rng.randint(1, 99)), f"{rng.random() * 100:.2f}"] for i in range(8)]
            elements.append(Table(rows))
        if page < pages - 1:
            elements.append(PageBreak())

    def rotate_page(canvas, _doc) -> None:
        canvas.setPageRotation(rotate)

    SimpleDocTemplate(str(path), pagesize=A4, invariant=1).build(
        elements, onFirstPage=rotate_page if rotate else (lambda *_: None), onLaterPages=rotate_page if rotate else (lambda *_: None)
    )


def main(out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    build(out / "one_page_table.pdf", 1, 31013)
    build(out / "thirty_page.pdf", 30, 31030)
    build(out / "text_only.pdf", 2, 31101, tables=0)
    build(out / "two_tables.pdf", 1, 31102, tables=2)
    build(out / "rotated.pdf", 1, 31103, rotate=90)


if __name__ == "__main__":
    main(Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).parent)
