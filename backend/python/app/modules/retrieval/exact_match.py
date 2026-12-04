"""Exact-match pin: a hit holding a token the query typed exactly is put first.

A query that carries an exact lookup token (a quoted string, an identifier, a UUID, a ticket or error code, a path)
names the passage it wants, but rank fusion weighs the dense leg as much as the lexical one, so the passage holding
the token can sit a few places down (an offline eval of 1,940 code, document and JSON queries: hit@1 rose on
identifier and ID lookups and no question class moved). Weighting BM25 up instead reorders every list and costs
questions. This moves one hit for a lookup query and leaves every other query's results untouched.

Runs on each query's fused, merged list in ``RetrievalService._run_searches``, so it is the same on every vector store
and every caller. The search API's ``_apply_result_limit`` (``api/routes/search.py``) later puts passages holding the
whole typed text first when it cuts to the limit: the pinned hit stays first among them when it holds that text, and
first after them when it does not.
"""

from __future__ import annotations

import math
import re
from dataclasses import replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from app.services.vector_db.models import SearchResult

# Only the first hits of a batch are looked at, whatever the caller over-fetched: the eval pinned from the top 20,
# and a holder found deeper is more often a passage that merely mentions the token.
PIN_DEPTH = 20
# A longer query is a pasted passage or a question, not a lookup; it is also never scanned by the regexes below.
MAX_QUERY_CHARS = 300
MAX_TOKENS = 5

# A PascalCase-only token (``OpenAI``, ``SharePoint``, ``OneDrive``) is as often a product or connector name as a class
# name: it pins only when it singles out a few of the window's hits.
PASCAL_MAX_HOLDERS = 3

_SPAN = r"{2,200}"  # a quoted span: 2 to 200 characters, never across a line
QUOTED = re.compile(
    rf'"([^"\n]{_SPAN})"|`([^`\n]{_SPAN})`|“([^”\n]{_SPAN})”|„([^“”\n]{_SPAN})[“”]'
    rf"|«([^»\n]{_SPAN})»|「([^」\n]{_SPAN})」|『([^』\n]{_SPAN})』"
)
_PASCAL = r"\b[A-Z][a-z0-9]+(?:[A-Z][a-z0-9]*)+\b"
_PATH_PART = r"[A-Za-z0-9_.-]"
IDENTIFIER = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"  # UUID
    # A path: a leading slash, two or more slashes, or a file name last; never "and/or", "A/B", "24/7".
    rf"|(?<![\w/.])(?:/(?:{_PATH_PART}*/)*{_PATH_PART}+|{_PATH_PART}+(?:/{_PATH_PART}+){{2,}}"
    rf"|{_PATH_PART}+/{_PATH_PART}*\.{_PATH_PART}+)"
    r"|\b_*[A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)+\b|\b_[a-z][a-z0-9]+\b"           # snake_case, SCREAMING_CASE, _private
    r"|\b[a-z][a-z0-9]*[A-Z][A-Za-z0-9]*\b"                                         # camelCase
    rf"|{_PASCAL}"                                                                   # PascalCase, 2+ humps
    r"|\b[A-Za-z_]\w+(?:\.[A-Za-z_]\w+)+\b"  # dotted name, every part 2+ characters: never "e.g", "a.m", "U.S"
    r"|\b[A-Z][A-Z0-9]{0,9}(?:-[A-Z][A-Z0-9]{0,9})*-\d[\w-]*\b|\b[A-Z]{1,5}\d{2,}\b"  # ticket or error code
)
_PASCAL_ONLY = re.compile(_PASCAL)
_SYMBOL = re.compile(r"[^\w\s?.,!'’]")
_ASCII_WORDISH = re.compile(r"[\w./-]+", re.ASCII)


def _tokens(query: str) -> list[tuple[str, bool]]:
    """``(token, pascal_only)`` for each exact token ``query`` carries; see ``lookup_tokens``."""
    if len(query) > MAX_QUERY_CHARS:
        return []
    found = [(next(g for g in m.groups() if g), False) for m in QUOTED.finditer(query)]
    found += [(t, _PASCAL_ONLY.fullmatch(t) is not None) for t in (m.group(0) for m in IDENTIFIER.finditer(query))]
    if not found and "\n" not in query and len(query.split()) <= 4 and _SYMBOL.search(query):
        found = [(query.strip(), False)]
    first: dict[str, bool] = {}
    for token, pascal_only in found:  # quoted spans come first, so a quoted "OpenAI" is never held back
        if token.strip():
            first.setdefault(token, pascal_only)
    unique = list(first.items())
    # Dropped only when it is a whole token of the longer one: "SCH-7" in "UI3-SCH-7" goes, "SUP-3" beside "SUP-34" stays.
    tokens = [t for t in unique if not any(t[0] != o[0] and _matcher(t[0])(o[0]) for o in unique)]
    return tokens if len(tokens) <= MAX_TOKENS else []


def lookup_tokens(query: str) -> list[str]:
    """The exact tokens ``query`` carries, in order, or ``[]`` when it is not a lookup.

    Quoted spans and identifiers; failing those, a one-line query of four words or fewer holding a symbol is one
    token. A token that is a whole token of a longer one (``SCH-7`` in ``UI3-SCH-7``) is dropped, and the query is
    not a lookup past ``MAX_TOKENS`` tokens or ``MAX_QUERY_CHARS`` characters.
    """
    return [token for token, _ in _tokens(query)]


def _matcher(token: str) -> Callable[[str], bool]:
    """ASCII identifiers match whole (``SUP-34`` is not in ``SUP-346``); quoted and CJK text by substring, as
    ``\\w`` matches CJK and would never see a boundary there."""
    if _ASCII_WORDISH.fullmatch(token):
        bounded = re.compile(rf"(?<!\w){re.escape(token)}(?!\w)")
        return lambda text: token in text and bounded.search(text) is not None
    return lambda text: token in text


def _holder_index(query: str, hits: Sequence[SearchResult]) -> int | None:
    """Index of the best hit in the first ``PIN_DEPTH`` holding a token of ``query``, or None."""
    texts = [hit.payload.get("page_content") if isinstance(hit.payload, dict) else None for hit in hits[:PIN_DEPTH]]
    texts = [text if isinstance(text, str) else "" for text in texts]
    best = None
    for token, pascal_only in _tokens(query):
        match = _matcher(token)
        holders = [index for index, text in enumerate(texts) if match(text)]
        if holders and not (pascal_only and len(holders) > PASCAL_MAX_HOLDERS):
            best = holders[0] if best is None else min(best, holders[0])
    return best


def _score(hit: SearchResult) -> float:
    return float(hit.score or 0.0)


def pin_exact_matches(queries: Sequence[str], batches: list[list[SearchResult]]) -> list[list[SearchResult]]:
    """``batches`` (one fused list per query, best first) with the typed query's best holder of its token first.

    Only ``queries[0]`` is read: every caller puts what the person typed first and the model's rewrites and expansions
    after it, and a token a model invented names nothing. The pinned hit is a copy scored just above the best score
    of every batch, so the score sorts callers run over the whole call (query variants, several collections) keep it
    first. With no holder in the first ``PIN_DEPTH`` hits, or no lookup token, ``batches`` comes back as it was.
    """
    if not queries or not batches:
        return batches
    index = _holder_index(queries[0], batches[0])
    if index is None:
        return batches
    score = math.nextafter(max(_score(hit) for batch in batches for hit in batch), math.inf)
    typed = batches[0]
    return [[replace(typed[index], score=score), *typed[:index], *typed[index + 1:]], *batches[1:]]
