"""The citation verifier (memory-v2 design 3.14; MEM-V2-CIT-3): does the source still say what a citation quotes?

Cheapest step first, stopping at the first decisive one, and no model call:

1. exists: the record is in the org and not deleted, or the citation is `source_gone`;
2. ready: indexing still pending is `unreachable` (a connector's update lands before its blocks do, and checking then
   would compare the new token with the old blocks); a terminal status that indexed nothing is `unverifiable`; an
   EMPTY record has no text now, so a quote is `changed` and nothing stored is read;
3. revision: only for a connector that declares its token `content` or `superset`, only on a real token on both
   sides, and only if the cited block still resolves (a parser upgrade changes block ids at the same token);
4. block hash: the cited block's hash is the one cited;
5. quote: the quote is re-located in the record's concatenated normalised text, prefix and suffix choosing among
   matches. Found in the cited block is `verified`, elsewhere `moved`; a short sub-block quote that only matches
   without its context is not accepted (`unverifiable`);
6. otherwise `changed`: the quote is gone. A new revision, a re-index or whitespace alone is never a change.

The record's stored blocks are read once per call, for steps 3 to 5. Its reconciliation metadata is not read: the indexer
now saves it before COMPLETED, stamped with its run (`reconciliation.service.INDEX_RUN`), but no test yet shows that a
stamped index gives the blocks' answer over the whole indexer path, and a stale one verified a sentence the source no
longer had. A read that fails is `unreachable` and nothing else: the row's store keeps the last real result. Each record
is read at most once per call, whatever the number of citations of it, and records are read a few at a time.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol, TypeVar

from app.config.constants.arangodb import ProgressStatus
from app.connectors.core.registry.revision import Revision, revision_of
from app.utils import error_class
from app.utils.text_fragments.normalize import TextNormalizer

logger = logging.getLogger(__name__)

# The row's statuses, steps and policy modes are Node's (`libs/repositories/citation-verification/types.ts`).
VERIFIED, MOVED, CHANGED, SOURCE_GONE, UNREACHABLE, UNVERIFIABLE = (
    "verified", "moved", "changed", "source_gone", "unreachable", "unverifiable",
)
STATUSES = frozenset({VERIFIED, MOVED, CHANGED, SOURCE_GONE, UNREACHABLE, UNVERIFIABLE})
STEPS = ("ready", "exists", "revision", "block_hash", "quote")
POLICY_BY_KIND = {"indexed": "on_event", "attachment": "immutable"}
# Kinds this verifier reads from the graph and the stored blocks. A chat is the serve gate's (authority); a live or web
# source is re-read through the platform web path; a generated one has no source to compare.
CHECKED_KINDS = frozenset(POLICY_BY_KIND)

_S = ProgressStatus
# What each indexing status lets the verifier do. Every member is classified (`test_every_indexing_status_is_classified`).
PENDING = frozenset({_S.NOT_STARTED.value, _S.PAUSED.value, _S.QUEUED.value, _S.IN_PROGRESS.value})
READY = frozenset({_S.COMPLETED.value})
EMPTY = frozenset({_S.EMPTY.value})
# Nothing will index these until the source changes again: the citation cannot be checked, not "try again later".
TERMINAL = frozenset({
    _S.FAILED.value, _S.FILE_TYPE_NOT_SUPPORTED.value, _S.AUTO_INDEX_OFF.value, _S.ENABLE_MULTIMODAL_MODELS.value,
    _S.SKIPPED.value, _S.PASSWORD_PROTECTED.value,
})
# Below this many code points a part of a block that matches without its prefix or suffix could be anyone's words.
MIN_CONTEXT_FREE_QUOTE = 40
READ_CONCURRENCY = 4
_TOKEN_MAX = 1024
_QUOTED_BLOCK_TYPES = frozenset({"text", "code"})
_normalizer = TextNormalizer()
_T = TypeVar("_T")


@dataclass(frozen=True)
class RecordState:
    """What the graph says of a record now. `placeholders` are ids a stand-in token would copy."""

    indexing_status: str | None
    deleted: bool
    revision: str | None
    connector: str | None
    placeholders: frozenset[str] = frozenset()


@dataclass(frozen=True)
class SourceBlock:
    id: str
    type: str
    hash: str | None
    text: str | None
    # The block's position in the record (`index`, 0-based), as an answer citation's `blockNum` counts it from 1.
    index: int | None = None


class ContentUnavailable(Exception):
    """The record's stored content cannot be read as blocks: unread, never empty."""


class ContentMoved(ContentUnavailable):
    """The stored blocks read are not, or no longer, the content the record's state described."""


class RecordSource(Protocol):
    async def state(self, record_id: str) -> RecordState | None:
        """The record in the bound org; None when it is not there. Raises when the read fails."""
        ...

    async def blocks(self, record_id: str) -> list[SourceBlock]:
        """The record's indexed blocks, of the content `state` described. Raises when they cannot be read or are
        another revision's (`ContentMoved`), never answers empty for a failed read."""
        ...


# Node's `VerificationBasis` of a citation with no row: what a check started from when its caller read none.
NO_ROW: Mapping[str, Any] = {"version": 0, "status": "unverified", "verifiedRevision": None, "lastVerifiedAt": None}


@dataclass(frozen=True)
class Verification:
    citation_id: str
    status: str
    verified_revision: str | None
    checks: tuple[tuple[str, bool], ...]
    policy_mode: str
    # The row the caller read before the check (the citation's `verificationBasis`), handed back unchanged: Node writes
    # the result only on that row, so a newer check's result that landed meanwhile is never replaced.
    basis: Mapping[str, Any] = field(default_factory=lambda: NO_ROW)

    def as_result(self) -> dict[str, Any]:
        """The `CheckedCitationResult` the row's recorder takes."""
        return {
            "citationId": self.citation_id,
            "status": self.status,
            "verifiedRevision": self.verified_revision,
            "checks": [{"step": step, "passed": passed} for step, passed in self.checks],
            "policy": {"mode": self.policy_mode, "maxAgeMs": None},
            "basis": dict(self.basis),
        }


def _kind(citation: Mapping[str, Any]) -> str | None:
    kind = citation.get("sourceKind")
    return kind.strip().lower() if isinstance(kind, str) else None


def names_graph_record(citation: Mapping[str, Any]) -> bool:
    """Node's `namesGraphRecord` (`record-redaction.ts`), over the shared vectors
    (`contracts/harness/vectors/citation-graph-record.json`): a web page, a public repository file, a live item and a
    chat name no graph record."""
    record_id = citation.get("recordId")
    if not isinstance(record_id, str) or not record_id:
        return False
    citation_type = citation.get("citationType")
    if isinstance(citation_type, str) and citation_type.startswith("web"):
        return False
    if citation.get("origin") in ("WEB_SEARCH", "REPOSITORY"):
        return False
    if _kind(citation) in ("web", "live", "chat"):
        return False
    return not record_id.startswith("live:")


def source_kind(citation: Mapping[str, Any]) -> str | None:
    """The kind of source a citation names; `indexed` when it names a graph record and says nothing more."""
    record_id = citation.get("recordId")
    if _kind(citation) == "chat" or (isinstance(record_id, str) and record_id.startswith("chat:")):
        return "chat"
    if not names_graph_record(citation):
        return _kind(citation) if _kind(citation) in ("web", "live") else None
    return _kind(citation) or "indexed"


def real_token(token: object, placeholders: frozenset[str]) -> str | None:
    """`token` when it is a revision at all: a bounded non-blank string that is not one of the record's own ids."""
    if not isinstance(token, str) or not token.strip() or len(token) > _TOKEN_MAX or token in placeholders:
        return None
    return token


@dataclass(frozen=True)
class _Text:
    """A record's quotable text: its text and code blocks normalised and joined by one space, and where each sits."""

    text: str
    spans: tuple[tuple[int, int, str], ...]

    @classmethod
    def of(cls, blocks: list[SourceBlock]) -> _Text:
        parts: list[str] = []
        spans: list[tuple[int, int, str]] = []
        offset = 0
        for block in blocks:
            text = _normalizer.normalize(block.text) if block.type in _QUOTED_BLOCK_TYPES and block.text else ""
            if text:
                spans.append((offset, offset + len(text), block.id))
                parts.append(text)
                offset += len(text) + 1
        return cls(" ".join(parts), tuple(spans))


@dataclass
class _Located:
    block_id: str
    inside_block: bool


def _locate(quote: Mapping[str, Any], record: _Text, cited_block: object = None) -> _Located | None | bool:
    """The match the quote's context picks, the one inside the cited block first; None when the quote is not in the text;
    False when it is, but too short to be told from the same words elsewhere without the context it was cut with."""
    exact = _normalizer.normalize(quote.get("exact") or "")
    prefix = _normalizer.normalize(quote.get("prefix") or "")
    suffix = _normalizer.normalize(quote.get("suffix") or "")
    if not exact:
        return False
    text = record.text
    matches = []
    at = text.find(exact)
    while at >= 0:
        matches.append(at)
        at = text.find(exact, at + 1)
    if not matches:
        return None

    def span_of(at: int) -> tuple[int, int, str] | None:
        return next((s for s in record.spans if s[0] <= at < s[1]), None)

    def in_context(at: int) -> bool:
        span = span_of(at)
        # A whole block quoted (the answer path quotes whole blocks, with no prefix or suffix): its bounds are its context.
        if span is not None and span[0] == at and span[1] == at + len(exact):
            return True
        if not (prefix or suffix):
            return False
        before, after = text[:at].rstrip(), text[at + len(exact):].lstrip()
        return (not prefix or before.endswith(prefix)) and (not suffix or after.startswith(suffix))

    def in_cited_block(at: int) -> bool:
        span = span_of(at)
        return span is not None and span[2] == cited_block and at + len(exact) <= span[1]

    def first_of(candidates: list[int]) -> int | None:
        # Matches the context cannot tell apart are equally the quote: the one where the citation says it is wins.
        return next((m for m in candidates if in_cited_block(m)), candidates[0] if candidates else None)

    chosen = first_of([m for m in matches if in_context(m)])
    if chosen is None:
        if len(exact) < MIN_CONTEXT_FREE_QUOTE:
            return False
        chosen = first_of(matches)
    span = span_of(chosen)
    if span is None:
        return None
    return _Located(block_id=span[2], inside_block=chosen + len(exact) <= span[1])


@dataclass
class _Reads:
    """Each record's state, block index, blocks and text, read once per call; a failed read is kept as its exception."""

    source: RecordSource
    states: dict[str, RecordState | None | BaseException] = field(default_factory=dict)
    blocks: dict[str, list[SourceBlock] | BaseException] = field(default_factory=dict)
    texts: dict[str, _Text] = field(default_factory=dict)

    async def _once(
        self, memo: dict[str, _T | BaseException], record_id: str, read: Callable[[str], Awaitable[_T]], event: str,
    ) -> _T:
        if record_id not in memo:
            try:
                memo[record_id] = await read(record_id)
            except ContentUnavailable as exc:
                # Expected of a stored copy gone, of another shape or being re-indexed: no stack, no alarm.
                error_class.log_failure(
                    logger, event, exc, level=logging.WARNING, include_error_text=False,
                    error_class="conflict" if isinstance(exc, ContentMoved) else "unavailable",
                    record_id=record_id,
                )
                memo[record_id] = exc
            except Exception as exc:  # any failed read is "could not check", never an answer
                error_class.log_failure(logger, event, exc, include_error_text=False, record_id=record_id)
                memo[record_id] = exc
        value = memo[record_id]
        if isinstance(value, BaseException):
            raise _Unreadable from value
        return value

    async def state(self, record_id: str) -> RecordState | None:
        return await self._once(self.states, record_id, self.source.state, "citation_verify.state_read_failed")

    async def blocks_of(self, record_id: str) -> list[SourceBlock]:
        return await self._once(self.blocks, record_id, self.source.blocks, "citation_verify.blocks_read_failed")

    def forget(self, record_id: str) -> None:
        """Drops a record's content once its citations are checked: a call holds at most a few records' blocks."""
        self.blocks.pop(record_id, None)
        self.texts.pop(record_id, None)

    async def text_of(self, record_id: str) -> _Text:
        if record_id not in self.texts:
            self.texts[record_id] = _Text.of(await self.blocks_of(record_id))
        return self.texts[record_id]


class _Unreadable(Exception):
    pass


def _quote_of(citation: Mapping[str, Any]) -> Mapping[str, Any] | None:
    quote = citation.get("quote")
    if not isinstance(quote, Mapping) or not isinstance(quote.get("exact"), str) or not quote["exact"].strip():
        return None
    return quote


async def _verify(citation: Mapping[str, Any], reads: _Reads, revision: Callable[[str | None], Revision]) -> Verification | None:
    kind = source_kind(citation)
    if kind not in CHECKED_KINDS:
        return None
    citation_id = str(citation.get("citationId") or "")
    record_id: str = citation["recordId"]
    mode = POLICY_BY_KIND[kind]
    checks: list[tuple[str, bool]] = []
    basis = citation.get("verificationBasis") or NO_ROW

    def result(status: str, rev: str | None = None) -> Verification:
        return Verification(citation_id, status, rev, tuple(checks), mode, basis)

    try:
        state = await reads.state(record_id)
        if state is None or state.deleted:
            checks.append(("exists", False))
            return result(SOURCE_GONE)
        checks.append(("exists", True))
        status = state.indexing_status
        token = real_token(state.revision, state.placeholders)
        quote = _quote_of(citation)
        if status in EMPTY:
            checks.append(("ready", True))
            if quote is None:
                return result(UNVERIFIABLE, token)
            checks.append(("quote", False))
            return result(CHANGED, token)
        if status in TERMINAL:
            checks.append(("ready", False))
            return result(UNVERIFIABLE)
        if status not in READY:
            checks.append(("ready", False))
            return result(UNREACHABLE)
        checks.append(("ready", True))

        cited_block = citation.get("blockId")
        if (
            revision(state.connector) is not Revision.NONE
            and token is not None
            and real_token(citation.get("externalRevisionId"), state.placeholders) == token
            and isinstance(cited_block, str)
            and any(b.id == cited_block for b in await reads.blocks_of(record_id))
        ):
            checks.append(("revision", True))
            return result(VERIFIED, token)
        checks.append(("revision", False))

        cited_hash = citation.get("blockHash")
        if isinstance(cited_block, str) and isinstance(cited_hash, str):
            block = next((b for b in await reads.blocks_of(record_id) if b.id == cited_block), None)
            if block is not None and block.hash == cited_hash:
                checks.append(("block_hash", True))
                return result(VERIFIED, token)
        checks.append(("block_hash", False))

        if quote is None:
            return result(UNVERIFIABLE, token)
        located = _locate(quote, await reads.text_of(record_id), cited_block)
        if located is False:
            checks.append(("quote", False))
            return result(UNVERIFIABLE, token)
        if located is None:
            checks.append(("quote", False))
            return result(CHANGED, token)
        checks.append(("quote", True))
        return result(VERIFIED if located.inside_block and located.block_id == cited_block else MOVED, token)
    except _Unreadable:
        return result(UNREACHABLE)


_REFERENCES = ("citationType", "origin", "sourceKind", "externalRevisionId", "blockId", "blockHash")
_QUOTE_PARTS = ("exact", "prefix", "suffix")


def malformed(citation: object) -> str | None:
    """Why a citation cannot be read as one at all (a reason token), or None. Values a writer could not have stored."""
    if not isinstance(citation, Mapping):
        return "not_an_object"
    if not isinstance(citation.get("citationId"), str) or not citation["citationId"]:
        return "citation_id"
    if citation.get("recordId") is not None and not isinstance(citation.get("recordId"), str):
        return "record_id"
    if any(citation.get(key) is not None and not isinstance(citation.get(key), str) for key in _REFERENCES):
        return "reference"
    basis = citation.get("verificationBasis")
    if basis is not None and (
        not isinstance(basis, Mapping) or type(basis.get("version")) is not int or basis["version"] < 0
    ):
        return "basis"
    quote = citation.get("quote")
    if quote is not None and (
        not isinstance(quote, Mapping)
        or any(quote.get(part) is not None and not isinstance(quote.get(part), str) for part in _QUOTE_PARTS)
    ):
        return "quote"
    return None


async def verify_citations(
    citations: Iterable[object],
    source: RecordSource,
    revision: Callable[[str | None], Revision] = revision_of,
) -> list[Verification]:
    """One result per citation this verifier checks (indexed and attachment kinds), in the given order. The citations
    of one record are checked in turn; up to `READ_CONCURRENCY` records at once.

    A citation of a shape no writer stores is `unverifiable` on its own (no read), and one whose check fails for a
    reason of ours gets no result: either way the others' results stand.
    """
    reads = _Reads(source)
    items = list(citations)
    results: list[Verification | None] = [None] * len(items)
    by_record: dict[str, list[tuple[int, Mapping[str, Any]]]] = {}
    for i, citation in enumerate(items):
        reason = malformed(citation)
        if reason is None and isinstance(citation, Mapping):
            by_record.setdefault(citation.get("recordId") or "", []).append((i, citation))
            continue
        citation_id = citation.get("citationId") if isinstance(citation, Mapping) else None
        if not isinstance(citation_id, str) or not citation_id:
            logger.warning("citation_verify.citation_malformed", extra={"reason": reason})
            continue
        logger.warning("citation_verify.citation_malformed", extra={"reason": reason, "citation_id": citation_id})
        basis = (reason != "basis" and citation.get("verificationBasis")) or NO_ROW
        results[i] = Verification(citation_id, UNVERIFIABLE, None, (), "on_event", basis)
    gate = asyncio.Semaphore(READ_CONCURRENCY)

    async def check(record_id: str, cited: list[tuple[int, Mapping[str, Any]]]) -> None:
        async with gate:
            for i, citation in cited:
                try:
                    results[i] = await _verify(citation, reads, revision)
                except Exception as exc:  # a fault of ours in one check must not cost the other citations theirs
                    error_class.log_failure(
                        logger, "citation_verify.check_failed", exc, include_error_text=False,
                        citation_id=citation["citationId"], record_id=record_id,
                    )
            reads.forget(record_id)

    await asyncio.gather(*(check(record_id, cited) for record_id, cited in by_record.items()))
    return [r for r in results if r is not None]


__all__ = [
    "CHECKED_KINDS",
    "EMPTY",
    "MIN_CONTEXT_FREE_QUOTE",
    "NO_ROW",
    "PENDING",
    "READY",
    "STATUSES",
    "STEPS",
    "TERMINAL",
    "ContentMoved",
    "ContentUnavailable",
    "RecordSource",
    "RecordState",
    "SourceBlock",
    "Verification",
    "names_graph_record",
    "real_token",
    "source_kind",
    "malformed",
    "verify_citations",
]
