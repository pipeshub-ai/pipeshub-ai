"""Records found by their name whose content is not indexed yet.

Content search reads only indexed text, so a record that was just synced, or
whose automatic indexing is off, is invisible to it. Every record has a title
entry in the entity index, and a search over those entries finds it by name or
meaning. Each hit passes the same graph permission check as any entity hit
(``entity_permissions.search_entities_for_user``); this module only keeps the
ones whose content is not readable yet and shapes them for the model and for
the public search response, labelled with ``utils.not_indexed``. The indexed
records the query names are reported beside them (``NameMatches.exact``), for a caller
that puts their passages first: those named exactly so, or else the few whose name has
the query as a part of it.
"""
from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from app.config import file_types
from app.config.constants.arangodb import FOLDER_MIME_TYPES
from app.modules.retrieval.entity_permissions import (
    RECORD_ENTITY_TYPE,
    EntityAccessContext,
    EntityHit,
    search_entities_for_user,
)
from app.utils.not_indexed import not_indexed_note

if TYPE_CHECKING:
    from collections.abc import Iterable

    from app.harness.knowledge.read_gate import PublicationReads, RecordReadGate
    from app.modules.transformers.entity_vectorstore import EntityVectorStore
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

# Titles of indexed records share the search, and only the unindexed ones are
# kept, so the vector search reads more than the caller shows.
TITLE_SEARCH_TOP_K = 25
MAX_UNINDEXED_MATCHES = 10
# Many records can share a name ("README"); more of them would leave a page no other results. Words that more names have
# say little about any of them ("contract"), and those records are left to normal ranking.
MAX_EXACT_NAMES = 5
# Cosine of the query to a record name below which the record is not a match.
# Measured with text-embedding-3-small: meaning matches 0.50-0.95 ("staff policy
# document" to "Employee handbook" 0.59), near misses up to 0.37, gibberish up to
# 0.25, unrelated text up to 0.17. Other models spread differently; re-measure.
MIN_TITLE_COSINE = 0.45
_MAX_NAME_CHARS = 200
_UPLOAD_MIMES = file_types.node_upload_table()

TITLE_BLOCK_HEADER = (
    "Records whose names match, but whose content is not indexed yet "
    "(search cannot see their text):"
)


class _Shortener(Protocol):
    def get_or_create_short_id(self, full_id: str) -> str: ...


@dataclass(frozen=True)
class UnindexedMatch:
    record_id: str
    name: str
    score: float
    indexing_status: str | None
    connector: str | None = None
    connector_id: str | None = None
    record_type: str | None = None
    virtual_record_id: str | None = None

    @property
    def note(self) -> str:
        return not_indexed_note(self.indexing_status, listing=True)

    def payload(self) -> dict[str, Any]:
        """The additive ``unindexedMatches`` entry of the public search response."""
        return {
            "recordId": self.record_id,
            "recordName": self.name,
            "connector": self.connector,
            "connectorId": self.connector_id,
            "recordType": self.record_type,
            "indexingStatus": self.indexing_status,
            "note": self.note,
        }


class NameMatches(list[UnindexedMatch]):
    """The unindexed matches, and in ``exact`` the virtual record ids of the indexed
    records the query names (``named_records``), best first."""

    def __init__(self, matches: Iterable[UnindexedMatch] = (), *, exact: tuple[str, ...] = ()) -> None:
        super().__init__(matches)
        self.exact = exact


def _plain_name(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def _without_extension(name: str) -> tuple[str, file_types.FileType | None, str]:
    """``name`` cut before its extension, the file type and the extension; type None when it ends in no known one."""
    stem, _, extension = name.rpartition(".")
    kind = file_types.by_extension(extension) if stem.strip() else None
    return (stem, kind, extension) if kind is not None else (name, None, "")


def is_named(name: object, mime_type: object, query: str) -> bool:
    """Whether ``query`` is the name of a record called ``name`` of type ``mime_type``.

    An upload is stored without its extension and a synced file with it. A typed extension the record's name lacks
    must be the record's own type: "budget.xlsx" is not the "budget" that is a PDF. A stored one may be left out by the
    person, except in a source file, where it is part of the name ("node.js" is not "node")."""
    stored, typed = _plain_name(str(name or "")), _plain_name(query.strip().strip("\"“”"))
    if not stored or not typed:
        return False
    if stored == typed:
        return True
    stem, kind, extension = _without_extension(typed)
    if kind is not None and stem == stored:
        mimes = {*kind.mimes, kind.alias_mime, _UPLOAD_MIMES.get(extension)} - {None}
        return isinstance(mime_type, str) and file_types.normalize_mime(mime_type) in {
            file_types.normalize_mime(mime) for mime in mimes
        }
    stem, kind, _ = _without_extension(stored)
    return kind is not None and not (kind.grammar or kind.code_language) and stem == typed


def _words(text: str) -> str:
    """The words of ``text``, each between spaces; a number with a point, as in "v1.2", is one word. A combining mark, such as
    a Hindi vowel sign, belongs to its word, though ``\\w`` leaves it out."""
    plain = _plain_name(text)
    kept = (
        c if c.isalnum() or unicodedata.category(c).startswith("M")
        or (c == "." and plain[i - 1:i].isdigit() and plain[i + 1:i + 2].isdigit()) else " "
        for i, c in enumerate(plain)
    )
    return f" {' '.join(''.join(kept).split())} "


def is_in_name(name: object, mime_type: object, query: str) -> bool:
    """Whether the words of ``query`` stand next to each other in ``name``, however the name joins them: "zanzibar 77" is a part
    of "Protocollo_Zanzibar_77". The extension is no word of a name, and the name of a source file is matched whole only."""
    stem, kind, _ = _without_extension(_plain_name(str(name or "")))
    # An uploaded source file is stored without its extension: only its type tells what it is.
    kinds = (kind, file_types.by_mime(mime_type) if isinstance(mime_type, str) else None)
    if any(k is not None and (k.grammar or k.code_language) for k in kinds):
        return False
    typed = _words(query)
    return bool(typed.strip()) and typed in _words(stem)


def named_records(hits: Iterable[EntityHit], query: str) -> tuple[str, ...]:
    """The virtual record ids of the indexed record hits named exactly as ``query``, best first; without one, those of the
    records that have it in their name, unless more than ``MAX_EXACT_NAMES`` do."""
    ranked = sorted(hits, key=lambda h: (-h.score, h.entity_id))
    rows = [h.records[0] for h in ranked if h.entity_type == RECORD_ENTITY_TYPE and h.indexed and h.records]
    rows = [row for row in rows if row.get("virtualRecordId") and row.get("mimeType") not in FOLDER_MIME_TYPES]
    exact = dict.fromkeys(row["virtualRecordId"] for row in rows if is_named(row.get("recordName"), row.get("mimeType"), query))
    if exact:
        return tuple(exact)[:MAX_EXACT_NAMES]
    part = dict.fromkeys(row["virtualRecordId"] for row in rows if is_in_name(row.get("recordName"), row.get("mimeType"), query))
    return tuple(part) if len(part) <= MAX_EXACT_NAMES else ()


def _one_line(name: str) -> str:
    """A name on one line, so it cannot open a line of its own in the result."""
    text = " ".join(name.split())
    return text if len(text) <= _MAX_NAME_CHARS else text[: _MAX_NAME_CHARS - 1] + "…"


def unindexed_matches(
    hits: Iterable[EntityHit], context: EntityAccessContext, limit: int = MAX_UNINDEXED_MATCHES,
) -> list[UnindexedMatch]:
    """The record hits whose content is not indexed, best score first."""
    matches: list[UnindexedMatch] = []
    for hit in sorted(hits, key=lambda h: h.score, reverse=True):
        if hit.entity_type != RECORD_ENTITY_TYPE or hit.indexed or not hit.records:
            continue
        row = hit.records[0]
        if row.get("mimeType") in FOLDER_MIME_TYPES:  # folders are never indexed
            continue
        connector_id = row.get("connectorId")
        matches.append(UnindexedMatch(
            record_id=hit.entity_id,
            name=_one_line(str(row.get("recordName") or hit.name or hit.entity_id)),
            score=hit.score,
            indexing_status=hit.indexing_status,
            connector=context.app_names.get(connector_id) or row.get("connectorName"),
            connector_id=connector_id,
            record_type=row.get("recordType"),
            virtual_record_id=row.get("virtualRecordId"),
        ))
        if len(matches) >= limit:
            break
    return matches


async def find_unindexed_matches(
    store: EntityVectorStore,
    graph_provider: IGraphDBProvider,
    context: EntityAccessContext,
    query: str,
    *,
    limit: int = MAX_UNINDEXED_MATCHES,
    by_part: bool = False,
) -> NameMatches:
    """Permitted records matching ``query`` by name whose content is not indexed,
    and beside them the indexed ones it names (``NameMatches.exact``). With ``by_part``
    a record that has the query in its name matches however low its cosine is.

    Raises what ``search_entities_for_user`` raises: ``EntitySearchTimedOut``
    and ``EntityAccessError``. Callers add a gap note; content results stand.
    """
    hits = await search_entities_for_user(
        store, graph_provider, context, query,
        entity_types=[RECORD_ENTITY_TYPE], top_k=TITLE_SEARCH_TOP_K,
        allowed_types=frozenset({RECORD_ENTITY_TYPE}),
    )
    candidates = unindexed_matches(hits, context, TITLE_SEARCH_TOP_K)
    exact = named_records(hits, query)
    if not candidates:
        return NameMatches(exact=exact)
    # The hit scores are rank fused (the best hit scores the same for any query),
    # so relevance is the dense cosine of the query to the name.
    cosines = await store.dense_similarities(query, [m.name for m in candidates])
    # Asked of the stored names: a match carries its name cut for display.
    parts = {
        h.entity_id for h in hits if by_part and h.records
        and is_in_name(h.records[0].get("recordName"), h.records[0].get("mimeType"), query)
    }
    matches = [
        m for m, cosine in zip(candidates, cosines)
        if cosine >= MIN_TITLE_COSINE or m.record_id in parts
    ]
    return NameMatches(matches[:limit], exact=exact)


@dataclass(frozen=True)
class TitleScope:
    """Whom a title lookup answers: ``reader_user_id`` is the token user id the search reads as, ``caller_user_id``
    whom it answers when that is not the reader (a service-account agent)."""

    reader_user_id: str
    caller_user_id: str | None = None

    @property
    def delegated_caller(self) -> str | None:
        return self.caller_user_id if self.caller_user_id and self.caller_user_id != self.reader_user_id else None


def _gate(
    graph_provider: IGraphDBProvider, org_id: str, scope: TitleScope, publications: PublicationReads | None,
) -> RecordReadGate:
    from app.harness.knowledge.read_gate import RecordReadGate

    return RecordReadGate(
        graph_provider, org_id, scope.reader_user_id, caller_user_id=scope.delegated_caller, publications=publications,
    )


async def _admitted(
    graph_provider: IGraphDBProvider,
    org_id: str,
    scope: TitleScope,
    record_ids: list[str],
    *,
    publications: PublicationReads | None,
) -> set[str]:
    """The ids the read gate lets this search show: what may serve an answer, for the reader and, when delegated,
    its caller. An id nobody could decide on is left out."""
    from harness_core.knowledge.publications import permits

    if not record_ids:
        return set()
    grants = await _gate(graph_provider, org_id, scope, publications).decide_grants(record_ids)
    return {rid for rid, grant in grants.items() if permits(grant.decision, "answer")}


async def find_title_matches(
    store: EntityVectorStore | None,
    graph_provider: IGraphDBProvider,
    context: EntityAccessContext,
    query: str,
    scope: TitleScope,
    *,
    limit: int = MAX_UNINDEXED_MATCHES,
    publications: PublicationReads | None = None,
) -> list[UnindexedMatch]:
    """Records the search may show whose name matches ``query`` and whose content is not indexed yet. A delegated
    caller's access is checked too, before the limit, so a record the caller cannot read never takes a place. Raises
    on any failed read or check: a caller drops the titles, never lists them unchecked."""
    if store is None:
        return []
    matches = await find_unindexed_matches(store, graph_provider, context, query, limit=TITLE_SEARCH_TOP_K)
    if scope.delegated_caller and matches:
        admitted = await _admitted(
            graph_provider, context.org_id, scope, [m.record_id for m in matches], publications=publications,
        )
        matches = [m for m in matches if m.record_id in admitted]
    return matches[:limit]


def _line(match: UnindexedMatch, shortener: _Shortener | None) -> str:
    record_id = shortener.get_or_create_short_id(match.record_id) if shortener else match.record_id
    parts = [match.name, match.connector or "", f"status: {match.indexing_status or 'unknown'}"]
    return "- " + " | ".join(p for p in parts if p) + f" | Record ID: {record_id}"


def render_title_block(
    matches: list[UnindexedMatch], max_chars: int, shortener: _Shortener | None = None,
) -> tuple[str, list[UnindexedMatch]]:
    """The text block for ``matches`` in at most ``max_chars``, and the matches it
    names. Matches are dropped from the end (lowest score) until it fits; a
    block that cannot hold even one is empty."""
    for count in range(len(matches), 0, -1):
        shown = matches[:count]
        lines = [TITLE_BLOCK_HEADER, *(_line(m, shortener) for m in shown)]
        if count < len(matches):
            lines.append(f"({len(matches) - count} more left out to fit the result size.)")
        statuses = list(dict.fromkeys(m.indexing_status for m in shown))
        lines.extend(not_indexed_note(status, listing=True) for status in statuses)
        text = "\n".join(lines) + "\n\n"
        if len(text) <= max_chars:
            return text, shown
    return "", []
