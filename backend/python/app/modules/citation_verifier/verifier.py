"""The citation verifier (memory-v2 design 3.14; MEM-V2-CIT-3): does the source still say what a citation quotes?

Cheapest step first, stopping at the first decisive one, and no model call:

1. exists: the record is in the org and not deleted, or the citation is `source_gone`;
2. ready: the record's indexing is done, or `unreachable` (a connector's update lands before its blocks do, and
   checking then would compare the new token with the old blocks);
3. revision: only for a connector that declares its token `content` or `superset`, only on a real token on both
   sides, and only if the cited block still resolves (a parser upgrade changes block ids at the same token);
4. block hash: the cited block's hash is the one cited;
5. quote: the quote is re-located in the record's concatenated normalised text, prefix and suffix choosing among
   matches. Found in the cited block is `verified`, elsewhere `moved`; a short quote that only matches without its
   context is not accepted (`unverifiable`);
6. otherwise `changed`: the quote is gone. A new revision, a re-index or whitespace alone is never a change.

A read that fails is `unreachable` and nothing else: the row's store keeps the last real result. Each record is read
at most once per call, whatever the number of citations of it.
"""

from __future__ import annotations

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

# The statuses that mean the record's content was read to the end: EMPTY is a finished index with no text.
_READY = frozenset({ProgressStatus.COMPLETED.value, ProgressStatus.EMPTY.value})
# Below this many code points a quote that matches without its prefix or suffix could be anyone's words.
MIN_CONTEXT_FREE_QUOTE = 40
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


class RecordSource(Protocol):
    async def state(self, record_id: str) -> RecordState | None:
        """The record in the bound org; None when it is not there. Raises when the read fails."""
        ...

    async def blocks(self, record_id: str) -> list[SourceBlock]:
        """The record's indexed blocks. Raises when they cannot be read, never answers empty for a failed read."""
        ...


@dataclass(frozen=True)
class Verification:
    citation_id: str
    status: str
    verified_revision: str | None
    checks: tuple[tuple[str, bool], ...]
    policy_mode: str

    def as_result(self) -> dict[str, Any]:
        """The `CitationVerificationResult` the row's writer takes."""
        return {
            "citationId": self.citation_id,
            "status": self.status,
            "verifiedRevision": self.verified_revision,
            "checks": [{"step": step, "passed": passed} for step, passed in self.checks],
            "policy": {"mode": self.policy_mode, "maxAgeMs": None},
        }


def source_kind(citation: Mapping[str, Any]) -> str:
    kind = citation.get("sourceKind")
    if isinstance(kind, str) and kind:
        return kind
    record_id = citation.get("recordId")
    if isinstance(record_id, str) and record_id.startswith(("chat:", "live:")):
        return record_id.split(":", 1)[0]
    return "indexed"


def real_token(token: object, placeholders: frozenset[str]) -> str | None:
    """`token` when it is a revision at all: a bounded non-blank string that is not one of the record's own ids."""
    if not isinstance(token, str) or not token.strip() or len(token) > _TOKEN_MAX or token in placeholders:
        return None
    return token


def _block_text(block: SourceBlock) -> str:
    return _normalizer.normalize(block.text) if block.type in _QUOTED_BLOCK_TYPES and block.text else ""


@dataclass
class _Located:
    """Where a quote sits in the record's text: the blocks' normalised texts joined by one space."""

    block_id: str
    inside_block: bool


def _locate(quote: Mapping[str, Any], blocks: list[SourceBlock]) -> _Located | None | bool:
    """The match the quote's context picks; None when the quote is not in the text; False when it is, but too short
    to be told from the same words elsewhere without the context it was cut with."""
    exact = _normalizer.normalize(quote.get("exact") or "")
    prefix = _normalizer.normalize(quote.get("prefix") or "")
    suffix = _normalizer.normalize(quote.get("suffix") or "")
    if not exact:
        return False
    starts: list[tuple[int, int, str]] = []
    parts: list[str] = []
    offset = 0
    for block in blocks:
        text = _block_text(block)
        if not text:
            continue
        starts.append((offset, offset + len(text), block.id))
        parts.append(text)
        offset += len(text) + 1
    text = " ".join(parts)
    matches = []
    at = text.find(exact)
    while at >= 0:
        matches.append(at)
        at = text.find(exact, at + 1)
    if not matches:
        return None

    def in_context(at: int) -> bool:
        before, after = text[:at].rstrip(), text[at + len(exact):].lstrip()
        return (not prefix or before.endswith(prefix)) and (not suffix or after.startswith(suffix))

    chosen = next((m for m in matches if (prefix or suffix) and in_context(m)), None)
    if chosen is None:
        if len(exact) < MIN_CONTEXT_FREE_QUOTE:
            return False
        chosen = matches[0]
    for start, end, block_id in starts:
        if start <= chosen < end:
            return _Located(block_id=block_id, inside_block=chosen + len(exact) <= end)
    return None


@dataclass
class _Reads:
    """Each record's state and blocks, read once per call; a failed read is kept as its exception."""

    source: RecordSource
    states: dict[str, RecordState | None | BaseException] = field(default_factory=dict)
    blocks: dict[str, list[SourceBlock] | BaseException] = field(default_factory=dict)

    async def _once(
        self, memo: dict[str, _T | BaseException], record_id: str, read: Callable[[str], Awaitable[_T]], event: str,
    ) -> _T:
        if record_id not in memo:
            try:
                memo[record_id] = await read(record_id)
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


class _Unreadable(Exception):
    pass


async def _verify(citation: Mapping[str, Any], reads: _Reads, revision: Callable[[str | None], Revision]) -> Verification | None:
    kind = source_kind(citation)
    if kind not in CHECKED_KINDS:
        return None
    citation_id = str(citation.get("citationId") or "")
    record_id = citation.get("recordId")
    mode = POLICY_BY_KIND[kind]
    checks: list[tuple[str, bool]] = []

    def result(status: str, rev: str | None = None) -> Verification:
        return Verification(citation_id, status, rev, tuple(checks), mode)

    if not isinstance(record_id, str) or not record_id:
        return result(UNVERIFIABLE)
    try:
        state = await reads.state(record_id)
        if state is None or state.deleted:
            checks.append(("exists", False))
            return result(SOURCE_GONE)
        checks.append(("exists", True))
        if state.indexing_status not in _READY:
            checks.append(("ready", False))
            return result(UNREACHABLE)
        checks.append(("ready", True))

        token = real_token(state.revision, state.placeholders)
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

        blocks = await reads.blocks_of(record_id)
        block = next((b for b in blocks if b.id == cited_block), None) if isinstance(cited_block, str) else None
        cited_hash = citation.get("blockHash")
        if block is not None and isinstance(cited_hash, str) and block.hash == cited_hash:
            checks.append(("block_hash", True))
            return result(VERIFIED, token)
        checks.append(("block_hash", False))

        quote = citation.get("quote")
        if not isinstance(quote, Mapping) or not isinstance(quote.get("exact"), str) or not quote["exact"].strip():
            return result(UNVERIFIABLE, token)
        located = _locate(quote, blocks)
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


async def verify_citations(
    citations: Iterable[Mapping[str, Any]],
    source: RecordSource,
    revision: Callable[[str | None], Revision] = revision_of,
) -> list[Verification]:
    """One result per citation this verifier checks (indexed and attachment kinds), in the given order."""
    reads = _Reads(source)
    results = []
    for citation in citations:
        verification = await _verify(citation, reads, revision)
        if verification is not None:
            results.append(verification)
    return results


__all__ = [
    "CHECKED_KINDS",
    "MIN_CONTEXT_FREE_QUOTE",
    "STATUSES",
    "STEPS",
    "RecordSource",
    "RecordState",
    "SourceBlock",
    "Verification",
    "real_token",
    "source_kind",
    "verify_citations",
]
