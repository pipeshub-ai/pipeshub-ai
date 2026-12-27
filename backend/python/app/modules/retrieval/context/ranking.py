"""Relevance ranking of renderable units."""

from __future__ import annotations

import math
import re
from typing import TYPE_CHECKING, Any, Final

from app.config.constants.arangodb import RecordTypes
from app.modules.retrieval.context.units import Unit, unit_score

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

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


def carrying_order(units: list[Unit]) -> list[Unit]:
    """Copies of ``units`` whose scores sort into the order given: each keeps its score, raised where needed to just
    above the ones after it. For an order a reranker chose, since what cuts or trims later ranks by score."""
    top = -math.inf
    carried: list[Unit] = []
    for unit in reversed(units):
        top = max(unit_score(unit) or 0.0, math.nextafter(top, math.inf))
        carried.append({**unit, "score": top})
    return carried[::-1]


def code_first(units: list[Unit], records: Mapping[str, Any]) -> list[Unit]:
    """``units`` with each code repository's code files ahead of its other files.

    A repository's docs (rst, txt, changelogs) index as many short sentences that outrank its code in a vector
    search, so a code question's first hit was a doc. A connector is a repository when one of ``records``
    (virtual record id -> graph record) from it is a code file. Its units are put back in the slots they held,
    code first, each kind in its own order; every other unit keeps its place, so a search reaching no
    repository is ``units`` itself. ``records`` lacking a unit's record leaves that unit where it is.
    """
    def connector_kind(unit: Unit) -> tuple[Any, Any]:
        record = records.get(unit.get("virtual_record_id") or "") or {}
        return record.get("connectorId"), record.get("recordType")

    kinds = [connector_kind(unit) for unit in units]
    repos = {connector for connector, kind in kinds if connector and kind == RecordTypes.CODE_FILE.value}
    # Within a repository only code files and plain files trade places; other record types keep theirs.
    movable = [
        i for i, (connector, kind) in enumerate(kinds)
        if connector in repos and kind in (RecordTypes.CODE_FILE.value, RecordTypes.FILE.value)
    ]
    if not movable:
        return units
    reordered = sorted(movable, key=lambda i: kinds[i][1] != RecordTypes.CODE_FILE.value)
    out = list(units)
    for slot, i in zip(movable, reordered, strict=True):
        out[slot] = units[i]
    return out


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
