"""GraphNavigator: node → NavigationView.

Wraps KnowledgeHubService (for children + breadcrumbs) and IGraphDBProvider
(for node-access gate and linked records). No FastAPI coupling.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException

from app.config.constants.arangodb import (
    FOLDER_MIME_TYPES,
    RecordRelations,
    RecordTypes,
)
from app.connectors.core.base.source_metadata import prepare_shown_fields
from app.connectors.sources.localKB.api.knowledge_hub_models import OriginType
from app.connectors.sources.localKB.handlers.knowledge_hub_service import (
    MAX_PAGE_WALK,
    KnowledgeHubService,
)
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.models.entities import (
    answered_link,
    learn_app_types,
    link_source_of,
    record_page,
    shown_web_url,
)
from app.services.graph_db.common.containment import CONTAINMENT_RELATIONS
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from app.utils.error_class import error_text
from app.utils.mail_thread import ThreadMail, mail_thread
from app.utils.time_conversion import format_epoch_ms_for_llm

from .models import (
    EARLIER_IN_THREAD,
    LATER_IN_THREAD,
    NavigationView,
    NodeRef,
    NodeRow,
    PaginationInfo,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.config.configuration_service import ConfigurationService
    from app.connectors.sources.localKB.api.knowledge_hub_models import (
        KnowledgeHubNodesResponse,
    )

logger = logging.getLogger(__name__)


class ListingFailedError(RuntimeError):
    """The listing under a node did not complete. Rendered as an empty listing, it read as "(no children)"."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def cursor_keeps_to(response: KnowledgeHubNodesResponse, source_ids: list[str]) -> bool:
    """Whether a page read by cursor stayed inside ``source_ids``. The cursor's own
    filters decide the page, so one issued for wider sources must not resume here."""
    applied = getattr(getattr(response, "filters", None), "applied", None)
    issued = getattr(applied, "connectorIds", None)
    return bool(issued) and set(issued) <= set(source_ids)


def cursor_keeps_origins(response: KnowledgeHubNodesResponse, origins: list[str]) -> bool:
    """Whether a page read by cursor stayed inside ``origins``: a cursor issued to a listing of every origin must not
    resume one narrowed to collections or to connectors."""
    applied = getattr(getattr(response, "filters", None), "applied", None)
    issued = getattr(applied, "origins", None)
    return bool(issued) and set(issued) <= set(origins)


def _bound(value: object, key: str) -> int | None:
    found = value.get(key) if isinstance(value, dict) else getattr(value, key, None)
    return found if isinstance(found, int) and not isinstance(found, bool) else None


def cursor_keeps_dates(
    response: KnowledgeHubNodesResponse,
    created_at: dict[str, int | None] | None,
    updated_at: dict[str, int | None] | None,
) -> bool:
    """Whether a page read by cursor stayed inside these date bounds (``get_nodes``' ``created_at``/``updated_at``).
    The cursor's own filters decide the page, so one issued without the bounds, or with wider ones, must not resume
    where they hold."""
    applied = getattr(getattr(response, "filters", None), "applied", None)
    for wanted, issued in ((created_at, getattr(applied, "createdAt", None)), (updated_at, getattr(applied, "updatedAt", None))):
        if not wanted:
            continue
        after, before = wanted.get("gte"), wanted.get("lte")
        issued_after, issued_before = _bound(issued, "gte"), _bound(issued, "lte")
        if after is not None and (issued_after is None or issued_after < after):
            return False
        if before is not None and (issued_before is None or issued_before > before):
            return False
    return True


def cursor_page_held_to_dates(
    response: KnowledgeHubNodesResponse,
    created_at: dict[str, int | None] | None,
    updated_at: dict[str, int | None] | None,
    *,
    root: bool = False,
) -> bool:
    """Whether a page read by cursor may be shown in a turn held to these dates: its cursor kept them, or the page is
    a root listing of apps alone, which the dates never bound. A cursor resumes its own listing whatever the call asks
    for, so the page, not the call, decides: one issued in an undated turn must not list records past the dates."""
    if cursor_keeps_dates(response, created_at, updated_at):
        return True
    items = response.items or []
    if not items:
        # A root listing's (``root``) last page may be empty (its last apps went between reads): it lists nothing and
        # offers no further page. Any other empty page of a cursor issued outside the dates is still refused.
        pagination = getattr(response, "pagination", None)
        return root and not getattr(pagination, "hasNext", False) and not getattr(pagination, "nextCursor", None)
    return all(getattr(item.nodeType, "value", item.nodeType) == "app" for item in items)


# Every relation that is not containment: the "Related" section.
_CROSS_REF_RELATIONS = [
    r.value for r in RecordRelations if r.value not in CONTAINMENT_RELATIONS
]

# Beside a listed mail thread: its SIBLING links name some of the same mails.
_LINKS_BESIDE_A_THREAD = [r for r in _CROSS_REF_RELATIONS if r != RecordRelations.SIBLING.value]
_MAIL_TYPES = frozenset({RecordTypes.MAIL.value, RecordTypes.GROUP_MAIL.value})
# Mails listed on each side of an opened mail; the rest are reached by opening the last one listed.
_THREAD_REACH = 5

_MAX_RELATED = 10
_MIN_LIMIT = 50
_MAX_LIMIT = 200
_MAX_DEPTH = 3


def _node_ref(
    node_id: str,
    name: str,
    node_type: str,
    sub_type: str | None = None,
) -> NodeRef:
    return NodeRef(
        id=node_id,
        name=name,
        node_type=node_type,
        sub_type=sub_type,
        is_record=node_type in ("record", "folder"),
    )


def _node_item_to_row(item: Any) -> NodeRow:
    """Convert a NodeItem (from KnowledgeHubService) to a NodeRow."""
    node_type = getattr(item, "nodeType", None)
    if hasattr(node_type, "value"):
        node_type = node_type.value
    sub_type = (
        getattr(item, "recordType", None)
        or getattr(item, "recordGroupType", None)
        or getattr(item, "connector", None)
    )

    detail_parts = []
    size = getattr(item, "sizeInBytes", None)
    if size:
        detail_parts.append(f"{size // 1024} KB" if size >= 1024 else f"{size} B")
    status = getattr(item, "indexingStatus", None)
    if status and status != "COMPLETED":
        detail_parts.append(status)

    # `createdAt`/`updatedAt` on NodeItem are already the projected source
    # timestamps (KnowledgeHubService._doc_to_node_item / the graph
    # provider's coalescing expressions prefer sourceCreatedAtTimestamp for
    # connector records). 0 is the "missing" sentinel used when a doc has no
    # timestamp at all — treat it as None so we don't render 1970-01-01.
    created_at = getattr(item, "createdAt", None) or None
    updated_at = getattr(item, "updatedAt", None) or None

    return NodeRow(
        id=item.id,
        name=item.name,
        node_type=node_type or "record",
        sub_type=sub_type,
        is_record=node_type in ("record", "folder"),
        is_placeholder=getattr(item, "isPlaceholder", None) is True,
        has_children=getattr(item, "hasChildren", False),
        detail=", ".join(detail_parts) or None,
        web_url=getattr(item, "webUrl", None),
        indexing_status=status,
        source_created_at=created_at,
        source_modified_at=updated_at,
        upload_dated=getattr(item, "origin", None) == OriginType.COLLECTION.value and node_type == "record",
    )


def _linked_dict_to_row(d: dict[str, Any]) -> NodeRow:
    """Convert a get_linked_records dict to a NodeRow."""
    return NodeRow(
        id=d.get("id", ""),
        name=d.get("name", ""),
        node_type="record",
        sub_type=d.get("recordType"),
        is_record=True,
        has_children=d.get("hasChildren", False),
        detail=d.get("relationshipType"),
        web_url=answered_link(d.get("webUrl"), d.get("hideWeburl"), d.get("connectorName"), d.get("id"),
                              connector_id=d.get("connectorId")),
        indexing_status=d.get("indexingStatus"),
    )


def _thread_mail_to_row(mail: ThreadMail, detail: str) -> NodeRow:
    facts = [
        f"From: {mail.sender}" if mail.sender else None,
        f"Sent: {format_epoch_ms_for_llm(mail.sent_at)}" if mail.sent_at else None,
    ]
    return NodeRow(
        id=mail.id,
        name=mail.name,
        node_type="record",
        sub_type=mail.record_type,
        is_record=True,
        has_children=False,
        detail=detail,
        web_url=record_page(mail.id),
        indexing_status=mail.indexing_status,
        context_summary=", ".join(fact for fact in facts if fact) or None,
    )


def _within(value: int, bounds: dict[str, int | None] | None) -> bool:
    after, before = (bounds or {}).get("gte"), (bounds or {}).get("lte")
    return (after is None or value >= after) and (before is None or value <= before)


def _condensed_summary(context_block: str) -> str | None:
    """Extract type-specific metadata from a ``Record.to_llm_context()``
    block into one comma-joined line.

    Primary path: ``* Field: value`` lines (status, assignee, priority, …)
    produced by TicketRecord, MailRecord, MessageRecord, etc.

    Fallback: ``Summary: …`` from semantic metadata — covers record types
    without ``*`` lines (WebpageRecord, base Record, FileRecord without
    extension).
    """
    parts = [
        line[2:].strip()
        for line in context_block.splitlines()
        if line.startswith("* ")
    ]
    if parts:
        return ", ".join(parts)

    for line in context_block.splitlines():
        if line.startswith("Summary: "):
            summary = line[len("Summary: "):].strip()
            if len(summary) > 150:
                summary = summary[:147] + "..."
            return summary
    return None


class GraphNavigator:
    """Navigate from a node_id to a NavigationView.

    Depends only on:
    - KnowledgeHubService (stateless, constructed per call)
    - IGraphDBProvider (for get_knowledge_hub_node_access + get_linked_records)
    """

    def __init__(
        self,
        graph_provider: IGraphDBProvider,
        user_id: str,
        user_key: str,
        org_id: str,
        frontend_url: str | None = None,
        excluded_app_ids: frozenset[str] = frozenset(),
        config_service: ConfigurationService | None = None,
    ) -> None:
        self._graph = graph_provider
        self._user_id = user_id
        self._user_key = user_key
        self._org_id = org_id
        self._frontend_url = frontend_url
        self._excluded_app_ids = excluded_app_ids
        self._service = KnowledgeHubService(
            logger=logger,
            graph_provider=graph_provider,
            excluded_app_ids=excluded_app_ids,
            # Signs the cursors a page hands out; without it pages go by number only.
            config_service=config_service,
        )

    async def _context_block(self, node_id: str) -> str | None:
        """`Record.to_llm_context()` for an already-authorized record node.

        `get_knowledge_hub_node_access` returns identity and indexing state
        only, so without this a ticket node shows no status, assignee or
        priority — the fields a question about it usually turns on. Degrades
        to None rather than failing navigation.

        Call only AFTER the node-access gate has passed: this read is not
        itself permission-filtered.
        """
        try:
            record = await self._graph.get_record_by_id(record_id=node_id)
        except Exception as e:
            logger.warning("get_record_by_id failed for %s: %s", node_id, error_text(e))
            return None
        if record is None:
            return None
        await prepare_shown_fields([record])
        try:
            block = record.to_llm_context(frontend_url=self._frontend_url)
        except Exception as e:
            logger.warning("to_llm_context failed for %s: %s", node_id, error_text(e))
            return None
        # A provider that hands back something other than a typed Record
        # must not take the whole navigation down with it.
        return block if isinstance(block, str) else None

    async def _thread_rows(
        self,
        node_id: str,
        dates: tuple[dict[str, int | None] | None, dict[str, int | None] | None] | None,
        within: Callable[[list[str]], Awaitable[set[str]]] | None,
    ) -> list[NodeRow]:
        """The mails before and after an opened mail in its thread, oldest first, inside ``dates`` (the turn's).

        A thread that cannot be read leaves the mail's links, as before; an access check that cannot answer raises.
        """
        try:
            mails = await mail_thread(self._graph, node_id, self._org_id, self._user_id, within=within)
        except (PermissionVerificationUnavailableError, HTTPException):  # HTTPException: the API's own ``within``
            raise
        except Exception as e:
            logger.error("Mail thread read failed for %s: %s", node_id, error_text(e), exc_info=True)
            return []
        created, modified = dates or (None, None)
        opened = next((i for i, mail in enumerate(mails) if mail.id == node_id), 0)
        earlier = [m for m in mails[:opened] if _within(m.sent_at, created) and _within(m.modified_at, modified)]
        later = [m for m in mails[opened + 1:] if _within(m.sent_at, created) and _within(m.modified_at, modified)]
        rows = [
            *(_thread_mail_to_row(m, EARLIER_IN_THREAD) for m in earlier[-_THREAD_REACH:]),
            *(_thread_mail_to_row(m, LATER_IN_THREAD) for m in later[:_THREAD_REACH]),
        ]
        if len(earlier) > _THREAD_REACH:
            rows[0].detail = f"{EARLIER_IN_THREAD}; open it for the mails before it"
        if len(later) > _THREAD_REACH:
            rows[-1].detail = f"{LATER_IN_THREAD}; open it for the mails after it"
        return rows

    def _enrich_rows_from_typed_records(
        self,
        rows: list[NodeRow],
        typed_records: dict[str, Any],
    ) -> None:
        """Enrich rows from typed Records fetched alongside get_nodes().

        Fills gaps left by the NodeItem projection: ``web_url`` (when the
        AQL didn't carry it but the record doc does), ``source_modified_at``,
        and ``context_summary`` (type-specific ``* Field: value`` lines
        or ``Summary:`` from semantic metadata).
        """
        for row in rows:
            if not row.is_record or row.id not in typed_records:
                continue
            record = typed_records[row.id]
            if not row.web_url and getattr(record, "weburl", None):
                row.web_url = shown_web_url(record.weburl, getattr(record, "hide_weburl", False),
                                            link_source_of(record), row.id, self._frontend_url,
                                            connector_id=getattr(record, "connector_id", None))
            if not row.source_modified_at and getattr(record, "source_updated_at", None):
                row.source_modified_at = record.source_updated_at
            try:
                block = record.to_llm_context(frontend_url=self._frontend_url)
            except Exception:
                continue
            if isinstance(block, str):
                summary = _condensed_summary(block)
                if summary:
                    row.context_summary = summary

    async def navigate(
        self,
        node_id: str | None = None,
        name_filter: str | None = None,
        page: int = 1,
        limit: int = 50,
        connector_ids: list[str] | None = None,
        record_group_ids: list[str] | None = None,
        depth: int = 1,
        created_at: dict[str, int | None] | None = None,
        updated_at: dict[str, int | None] | None = None,
        node_types: list[str] | None = None,
        app_names: dict[str, str] | None = None,
        cursor: str | None = None,
        author_ids: list[str] | None = None,
        *,
        everywhere: bool = False,
        cursor_dates: tuple[dict[str, int | None] | None, dict[str, int | None] | None] | None = None,
        related_dates: tuple[dict[str, int | None] | None, dict[str, int | None] | None] | None = None,
        thread_within: Callable[[list[str]], Awaitable[set[str]]] | None = None,
        origins: list[str] | None = None,
    ) -> NavigationView:
        """Build a NavigationView for the given node.

        node_id=None → root (list of connected apps).
        depth == 1 lists the direct children (browse mode, cursor paged);
        depth > 1 fetches descendants up to `depth` levels via
        get_nodes(flattened=True, depth=...).

        `created_at`/`updated_at` are optional `{"gte": epoch_ms|None,
        "lte": epoch_ms|None}` filters on the child's source timestamps.

        `cursor` is a previous page's `next_cursor`: it decides the page, the
        filters and the sort, and `page` is ignored.

        `author_ids` lists only records below the node, at any depth, an
        author of which is one of these graph nodes (the listing's `authorIds`
        filter); `depth` then bounds nothing. It may not be empty or hold a
        blank id: the listing reads those as no author filter.

        `cursor_dates` (`created_at`, `updated_at`): bounds a page read by
        cursor must have been issued inside (the turn's dates); a cursor
        issued without them is refused.

        `related_dates` (`created_at`, `updated_at`): bounds the opened
        record's linked records are read inside (the turn's dates), in the
        store's read before its cut. None: read as without dates.

        `thread_within`: of an opened mail's thread, the ids the caller may
        name (`mail_thread`'s `within`). None: all the user can open.
        """
        if author_ids is not None and (not author_ids or not all(isinstance(i, str) and i.strip() for i in author_ids)):
            raise ValueError("author_ids must name at least one author")
        limit = min(max(_MIN_LIMIT, limit), _MAX_LIMIT)
        page = max(1, page)
        depth = min(max(1, depth), _MAX_DEPTH)
        if page > MAX_PAGE_WALK and not cursor:
            raise ListingFailedError(
                f"Page {page} is past the last page reached by number ({MAX_PAGE_WALK}). Pass the cursor "
                "printed with a previous page to go further; a larger limit "
                f"(up to {_MAX_LIMIT}) or a created or modified date range also reaches the children in fewer pages.",
                400,
            )

        current: NodeRef | None = None
        breadcrumbs: list[NodeRef] = []
        web_url: str | None = None
        indexing_status: str | None = None
        connector: str | None = None
        related: list[NodeRow] = []
        context_block: str | None = None

        # ── Resolve the node being opened ──────────────────────────────
        parent_type: str | None = None

        if node_id:
            node_info = await self._graph.get_knowledge_hub_node_access(
                node_id=node_id,
                user_key=self._user_key,
                org_id=self._org_id,
                folder_mime_types=FOLDER_MIME_TYPES,
            )
            if node_info is None:
                # App nodes may fail the strict role check but still be
                # reachable via the caller's connector_ids scope.
                if connector_ids and node_id in connector_ids:
                    parent_type = "app"
                    current = _node_ref(
                        node_id,
                        (app_names or {}).get(node_id, node_id),
                        "app",
                    )
                else:
                    return NavigationView(
                        current=None,
                        breadcrumbs=[],
                        rows=[],
                        related=[],
                        pagination=None,
                        web_url=None,
                        indexing_status=None,
                        connector=None,
                    )
            elif await self._service._belongs_to(node_id, node_info["nodeType"], self._excluded_app_ids):
                # Switched-off demo data: as if the node were not there.
                return NavigationView(
                    current=None, breadcrumbs=[], rows=[], related=[], pagination=None,
                    web_url=None, indexing_status=None, connector=None,
                )
            else:
                parent_type = node_info["nodeType"]
                current = _node_ref(
                    node_id,
                    node_info["name"],
                    node_info["nodeType"],
                    node_info.get("subType"),
                )
                # The catalog may not have learned this app (a failed or earlier lookup), and the link is fixed here.
                await learn_app_types(self._graph, [node_info.get("connectorId")])
                web_url = answered_link(
                    node_info.get("webUrl"), node_info.get("hideWeburl"), node_info.get("connector"), node_id,
                    connector_id=node_info.get("connectorId"), is_record=node_info["nodeType"] in ("record", "folder"),
                )
                indexing_status = node_info.get("indexingStatus")
                connector = node_info.get("connector")

        # Breadcrumbs and record metadata only on page 1 to save tokens. The
        # breadcrumbs are the placement trail the listing computes for this
        # user: the raw hierarchy would name ancestors they cannot open.
        # A cursor page is never the first one.
        first_page = page == 1 and not cursor
        crumbs_wanted = first_page and node_id is not None

        # ── Fetch children via unified get_nodes() ────────────────────
        nodes = self._service.get_nodes(
            user_id=self._user_id,
            org_id=self._org_id,
            parent_id=node_id,
            parent_type=parent_type,
            page=page,
            limit=limit,
            q=name_filter if name_filter else None,
            connector_ids=connector_ids,
            record_group_ids=record_group_ids,
            origins=origins,
            created_at=created_at,
            updated_at=updated_at,
            # An Author filter lists records from the whole subtree, as the listing's own Author filter does: a depth
            # bound would cut it to the levels the browse reaches (none below the Apps at the root).
            # everywhere: a name search over everything the caller may open, at any depth.
            flattened=True if author_ids or everywhere else depth > 1,
            depth=None if author_ids or everywhere else depth,
            include_typed_records=True,
            node_types=node_types,
            include=["breadcrumbs"] if crumbs_wanted else None,
            cursor=cursor,
            **({"author_ids": author_ids} if author_ids is not None else {}),
        )
        # Gathered so the extra record read costs no extra latency.
        if crumbs_wanted and parent_type in ("record", "folder"):
            response, context_block = await asyncio.gather(nodes, self._context_block(node_id))
        else:
            response = await nodes
        if not response.success:
            raise ListingFailedError(response.error or "The listing did not complete.", response.errorCode)
        if cursor and connector_ids and not cursor_keeps_to(response, connector_ids):
            # The cursor's own filters decide the page, so one issued for wider sources must not resume here.
            raise ListingFailedError("Invalid cursor: issued for a different listing", 400)
        if cursor and origins and not cursor_keeps_origins(response, origins):
            raise ListingFailedError("Invalid cursor: issued for a different listing", 400)
        root = node_id is None and depth == 1 and not author_ids and not everywhere
        if cursor and cursor_dates and not cursor_page_held_to_dates(response, *cursor_dates, root=root):
            # A cursor issued outside the turn's dates would list what they leave out.
            raise ListingFailedError("Invalid cursor: issued for a different listing", 400)
        if crumbs_wanted:
            breadcrumbs = [
                _node_ref(crumb.id, crumb.name, crumb.nodeType, crumb.subType)
                for crumb in (response.breadcrumbs or [])
                if crumb.id and crumb.id != node_id
            ]

        rows: list[NodeRow] = [_node_item_to_row(item) for item in (response.items or [])]

        # Populate row.level for depth>1 traversals so the LLM sees nesting
        if depth > 1 and rows:
            record_ids = [row.id for row in rows if row.is_record]
            if record_ids:
                depth_map = await self._graph.get_node_depths_batch(
                    parent_id=node_id,
                    node_ids=record_ids,
                    max_depth=depth,
                    parent_type=parent_type,
                )
                for row in rows:
                    if row.id in depth_map:
                        row.level = depth_map[row.id]

        pag_raw = response.pagination
        pagination: PaginationInfo | None = None
        if pag_raw:
            pagination = PaginationInfo(
                # A page reached by cursor has no number: after a short page, one worked out from its position would be wrong.
                page=None if cursor else pag_raw.page,
                start_index=pag_raw.startIndex,
                limit=pag_raw.limit,
                total=pag_raw.totalItems,
                total_capped=pag_raw.totalCapped,
                has_next=pag_raw.hasNext,
                has_prev=pag_raw.hasPrev,
                next_cursor=pag_raw.nextCursor,
            )

        # Enrich rows with typed record context
        if response.typed_records:
            await prepare_shown_fields(response.typed_records.values())
            self._enrich_rows_from_typed_records(rows, response.typed_records)

        # ── Linked records (page 1, record/folder nodes only) ──────────
        if first_page and node_id and parent_type in ("record", "folder"):
            if current and current.sub_type in _MAIL_TYPES:
                related = await self._thread_rows(node_id, related_dates, thread_within)
            try:
                linked = await self._graph.get_linked_records(
                    record_id=node_id,
                    org_id=self._org_id,
                    user_key=self._user_key,
                    relation_types=_LINKS_BESIDE_A_THREAD if related else _CROSS_REF_RELATIONS,
                    limit=_MAX_RELATED,
                    **({"created_at": related_dates[0], "updated_at": related_dates[1]} if related_dates else {}),
                )
                # The link rule reads each record's app.
                await learn_app_types(self._graph, [d.get("connectorId") for d in linked])
                related += [_linked_dict_to_row(d) for d in linked if d.get("id")]
            except PermissionVerificationUnavailableError:
                # Fail closed like the listing itself: an unanswerable access
                # check must not look like "no linked records".
                raise
            except Exception as e:
                logger.error("get_linked_records failed for %s: %s", node_id, error_text(e), exc_info=True)

        return NavigationView(
            cursor_after=response.cursor_after,
            depth=depth,
            direct=depth == 1 and not author_ids and not everywhere,
            current=current,
            breadcrumbs=breadcrumbs,
            rows=rows,
            related=related,
            pagination=pagination,
            web_url=web_url,
            indexing_status=indexing_status,
            connector=connector,
            context_block=context_block,
            preparing=getattr(response, "preparing", None) is True,
        )
