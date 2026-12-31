"""RecordResolver: identifier → permission-checked record.

Resolution is driven by a declarative STRATEGY_TABLE that maps each
``RefKind`` to an ordered list of ``LookupStrategy`` objects. This makes
the resolver generic: adding a new connector never requires editing this
file — at most one extractor regex in ``identifiers.py`` and, if the
connector needs a special lookup method, one row in the table.

Resolution order for each identifier:
1. ``resolve_canonical_ref`` → ``RefKind`` + optional connector hint.
   A bare identifier is first tried as a PipesHub Record ID: it is what every
   other knowledge tool shows the model, and a Record ID is lexically just an
   external id (or, UUID-shaped, a Drive file id).
2. Walk ``STRATEGY_TABLE[kind]`` in order; execute each strategy over the
   catalog-filtered connector set; stop on the first that yields a match the
   user may open and the turn may read (step 5), so a ticket denied or out of
   the turn's scope does not end the search.
3. If the input was a URL and canonical strategies all missed, fall back to
   ``get_records_by_weburls(normalized)`` then ``(raw)`` — so connectors with
   no dedicated extractor still resolve via their indexed ``webUrl``. Every
   record at the URL is a candidate: several connectors can sync one page.
4. Bare non-URL inputs that miss every strategy fall back to a name match
   over the catalog's knowledge bases: a KB upload has no source key, so the
   ticket key or title it is about is only in its name.
5. Every candidate passes ``get_knowledge_hub_node_access`` (org + user ACL)
   and the caller's ``within_scope`` (what the turn is limited to).

Lookup searches the **org-wide user-accessible catalog**; agent-scoped
connectors are sorted first for performance.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from app.config.constants.arangodb import (
    FOLDER_MIME_TYPES,
    RECORD_TYPE_COLLECTION_MAPPING,
    CollectionNames,
    Connectors,
)
from app.connectors.core.base.source_metadata import prepare_shown_fields
from app.connectors.sources.localKB.api.knowledge_hub_models import NodeType
from app.connectors.sources.localKB.handlers.knowledge_hub_service import (
    KnowledgeHubService,
)
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.models.entities import Record, answered_link
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from app.utils.concurrency import GRAPH_FANOUT_CONCURRENCY, gather_with_concurrency
from app.utils.error_class import error_text, log_failure
from app.utils.not_indexed import is_not_indexed

from .catalog import ConnectorCatalog, ConnectorInfo
from .identifiers import (
    CanonicalRef,
    RefKind,
    external_id_forms,
    normalize_weburl,
    resolve_canonical_ref,
)
from .models import LookupMatch, LookupResult

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Strategy table
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LookupStrategy:
    """One step in the resolution chain for a given RefKind.

    method:
        "record_id"   — get_record_by_id(value), held to the catalog's connectors
        "external_id" — get_record_by_external_id(connector_id, value)
        "issue_key"   — get_record_by_issue_key(connector_id, value)
        "linear_key"  — the same; for an address only a ticket of its own workspace
        "weburl"      — get_records_by_weburls([value], org_id), each row read by id
        "slack_ts"    — find_slack_burst_record_by_ts(connector_id, group, ts),
                        in the reply's thread group, else the channel

    connector_types:
        frozenset of connector type strings to restrict to (e.g. {"JIRA"}).
        None means "all connectors in the catalog".
        An empty frozenset means the strategy is skipped (never match).
    """

    method: str
    connector_types: frozenset[str] | None


# The table. Each kind gets an ordered list of strategies; the resolver
# walks them until a hit, then gates the result with the ACL check.
#
# Design rules:
# - external_id is the universal key — every connector indexes it.
# - issue_key / slack_ts are per-type exceptions (provider methods are shaped
#   specifically for those connectors).
# - The final weburl strategy with None types acts as the universal URL fallback
#   and is also inserted automatically for URL inputs by _fetch_candidates.
_JIRA_TYPES: frozenset[str] = frozenset({"JIRA"})
_LINEAR_TYPES: frozenset[str] = frozenset({"LINEAR"})
_SLACK_TYPES: frozenset[str] = frozenset({"SLACK"})
_DRIVE_TYPES: frozenset[str] = frozenset({"DRIVE", "GOOGLE_DRIVE", "GOOGLE_WORKSPACE", "GOOGLEDRIVE"})

STRATEGY_TABLE: dict[RefKind, list[LookupStrategy]] = {
    RefKind.ISSUE_KEY: [
        # Jira: the key stands in its webUrl /browse/{key}
        LookupStrategy("issue_key", _JIRA_TYPES),
        # Linear: the key stands in its webUrl /issue/{key}/{title} too; externalRecordId holds Linear's own id. A step of
        # its own, since the hint of a bare key would leave Linear out beside Jira.
        LookupStrategy("linear_key", _LINEAR_TYPES),
        # Last resort: maybe stored by webUrl on any connector
        LookupStrategy("weburl", None),
    ],
    RefKind.DRIVE_FILE: [
        LookupStrategy("record_id", None),
        # Try Drive-type connectors first, then widen to all
        LookupStrategy("external_id", _DRIVE_TYPES),
        LookupStrategy("external_id", None),
    ],
    RefKind.EXTERNAL_ID: [
        LookupStrategy("record_id", None),
        # Hinted connectors first, then all — handled in _fetch_by_external_id
        LookupStrategy("external_id", None),
    ],
    RefKind.WEB_URL: [
        LookupStrategy("weburl", None),
    ],
    RefKind.SLACK_TS: [
        LookupStrategy("slack_ts", _SLACK_TYPES),
    ],
    RefKind.RECORD_ID: [
        LookupStrategy("record_id", None),
        # A UUID can also be a connector's own id (Notion pages, for one)
        LookupStrategy("external_id", None),
    ],
}

# The name search matches substrings, so a key inside longer ones (HELP-3307 in
# HELP-33071, HELP-33072, ...) can push its own record past the first page. Pages
# are read by number, each walking from the first, so the walk is capped.
_KB_NAME_SEARCH_LIMIT = 200
_KB_NAME_SEARCH_PAGES = 5
# Matches read per identifier: each costs a record read and an ACL check.
_KB_NAME_MATCH_LIMIT = 10
# Records read per URL, for the same reason. Past it, a URL with more copies than this
# misses a copy the user can open only when none of the first ones is readable.
_WEBURL_MATCH_LIMIT = 10


def _stored_address(record: Any) -> str | None:  # noqa: ANN401 - a provider's Record, its raw row, or None
    return record.weburl if isinstance(record, Record) else record.get("webUrl") if isinstance(record, dict) else None


def _workspace(address: str | None) -> tuple[str, str] | None:
    """The host and the first part of the path of an address, which tell Linear's workspaces apart; None for a bare key."""
    parsed = urlparse(address or "")
    return (parsed.hostname, parsed.path.strip("/").partition("/")[0].lower()) if parsed.hostname else None


def _holds_token(name: str, token: str) -> bool:
    """Whether ``token`` is in ``name`` with no letter or digit run into it.

    Underscores separate too: upload names join their parts with them.
    """
    return re.search(rf"(?<![^\W_]){re.escape(token)}(?![^\W_])", name, re.IGNORECASE) is not None


# ---------------------------------------------------------------------------
# Match building
# ---------------------------------------------------------------------------


def _lookup_status(status: str | None, is_file: object, mime_type: object) -> str | None:
    """``FOLDER`` for a folder that is not indexed: a read never parses a folder,
    so its note must not offer one."""
    if is_not_indexed(status) and (is_file is False or mime_type in FOLDER_MIME_TYPES):
        return "FOLDER"
    return status


def _record_to_match(
    record: Any, identifier_used: str, frontend_url: str | None = None,
) -> LookupMatch | None:
    """Convert a record dict/object to a LookupMatch; None on bad data.

    Provider lookups (``get_record_by_issue_key``/``get_record_by_external_id``/
    ``get_record_by_id``) return the Pydantic ``Record`` model from
    ``app.models.entities``, which is snake_case throughout — this branches
    on ``isinstance(record, Record)`` first (rather than the previous
    duck-typed ``hasattr(record, "id")``, which matched but then read
    nonexistent camelCase attributes). ``record_type``/``connector_name``
    are enums and need ``.value``; ``context_block`` reuses the polymorphic
    ``to_llm_context()`` so ticket/file/mail-specific fields (Status,
    Priority, Assignee, ...) show up automatically for every record
    subtype without this function needing to know about them.
    """
    if record is None:
        return None
    if isinstance(record, Record):
        return LookupMatch(
            id=record.id or "",
            name=record.record_name or "",
            record_type=record.record_type.value if record.record_type else None,
            # The record's app (else the name its document held), never a parser's default.
            connector_name=record.source_label,
            web_url=answered_link(record.weburl, record.hide_weburl, record.link_source, record.id,
                                  connector_id=record.connector_id),
            indexing_status=_lookup_status(
                record.indexing_status, getattr(record, "is_file", None), record.mime_type,
            ),
            identifier_used=identifier_used,
            external_id=record.external_record_id or None,
            context_block=record.to_llm_context(frontend_url=frontend_url),
        )
    if isinstance(record, dict):
        return LookupMatch(
            id=record.get("id") or record.get("_key") or "",
            name=record.get("recordName") or record.get("name") or "",
            record_type=record.get("recordType"),
            connector_name=record.get("connectorName"),
            web_url=answered_link(
                record.get("webUrl"), record.get("hideWeburl"), record.get("connectorName"),
                record.get("id") or record.get("_key"), connector_id=record.get("connectorId"),
            ),
            indexing_status=_lookup_status(
                record.get("indexingStatus"), record.get("isFile"), record.get("mimeType"),
            ),
            identifier_used=identifier_used,
            external_id=record.get("externalRecordId") or record.get("external_record_id"),
        )
    return None


# ---------------------------------------------------------------------------
# RecordResolver
# ---------------------------------------------------------------------------


class RecordResolver:
    """Resolve one or more identifier strings to accessible LookupMatch objects.

    All results are:
    - Scoped to ``org_id`` (via catalog which uses user-scoped filter_options).
    - Filtered through user ACL (``get_knowledge_hub_node_access``).
    - Cross-connector: a Jira key found inside a Confluence doc resolves even
      when the agent scope is filtered to Confluence.
    """

    def __init__(
        self,
        graph_provider: IGraphDBProvider,
        catalog: ConnectorCatalog,
        org_id: str,
        user_id: str,
        user_key: str,
        folder_mime_types: list[str],
        agent_connector_ids: list[str] | None = None,
        connector_name_hint: str | None = None,
        frontend_url: str | None = None,
        excluded_app_ids: frozenset[str] = frozenset(),
        within_scope: Callable[[list[str]], Awaitable[set[str]]] | None = None,
    ) -> None:
        self._graph = graph_provider
        self._within_scope = within_scope
        # By identifier: the ids the user may open that ``within_scope`` left out, so the caller can say why.
        self.left_out: dict[str, list[str]] = {}
        self._excluded_app_ids = excluded_app_ids
        self._hub = KnowledgeHubService(
            logger=logger,
            graph_provider=graph_provider,
            excluded_app_ids=excluded_app_ids,
        )
        self._catalog = catalog
        self._org_id = org_id
        self._user_id = user_id
        self._user_key = user_key
        self._folder_mime_types = folder_mime_types
        # agent-scoped ids: tried first within each strategy for lower latency
        self._agent_ids: list[str] = agent_connector_ids or []
        self._connector_hint: str | None = (connector_name_hint or "").strip().upper() or None
        # Threaded into Record.to_llm_context() so relative `weburl` values
        # resolve against the deployment's real frontend instead of the
        # hardcoded localhost default (see entities.py::Record.to_llm_context).
        self._frontend_url = frontend_url

    # ------------------------------------------------------------------
    # Public entry point
    # ------------------------------------------------------------------

    async def resolve_many(self, identifiers: list[str]) -> LookupResult:
        """Resolve a list of identifier strings in parallel."""
        tasks = [self._resolve_one(ident) for ident in identifiers]
        per_ident = await asyncio.gather(*tasks, return_exceptions=True)

        matches: list[LookupMatch] = []
        ambiguous = False
        not_found: list[str] = []
        searched_connectors: dict[str, list[str]] = {}  # ident → type names searched

        seen_ids: set[str] = set()
        for ident, result in zip(identifiers, per_ident):
            if isinstance(result, PermissionVerificationUnavailableError):
                raise result                      # the scope could not be read: not the same as "not found"
            if isinstance(result, BaseException):
                logger.warning("resolve_one failed for %r: %s", ident, result)
                not_found.append(ident)
                continue

            candidates, searched = result
            searched_connectors[ident] = searched

            unique = [c for c in candidates if c.id not in seen_ids]
            for c in unique:
                seen_ids.add(c.id)

            if len(unique) > 1:
                ambiguous = True
                matches.extend(unique)
            elif unique:
                matches.extend(unique)
            else:
                not_found.append(ident)

        return LookupResult(
            matches=matches,
            ambiguous=ambiguous,
            not_found_identifiers=not_found,
            searched_connectors=searched_connectors,
        )

    # ------------------------------------------------------------------
    # Single-identifier resolution
    # ------------------------------------------------------------------

    async def _resolve_one(self, raw: str) -> tuple[list[LookupMatch], list[str]]:
        """Return (accessible matches, type-names searched) for one identifier."""
        raw = raw.strip()
        if not raw:
            return [], []

        ref = resolve_canonical_ref(raw)
        if ref is None:
            logger.debug("resolve_one(%r): no canonical ref produced", raw)
            return [], []

        logger.debug("resolve_one(%r): ref=%s/%s hint=%s", raw, ref.kind, ref.value, ref.connector_hint)
        matches, searched = await self._fetch_candidates(raw, ref)
        logger.debug("resolve_one(%r): %d match(es), searched=%s", raw, len(matches), searched)
        return matches, searched

    async def _admitted(self, raw: str, candidates: list[LookupMatch]) -> list[LookupMatch]:
        """The candidates the user may open and the turn may read."""
        gated = await self._gated(raw, candidates)
        inside = set(await self._in_scope([m.id for m in gated]))
        if left_out := [m.id for m in gated if m.id not in inside]:
            self.left_out.setdefault(raw, []).extend(left_out)
        return [m for m in gated if m.id in inside]

    async def _in_scope(self, ids: list[str]) -> list[str]:
        if self._within_scope is None or not ids:
            return ids
        inside = await self._within_scope(ids)
        return [i for i in ids if i in inside]

    async def _gated(self, raw: str, candidates: list[LookupMatch]) -> list[LookupMatch]:
        """The candidates the user may open (``get_knowledge_hub_node_access``), with gaps filled from the node."""
        gated: list[LookupMatch] = []
        for match in candidates:
            node = await self._graph.get_knowledge_hub_node_access(
                node_id=match.id,
                user_key=self._user_key,
                org_id=self._org_id,
                folder_mime_types=self._folder_mime_types,
            )
            if node and node.get("isPlaceholder") is True:
                # Listed for browsing, but not a record to open: the same answer as for one the user cannot read.
                logger.debug("resolve_one(%r): candidate %s is a placeholder", raw, match.id)
            elif node and await self._in_excluded_app(match.id):
                logger.debug("resolve_one(%r): candidate %s is switched-off demo data", raw, match.id)
            elif node:
                if not match.record_type:
                    match.record_type = node.get("recordType")
                if not match.connector_name:
                    match.connector_name = node.get("connector")
                if node.get("hideWeburl"):
                    # The node read carries the hide flag on every store; a URL-index row standing in does not.
                    match.web_url = None
                elif not match.web_url:
                    match.web_url = answered_link(
                        node.get("webUrl"), node.get("hideWeburl"), node.get("connector"), match.id,
                        connector_id=node.get("connectorId"),
                        is_record=node.get("nodeType") in (None, "record", "folder"),
                    )
                if not match.name:
                    match.name = node.get("name", "")
                gated.append(match)
            else:
                logger.debug(
                    "resolve_one(%r): candidate %s denied/missing by ACL", raw, match.id,
                )

        return gated

    async def _can_open(self, record_id: str) -> bool:
        """Whether the user may open ``record_id`` as ``_gated`` decides it, for a match the turn's scope left out.

        It only decides whether the miss is explained, so a check that fails answers False (the match reads as not
        found) instead of failing the lookup and its admitted matches.
        """
        try:
            node = await self._graph.get_knowledge_hub_node_access(
                node_id=record_id, user_key=self._user_key, org_id=self._org_id,
                folder_mime_types=self._folder_mime_types,
            )
            return bool(node) and node.get("isPlaceholder") is not True and not await self._in_excluded_app(record_id)
        except Exception as exc:
            log_failure(logger, "lookup.left_out_check_failed", exc, include_error_text=False)
            return False

    async def _in_excluded_app(self, record_id: str) -> bool:
        if not self._excluded_app_ids:
            return False
        doc = await self._graph.get_document(record_id, CollectionNames.RECORDS.value)
        return bool(doc) and doc.get("connectorId") in self._excluded_app_ids

    async def _fetch_candidates(
        self, raw: str, ref: CanonicalRef
    ) -> tuple[list[LookupMatch], list[str]]:
        """Walk the strategy table for *ref*; return (admitted matches, searched-type-names).

        Each strategy's candidates pass the access gate and the turn's scope before the walk stops, so a record
        the user may not open, or the turn may not read, neither ends the walk early nor shortens the searched
        trail: it reads exactly as one that does not exist.
        """
        is_url = raw.startswith(("http://", "https://"))
        strategies = STRATEGY_TABLE.get(ref.kind, [])

        # Merge the caller's connector_name_hint into the ref hint
        effective_hint = self._connector_hint or ref.connector_hint

        all_matches: list[LookupMatch] = []
        searched_types: list[str] = []

        for strategy in strategies:
            if is_url and strategy.connector_types and ref.connector_hint not in strategy.connector_types:
                continue  # An address names its source: a ticket of another one may have the same key.
            connectors = self._resolve_connectors(strategy, effective_hint)
            if strategy.connector_types is not None and not connectors:
                # Typed strategy but no matching connectors in catalog — skip
                continue

            type_label = (
                "record id" if strategy.method == "record_id"
                else "/".join(sorted(strategy.connector_types)) if strategy.connector_types
                else "all"
            )
            searched_types.append(type_label)

            matches = await self._execute_strategy(strategy.method, connectors, ref, raw)
            all_matches.extend(await self._admitted(raw, matches))
            if all_matches:
                break  # first strategy with an accessible match wins

        # Universal URL fallback: if input was a URL and nothing found yet
        if is_url and not all_matches and ref.kind != RefKind.WEB_URL:
            searched_types.append("weburl-fallback")
            url_matches = await self._by_weburl(ref.value if ref.kind == RefKind.WEB_URL else raw)
            all_matches.extend(await self._admitted(raw, url_matches))

        # A KB upload has no source key: the key or title it is about is in its name.
        kbs = [c for c in self._catalog.connectors if c.type == Connectors.KNOWLEDGE_BASE.value]
        if kbs and not is_url and not all_matches:
            searched_types.append(Connectors.KNOWLEDGE_BASE.value)
            # Already limited to the turn's scope, before the match cap.
            all_matches.extend(await self._gated(raw, await self._by_kb_name(ref.value, kbs, raw)))

        return all_matches, searched_types

    def _resolve_connectors(
        self, strategy: LookupStrategy, hint: str | None,
    ) -> list[ConnectorInfo]:
        """Return catalog connectors for *strategy*, with agent ids sorted first."""
        from .catalog import _types_overlap as _to

        types_filter = strategy.connector_types  # frozenset | None
        hint_for_filter = hint if hint else None

        if types_filter is None:
            # "all connectors" — apply hint only (hint narrows but never dead-ends)
            return self._catalog.filter(
                hint=hint_for_filter,
                prefer_ids=self._agent_ids,
            )

        # Type-restricted strategy: first restrict to the required types,
        # then optionally narrow by the hint.
        all_sorted = self._catalog.filter(prefer_ids=self._agent_ids)
        by_type = [c for c in all_sorted if any(_to(c.type, t) for t in types_filter)]

        if hint_for_filter:
            narrowed = [c for c in by_type if _to(c.type, hint_for_filter) or _to(c.name, hint_for_filter)]
            by_type = narrowed if narrowed else by_type  # widen if hint matches nothing

        return by_type

    # ------------------------------------------------------------------
    # Strategy executors
    # ------------------------------------------------------------------

    async def _execute_strategy(
        self,
        method: str,
        connectors: list[ConnectorInfo],
        ref: CanonicalRef,
        raw: str,
    ) -> list[LookupMatch]:
        if method == "record_id":
            return await self._by_record_id(ref.value, raw)
        if method == "issue_key":
            return await self._by_issue_key(ref.value, connectors, raw)
        if method == "linear_key":
            return await self._by_issue_key(ref.value, connectors, raw, workspace=_workspace(raw))
        if method == "external_id":
            return await self._by_external_id(ref.value, connectors, raw)
        if method == "weburl":
            return await self._by_weburl(ref.value if ref.kind == RefKind.WEB_URL else raw)
        if method == "slack_ts":
            return await self._by_slack_ts(ref, connectors)
        return []

    async def _match(self, rec: Any, raw: str) -> LookupMatch | None:  # noqa: ANN401
        """``rec`` as a match, once its source metadata may be shown."""
        await prepare_shown_fields([rec])
        return _record_to_match(rec, raw, self._frontend_url)

    async def _by_record_id(self, record_id: str, raw: str) -> list[LookupMatch]:
        """``get_record_by_id``; the connector hint never narrows an exact id, the catalog and the ACL gate still bound it."""
        try:
            rec = await self._graph.get_record_by_id(record_id)
        except Exception as exc:
            logger.debug("_by_record_id(%r): %s", record_id, error_text(exc))
            return []
        # A provider answers a ``Record``; a dict row (its raw form) is held to the catalog the same way.
        connector_id = rec.connector_id if isinstance(rec, Record) else rec.get("connectorId") if isinstance(rec, dict) else None
        if connector_id not in set(self._catalog.connector_ids()):
            return []
        m = await self._match(rec, raw)
        return [m] if m and m.id else []

    async def _by_kb_name(
        self, name_part: str, kbs: list[ConnectorInfo], raw: str,
    ) -> list[LookupMatch]:
        """Records of ``kbs`` the user can open whose name holds ``name_part``
        as a whole token (``2019-04-02_HELP-3307-printer-jam.md`` for HELP-3307)."""
        ids: list[str] = []
        for page_number in range(1, _KB_NAME_SEARCH_PAGES + 1):
            page = await self._hub.get_nodes(
                user_id=self._user_id,
                org_id=self._org_id,
                q=name_part,
                connector_ids=[kb.id for kb in kbs],
                node_types=[NodeType.RECORD.value],
                page=page_number,
                limit=_KB_NAME_SEARCH_LIMIT,
                sort_by="name",
                sort_order="asc",
                flattened=True,
            )
            named = [item.id for item in page.items if _holds_token(item.name, name_part)]
            inside = await self._in_scope(named)
            if left_out := [i for i in named if i not in inside and await self._can_open(i)]:
                self.left_out.setdefault(raw, []).extend(left_out)
            ids += inside
            if len(ids) >= _KB_NAME_MATCH_LIMIT or not (page.pagination and page.pagination.hasNext):
                break
        found = await asyncio.gather(*(self._by_record_id(i, raw) for i in ids[:_KB_NAME_MATCH_LIMIT]))
        return [m for matches in found for m in matches]

    async def _typed(self, rec: Record) -> Record:
        """Swap a base ``Record`` for its typed subclass when it has one.

        ``get_record_by_external_id`` returns a base ``Record`` on every graph
        provider, ``get_record_by_issue_key`` on most, so its
        ``to_llm_context()`` carries no type-specific fields: a pull request
        looked up by URL showed no merge state, a ticket no status.
        ``get_record_by_id`` joins the type document. Same id, so the caller's
        ACL gate is unchanged; on any miss the base record is kept, as before.
        """
        if type(rec) is not Record or not rec.id:
            return rec
        record_type = rec.record_type.value if rec.record_type else None
        # Types with no type collection have nothing to add, and
        # get_record_by_id answers None for them.
        if record_type not in RECORD_TYPE_COLLECTION_MAPPING:
            return rec
        try:
            typed = await self._graph.get_record_by_id(rec.id)
        except Exception as exc:
            logger.debug("_typed(%r): %s", rec.id, error_text(exc))
            return rec
        return typed if isinstance(typed, Record) and typed.id == rec.id else rec

    async def _by_issue_key(
        self, key: str, connectors: list[ConnectorInfo], raw: str, *, workspace: tuple[str, str] | None = None,
    ) -> list[LookupMatch]:
        """``get_record_by_issue_key``: the ticket whose webUrl names the key (Jira's /browse/{key}, Linear's /issue/{key}).
        ``workspace``: only a ticket stored there. Two workspaces, or a tracker of another kind, may use the same key, and an
        address must not answer with a ticket of another one."""
        if not connectors:
            return []
        tasks = [self._graph.get_record_by_issue_key(c.id, key) for c in connectors]
        results = await gather_with_concurrency(GRAPH_FANOUT_CONCURRENCY, *tasks, return_exceptions=True)
        matches = []
        for i, rec in enumerate(results):
            if isinstance(rec, Exception):
                logger.debug("_by_issue_key(%r): connector %s raised: %s", key, connectors[i].id, rec)
                continue
            if workspace is not None and _workspace(_stored_address(rec)) != workspace:
                continue
            m = await self._match(await self._typed(rec), raw)
            if m and m.id:
                matches.append(m)
        return matches

    async def _by_external_id(
        self, external_id: str, connectors: list[ConnectorInfo], raw: str
    ) -> list[LookupMatch]:
        """``get_record_by_external_id`` across the given connectors, for each form the id may be stored in."""
        if not connectors:
            return []
        tasks = [
            self._graph.get_record_by_external_id(c.id, form)
            for form in external_id_forms(external_id)
            for c in connectors
        ]
        results = await gather_with_concurrency(GRAPH_FANOUT_CONCURRENCY, *tasks, return_exceptions=True)
        matches = []
        for rec in results:
            if isinstance(rec, Exception) or rec is None:
                continue
            m = await self._match(await self._typed(rec), raw)
            if m and m.id:
                matches.append(m)
        return matches

    async def _by_weburl(self, weburl: str) -> list[LookupMatch]:
        """Every live record stored under the URL (``get_records_by_weburls``), normalized first, then raw.

        Several connectors can sync one page, each to its own record. All of them go to the
        caller's ACL gate: one record picked for the whole org could be a copy the user cannot
        open while another copy is readable.
        """
        normalized = normalize_weburl(weburl)
        candidates_to_try = [normalized]
        if normalized != weburl:
            candidates_to_try.append(weburl)

        for url in candidates_to_try:
            try:
                rows = await self._graph.get_records_by_weburls([url], self._org_id, per_address=_WEBURL_MATCH_LIMIT)
            except Exception as exc:
                logger.debug("_by_weburl(%r): %s", url, error_text(exc))
                continue
            found = await gather_with_concurrency(
                GRAPH_FANOUT_CONCURRENCY,
                *(self._weburl_match(row, weburl) for row in rows if row.get("id")),
                return_exceptions=True,
            )
            # One copy that cannot be built must not hide the others: the whole URL would read as not found.
            for failure in (f for f in found if isinstance(f, BaseException)):
                logger.debug("_by_weburl(%r): a record could not be read: %s", url, failure)
            matches = [m for m in found if isinstance(m, LookupMatch) and m.id]
            if matches:
                return matches
        return []

    async def _weburl_match(self, row: dict[str, Any], weburl: str) -> LookupMatch | None:
        """The typed record of a URL row, else its base record, else the row itself.

        Only a read of the row's own id may stand in for it: the caller's ACL gate runs on that id.
        """
        record_id = str(row["id"])
        typed = [m for m in await self._by_record_id(record_id, weburl) if m.id == record_id]
        if typed:
            return typed[0]
        base: Record | None = None
        try:
            doc = await self._graph.get_document(record_id, CollectionNames.RECORDS.value)
            base = Record.from_arango_base_record(doc) if doc else None
        except Exception as exc:
            logger.debug("_weburl_match(%r): %s", record_id, error_text(exc))
        if base is not None and base.id == record_id:
            return await self._match(base, weburl)
        return await self._match(row, weburl)

    async def _by_slack_ts(
        self, ref: CanonicalRef, connectors: list[ConnectorInfo]
    ) -> list[LookupMatch]:
        """``find_slack_burst_record_by_ts`` across Slack-type connectors.

        Channel messages are grouped into records under the channel's group id.
        Thread replies are grouped under the thread's own group,
        ``thread_<channel>_<thread_ts>`` (see the Slack connectors'
        ``_build_thread_burst_record``), so a reply's permalink, which names
        its thread, is looked up in that thread's group only. The channel is
        not searched for a reply: a channel burst whose time window happens to
        cover the reply's timestamp would be the wrong record. A miss falls
        through to the webUrl fallback in ``_fetch_candidates``, which finds
        a reply stored on its own (those have ``startTs == endTs``, which the
        provider query skips). Links without ``thread_ts``, and the thread's
        first message (``thread_ts == ts``), are looked up in the channel.
        """
        if not connectors:
            logger.debug("No Slack connectors in catalog — skipping Slack ts lookup")
            return []
        channel_id = ref.channel_id or ""
        if ref.thread_ts and ref.thread_ts != ref.value:
            group_id = f"thread_{channel_id}_{ref.thread_ts}"
        else:
            group_id = channel_id

        tasks = [
            self._graph.find_slack_burst_record_by_ts(
                connector_id=c.id,
                channel_id=group_id,
                ts=ref.value,
            )
            for c in connectors
        ]
        results = await gather_with_concurrency(GRAPH_FANOUT_CONCURRENCY, *tasks, return_exceptions=True)
        matches = []
        for rec in results:
            if isinstance(rec, Exception) or rec is None:
                continue
            m = await self._match(rec, ref.value)
            if m and m.id:
                matches.append(m)
        return matches
