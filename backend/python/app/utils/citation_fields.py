"""The verification fields an answer's citation carries (memory-v2 design 3.12; MEM-V2-CIT-1b).

Readers accept them since CIT-1a (Mongo, PostgreSQL, the harness contract); this module fills them. A value that is
not known is left out: no stand-in id is ever written as a revision. The formats are the contract's
(`x.pipeshub.citation.recorded`): hashes `<alg>-<base64 digest>` (SRI), times RFC 3339 UTC with `Z`.

Two steps. `citation_fields` adds the small references (revision, block, hashes, times) to every block's metadata.
`finish_answer_citations` runs once on the answer's resolved citations, the last point before they are streamed,
stored or posted: it adds the quote of each cited text or code block, and reduces each chat citation to references
and hashes, never the cited text (R4-1), since the answer may be shared with people who cannot read the conversation.

The quote is the block's text as the text-fragment normaliser sees it (NFC, whitespace collapsed), so `span` counts
code points of that same text and `quote.exact` is exactly the text at those offsets.
"""

from __future__ import annotations

import base64
import hashlib
import re
from datetime import datetime, timezone
from typing import Any

from app.utils.text_fragments.normalize import TextNormalizer

CHAT_SOURCE_KIND = "chat"
# The chat record id (`chat:<sessionId>`, MEM-V2-CHAT): disjoint from every records key, as `live:` is.
CHAT_RECORD_ID_PREFIX = "chat:"
# The contract's bounds; past them the stores would drop the field.
_QUOTE_MAX = 8192
_TOKEN_MAX = 1024
# Only these blocks' text is the source's own words. A table's summary and a row's sentence are written by a model.
_QUOTED_BLOCK_TYPES = frozenset({"text", "code"})
# Set on a citation whose `blockText` was joined from the block's children; never emitted.
ASSEMBLED_TEXT = "_assembledText"
# On a record read with its graph document: the revision its stored text is of, "" when not known (never None: a
# conversion drops those). Its `external_revision_id` is then the graph's, which moves on before the new text is indexed.
CONTENT_REVISION = "content_revision_id"

# The reconciliation hash is `<sha256 hex>:<md5 hex>` (or the sha256 alone, code units); its sha256 is the block's hash.
_RECONCILIATION_HASH = re.compile(r"^([0-9a-f]{64})(?::[0-9a-f]{32})?$")
_MD5_HEX = re.compile(r"^[0-9a-f]{32}$")
_normalizer = TextNormalizer()


def _sri(alg: str, digest: bytes) -> str:
    return f"{alg}-{base64.b64encode(digest).decode('ascii')}"


def rfc3339(epoch_ms: object) -> str | None:
    """An epoch-ms time as the contract writes it, or None when it is not a time."""
    if isinstance(epoch_ms, bool) or not isinstance(epoch_ms, (int, float)) or epoch_ms <= 0:
        return None
    try:
        moment = datetime.fromtimestamp(epoch_ms / 1000, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def read_time() -> str:
    """Now, as the contract writes a time: when a record read for an answer was read."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def mark_fetched(record: dict[str, Any]) -> dict[str, Any]:
    """Stamps on a record just read the time it was read, which its citations carry as `fetchedAt`."""
    record["fetched_at"] = read_time()
    return record


def block_hash(content_hash: object) -> str | None:
    """The `blockHash` of a block whose reconciliation hash is `content_hash`; None for any other form."""
    match = _RECONCILIATION_HASH.match(content_hash) if isinstance(content_hash, str) else None
    return _sri("sha256", bytes.fromhex(match.group(1))) if match else None


def quote_hash(text: str) -> str:
    """sha256 of the quote as the text-fragment normaliser sees it, so whitespace alone is no change."""
    return _sri("sha256", hashlib.sha256(_normalizer.normalize(text).encode("utf-8")).digest())


def is_chat_record(record: dict[str, Any], record_id: object) -> bool:
    return record.get("source_kind") == CHAT_SOURCE_KIND or (
        isinstance(record_id, str) and record_id.startswith(CHAT_RECORD_ID_PREFIX)
    )


def _token(value: object) -> str | None:
    return value if isinstance(value, str) and 0 < len(value) <= _TOKEN_MAX else None


def citation_fields(record: dict[str, Any], block: dict[str, Any] | None, *, record_id: str) -> dict[str, Any]:
    """The references of a citation of `block` of `record` (None: the record as a whole).

    The revision is the stored record's own: a citation naming another record (`record_id` differs) has none. The
    record hash is of the stored bytes, which every record sharing them has in common.
    """
    md5 = record.get("md5_hash")
    revision = record.get(CONTENT_REVISION, record.get("external_revision_id"))
    fields: dict[str, Any] = {
        "externalRevisionId": _token(revision) if record.get("id") == record_id else None,
        "recordHash": _sri("md5", bytes.fromhex(md5)) if isinstance(md5, str) and _MD5_HEX.match(md5) else None,
        "fetchedAt": record.get("fetched_at"),
        "indexedAt": record.get("indexed_at"),
    }
    if block is not None:
        fields["blockId"] = _token(block.get("id"))
        fields["blockHash"] = block_hash(block.get("content_hash"))
    return {k: v for k, v in fields.items() if v is not None}


QuoteMemo = dict[tuple[Any, ...], dict[str, Any]]


def _quote_fields(metadata: dict[str, Any], memo: QuoteMemo | None = None) -> dict[str, Any]:
    """The quote of a cited block: its normalised text, the span of it, and its hash. With `memo`, each block's are
    worked out once: a streamed answer resolves its citations again on every chunk."""
    text = metadata.get("blockText")
    if (
        "blockId" not in metadata or metadata.get("blockType") not in _QUOTED_BLOCK_TYPES
        or metadata.get(ASSEMBLED_TEXT) or not isinstance(text, str)
    ):
        return {}
    if memo is None:
        return _quote_of(text)
    # The text is in the key: a block read again with other words mid-answer is not served the old quote.
    key = (metadata.get("recordId"), metadata["blockId"], text)
    if key not in memo:
        memo[key] = _quote_of(text)
    return memo[key]


def _quote_of(text: str) -> dict[str, Any]:
    exact = _normalizer.normalize(text)
    if not exact:
        return {}
    fields: dict[str, Any] = {"span": {"start": 0, "end": len(exact)}, "quoteHash": quote_hash(exact)}
    if len(exact) <= _QUOTE_MAX:
        fields["quote"] = {"exact": exact}
    return fields


# What a chat citation keeps: references, hashes and times. Everything else could carry the cited words.
_CHAT_KEPT = (
    "orgId", "recordId", "recordType", "recordVersion", "externalRevisionId", "blockId", "span", "blockHash",
    "quoteHash", "fetchedAt", "indexedAt", "blockNum", "pageNum",
)


def chat_citation_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    """`metadata` of a chat citation reduced to what may leave the answer path (R4-1)."""
    kept = {k: metadata[k] for k in _CHAT_KEPT if k in metadata}
    return {**kept, "sourceKind": CHAT_SOURCE_KIND, "mimeType": "text/plain", "origin": CHAT_SOURCE_KIND}


def finish_answer_citations(citations: list[dict[str, Any]], memo: QuoteMemo | None = None) -> list[dict[str, Any]]:
    """The answer's resolved citations with their quotes, and every chat citation text-free (content emptied).

    Metadata is copied, never changed in place: it may be a search result's, shared with later calls. `memo` belongs
    to one answer (its stream): never share it across answers.
    """
    finished = []
    for citation in citations:
        metadata = citation.get("metadata")
        if not isinstance(metadata, dict):
            finished.append(citation)
            continue
        metadata = {**metadata, **_quote_fields(metadata, memo)}
        metadata.pop(ASSEMBLED_TEXT, None)
        if is_chat_record({"source_kind": metadata.get("sourceKind")}, metadata.get("recordId")):
            finished.append({**citation, "content": "", "metadata": chat_citation_metadata(metadata)})
        else:
            finished.append({**citation, "metadata": metadata})
    return finished


__all__ = [
    "ASSEMBLED_TEXT",
    "CHAT_RECORD_ID_PREFIX",
    "CHAT_SOURCE_KIND",
    "CONTENT_REVISION",
    "QuoteMemo",
    "block_hash",
    "chat_citation_metadata",
    "citation_fields",
    "finish_answer_citations",
    "is_chat_record",
    "mark_fetched",
    "quote_hash",
    "read_time",
    "rfc3339",
]
