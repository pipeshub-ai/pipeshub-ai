"""Knowledge graph listing operation.

Extracted from KnowledgeHub.list_files and updated to:
- Accept ``source_ids`` instead of the split ``connector_ids`` / ``record_group_ids``
- Return flat-text output (same grammar as navigate) instead of JSON
- Drop the four unreachable parameters: parent_id, parent_type, only_containers, flattened

The underlying KnowledgeHubService call is unchanged; only the LLM surface
is simplified.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

from app.agents.actions.knowledge_graph.listing_citations import cite_listed_records
from app.agents.actions.knowledge_graph.navigator import (
    ListingFailedError,
    cursor_keeps_to,
    cursor_page_held_to_dates,
)
from app.agents.actions.knowledge_graph.ops.page_handles import (
    USUAL_SORT,
    ListingPages,
    call_text,
    cannot_go_on,
    is_page_handle,
    which_list,
    whole_call,
)
from app.agents.actions.knowledge_graph.ops.time_range import (
    records_only,
    time_range_to_kh_filters,
)
from app.agents.actions.knowledge_graph.views import (
    CITE_NOTE,
    PREPARING,
    REST_CALL,
    not_the_whole_list,
    unnamed_sources_note,
)
from app.config.constants.arangodb import FOLDER_MIME_TYPES
from app.connectors.sources.localKB.api.knowledge_hub_models import (
    KnowledgeHubNodesResponse,
    NodeItem,
    NodeType,
)
from app.connectors.sources.localKB.handlers.kh_bounded import (
    BOUNDED_BATCH,
    BOUNDED_MAX_BATCHES,
    Position,
    read_inside,
)
from app.connectors.sources.localKB.handlers.knowledge_hub_service import (
    KnowledgeHubService,
)
from app.core.org_context import bound_org_id
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.models.entities import RecordType
from app.modules.demo_data.chat import excluded_app_ids
from app.modules.retrieval.selection_scope import unavailable_message
from app.modules.retrieval.turn_filters import (
    TURN_DATES_NOTE,
    turn_window,
    unwindowed_cursor,
)
from app.services.graph_db.interface.graph_db_provider import SCOPE_CARRIED_FILTER_KEYS
from app.utils.error_class import error_text
from app.utils.record_access import knowledge_user_id_of

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from app.modules.agents.qna.chat_state import ChatState
    from app.modules.retrieval.context.hit_choice import HitChoice
    from app.utils.chat_helpers import RecordIdShortener

logger = logging.getLogger(__name__)

_VALID_NODE_TYPES = {nt.value for nt in NodeType}
_VALID_RECORD_TYPES = frozenset(rt.value for rt in RecordType)
_VALID_SORT_FIELDS = {"name", "createdAt", "updatedAt", "size", "type"}
_VALID_SORT_ORDERS = {"asc", "desc"}

_FETCHABLE_NODE_TYPES = frozenset({NodeType.RECORD.value, NodeType.FOLDER.value})

MIN_QUERY_LENGTH = 2

_NO_NAMED_SOURCE_NOTE = (
    "None of the named sources is available in this conversation; "
    "these are the sources you can list."
)
_NAME_A_SOURCE_NOTE = (
    "To list records or folders, name one source: call again with "
    "source_ids=[<node_id of a source below>]."
)
_ONE_SELECTED_SOURCE_MESSAGE = (
    "This conversation is limited to specific items: name one of their ids per call in source_ids."
)
_TOO_LARGE_MESSAGE = (
    "This listing is too large to read at once. Name one source with source_ids, "
    "open a folder with knowledgegraph__navigate(), or pass a query."
)
MAX_QUERY_LENGTH = 500

_NODE_TYPE_LABELS = {
    NodeType.APP.value: "App",
    NodeType.RECORD_GROUP.value: "RecordGroup",
    NodeType.FOLDER.value: "Folder",
    NodeType.RECORD.value: "Record",
}


def _record_ids_in_items(items: list[NodeItem] | None) -> list[str]:
    ids: list[str] = []
    for item in items or []:
        node_type = getattr(item.nodeType, "value", item.nodeType)
        if node_type in _FETCHABLE_NODE_TYPES and item.id:
            ids.append(item.id)
    return ids


def _normalize_list(value: Any) -> list[str] | None:
    if value is None:
        return None
    if isinstance(value, str):
        v = value.strip()
        return [v] if v else None
    if isinstance(value, list):
        filtered = [str(v) for v in value if v]
        return filtered if filtered else None
    return None


_NOT_THIS_LISTING_CURSOR = (
    "That cursor is not a page of this listing. Call knowledgegraph__list_files again "
    "without a cursor, with the same query and source_ids."
)


_LIST_FILES_TOOL_NAME = "knowledgegraph__list_files"
# What a call that leaves these out asks for.
_LIST_FILES_DEFAULTS = {**USUAL_SORT, "limit": 20}


def _rest_line(
    call: dict[str, Any], page: int, response: KnowledgeHubNodesResponse | None = None, *, matches: bool = False,
) -> str:
    """The last line of a page with more of the list after it: how much of it was shown, and the call for the rest,
    which is ``call``, the one that asked for the list, for another page. ``matches``: the page was narrowed after it
    was read, so its totals and positions are not shown."""
    pagination = getattr(response, "pagination", None)
    next_cursor = getattr(pagination, "nextCursor", None)
    first, total = getattr(pagination, "startIndex", None), getattr(pagination, "totalItems", None)
    shown = not_the_whole_list(None, None, "")
    if first and not matches:
        of = f" of {'at least ' if getattr(pagination, 'totalCapped', False) else ''}{total}" if total else ""
        shown = not_the_whole_list(first, first + len(response.items or []) - 1, of)
    # The cursor resumes where this page ended; page numbers stop at 50.
    at = {"cursor": next_cursor} if next_cursor else {"page": page + 1}
    more = f"{call_text(_LIST_FILES_TOOL_NAME, **call, **at)} for more"
    return f"{shown} {REST_CALL.format(call=more + (' (later pages may hold matches)' if matches else ''))}"


async def _chosen(choice: HitChoice, items: list[Any], query: str | None) -> list[Any]:
    """The items the chat extension's choice shows, in their order. The hub lists by date or name, not by how well an item
    matches: only those the query names in full are best matches, and with none the names that may be shown decide."""
    name = (query or "").strip().casefold()
    named = [item for item in items if name and str(item.name or "").casefold() == name]
    if named:
        rest = [item for item in items if item not in named]
        shown = {i.id for i in await choice.matches([*named, *rest], lambda item: [item.id], best=len(named))}
        return [item for item in items if item.id in shown]
    held = await choice.beside({item.id for item in items})
    return items if held is None else [item for item in items if item.id in held]


def _render_flat_text(
    response: KnowledgeHubNodesResponse,
    query: str | None,
    shortener: "RecordIdShortener | None" = None,
    cite_refs: "Mapping[str, str] | None" = None,
    *,
    page: int = 1,
    more_matches: bool | None = None,
    call: dict[str, Any] | None = None,
    stopped: bool = False,
) -> str:
    """Render list_files output in the same flat-text grammar as navigate(). ``call``: the arguments that asked for it.
    ``stopped``: the search stopped before the end of the source, so that an empty page does not tell that the list has ended.

    ``more_matches`` is set when the items were narrowed after the page was read (the turn's people, the extension's choice): no total is
    shown, and when the page read had more after it, the next page is offered as one that may hold more matches.

    `shortener` is the TEMPORARY token-savings `RecordIdShortener` (see
    `app.utils.chat_helpers`) — when supplied, every printed id becomes a
    short `R<n>` label instead of the full record id. `cite_refs` (Record ID ->
    Citation ID) marks the records an answer may cite for their names.
    """
    cite_refs = cite_refs or {}
    if not response.success:
        if getattr(response, "errorCode", None) == HTTPStatus.UNPROCESSABLE_ENTITY:
            return f"Error: {_TOO_LARGE_MESSAGE}"
        error = response.error or "Failed to browse knowledge files"
        return f"Error: {error}"

    items = response.items or []
    if not items and getattr(response, "preparing", None) is True:
        return PREPARING
    if not items and more_matches:
        return f"No matching items on this page. {_rest_line(call or {}, page, response, matches=True)}"
    if not items and page > 1:
        return "No more items found." if stopped else "No more items: this list ended on an earlier page."
    if not items:
        if query:
            return f'No items found matching "{query}".'
        return "No items found."

    lines: list[str] = []
    header_parts: list[str] = [f"Found {len(items)} item{'s' if len(items) != 1 else ''}"]
    if query:
        header_parts.append(f'matching "{query}"')
    lines.append(" ".join(header_parts) + ".")
    cited = [cite_refs[item.id] for item in items if item.id in cite_refs]
    if cited:
        lines.append(CITE_NOTE.format(ref=cited[0]))
    lines.append("")

    for item in items:
        node_type = getattr(item.nodeType, "value", str(item.nodeType))
        label = _NODE_TYPE_LABELS.get(node_type, node_type)
        sub = getattr(item, "subType", None) or ""
        type_str = f"{label}/{sub}" if sub else label

        id_label = "record_id" if node_type in _FETCHABLE_NODE_TYPES else "node_id"
        item_id = shortener.get_or_create_short_id(item.id) if shortener is not None else item.id
        line = f"  [{type_str}] {item.name}  | {id_label}={item_id}"
        if item.id in cite_refs:
            line += f"  | cite={cite_refs[item.id]}"
        if hasattr(item, "webUrl") and item.webUrl:
            line += f"  | url={item.webUrl}"
        lines.append(line)

    lines.append("")
    rest = ""
    total = getattr(response, "total", None)
    if more_matches is not None:
        if more_matches:
            rest = _rest_line(call or {}, page, response, matches=True)
    elif total and total > len(items):
        remaining = total - len(items)
        lines.append(f"({remaining} more items — increase page or limit to see them)")
        lines.append("")
    elif getattr(getattr(response, "pagination", None), "hasNext", False):
        rest = _rest_line(call or {}, page, response)

    lines.append(
        "Next: pass record_id to knowledgegraph__navigate() to see its children, "
        "or to knowledgegraph__fetch_record() to read its content."
    )
    if rest:
        lines.extend(("", rest))
    return "\n".join(lines)


def _bound_as_selection(filters: dict[str, Any]) -> dict[str, Any]:
    """``filters`` with what every bound below app level names written as the
    turn's selection, so ``list_selected_nodes`` lists those nodes and keeps
    each one every bound admits: a file one bound names inside a folder another
    names is listed, and the folder is not. A bound of whole apps only adds
    nothing, or it would list every app it names."""
    from app.modules.retrieval.selection_scope import allowed_filters

    selection: dict[str, list[str]] = {"apps": [], "recordGroups": [], "records": []}
    for bound in allowed_filters(filters):
        if bound["recordGroups"] or bound["records"]:
            for key, ids in selection.items():
                ids.extend(i for i in bound[key] if i not in ids)
    from app.services.graph_db.interface.graph_db_provider import (
        PEOPLE_FILTER_KEY,
        STRICT_SCOPE_FILTER_KEY,
    )

    # The turn's people (and how strictly they hold) carry over: the nodes listed are still held to them.
    kept = (*SCOPE_CARRIED_FILTER_KEYS, PEOPLE_FILTER_KEY, STRICT_SCOPE_FILTER_KEY)
    bounded = {key: filters[key] for key in kept if key in filters}
    return {**bounded, **selection, "kb": []}


async def _page_inside_bounds(
    fetch: Callable[..., Awaitable[KnowledgeHubNodesResponse]],
    inside: Callable[[list[str]], Awaitable[set[str]]],
    *,
    page: int,
    limit: int,
    in_selection: bool = False,
    call: dict[str, Any] | None = None,
) -> tuple[KnowledgeHubNodesResponse, str | None]:
    """Page ``page`` of the rows ``inside`` admits, read from the source's pages
    until it is full or they run out, and a line saying whether more follow.
    ``call``: the arguments that asked for the list.
    The response carries no total: the source's counts include dropped rows."""
    read = await read_inside(fetch, inside, start=Position(), want=page * limit + 1)
    if read.failed:
        return read.first, None
    items = read.kept[(page - 1) * limit:page * limit]
    if len(read.kept) > page * limit:
        hint = _rest_line(call or {}, page)
    elif read.stop is not None:
        narrow = "Narrow the query or name one selected id in source_ids" if in_selection else "Narrow the query"
        hint = (
            f"(Stopped after checking {BOUNDED_BATCH * BOUNDED_MAX_BATCHES} items; more may match. "
            f"{narrow} to find them.)"
        )
    else:
        hint = None
    # A source still being prepared answers an empty first page with no cursor: say so, not that nothing matched.
    return KnowledgeHubNodesResponse(success=True, items=items, preparing=read.first.preparing if not items else None), hint


def _asks_for_contents(node_types: list[str] | None, record_types: list[str] | None) -> bool:
    """Whether a call asks for records or folders, which the root never holds."""
    return bool(_FETCHABLE_NODE_TYPES.intersection(node_types or ()) or record_types)


def _wants_flat_listing(
    query: str | None,
    matched_source_ids: list[str],
    *,
    wants_contents: bool,
    single_source: bool,
) -> bool | None:
    """The service's ``flattened`` flag: None searches, False lists the root
    (the sources themselves), True lists what is inside the sources.

    Without a query, the contents are listed for a source the call named, or
    for the only source in scope when the call asks for records or folders;
    across several sources the root is listed, so a listing never mixes them.
    """
    if query:
        return None
    return bool(matched_source_ids or (wants_contents and single_source))


@dataclass(frozen=True)
class ScopedListing:
    """How a listing reads the knowledge service as the run's person, inside the run's scope: ``fetch`` reads a
    page of the service; ``inside``, when set, keeps only the rows a bound below app level (or the turn's
    selection) admits (the service knows nothing of it). ``note`` leads the listing's text; ``in_selection``:
    the rows are a search inside the turn's selection, not under one node of it. ``fetch`` takes the service's
    cursor third; ``connector_ids`` are the sources it lists, which a cursor issued for wider ones must not leave."""

    fetch: Callable[..., Awaitable[KnowledgeHubNodesResponse]]
    inside: Callable[[list[str]], Awaitable[set[str]]] | None
    query: str | None
    note: str | None = None
    in_selection: bool = False
    connector_ids: tuple[str, ...] = ()
    # The turn's dates as ``fetch`` passes them (``created_at``, ``updated_at``); a cursor issued outside them must not resume.
    dates: tuple[dict[str, int | None] | None, dict[str, int | None] | None] | None = None
    # A root listing (sources alone), which the dates do not bound.
    root: bool = False


async def plan_listing(
    state: "ChatState",
    *,
    query: str | None = None,
    source_ids: list[str] | None = None,
    node_types: list[str] | None = None,
    record_types: list[str] | None = None,
    sort_by: str = "updatedAt",
    sort_order: str = "desc",
    cursor: str | None = None,
    flatten: bool = False,
) -> ScopedListing | tuple[bool, str]:
    """The listing a call makes, or its answer when it needs no listing (the turn's selection, an empty scope,
    an unknown record type). ``source_ids`` accepts both app-connector IDs and KB-collection IDs and only ever
    narrows the run's scope. ``flatten``: every record inside the sources, with or without a query (the bulk
    export, G-35), where a listing without one names the sources; it never searches inside a selection, so an
    export under one is refused by its caller. Shared by ``knowledgegraph__list_files`` and the export, so both
    read exactly what the person may read in the run's scope."""
    logger_instance = state.get("logger", logger)
    graph_provider = state.get("graph_provider")
    org_id = bound_org_id() or ""
    user_id = knowledge_user_id_of(state)

    if not graph_provider:
        return False, "Graph provider not available."

    from app.agents.actions.knowledge_graph.ops.scope import (
        OUTSIDE_FILTERS_MESSAGES,
        SELECTION_OUTSIDE_MESSAGE,
        browsable_app_ids,
        ids_within_scope,
        list_selected_nodes,
        resolve_scope,
        selected_node_ids,
        selection_browse_refusal,
        turn_picked_sources,
    )
    from app.modules.retrieval.selection_scope import (
        has_selection,
        resolve_request_scopes,
        resolve_user_key,
        selection_scopes,
    )

    # Input normalization
    query = query.strip() if query else None
    if query and len(query) < MIN_QUERY_LENGTH:
        query = None
    elif query and len(query) > MAX_QUERY_LENGTH:
        query = query[:MAX_QUERY_LENGTH]

    source_ids_norm = _normalize_list(source_ids)
    node_types = _normalize_list(node_types)
    record_types = _normalize_list(record_types)

    filters = state.get("filters") or {}
    # Under a selection a search runs inside it; a cursor pages the
    # selection itself, whatever the query says.
    selection_search = not flatten and has_selection(filters) and not cursor and bool(
        query or record_types or node_types or source_ids_norm
    )
    if not selection_search:
        selected = await list_selected_nodes(
            state, graph_provider, user_id, org_id, cursor=cursor,
        )
        if selected is not None:
            return True, selected

    scope = await resolve_scope(state)
    agent_source_ids = browsable_app_ids(state, scope)
    if not agent_source_ids:
        if turn_picked_sources(state):
            return True, "This conversation has no sources to list; only attached files."
        if not state.get("has_knowledge"):
            return False, "No knowledge sources configured for this agent."

    if node_types:
        node_types = [nt for nt in node_types if nt in _VALID_NODE_TYPES] or None
    if record_types:
        record_types = [rt.upper() for rt in record_types]
        unknown = [rt for rt in record_types if rt not in _VALID_RECORD_TYPES]
        if unknown:
            # KN-04: an unknown type would list nothing, read as "no such files".
            return False, (
                f"Unknown record_types {unknown}. Use any of {', '.join(sorted(_VALID_RECORD_TYPES))}, "
                "or omit record_types."
            )

    if sort_by not in _VALID_SORT_FIELDS:
        sort_by = "updatedAt"
    if sort_order not in _VALID_SORT_ORDERS:
        sort_order = "desc"

    # source_ids may name apps and KBs; narrow to them, never widen. With no
    # agent sources the user picked nothing, and the service gates by the
    # user's own access: what they name is checked there.
    allowed = set(agent_source_ids)
    matched = [sid for sid in source_ids_norm or [] if not allowed or sid in allowed]
    note: str | None = None
    if source_ids_norm and not matched and not selection_search:
        # Listing the rest under a source the call named would pass it off
        # as that source's contents.
        query = None
        note = _NO_NAMED_SOURCE_NOTE
    use_connector_ids = matched or agent_source_ids

    # The agent's sources can be everything the user reads, while a bound
    # (a connected app's limit, a saved agent's or a project's sources) is
    # narrower, and the listing service knows nothing of it.
    bound_user_key: str | None = None
    partial_ids: set[str] = set()
    row_scoped = False
    parent_id: str | None = None
    parent_type: str | None = None
    carried = any(key in filters for key in SCOPE_CARRIED_FILTER_KEYS)
    if selection_search or carried:
        bound_user_key = await resolve_user_key(graph_provider, user_id, org_id)
        if not bound_user_key:
            return False, "User not found."
    else:
        # No scope key in the request: a scope an edition adds (``extra_request_scopes``) may still bound the rows, as it does in a search.
        key_or_none = await resolve_user_key(graph_provider, user_id, org_id)
        if key_or_none:
            _, extra = await resolve_request_scopes(graph_provider, key_or_none, org_id, filters)
            if extra:
                bound_user_key, row_scoped = key_or_none, True
    if selection_search:
        # Every row is checked against the selection and the bounds below;
        # a source the call names only narrows where the search starts.
        if len(source_ids_norm or []) > 1:
            return False, _ONE_SELECTED_SOURCE_MESSAGE
        start: str | None = None
        if not source_ids_norm:
            # A scan of the touched apps stops after a few hundred rows, before
            # the selection is applied: start from the one selected node instead.
            named = selected_node_ids(state)
            if len(named) > 1 and not query:
                return False, _ONE_SELECTED_SOURCE_MESSAGE
            if (
                len(named) == 1 and named[0] not in (filters.get("recordsExact") or ())
                and not await selection_browse_refusal(state, graph_provider, bound_user_key, org_id, named[0])
            ):
                start = named[0]
        elif source_ids_norm[0] not in agent_source_ids:
            refusal = await selection_browse_refusal(
                state, graph_provider, bound_user_key, org_id, source_ids_norm[0],
            )
            if refusal:
                return refusal in OUTSIDE_FILTERS_MESSAGES, refusal
            start = source_ids_norm[0]
        if start:
            # The start node bounds the search; its app may not be a touched one.
            use_connector_ids = []
            info = await graph_provider.get_knowledge_hub_node_access(
                node_id=start, user_key=bound_user_key, org_id=org_id,
                folder_mime_types=FOLDER_MIME_TYPES,
            )
            if info is None:
                return False, SELECTION_OUTSIDE_MESSAGE
            parent_id, parent_type = start, info["nodeType"]
    elif bound_user_key and carried:
        _, all_bounds = await resolve_request_scopes(graph_provider, bound_user_key, org_id, filters)
        # A scope an edition adds decides by ``admits`` alone: it names no sources to narrow by, so every listed row is
        # checked against it below (``inside``) instead.
        bounds = selection_scopes(all_bounds)
        row_scoped = len(bounds) != len(all_bounds)
        if not use_connector_ids and bounds:
            use_connector_ids = sorted(bounds[0].connector_ids)
        for bound in bounds:
            use_connector_ids = [sid for sid in use_connector_ids if sid in bound.connector_ids]
        # Only row scopes (no selection naming sources): list every source the person reads; each row is checked below.
        only_row_scopes = row_scoped and not bounds
        if not use_connector_ids and not only_row_scopes:
            return True, _render_flat_text(KnowledgeHubNodesResponse(success=True, items=[]), query)
        # Sources a bound reaches only through some of its folders or files.
        partial_ids = {sid for sid in use_connector_ids if any(sid not in b.app_ids for b in bounds)}
        if partial_ids and not query and not flatten:
            # A root listing names sources, and a partly shared one lies
            # outside its own bound: list what the bound names instead.
            from app.modules.agents.privacy.ledger import NAMED_STATE_KEY

            # The copy below shares this set, so what the listing names reaches the request state.
            if not isinstance(state.get(NAMED_STATE_KEY), set):
                state[NAMED_STATE_KEY] = set()
            listing = await list_selected_nodes(
                {**state, "filters": _bound_as_selection(filters)}, graph_provider, user_id, org_id,
                cursor=cursor,
            )
            if listing is not None:
                return True, listing
    wants_contents = _asks_for_contents(node_types, record_types)
    single_source = len(use_connector_ids) == 1 and note is None
    if flatten or selection_search:
        flattened: bool | None = True
    else:
        flattened = _wants_flat_listing(query, matched, wants_contents=wants_contents, single_source=single_source)
    if flattened is False and row_scoped and not use_connector_ids:
        # The root names only sources, which a row scope does not admit: list what is inside them.
        flattened = True
    if flattened is False and wants_contents:
        # The root holds only sources: listed by record type it is empty.
        node_types = record_types = None
        note = note or _NAME_A_SOURCE_NOTE

    service = KnowledgeHubService(
        logger=logger_instance,
        graph_provider=graph_provider,
        excluded_app_ids=excluded_app_ids(state),
        config_service=state.get("config_service"),
    )
    # The turn's dates hold every record listed, in the service's query. A root listing names only the sources,
    # which are not records: the dates are not theirs to meet.
    root = flattened is False and parent_id is None
    created_at, updated_at = (None, None) if root else records_only(*time_range_to_kh_filters(turn_window(state)))
    dates = {
        **({"created_at": created_at} if created_at else {}), **({"updated_at": updated_at} if updated_at else {}),
    }

    async def fetch(service_page: int, service_limit: int, service_cursor: str | None = None) -> KnowledgeHubNodesResponse:
        return await service.get_nodes(
            user_id=user_id,
            org_id=org_id,
            parent_id=parent_id,
            parent_type=parent_type,
            only_containers=False,
            page=service_page,
            limit=service_limit,
            sort_by=sort_by,
            sort_order=sort_order,
            q=query,
            node_types=node_types,
            record_types=record_types,
            connector_ids=use_connector_ids or None,
            flattened=flattened,
            cursor=service_cursor,
            **dates,
        )

    inside = None
    if bound_user_key and (partial_ids or selection_search or row_scoped):
        key = bound_user_key

        async def inside(ids: list[str]) -> set[str]:
            return await ids_within_scope(state, graph_provider, key, org_id, ids)

    return ScopedListing(
        fetch=fetch, inside=inside, query=query, note=note,
        in_selection=selection_search and parent_id is None,
        connector_ids=tuple(use_connector_ids),
        dates=(created_at, updated_at) if dates else None,
        root=root,
    )


async def execute_list_files(
    state: "ChatState",
    *,
    query: str | None = None,
    source_ids: list[str] | None = None,
    node_types: list[str] | None = None,
    record_types: list[str] | None = None,
    page: int = 1,
    limit: int = 20,
    sort_by: str | None = None,
    sort_order: str | None = None,
    cursor: str | None = None,
) -> tuple[bool, str]:
    """List or search items in the knowledge graph.

    ``source_ids`` accepts both app-connector IDs and KB IDs; a KB is an app,
    so both filter by connector id.

    Returns ``(success, text)`` in the flat-text grammar.
    """
    if not state:
        return False, "Tool state not initialized."
    # A cursor printed in a dated turn names its dates (the selection's too): one from other dates, or none, would
    # resume a listing of another set.
    try:
        # A handle's cursor was read under this turn's dates, and is not printed.
        cursor = cursor if is_page_handle(cursor) else unwindowed_cursor(cursor, turn_window(state))
    except ValueError as exc:
        return False, str(exc)

    try:
        given = {
            "query": (query or "").strip(), "source_ids": _normalize_list(source_ids), "node_types": _normalize_list(node_types),
            "record_types": _normalize_list(record_types), "sort_by": sort_by, "sort_order": sort_order,
            # The usual limit reads as left out, also where the call writes it.
            "limit": min(max(1, limit), 50) if limit != _LIST_FILES_DEFAULTS["limit"] else None,
        }
        given = {name: value or None for name, value in given.items()}
        page = max(1, page)
        if which := which_list(state, _LIST_FILES_TOOL_NAME, cursor, given, page):
            return False, which
        call = whole_call(state, _LIST_FILES_TOOL_NAME, cursor, given, page)
        asked = {name: value or _LIST_FILES_DEFAULTS.get(name) for name, value in call.items()}
        limit = asked.pop("limit")
        planned = await plan_listing(state, **asked, cursor=cursor)
        if isinstance(planned, tuple):
            return planned
        graph_provider = state.get("graph_provider")
        org_id = state.get("org_id", "")
        from app.agents.actions.knowledge_graph.ops.turn_people import (
            turn_people_clauses,
        )

        # The sources, dates and people are the turn's as much as the call's: a cursor of a turn with others is of another list.
        pages = ListingPages(state, org_id, _LIST_FILES_TOOL_NAME, [
            asked, sorted(planned.connector_ids), planned.dates, turn_people_clauses(state),
        ], given, cursor, page, cursors=planned.inside is None)
        handle, cursor, number = pages.resume(cursor, page)
        if not (handle or cursor) and (said := pages.instead_of(page, filled=True)):
            return said

        async def read_again(at: str | None, rows: int) -> tuple[list[str], Callable[[str], str | None], str | None]:
            again = await planned.fetch(1, rows, at)
            if not again.success:
                raise ListingFailedError(again.error or "The listing did not complete.", again.errorCode)
            return [item.id for item in again.items or []], again.cursor_after, getattr(again.pagination, "nextCursor", None)

        if handle and cursor is None and planned.inside is None:
            # Printed for an earlier question, or by a process that is gone.
            cursor = await pages.reopen(handle, read_again)
            if cursor is None:
                return False, cannot_go_on(handle, _LIST_FILES_TOOL_NAME, call)

        hint: str | None = None
        if planned.inside is not None:
            if handle:
                return False, cannot_go_on(handle, _LIST_FILES_TOOL_NAME, call)
            if cursor:
                return False, _NOT_THIS_LISTING_CURSOR
            # Batches are read by page number; the rows a bound drops leave no keyset to resume from.
            response, hint = await _page_inside_bounds(
                lambda position, **_: planned.fetch(position.page, BOUNDED_BATCH),
                planned.inside,
                page=page, limit=limit, in_selection=planned.in_selection, call=call,
            )
        else:
            response = await planned.fetch(page, limit, cursor)
            if cursor and not response.success and response.errorCode == HTTPStatus.BAD_REQUEST:
                return False, f"Listing failed: {response.error}. This call listed nothing. {pages.way_on(handle)}"
            if (
                cursor and planned.connector_ids and response.success
                and not cursor_keeps_to(response, list(planned.connector_ids))
            ):
                # The cursor's own filters decide the page, so one issued for wider sources must not resume here.
                return False, _NOT_THIS_LISTING_CURSOR
            turn_dates = turn_window(state)
            if (
                cursor and turn_dates and response.success
                and not cursor_page_held_to_dates(response, *time_range_to_kh_filters(turn_dates), root=planned.root)
            ):
                # Nor one issued outside the turn's dates, whatever this call would list.
                return False, _NOT_THIS_LISTING_CURSOR

        # Before any is left out below: a handle counts the rows of the listing.
        listed_ids = [item.id for item in response.items or []]
        from app.agents.actions.knowledge_graph.ops.scope import hide_placeholder_names
        from app.agents.actions.knowledge_graph.ops.turn_people import (
            ids_by_turn_people,
        )
        from app.modules.agents.chat_extension import get_chat_extension
        from app.modules.agents.context.named_sources import nameable_source_ids
        from app.modules.agents.privacy.ledger import note_named
        from app.modules.agents.qna.chat_state import (
            remember_record_ids,
            remember_shown_nodes,
        )
        from app.modules.retrieval.context.hit_choice import choice_note
        nameable = nameable_source_ids(state)
        unnamed_sources = 0
        if nameable is not None and response.items:
            # A source the run may not name is left out, and counted.
            kept = [
                item for item in response.items
                if getattr(item.nodeType, "value", str(item.nodeType)) != NodeType.APP.value or item.id in nameable
            ]
            unnamed_sources = len(response.items) - len(kept)
            response.items = kept
        people_filtered = turn_people_clauses(state) is not None
        # With no words to match nothing is a better match than another: a listing lists.
        choice = get_chat_extension().hit_choice(state) if (planned.query or "").strip() else None
        narrowed = people_filtered or choice is not None
        if narrowed:
            # shortcut: the turn's people and the extension's choice are applied to the page the hub read (page numbers up
            # to 50, at most 200 rows), not pushed into get_nodes, so the hub's total counts files outside them: it is
            # not shown, and a next page is offered as one that may hold more matches.
            more_pages = bool(
                (getattr(response, "total", None) or 0) > page * limit
                or getattr(getattr(response, "pagination", None), "hasNext", False)
            )
        if people_filtered:
            # The turn's people hold for each file; the folders and sources that lead to them stay.
            held = await ids_by_turn_people(state, graph_provider, org_id, [item.id for item in response.items or []])
            response.items = [item for item in response.items or [] if held is None or item.id in held]
        placeholders = hide_placeholder_names(response.items)
        if choice is not None and response.items:
            response.items = await _chosen(choice, response.items, planned.query)
        fetchable = [rid for rid in _record_ids_in_items(response.items) if rid not in placeholders]
        remember_record_ids(
            state,
            fetchable,
            names={item.id: item.name for item in response.items or []},
        )
        # Containers are named too: folders' parents, record groups, collections, apps.
        containers = {
            item.id: item.name for item in response.items or [] if item.id and item.id not in {*fetchable, *placeholders}
        }
        note_named(state, nodes=list(containers))
        remember_shown_nodes(state, containers)
        # The listing states only names, so that is all a citation to one quotes.
        cite_refs = await cite_listed_records(state, graph_provider, org_id, dict.fromkeys(fetchable, ""))

        from app.utils.chat_helpers import get_record_id_shortener_if_enabled
        record_id_shortener = get_record_id_shortener_if_enabled(state)

        pagination = getattr(response, "pagination", None)
        if pagination is not None and get_chat_extension().hit_choice(state) is not None:
            # Others read the answer, and may not be able to open all that the total counts.
            pagination.totalItems = 0
        if next_cursor := getattr(pagination, "nextCursor", None):
            pagination.nextCursor = pages.after(
                next_cursor, listed_ids, listed_ids[-1] if listed_ids else None,
                first=getattr(pagination, "startIndex", None), numbered=not narrowed,
            )
        completed = response.success and not (not response.items and getattr(response, "preparing", None) is True)
        if completed:
            # Where there are no cursors the list goes on by numbers alone. Inside a bound the hint says that more follow or may.
            more = bool(getattr(pagination, "hasNext", False) or hint)
            # An empty page that was asked for by its number does not tell that the ones before it were read.
            empty = page > 1 and not (handle or listed_ids)
            pages.keep(getattr(pagination, "nextCursor", None), page=number, cut=False, more=more, empty=empty)
        text = _render_flat_text(
            response, planned.query, record_id_shortener, cite_refs, page=2 if cursor else page,
            more_matches=more_pages if narrowed else None, call=call, stopped=bool(hint),
        )
        if unnamed_sources:
            text = f"{text}\n{unnamed_sources_note(unnamed_sources)}"
        if planned.dates and completed and len(response.items or []) < 3:
            # "No items" inside the dates is not "no items"; a failed or unfinished read looked at nothing.
            text = f"{text}\n{TURN_DATES_NOTE}"
        return True, "\n".join(part for part in (planned.note, pages.said_first, text, hint, choice_note(choice).strip()) if part)

    except Exception as exc:
        logger_instance = state.get("logger", logger) if state else logger
        logger_instance.error("knowledgegraph__list_files error: %s", error_text(exc), exc_info=True)
        # The graph's own error text is never shown: a store failure says only "try again".
        said = unavailable_message() if isinstance(exc, PermissionVerificationUnavailableError) else f"Listing error: {exc}"
        return False, json.dumps({"status": "error", "message": said})
