"""Relevance ranking of renderable units."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Final

from app.modules.retrieval.context.units import Unit, unit_score

if TYPE_CHECKING:
    from collections.abc import Sequence

# Words of a claim or a block: runs of letters and digits, joined across ".,:/-" inside them ("2026-09-24", "OC-12B",
# "92,400.00"); digit-group commas dropped so "2,400" meets "2400".
_WORD_RE: Final = re.compile(r"[^\W_]+(?:[.,:/-][^\W_]+)*")
_DIGIT_COMMA_RE: Final = re.compile(r"(?<=\d),(?=\d{3})")


def rank_units(units: list[Unit], limit: int | None = None) -> list[Unit]:
    """``units`` most relevant first, cut to the best ``limit``.

    Ranks by retrieval score. Ties, and units without a score, keep the order
    retrieval returned them in, so equal inputs always rank the same way.
    """
    ranked = [
        unit
        for _, unit in sorted(
            enumerate(units),
            key=lambda item: (_sort_score(item[1]), item[0]),
        )
    ]
    return ranked if limit is None else ranked[: max(limit, 0)]


def _sort_score(unit: Unit) -> float:
    score = unit_score(unit)
    return float("inf") if score is None else -score


def _words(text: str) -> set[str]:
    words = {_DIGIT_COMMA_RE.sub("", w) for w in _WORD_RE.findall(text.lower())}
    # One- and two-letter words ("a", "of", "is") match too much to say which block a claim came from.
    return {w for w in words if len(w) > 2 or any(c.isdigit() for c in w)}


def overlap_scores(claim: str, texts: Sequence[str]) -> list[float]:
    """How much each of ``texts`` shares with ``claim``: each shared word counts more the fewer texts hold it, and
    twice when it has a digit."""
    claimed = _words(claim)
    held = [_words(text) & claimed for text in texts]
    spread: dict[str, int] = {}
    for words in held:
        for word in words:
            spread[word] = spread.get(word, 0) + 1
    return [sum((2 if any(c.isdigit() for c in w) else 1) / spread[w] for w in words) for words in held]
