"""Where the edge builder gets a file's full cross-file facts.

Block nodes carry only what every build reads for every file: heritage and
re-export facts, and the names the file references (see ``RESIDENT_RELATIONS``
in ``block_projection``). The bulk -- calls and imports, most of the bytes -- is
read only for the files a build re-resolves, and comes from the record's blob:
the indexing pipeline uploads the whole parsed record there, from the same parse
that produced the block nodes, before the record is marked COMPLETED.
"""
from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

from app.modules.artifacts.reader import record_artifact_reader
from app.modules.code_graph.block_projection import (
    FILE_SUMMARY_QUALIFIED_NAME,
    block_key_for,
)
from app.modules.code_graph.version import PARSER_VERSION
from app.modules.parsers.json.json_parser import JSONParser, _loads_allowing_comments
from app.modules.transformers.blob_storage import StorageDocumentNotFoundError
from app.utils.error_class import log_failure

if TYPE_CHECKING:
    from app.modules.transformers.blob_storage import BlobStorage
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

__all__ = [
    "BlobCodeFactsSource",
    "NodeCodeFactsSource",
    "CodeFactsSource",
    "RecordFacts",
    "facts_from_blob_record",
]

_FETCH_CONCURRENCY = 16

logger = logging.getLogger(__name__)


@dataclass
class RecordFacts:
    """One file's facts, keyed the way its block nodes are."""

    pending_edges: dict[str, list[dict]] = field(default_factory=dict)
    type_table: dict[str, str] = field(default_factory=dict)
    # False for a blob stored before code files carried code metadata. Its
    # facts are unknown, not empty: rebuilding from it would delete the file's
    # call and import edges.
    recognised: bool = True
    # PARSER_VERSION the blob was parsed under. A blob stored before the stamp
    # existed reads as current: until 2026.10.19 nothing told them apart.
    facts_version: str = PARSER_VERSION
    # A JSON file's parse as dot-path -> value (`compilerOptions.baseUrl` -> `.`): how a
    # tsconfig's settings reach the build. Empty for code.
    structured_fields: dict[str, str] = field(default_factory=dict)
    # A non-code file stored as its own lines (a repository connector's data file): its text, rebuilt from them,
    # for the caller that needs a parse of it (`structured_fields_from_source`). None otherwise.
    source_text: str | None = None
    # The blob exists but its read raised (store outage, decode error): its facts are unknown, not absent.
    read_failed: bool = False

    def data_fields(self) -> dict[str, str]:
        """``structured_fields``, else those of ``source_text`` read as JSON; empty when neither gives any."""
        if self.structured_fields or not self.source_text:
            return self.structured_fields
        return structured_fields_from_source(self.source_text)


class CodeFactsSource(Protocol):
    async def load(self, org_id: str, record_ids: set[str]) -> dict[str, RecordFacts]:
        """Facts for every record with a blob; a record absent from the result has none. One whose read
        failed is in it with ``read_failed`` (and ``recognised`` False): unknown, never absent."""


def facts_from_blob_record(record_id: str, record: dict[str, Any]) -> RecordFacts:
    """Facts out of a stored record, keyed by block node.

    Mirrors the key derivation in ``write_code_file_blocks_to_graph`` -- groups
    without a qualified name are skipped, a block without one is the file
    summary -- so each fact lands on the node the projection wrote for it.
    """
    out = RecordFacts()
    container = record.get("block_containers")
    if not isinstance(container, dict):
        out.recognised = False
        return out
    stamp = container.get("code_facts_version")
    if isinstance(stamp, str) and stamp:
        out.facts_version = stamp
    items = [*(container.get("block_groups") or []), *(container.get("blocks") or [])]
    if items and not any(_code_metadata(item) for item in items):
        out.recognised = False
        out.structured_fields = _structured_fields(container.get("blocks") or [])
        if not out.structured_fields:
            out.source_text = _source_text(container.get("blocks") or [])
        return out
    for group in container.get("block_groups") or []:
        meta = _code_metadata(group)
        qualified_name = meta.get("qualified_name")
        if not qualified_name:
            continue
        _take(out, block_key_for(record_id, qualified_name), meta)
    for block in container.get("blocks") or []:
        meta = _code_metadata(block)
        qualified_name = meta.get("qualified_name") or FILE_SUMMARY_QUALIFIED_NAME
        _take(out, block_key_for(record_id, qualified_name), meta)
    return out


def _code_metadata(item: object) -> dict[str, Any]:
    meta = item.get("code_metadata") if isinstance(item, dict) else None
    return meta if isinstance(meta, dict) else {}


def _structured_fields(blocks: list) -> dict[str, str]:
    """The JSON parser's flat-field text (`flatten_to_text`: "a.b: 1, c: x, y") read back into fields.

    A key is a run without spaces, colons or commas followed by ": ".
    shortcut: a value holding ", k: " splits there; such strings do not occur in a tsconfig's settings.
    """
    fields: dict[str, str] = {}
    for block in blocks:
        text = block.get("data") if isinstance(block, dict) and block.get("format") == "json" else None
        if not isinstance(text, str):
            continue
        keys = list(_FIELD_KEY.finditer(text))
        for key, nxt in zip(keys, [*keys[1:], None]):
            fields[key.group(1)] = text[key.end():nxt.start() if nxt else len(text)]
    return fields


def _source_text(blocks: list) -> str | None:
    """The file text behind plain-text line blocks (``plain_text_to_blocks``), each placed at its first line's number.

    A window drops the line break at its ends and a window of blank lines is dropped; the numbers put them back. A
    piece of a line too long for one window starts on the line the previous piece ended on, so it joins it unbroken.
    """
    parts: list[str] = []
    line = 1
    for block in blocks:
        text = block.get("data") if isinstance(block, dict) and block.get("format") in ("code", "txt") else None
        if not isinstance(text, str):
            continue
        cite = block.get("citation_metadata")
        start = cite.get("line_number") if isinstance(cite, dict) else None
        start = start if isinstance(start, int) and start >= line else line + 1   # unknown place: break, never glue
        parts.append("\n" * (start - line))
        parts.append(text)
        line = start + text.count("\n")
    return "".join(parts) if parts else None


def structured_fields_from_source(text: str) -> dict[str, str]:
    """*text* read the way the JSON parser reads a data file, as ``structured_fields``; empty when it is not JSON."""
    try:
        data = _loads_allowing_comments(text.removeprefix("\ufeff"))   # the JSON route drops a BOM too (decode_text)
        container = JSONParser().parse_data(data, "tsconfig.json")   # raises UnicodeEncodeError on a lone surrogate
        blocks = container.model_dump(mode="json", exclude_none=True).get("blocks") or []
    except (ValueError, RecursionError):
        return {}
    return _structured_fields(blocks)


_FIELD_KEY = re.compile(r"(?:^|, )([^\s:,]+): ")


def _take(out: RecordFacts, block_key: str, meta: dict[str, Any]) -> None:
    facts = meta.get("pending_edges")
    if isinstance(facts, list) and facts:
        out.pending_edges.setdefault(block_key, []).extend(
            fact for fact in facts if isinstance(fact, dict)
        )
    table = meta.get("type_table")
    if isinstance(table, dict):
        out.type_table.update(table)


class BlobCodeFactsSource:
    """``CodeFactsSource`` over the records the indexing pipeline stored."""

    def __init__(
        self,
        blob_storage: BlobStorage,
        graph_provider: IGraphDBProvider,
        log: logging.Logger | None = None,
        concurrency: int = _FETCH_CONCURRENCY,
    ) -> None:
        self._blob_storage = blob_storage
        self._graph_provider = graph_provider
        self._log = log or logger
        self._concurrency = concurrency

    async def load(self, org_id: str, record_ids: set[str]) -> dict[str, RecordFacts]:
        ids = sorted(record_ids)
        if not ids:
            return {}
        reader = record_artifact_reader(self._blob_storage)
        try:
            virtual_ids = await self._graph_provider.get_virtual_record_ids_for_record_ids(ids, raise_on_error=True)
            # One mapping query for the batch; the per-record lookup inside read_record would otherwise cost a graph
            # round trip each. Asked directly (every reader's lookup_many is this call) so an outage raises, not reads as unmapped.
            lookups = await self._blob_storage.get_document_ids_by_virtual_record_ids(
                sorted(set(virtual_ids.values())), raise_on_error=True)
        except Exception as e:
            # An outage is not an absence: the batch is unknown, so each consumer keeps what it has.
            log_failure(self._log, "code_facts.mapping_read_failed", e, include_error_text=False, records=len(ids))
            return {record_id: RecordFacts(recognised=False, read_failed=True) for record_id in ids}
        semaphore = asyncio.Semaphore(self._concurrency)

        async def one(record_id: str) -> tuple[str, RecordFacts | None]:
            virtual_id = virtual_ids.get(record_id)
            if not virtual_id:
                return record_id, None
            async with semaphore:
                try:
                    record = await reader.read_record(
                        virtual_id, org_id, lookup=lookups.get(virtual_id)
                    )
                except StorageDocumentNotFoundError:
                    return record_id, None
                except Exception as e:
                    log_failure(self._log, "code_facts.read_failed", e, include_error_text=False, record_id=record_id)
                    return record_id, RecordFacts(recognised=False, read_failed=True)
            if not record:
                return record_id, None
            return record_id, facts_from_blob_record(record_id, record)

        results = await asyncio.gather(*(one(record_id) for record_id in ids))
        return {record_id: facts for record_id, facts in results if facts is not None}


class NodeCodeFactsSource:
    """``CodeFactsSource`` over what the block nodes themselves carry, for a build with no blob store.

    Complete only for blocks projected before the residue change (later ones keep heritage and re-exports on the node);
    that is what a build without stored facts has always had. Used so every build takes the bounded path.
    """

    def __init__(self, graph_provider: IGraphDBProvider, page: int = 2000) -> None:
        self._graph_provider = graph_provider
        self._page = page

    async def load(self, org_id: str, record_ids: set[str]) -> dict[str, RecordFacts]:
        from app.config.constants.arangodb import CollectionNames
        from app.modules.code_graph.symbol_index import _ensure_dict, _ensure_list

        out: dict[str, RecordFacts] = {}
        for record_id in sorted(record_ids):
            facts = RecordFacts()
            after: str | None = None
            seen = False
            while True:
                page = await self._graph_provider.get_documents_paginated(
                    collection=CollectionNames.BLOCKS.value, limit=self._page, filters={"recordId": record_id},
                    sort_field="_key", after_key=after, return_fields=["_key", "pendingEdges", "typeTable"],
                    raise_on_error=True)
                for doc in page:
                    seen = True
                    key = doc.get("_key") or doc.get("id")
                    pending = [f for f in _ensure_list(doc.get("pendingEdges")) if isinstance(f, dict)]
                    if key and pending:
                        facts.pending_edges.setdefault(key, []).extend(pending)
                    facts.type_table.update(_ensure_dict(doc.get("typeTable")))
                if len(page) < self._page:
                    break
                after = page[-1].get("_key")
            if seen:
                out[record_id] = facts
        return out
