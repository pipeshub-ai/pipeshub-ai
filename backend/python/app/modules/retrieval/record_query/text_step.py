"""The text step of a record query: the words of a question no field covers, applied to the records the filter matched.

The filter decides which records match, and so the total, the groups and every aggregate; this step never changes them. It only
ranks the matches by relevance to ``text.about`` and tests each of ``text.phrases`` on the matches' own indexed text.

* **Inside the matches.** When the matches' points fit the store's exact scan (``IVectorDBService.exact_search_max_points``), one
  hybrid search narrowed to their virtual records ranks them, its dense leg exact: the order depends only on the matches and the
  question. ``ranked_within`` is ``filter``.
* **Among the top passages.** With more points than that (or a count that stopped, or a store with more points than it scans
  exactly), one search over the user's whole scope keeps its passages that belong to a match (``top_passages``): a ranking among
  the passages most relevant to the question, not over every match. None kept is ``narrow_to_rank``. A store too busy to count or
  scan says nothing about the size, so the ranking does not run (``did_not_run``, reason ``busy``) and nobody is told to narrow.
* **Phrases.** Each phrase is looked up by its most specific word in the lexical index, always narrowed to the matches (in parts of
  at most the cap), and verified on each returned chunk on word boundaries (case and runs of whitespace aside). A lookup that comes
  back full is split in halves, the records already verified left out, until no part is full or ``MAX_PHRASE_LOOKUPS`` are spent;
  only then is the count complete, else it is "at least". A record counts when any of its chunks holds the phrase, every copy of a
  shared text counted. Whether a lookup was full is decided before the access check, so it is read only from narrowed lookups:
  with no filter the count is always "at least".
* **Words only when meaning is late.** The question's dense embed gets ``TEXT_EMBED_WAIT_SECONDS``; past it the same search runs
  its sparse leg alone (same filter, same access check) and the ranking is ``words_only``, labelled so and never read as one by
  meaning. A store with no sparse leg leaves the ranking undone (``did_not_run``, reason ``timeout``).
* **Nothing here fails the call.** A search that answered partially, failed or ran past ``TEXT_DEADLINE_SECONDS`` leaves the
  ranking undone (``did_not_run``) and the exact total stands.

Logs carry counts and enums only: the question and the phrases are content.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import unicodedata
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol

from app.core.org_context import spawn_in_request
from app.modules.retrieval.lexical_search import LexicalSearchUnavailableError
from app.modules.retrieval.record_query.model import PhraseCount
from app.modules.retrieval.record_query.policy import TextStep
from app.utils.exact_text_index import STOP_WORDS, _word_specificity

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from app.modules.retrieval.lexical_search import LexicalSearchResult
    from app.modules.retrieval.record_query.model import TextPart

logger = logging.getLogger(__name__)

TEXT_DEADLINE_SECONDS = 4.0
# How long the question's dense embed may take inside the deadline. Past it the search runs its sparse leg alone (``WORDS_ONLY``),
# leaving the rest of the deadline for the access check and the search; a store with no sparse leg leaves the ranking undone.
TEXT_EMBED_WAIT_SECONDS = 2.0
# Kept of the deadline for the search itself: counting the matches and reading the scope come before the embed, so its wait also ends
# this long before the deadline, and a ranking by words is not lost to time spent waiting for one by meaning.
TEXT_SEARCH_RESERVE_SECONDS = 1.0
# Lookups one phrase may take inside the matches. A phrase whose rarest word is in a few percent of the matches' chunks completes
# in a handful; one made of common words does not complete at any bound worth paying for, and is reported as "at least".
MAX_PHRASE_LOOKUPS = 32
# Passages of the user's scope searched when the matches are too many to rank inside: the most one search leg fuses.
TOP_PASSAGES_DEPTH = 300
_WORD = re.compile(r"\w+")


class RankedWithin(StrEnum):
    FILTER = "filter"
    TOP_PASSAGES = "top_passages"
    SCOPE = "scope"


@dataclass(frozen=True)
class Match:
    """One matching record as the step reads it: its id, the virtual record its text is indexed under, and whether its indexing
    completed (a record pending, failed or with no text to index has none to search, or not all of it)."""

    record_id: str
    virtual_record_id: str | None
    indexed: bool


@dataclass(frozen=True)
class Hits:
    """One relevance search: ``(record id, virtual record id)`` best first, and ``state``: ``ok``, ``degraded`` (the store answered
    from part of its search), ``refused`` (more points than the store scans exactly), ``busy`` (the store could not count or scan
    exactly in its budget), ``timeout`` (the question's dense vector did not come in time and the store has no sparse leg to rank
    by) or ``failed``. ``words_only``: the dense vector did not come in time and the search ranked by its sparse leg alone."""

    pairs: list[tuple[str, str]]
    state: str = "ok"
    words_only: bool = False


class ScopeLookupRefused(Exception):
    """A lookup over the user's whole scope that cannot be held to the turn's people or dates (the keyword index takes
    neither): the phrase is not counted rather than counted over records outside them."""


class TextSearcher(Protocol):
    """The searches the step makes, all within the user's scope and permissions. ``lexical`` with no virtual records
    raises ``ScopeLookupRefused`` when the turn's people or dates cannot hold it. ``hybrid`` gives the question's dense embed
    ``TEXT_EMBED_WAIT_SECONDS``, and never past ``dense_by`` (``time.monotonic``)."""

    def exact_cap(self) -> int: ...

    async def count_points(self, virtual_record_ids: list[str]) -> int: ...

    async def hybrid(
        self, query: str, virtual_record_ids: list[str] | None, *, exact: bool, limit: int, dense_by: float | None = None,
    ) -> Hits: ...

    async def lexical(self, word: str, virtual_record_ids: list[str] | None) -> LexicalSearchResult: ...


@dataclass
class TextOutcome:
    step: TextStep = TextStep.RAN
    ranked: list[str] = field(default_factory=list)
    ranked_within: RankedWithin | None = None
    contains: list[PhraseCount] = field(default_factory=list)
    no_searchable_text: int = 0
    reason: str | None = None


@dataclass
class _Phrase:
    """One phrase's lookups so far: what verified, how many lookups, and why it is not complete (None while it may still be)."""

    text: str
    found: set[str] = field(default_factory=set)
    lookups: int = 0
    reason: str | None = None


def _pattern(phrase: str) -> re.Pattern[str]:
    words = phrase.split()
    body = r"\s+".join(re.escape(w) for w in words)
    # Whole words at the phrase's ends: "ERR_502" must not count inside "xERR_502".
    start = r"(?<!\w)" if _WORD.match(words[0][0]) else ""
    end = r"(?!\w)" if _WORD.match(words[-1][-1]) else ""
    return re.compile(start + body + end, re.IGNORECASE)


def _lookup_word(phrase: str) -> str | None:
    """The phrase's most specific word the index keeps; None for a phrase of stop words only."""
    words = [w for w in _WORD.findall(phrase) if w.casefold() not in STOP_WORDS]
    return max(words, key=_word_specificity) if words else None


def _verified(result: LexicalSearchResult, pattern: re.Pattern[str]) -> set[str]:
    return {hit.virtual_record_id for hit in result.hits[0] if pattern.search(unicodedata.normalize("NFC", hit.text))}


def _incomplete(result: LexicalSearchResult) -> str | None:
    if result.empty_query and result.empty_query[0]:
        return "too_common"
    if result.degraded or result.failed_collections:
        return "lookup_incomplete"
    return None


async def _phrase_inside(state: _Phrase, word: str, vrids: list[str], searcher: TextSearcher, part_size: int) -> None:
    """Look the word up in parts of at most ``part_size`` records (no lookup carries a longer list than the store narrows by), then
    halve full lookups, leaving out what verified, until none is full or the lookups are spent. The parts of one level are looked
    up together."""
    pattern = _pattern(state.text)
    size = max(part_size, 1)
    pending = [vrids[i:i + size] for i in range(0, len(vrids), size)]
    while pending:
        allowed = MAX_PHRASE_LOOKUPS - state.lookups
        if allowed <= 0:
            state.reason = state.reason or "lookups_spent"
            return
        batch, pending = pending[:allowed], pending[allowed:]
        state.lookups += len(batch)
        # Every part settles before a failure is raised: gather does not cancel the others when one raises, so they would
        # run on after the phrase gave up, past its deadline and its cleanup.
        results = await asyncio.gather(*(searcher.lexical(word, part) for part in batch), return_exceptions=True)
        if (failure := next((r for r in results if isinstance(r, BaseException)), None)) is not None:
            raise failure
        for part, result in zip(batch, results):
            if (why := _incomplete(result)) is not None:
                state.reason = state.reason or why
                continue
            state.found |= _verified(result, pattern)
            left = [v for v in part if v not in state.found] if result.capped[0] else []
            if not left:
                continue
            if len(part) == 1:
                # One record holds more chunks with the word than a lookup returns, and none of those returned holds the phrase.
                state.reason = state.reason or "lookup_full"
                continue
            mid = (len(left) + 1) // 2
            pending += [left[:mid], left[mid:]] if len(left) > 1 else [left]


async def _phrase_in_scope(state: _Phrase, word: str, searcher: TextSearcher) -> None:
    """One lookup over the user's whole scope. Never complete: whether it was full counts chunks of records the user cannot read."""
    state.lookups += 1
    result = await searcher.lexical(word, None)
    if (why := _incomplete(result)) is not None:
        state.reason = why
        return
    state.found |= _verified(result, _pattern(state.text))
    state.reason = "no_filter"


async def _phrase(state: _Phrase, vrids: list[str] | None, searcher: TextSearcher, *, part_size: int) -> None:
    word = _lookup_word(state.text)
    if word is None:
        state.reason = "too_common"
        return
    try:
        if vrids is None:
            await _phrase_in_scope(state, word, searcher)
        elif vrids:
            await _phrase_inside(state, word, vrids, searcher, part_size)
    except LexicalSearchUnavailableError:
        state.reason = "no_lexical_index"
    except ScopeLookupRefused:
        state.reason = "turn_filters"
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # a failed lookup leaves the count "at least"; the call still answers
        logger.info("record_query.text_step.lookup_failed", extra={"error_class": type(exc).__name__})
        state.reason = "lookup_failed"


def _ranked(hits: Hits, first_copy: dict[str, str] | None, limit: int) -> list[str]:
    """Record ids in relevance order, one per virtual record; with ``first_copy``, only matches, each text on the copy the filter
    listed first."""
    out: list[str] = []
    seen: set[str] = set()
    for record_id, vrid in hits.pairs:
        key = vrid or record_id
        if key in seen:
            continue
        seen.add(key)
        if first_copy is None:
            out.append(record_id)
        elif vrid in first_copy:
            out.append(first_copy[vrid])
        if len(out) >= limit:
            break
    return out


def _ranking(hits: Hits, ranked: list[str], within: RankedWithin) -> TextOutcome:
    """A ranking that ran, labelled by the legs that made it: a ranking by words alone is never one by meaning."""
    return TextOutcome(TextStep.WORDS_ONLY if hits.words_only else TextStep.RAN, ranked=ranked, ranked_within=within)


async def _rank(
    about: str, vrids: list[str] | None, first_copy: dict[str, str] | None, searcher: TextSearcher, *, inside: bool, limit: int,
    dense_by: float,
) -> TextOutcome:
    if vrids is None:
        hits = await searcher.hybrid(about, None, exact=False, limit=limit, dense_by=dense_by)
        if hits.state != "ok":
            return TextOutcome(TextStep.DID_NOT_RUN, reason=hits.state)
        return _ranking(hits, _ranked(hits, None, limit), RankedWithin.SCOPE)
    if inside:
        if not vrids:
            return TextOutcome(ranked_within=RankedWithin.FILTER)
        waited_until = time.monotonic() + TEXT_EMBED_WAIT_SECONDS
        hits = await searcher.hybrid(about, vrids, exact=True, limit=limit, dense_by=dense_by)
        if hits.state == "ok":
            return _ranking(hits, _ranked(hits, first_copy, limit), RankedWithin.FILTER)
        if hits.state != "refused":
            return TextOutcome(TextStep.DID_NOT_RUN, reason=hits.state)
        dense_by = min(dense_by, waited_until)     # the same question: its embed is not waited for twice
    hits = await searcher.hybrid(about, None, exact=False, limit=TOP_PASSAGES_DEPTH, dense_by=dense_by)
    if hits.state != "ok":
        return TextOutcome(TextStep.DID_NOT_RUN, reason=hits.state)
    ranked = _ranked(hits, first_copy, limit)
    if not ranked:
        return TextOutcome(TextStep.NARROW_TO_RANK)
    return _ranking(hits, ranked, RankedWithin.TOP_PASSAGES)


async def _busy() -> TextOutcome:
    return TextOutcome(TextStep.DID_NOT_RUN, reason="busy")


async def _keep_scope_holders(
    phrases: list[_Phrase], keep: Callable[[set[str]], Awaitable[set[str]]], deadline_seconds: float,
) -> None:
    """Narrow each phrase's holders to those ``keep`` admits. Holders are only ever dropped, so a count stays a lower bound; when
    ``keep`` fails none is counted, rather than counting records the answer leaves out."""
    found = set().union(*(p.found for p in phrases))
    if not found:
        return
    try:
        kept = await asyncio.wait_for(keep(found), deadline_seconds)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # the phrase counts say "at least 0" and why; the call still answers
        logger.info("record_query.text_step.holders_failed", extra={"error_class": type(exc).__name__})
        kept = set()
        why = "timeout" if isinstance(exc, TimeoutError) else "lookup_failed"
        for state in phrases:
            if state.found:
                state.reason = why
    for state in phrases:
        state.found &= kept


async def run_text_step(
    text: TextPart, matches: Sequence[Match] | None, searcher: TextSearcher, *, approximate: bool = False, limit: int = 10,
    deadline_seconds: float = TEXT_DEADLINE_SECONDS, correlation_id: str = "",
    keep_holders: Callable[[set[str]], Awaitable[set[str]]] | None = None,
) -> TextOutcome:
    """Rank ``matches`` by ``text.about`` and count each phrase in them. ``matches`` None: no filter, so the ranking and the phrase
    lookups run over the user's scope and no number is a count of matches. ``approximate``: the filter's count stopped, so the
    matches are only part of them. ``keep_holders``, with no filter: of the virtual records holding a phrase, those a record the
    answer may count holds (one read for every phrase); the matches were already filtered, so it is not called with them."""
    started = time.monotonic()
    first_copy: dict[str, str] | None = None
    vrids: list[str] | None = None
    inside, busy, points, no_text = False, False, -1, 0
    if matches is not None:
        first_copy = {}
        for match in matches:
            if not (match.indexed and match.virtual_record_id):
                no_text += 1
            # Only a searchable match is searched (one being indexed again is, through its indexed copy): a stale
            # record's old points would count it in a text line the answer says it is not in.
            if match.indexed and match.virtual_record_id and match.virtual_record_id not in first_copy:
                first_copy[match.virtual_record_id] = match.record_id
        vrids = list(first_copy)
        cap = searcher.exact_cap()
        # A record with text has at least one point, so more records than the cap need no count to rule the exact scan out.
        # The count only picks the ranking path: phrases alone skip it, so it never spends their part of the deadline.
        if text.about and not approximate and len(vrids) <= cap:
            try:
                points = await asyncio.wait_for(searcher.count_points(vrids), deadline_seconds)
                inside = points <= cap
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # unknown size: neither the exact scan nor "too many" can be said
                logger.info("record_query.text_step.count_failed", extra={"error_class": type(exc).__name__})
                busy = True
    phrases = [_Phrase(p) for p in text.phrases]
    jobs: dict[asyncio.Task, str] = {}
    if text.about:
        rank = _busy() if busy else _rank(text.about, vrids, first_copy, searcher, inside=inside, limit=limit,
                                          dense_by=started + deadline_seconds - TEXT_SEARCH_RESERVE_SECONDS)
        jobs[spawn_in_request(rank, name="record-query-text-rank")] = "rank"
    part_size = searcher.exact_cap() if vrids else 0
    for state in phrases:
        jobs[spawn_in_request(_phrase(state, vrids, searcher, part_size=part_size), name="record-query-text-phrase")] = "phrase"
    remaining = max(deadline_seconds - (time.monotonic() - started), 0.0)
    late: set[asyncio.Task] = set(jobs)
    try:
        _done, late = await asyncio.wait(jobs, timeout=remaining) if jobs else (set(), set())
    finally:
        # Also when the caller cancels this step: the searches are not tied to its lifetime and would run on.
        for task in late:
            task.cancel()
        await asyncio.gather(*late, return_exceptions=True)
    outcome = TextOutcome(no_searchable_text=no_text)
    for task in jobs:
        if jobs[task] != "rank":
            continue
        if task in late:
            outcome = TextOutcome(TextStep.DID_NOT_RUN, reason="timeout", no_searchable_text=no_text)
        elif (exc := task.exception()) is not None:
            logger.info("record_query.text_step.rank_failed", extra={"error_class": type(exc).__name__})
            outcome = TextOutcome(TextStep.DID_NOT_RUN, reason="failed", no_searchable_text=no_text)
        else:
            outcome = task.result()
            outcome.no_searchable_text = no_text
    for state, task in zip(phrases, [t for t in jobs if jobs[t] == "phrase"]):
        if task in late:
            state.reason = state.reason or "timeout"
    if matches is None and keep_holders is not None:
        await _keep_scope_holders(phrases, keep_holders, deadline_seconds)
    for state in phrases:
        holders = state.found if first_copy is None else {v for v in state.found if v in first_copy}
        count = len(holders) if matches is None else sum(
            1 for m in matches if m.indexed and m.virtual_record_id in holders)
        complete = state.reason is None and not (approximate and matches is not None)
        outcome.contains.append(PhraseCount(phrase=state.text, count=count, complete=complete,
                                            reason=None if complete else state.reason or "partial_matches"))
    logger.info("record_query.text_step", extra={
        "correlation_id": correlation_id, "step": outcome.step.value, "reason": outcome.reason,
        "ranked_within": outcome.ranked_within.value if outcome.ranked_within else None,
        "matches": -1 if matches is None else len(matches), "virtual_records": -1 if vrids is None else len(vrids),
        "points": points, "ranked": len(outcome.ranked), "phrases": len(phrases),
        "lookups": sum(p.lookups for p in phrases), "complete_phrases": sum(1 for c in outcome.contains if c.complete),
        "ms": int((time.monotonic() - started) * 1000),
    })
    return outcome


__all__ = [
    "MAX_PHRASE_LOOKUPS", "TEXT_DEADLINE_SECONDS", "TEXT_EMBED_WAIT_SECONDS", "TEXT_SEARCH_RESERVE_SECONDS", "TOP_PASSAGES_DEPTH", "Hits", "Match", "RankedWithin",
    "ScopeLookupRefused", "TextOutcome",
    "TextSearcher", "TextStep", "run_text_step",
]
