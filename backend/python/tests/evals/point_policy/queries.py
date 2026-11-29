"""Queries with known targets, built from the sampled blocks themselves (no hand labels).

Kinds:

- ``sentence_long``: part of a sentence of a text block over ``EMBED_SENTENCE_MIN_WORDS`` words, the
  blocks for which policy A writes a point per sentence and C does not. This is the kind the switch risks.
- ``sentence_short``: the same from a shorter block, which both policies store as one point.
- ``row_cell``: a column name and a cell value of a key-value table row (``Column: value, ...``).
- ``row_phrase``: part of a table row's text when it is prose rather than key-value pairs.
- ``question``: a question a chat model wrote for a block (optional, ``--generate-questions``).

The target is the block the text came from (the row's block for row queries).

Held out so a query is not a stored point under A: a sentence or phrase query is a contiguous window of
about 70% of its words, punctuation dropped, so it never equals a sentence point. A query is dropped when
its words occur in more than one block of the sample (the target would be ambiguous) or when it is
identical to any stored point's text.
"""
from __future__ import annotations

import random
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from app.modules.parsers.link_text import anchor_text_only
from app.modules.parsers.text_splitting import split_into_sentences

if TYPE_CHECKING:
    from collections.abc import Iterable

    from tests.evals.point_policy.sample import SampleRecord

KINDS = ("sentence_long", "sentence_short", "row_cell", "row_phrase", "question")
TEXT_TYPES = frozenset({"text", "paragraph", "textsection", "heading", "quote"})
_WORD = re.compile(r"\w+", re.UNICODE)
# "Column: value, Column: value" as generate_simple_row_text writes it; a split only before "Key: ".
_CELL_SPLIT = re.compile(r", (?=[^,:]{1,80}: )")
_MIN_CELL_CHARS = 4


@dataclass(frozen=True)
class Query:
    kind: str
    text: str
    virtual_record_id: str
    target_block_id: str


@dataclass(frozen=True)
class QueryLimits:
    sentence_long: int = 3
    sentence_short: int = 1
    row: int = 3
    window_share: float = 0.7
    min_words: int = 6


def words(text: str) -> list[str]:
    return _WORD.findall(text)


def normalized(text: str) -> str:
    return " ".join(w.lower() for w in words(text))


def block_kind(block: object) -> str:
    return str(getattr(block.type, "value", block.type)).lower()


def block_text(block: object) -> str:
    """The text a block is embedded from: a text block's data, a row's natural-language text."""
    data = block.data
    if block_kind(block) == "table_row":
        return anchor_text_only((data or {}).get("row_natural_language_text") or "") if isinstance(data, dict) else ""
    return anchor_text_only(data) if isinstance(data, str) else ""


def word_window(text: str, share: float, min_words: int, rng: random.Random) -> str | None:
    """A contiguous run of about ``share`` of ``text``'s words (at least ``min_words``), or None when
    ``text`` has too few words for the run to be shorter than the text."""
    ws = words(text)
    size = max(min_words, round(len(ws) * share))
    if size >= len(ws):
        return None
    start = rng.randint(0, len(ws) - size)
    return " ".join(ws[start:start + size])


def row_cells(row_text: str) -> list[tuple[str, str]]:
    """``(column, value)`` pairs of a key-value row, or [] when the row is prose."""
    parts = _CELL_SPLIT.split(row_text)
    cells = [tuple(p.split(": ", 1)) for p in parts if ": " in p]
    return [(k.strip(), v.strip()) for k, v in cells] if len(cells) == len(parts) and len(cells) >= 2 else []


class Corpus:
    """Every block's normalized text, to tell whether a query names exactly one block."""

    def __init__(self, texts: Iterable[str], stored_points: Iterable[str] = ()) -> None:
        self._joined = " \n " + " \n ".join(normalized(t) for t in texts) + " \n "
        self._points = {normalized(t) for t in stored_points}

    def occurrences(self, query: str) -> int:
        return self._joined.count(f" {normalized(query)} ")

    def is_point(self, query: str) -> bool:
        return normalized(query) in self._points

    def unique(self, query: str) -> bool:
        return bool(normalized(query)) and self.occurrences(query) == 1 and not self.is_point(query)


def _sentence_queries(record: SampleRecord, corpus: Corpus, limits: QueryLimits, min_block_words: int,
                      rng: random.Random) -> list[Query]:
    long_q: list[Query] = []
    short_q: list[Query] = []
    text_blocks = [b for b in record.blocks.blocks if block_kind(b) in TEXT_TYPES and block_text(b).strip()]
    rng.shuffle(text_blocks)
    for block in text_blocks:
        text = block_text(block)
        is_long = len(text.split()) > min_block_words
        bucket, cap = (long_q, limits.sentence_long) if is_long else (short_q, limits.sentence_short)
        if len(bucket) >= cap:
            continue
        sentences = [s for s in split_into_sentences(text) if len(words(s)) > limits.min_words]
        rng.shuffle(sentences)
        for sentence in sentences:
            window = word_window(sentence, limits.window_share, limits.min_words, rng)
            if window and corpus.unique(window):
                bucket.append(Query("sentence_long" if is_long else "sentence_short", window,
                                    record.virtual_record_id, block.id))
                break
        if len(long_q) >= limits.sentence_long and len(short_q) >= limits.sentence_short:
            break
    return long_q + short_q


def _row_queries(record: SampleRecord, corpus: Corpus, limits: QueryLimits, rng: random.Random) -> list[Query]:
    rows = [b for b in record.blocks.blocks if block_kind(b) == "table_row" and block_text(b).strip()]
    rng.shuffle(rows)
    out: list[Query] = []
    for row in rows:
        if len(out) >= limits.row:
            break
        text = block_text(row)
        cells = row_cells(text)
        if cells:
            rng.shuffle(cells)
            for column, value in cells:
                distinctive = (len(value) >= _MIN_CELL_CHARS and any(c.isalpha() for c in value)) or len(value) >= 6
                if distinctive and corpus.occurrences(value) == 1:
                    out.append(Query("row_cell", f"{column} {value}", record.virtual_record_id, row.id))
                    break
            continue
        window = word_window(text, limits.window_share, limits.min_words, rng)
        if window and corpus.unique(window):
            out.append(Query("row_phrase", window, record.virtual_record_id, row.id))
    return out


def build_queries(records: list[SampleRecord], stored_points: Iterable[str], limits: QueryLimits,
                  min_block_words: int, seed: int) -> list[Query]:
    """The sentence and row queries of ``records``. ``stored_points`` is every point text under policy A."""
    corpus = Corpus((block_text(b) for r in records for b in r.blocks.blocks), stored_points)
    rng = random.Random(seed)
    out: list[Query] = []
    for record in records:
        out.extend(_sentence_queries(record, corpus, limits, min_block_words, rng))
        out.extend(_row_queries(record, corpus, limits, rng))
    return out


def question_candidates(records: list[SampleRecord], per_record: int, min_block_words: int,
                        seed: int) -> list[tuple[str, str, str]]:
    """``(virtual record id, block id, text)`` of the blocks to write questions for, the longest first
    (those are where A and C differ)."""
    rng = random.Random(seed)
    out = []
    for record in records:
        blocks = [b for b in record.blocks.blocks if block_kind(b) in TEXT_TYPES
                  and len(block_text(b).split()) >= min(min_block_words, 30)]
        blocks.sort(key=lambda b: (-len(block_text(b).split()), rng.random()))
        out.extend((record.virtual_record_id, b.id, block_text(b)) for b in blocks[:per_record])
    return out


def question_is_held_out(question: str, passage: str, max_copied_words: int = 5) -> bool:
    """False when the question copies a run of more than ``max_copied_words`` words of its passage."""
    q, p = words(question.lower()), f" {normalized(passage)} "
    return not any(f" {' '.join(q[i:i + max_copied_words + 1])} " in p
                   for i in range(max(0, len(q) - max_copied_words)))
