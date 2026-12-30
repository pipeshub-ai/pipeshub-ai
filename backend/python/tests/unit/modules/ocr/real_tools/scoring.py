"""Character and word error rates and word recall of a page's text against its truth, as the OCR eval reports them:
lower-cased, whitespace collapsed, reading order counted."""

from __future__ import annotations

import re
from collections import Counter


def norm(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("­", "")).strip().lower()


def _distance(a: list[str] | str, b: list[str] | str) -> int:
    previous = list(range(len(b) + 1))
    for i, x in enumerate(a, start=1):
        current = [i]
        for j, y in enumerate(b, start=1):
            current.append(min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (x != y)))
        previous = current
    return previous[-1]


def cer(truth: str, hypothesis: str) -> float:
    t, h = norm(truth), norm(hypothesis)
    return _distance(t, h) / max(1, len(t))


def wer(truth: str, hypothesis: str) -> float:
    t, h = norm(truth).split(), norm(hypothesis).split()
    return _distance(t, h) / max(1, len(t))


def recall(truth: str, hypothesis: str) -> float:
    t = Counter(re.findall(r"[a-z0-9]+", norm(truth)))
    h = Counter(re.findall(r"[a-z0-9]+", norm(hypothesis)))
    return sum((t & h).values()) / max(1, sum(t.values()))


def page_texts(pdf: bytes) -> list[str]:
    import pypdfium2

    document = pypdfium2.PdfDocument(pdf)
    try:
        out = []
        for page in document:
            textpage = page.get_textpage()
            out.append(textpage.get_text_range())
            textpage.close()
            page.close()
        return out
    finally:
        document.close()
