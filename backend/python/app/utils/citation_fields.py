"""The verification fields an answer's citation carries (memory-v2 design 3.12; MEM-V2-CIT-1b).

Readers accept them since CIT-1a (Mongo, PostgreSQL, the harness contract); this module fills them. A value that is
not known is left out: no stand-in id is ever written as a revision. The formats are the contract's
(`x.pipeshub.citation.recorded`): hashes `<alg>-<digest>`, times RFC 3339 UTC with `Z`.

A chat citation holds references and hashes only, never the cited text (R4-1): the answer may be shared with people
who cannot read the cited conversation.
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

# The reconciliation hash is `<sha256 hex>:<md5 hex>` (or the sha256 alone, code units); its sha256 is the block's hash.
_RECONCILIATION_HASH = re.compile(r"^([0-9a-f]{64})(?::[0-9a-f]{32})?$")
_MD5_HEX = re.compile(r"^[0-9a-f]{32}$")
_normalizer = TextNormalizer()


def rfc3339(epoch_ms: object) -> str | None:
    """An epoch-ms time as the contract writes it, or None when it is not a time."""
    if isinstance(epoch_ms, bool) or not isinstance(epoch_ms, (int, float)) or epoch_ms <= 0:
        return None
    try:
        moment = datetime.fromtimestamp(epoch_ms / 1000, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def mark_fetched(record: dict[str, Any]) -> dict[str, Any]:
    """Stamps on a record just read the time it was read, which its citations carry as `fetchedAt`."""
    record["fetched_at"] = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    return record


def block_hash(content_hash: object) -> str | None:
    """The `blockHash` of a block whose reconciliation hash is `content_hash`; None for any other form."""
    match = _RECONCILIATION_HASH.match(content_hash) if isinstance(content_hash, str) else None
    return f"sha256-{match.group(1)}" if match else None


def quote_hash(text: str) -> str:
    """sha256 of the quote as the text-fragment normaliser sees it, so whitespace alone is no change."""
    digest = hashlib.sha256(_normalizer.normalize(text).encode("utf-8")).digest()
    return "sha256-" + base64.b64encode(digest).decode("ascii")


def is_chat_record(record: dict[str, Any], record_id: object) -> bool:
    return record.get("source_kind") == CHAT_SOURCE_KIND or (
        isinstance(record_id, str) and record_id.startswith(CHAT_RECORD_ID_PREFIX)
    )


def _token(value: object) -> str | None:
    return value if isinstance(value, str) and 0 < len(value) <= _TOKEN_MAX else None


def citation_fields(
    record: dict[str, Any], block: dict[str, Any] | None, block_text: str, *, record_id: str, quotable: bool,
) -> dict[str, Any]:
    """The verification fields of a citation of `block` of `record` (None: the record as a whole).

    `quotable` is False where `block_text` is not the block's words (an image's placeholder). The revision and the
    record hash are the stored record's own: a stored copy of another record's content (`record_id` differs) has none.
    """
    own = record.get("id") == record_id
    fields: dict[str, Any] = {
        "externalRevisionId": _token(record.get("external_revision_id")) if own else None,
        "recordHash": f"md5-{base64.b64encode(bytes.fromhex(record['md5_hash'])).decode('ascii')}"
        if own and isinstance(record.get("md5_hash"), str) and _MD5_HEX.match(record["md5_hash"])
        else None,
        "fetchedAt": record.get("fetched_at"),
        "indexedAt": record.get("indexed_at"),
    }
    if block is not None:
        fields["blockId"] = _token(block.get("id"))
        fields["blockHash"] = block_hash(block.get("content_hash"))
        if quotable and block_text:
            normalised = _normalizer.normalize(block_text)
            if normalised:
                fields["span"] = {"start": 0, "end": len(normalised)}
                fields["quoteHash"] = quote_hash(block_text)
                if len(block_text) <= _QUOTE_MAX:
                    fields["quote"] = {"exact": block_text}
    return {k: v for k, v in fields.items() if v is not None}


# What a chat citation keeps: references, hashes and times. Everything else could carry the cited words.
_CHAT_KEPT = (
    "orgId", "recordId", "recordType", "recordVersion", "externalRevisionId", "blockId", "span", "blockHash",
    "quoteHash", "fetchedAt", "indexedAt", "blockNum", "pageNum",
)


def chat_citation_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    """`metadata` of a chat citation reduced to what may be stored on an answer (R4-1)."""
    kept = {k: metadata[k] for k in _CHAT_KEPT if k in metadata}
    return {**kept, "sourceKind": CHAT_SOURCE_KIND, "mimeType": "text/plain", "origin": CHAT_SOURCE_KIND}


def text_free_chat_citations(citations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """`citations` with every chat citation's content emptied; its metadata is already text-free."""
    return [
        {**c, "content": ""} if (c.get("metadata") or {}).get("sourceKind") == CHAT_SOURCE_KIND else c
        for c in citations
    ]


__all__ = [
    "CHAT_RECORD_ID_PREFIX",
    "CHAT_SOURCE_KIND",
    "block_hash",
    "chat_citation_metadata",
    "citation_fields",
    "is_chat_record",
    "mark_fetched",
    "quote_hash",
    "rfc3339",
    "text_free_chat_citations",
]
