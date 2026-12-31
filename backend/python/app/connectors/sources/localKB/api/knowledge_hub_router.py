"""Knowledge Hub Unified Browse API Router"""

import asyncio
import contextlib
import copy
import logging
import re
import time
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Coroutine,
    Iterator,
    Mapping,
)
from dataclasses import replace
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Set, Union

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status

from app import edition_services
from app.api.connection_limit import (
    connection_apps,
    ids_outside_connection,
    named_inside_connection,
    refuse_outside_connection,
)
from app.api.middlewares.auth import connection_limit, is_request_admin, require_scopes
from app.api.scope_family import (
    CONNECTOR,
    READ,
    ids_outside_family,
    origins_for_family,
    refuse_node_outside_family,
    refuse_uncovered_family,
)
from app.config.constants.arangodb import ProgressStatus
from app.config.constants.service import OAuthScopes
from app.connectors.sources.localKB.api.knowledge_hub_models import (
    CountItem,
    CountsInfo,
    FiltersInfo,
    IncludeOption,
    KnowledgeHubErrorResponse,
    KnowledgeHubNodesResponse,
    NodeItem,
    NodeType,
    OriginType,
    PaginationInfo,
    SortField,
    SortOrder,
)
from app.connectors.sources.localKB.handlers.kh_bounded import (
    BOUNDED_BATCH,
    BOUNDED_MAX_BATCHES,
    BoundedCursor,
    BoundedRead,
    Position,
    bound_key,
    decode_bounded_cursor,
    encode_bounded_cursor,
    is_bounded_cursor,
    read_inside,
)
from app.connectors.sources.localKB.handlers.kh_listing_ext import (
    EXT_CURSOR_MAX_AGE,
    LEADING_APPS_MAX,
    NO_LISTING,
    NO_NAMED,
    KnowledgeHubListing,
    NamedFallback,
    NamedSet,
    RootGate,
)
from app.connectors.sources.localKB.handlers.kh_merge import sort_order
from app.connectors.sources.localKB.handlers.knowledge_hub_service import (
    BrowseRequestError,
    KnowledgeHubService,
)
from app.containers.connector import ConnectorAppContainer
from app.core.org_context import spawn_in_request
from app.edition import KNOWLEDGE_HUB_BROWSE_SERVICE_SCOPES
from app.exceptions.graph_db_exceptions import KnowledgeHubListingTooLarge
from app.models.entities import RecordType
from app.modules.retrieval.selection_scope import names_below_apps
from app.services.graph_db.common.utils import (
    RECORDS_MATCHING_MAX_IDS,
    author_people,
    modifier_people,
)
from app.utils import error_class
from app.utils.request_deadline import deadline_after, knowledge_hub_deadline_seconds
from app.utils.user_lookup import raise_if_unavailable
from app.utils.user_messages import action_failed

# Handlers bind their own ``logger`` inside the request, so the module logger
# needs a name a half-run handler cannot shadow.
_log = logging.getLogger(__name__)

knowledge_hub_router = APIRouter(
    prefix="/api/v1/knowledge-hub",
    tags=["Knowledge Hub"]
)

# Validation constants
MAX_TIMESTAMP_MS = 9999999999999  # Year 2286 in milliseconds
MAX_FILE_SIZE_BYTES = 1099511627776  # 1 TB in bytes
MAX_SEARCH_QUERY_LENGTH = 500
HTTP_CLIENT_ERROR_MIN = 400
HTTP_SERVER_ERROR_MIN = 500
MIN_SEARCH_QUERY_LENGTH = 2
MAX_COMMA_SEPARATED_ITEMS = 100
MAX_AUTHOR_IDS = 20
# A user or person node id as the graph stores write them. The value is never echoed in an error.
_AUTHOR_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,255}$")


async def get_knowledge_hub_service(request: Request) -> KnowledgeHubService:
    """
    Helper to resolve KnowledgeHubService with its dependencies.

    Uses graph_provider from app.state which is initialized once at startup,
    following the same pattern as arango_service and config_service.
    """
    container: ConnectorAppContainer = request.app.container
    logger = container.logger()
    graph_provider = request.app.state.graph_provider
    # The cursor-signing key comes from the config service; without it the
    # service hands out no cursors.
    return KnowledgeHubService(
        logger=logger,
        graph_provider=graph_provider,
        config_service=container.config_service(),
    )

def _get_enum_values(enum_class) -> Set[str]:
    """Get all valid values from an enum class."""
    return {e.value for e in enum_class}

def _validate_enum_values(
    values: Optional[List[str]],
    valid_values: Set[str],
    field_name: str
) -> Optional[List[str]]:
    """Validate every value, or answer 400.

    Dropping an unrecognised value silently leaves unapplied a filter the caller
    believes is applied: a *wider* result set that looks like a correct answer.
    """
    if not values:
        return None
    invalid = [value for value in values if value not in valid_values]
    if invalid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Invalid {field_name} value(s): {', '.join(invalid)}. "
                f"Allowed: {', '.join(sorted(valid_values))}"
            ),
        )
    return values

def _parse_comma_separated_str(value: Optional[str]) -> Optional[List[str]]:
    """Parses a comma-separated string into a list of strings, filtering out empty items."""
    if not value:
        return None
    items = [item.strip() for item in value.split(',') if item.strip()]
    if len(items) > MAX_COMMA_SEPARATED_ITEMS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Too many items in comma-separated list (max: {MAX_COMMA_SEPARATED_ITEMS}, got: {len(items)})"
        )
    return items if items else None

def _parse_author_ids(value: Optional[str], label: str = "author") -> Optional[list[str]]:
    """``author_ids`` (or ``modifier_ids``, ``label`` "modifier") as distinct ids in the order sent: at most ``MAX_AUTHOR_IDS``, each an id."""
    if not value:
        return None
    items = list(dict.fromkeys(item.strip() for item in value.split(",") if item.strip()))
    if len(items) > MAX_AUTHOR_IDS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Too many {label} ids (max: {MAX_AUTHOR_IDS})",
        )
    if any(not _AUTHOR_ID.match(item) for item in items):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Invalid {label} id format")
    return items or None

def _validate_uuid_format(value: Optional[str], field_name: str) -> None:
    """Validate UUID format for IDs."""
    if not value:
        return

    uuid_pattern = re.compile(r'^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$', re.IGNORECASE)
    if not uuid_pattern.match(value):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid UUID format for {field_name}"
        )

def _parse_date_range(value: Optional[str]) -> Optional[Dict[str, Optional[int]]]:
    """Parse and validate date range from query parameter"""
    if not value:
        return None
    # Format: "gte:1234567890,lte:1234567890"
    parts = value.split(',')
    result = {}
    for part in parts:
        if part and not part.startswith(("gte:", "lte:")):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid date filter. Use gte:<time>, lte:<time> or both with a comma between them, with the time in milliseconds since 1970, for example gte:1700000000000."
            )
        if ':' in part:
            key, val = part.split(':', 1)
            if key in ['gte', 'lte']:
                try:
                    timestamp = int(val)
                    # Validate reasonable timestamp range (0 to year 2286)
                    if timestamp < 0 or timestamp > MAX_TIMESTAMP_MS:
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"Timestamp out of valid range: {timestamp}"
                        )
                    result[key] = timestamp
                except ValueError:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=f"Invalid timestamp value: {val}"
                    ) from None

    # Validate gte <= lte
    if 'gte' in result and 'lte' in result and result['gte'] > result['lte']:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Date range invalid: gte must be <= lte"
        )

    return result if result else None

def _parse_size_range(value: Optional[str]) -> Optional[Dict[str, Optional[int]]]:
    """Parse and validate size range from query parameter"""
    if not value:
        return None
    # Format: "gte:1024,lte:1048576"
    parts = value.split(',')
    result = {}
    for part in parts:
        if part and not part.startswith(("gte:", "lte:")):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid size filter. Use gte:<bytes>, lte:<bytes> or both with a comma between them, for example gte:1024,lte:1048576."
            )
        if ':' in part:
            key, val = part.split(':', 1)
            if key in ['gte', 'lte']:
                try:
                    size = int(val)
                    # Validate non-negative
                    if size < 0:
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"Size must be non-negative, got: {size}"
                        )
                    # Validate reasonable max (1TB)
                    if size > MAX_FILE_SIZE_BYTES:
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"Size exceeds maximum (1TB): {size}"
                        )
                    result[key] = size
                except ValueError:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=f"Invalid size value: {val}"
                    ) from None

    # Validate gte <= lte
    if 'gte' in result and 'lte' in result and result['gte'] > result['lte']:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Size range invalid: gte must be <= lte"
        )

    return result if result else None


def _serialized(result: object) -> object:
    """The page as JSON, serialized once. Handed back as the model, FastAPI dumps
    it, validates the dump against the model again, serializes that and encodes
    the result: about six times the CPU for the same body, spent on the event
    loop every request of this service shares."""
    if isinstance(result, KnowledgeHubNodesResponse):
        return Response(content=result.model_dump_json(by_alias=True), media_type="application/json")
    return result


@knowledge_hub_router.get(
    "/nodes",
    response_model=KnowledgeHubNodesResponse,
    responses={
        400: {"model": KnowledgeHubErrorResponse},
        500: {"model": KnowledgeHubErrorResponse},
        503: {"model": KnowledgeHubErrorResponse},
    },
    dependencies=[Depends(require_scopes(OAuthScopes.KB_READ, service_scopes=KNOWLEDGE_HUB_BROWSE_SERVICE_SCOPES))],
)
async def get_knowledge_hub_root_nodes(
    request: Request,
    only_containers: bool = Query(False, description="Only return nodes with children (for sidebar)"),
    page: int = Query(1, ge=1, description="Page number (1-indexed)"),
    limit: int = Query(50, ge=1, le=200, description="Items per page"),
    sort_by: str = Query("updatedAt", description="Sort field: name, createdAt, updatedAt, size, type, origin"),
    sort_order: str = Query("desc", description="Sort order: asc or desc"),
    q: Optional[str] = Query(None, description="Full-text search query"),
    node_types: Optional[str] = Query(None, description="Comma-separated node types"),
    record_types: Optional[str] = Query(None, description="Comma-separated record types"),
    origins: Optional[str] = Query(None, description="Comma-separated origins: COLLECTION, CONNECTOR"),
    connector_ids: Optional[str] = Query(None, description="Comma-separated connector instance IDs"),
    author_ids: Optional[str] = Query(None, description=f"Comma-separated user or person ids, at most {MAX_AUTHOR_IDS}: records with an author edge to any of them"),
    modifier_ids: Optional[str] = Query(None, description=f"Comma-separated user or person ids, at most {MAX_AUTHOR_IDS}: records last modified by any of them"),
    indexing_status: Optional[str] = Query(None, description="Comma-separated indexing statuses"),
    created_at: Optional[str] = Query(None, description="Created date range: gte:timestamp,lte:timestamp"),
    updated_at: Optional[str] = Query(None, description="Updated date range: gte:timestamp,lte:timestamp"),
    size: Optional[str] = Query(None, description="Size range: gte:bytes,lte:bytes"),
    flattened: Optional[bool] = Query(None, description="Force flattened/recursive search (true) or direct listing (false). When omitted, computed from which filters are present."),
    include: Optional[str] = Query(None, description="Comma-separated includes: breadcrumbs, counts, availableFilters, permissions, exactTotal"),
    cursor: Optional[str] = Query(None, description="Opaque page cursor from a previous response. When set it decides listing mode, sort, filters and parent; only include comes from this request. A parent in the URL that disagrees is refused."),
    knowledge_hub_service: KnowledgeHubService = Depends(get_knowledge_hub_service),
) -> Union[KnowledgeHubNodesResponse, Dict[str, Any]]:
    """
    Get root level nodes (Apps) or search across all nodes.

    For browsing children of a specific node, use:
    GET /nodes/{parent_type}/{parent_id}
    """
    return _serialized(await _handle_get_nodes(
        request=request,
        knowledge_hub_service=knowledge_hub_service,
        parent_id=None,
        parent_type=None,
        only_containers=only_containers,
        page=page,
        limit=limit,
        sort_by=sort_by,
        sort_order=sort_order,
        q=q,
        node_types=node_types,
        record_types=record_types,
        origins=origins,
        connector_ids=connector_ids,
        author_ids=author_ids,
        modifier_ids=modifier_ids,
        indexing_status=indexing_status,
        created_at=created_at,
        updated_at=updated_at,
        size=size,
        flattened=flattened,
        include=include,
        cursor=cursor,
    ))


@knowledge_hub_router.get(
    "/nodes/{parent_type}/{parent_id}",
    response_model=KnowledgeHubNodesResponse,
    responses={
        400: {"model": KnowledgeHubErrorResponse},
        500: {"model": KnowledgeHubErrorResponse},
        503: {"model": KnowledgeHubErrorResponse},
    },
    dependencies=[Depends(require_scopes(OAuthScopes.KB_READ, service_scopes=KNOWLEDGE_HUB_BROWSE_SERVICE_SCOPES))],
)
async def get_knowledge_hub_children_nodes(
    request: Request,
    parent_type: str,
    parent_id: str,
    only_containers: bool = Query(False, description="Only return nodes with children (for sidebar)"),
    page: int = Query(1, ge=1, description="Page number (1-indexed)"),
    limit: int = Query(50, ge=1, le=200, description="Items per page"),
    sort_by: str = Query("updatedAt", description="Sort field: name, createdAt, updatedAt, size, type, origin"),
    sort_order: str = Query("desc", description="Sort order: asc or desc"),
    q: Optional[str] = Query(None, description="Full-text search query"),
    node_types: Optional[str] = Query(None, description="Comma-separated node types"),
    record_types: Optional[str] = Query(None, description="Comma-separated record types"),
    origins: Optional[str] = Query(None, description="Comma-separated origins: COLLECTION, CONNECTOR"),
    connector_ids: Optional[str] = Query(None, description="Comma-separated connector instance IDs"),
    author_ids: Optional[str] = Query(None, description=f"Comma-separated user or person ids, at most {MAX_AUTHOR_IDS}: records with an author edge to any of them"),
    modifier_ids: Optional[str] = Query(None, description=f"Comma-separated user or person ids, at most {MAX_AUTHOR_IDS}: records last modified by any of them"),
    indexing_status: Optional[str] = Query(None, description="Comma-separated indexing statuses"),
    created_at: Optional[str] = Query(None, description="Created date range: gte:timestamp,lte:timestamp"),
    updated_at: Optional[str] = Query(None, description="Updated date range: gte:timestamp,lte:timestamp"),
    size: Optional[str] = Query(None, description="Size range: gte:bytes,lte:bytes"),
    flattened: Optional[bool] = Query(None, description="Force flattened/recursive search (true) or direct listing (false). When omitted, computed from which filters are present."),
    include: Optional[str] = Query(None, description="Comma-separated includes: breadcrumbs, counts, availableFilters, permissions, exactTotal"),
    cursor: Optional[str] = Query(None, description="Opaque page cursor from a previous response. When set it decides listing mode, sort, filters and parent; only include comes from this request. A parent in the URL that disagrees is refused."),
    knowledge_hub_service: KnowledgeHubService = Depends(get_knowledge_hub_service),
) -> Union[KnowledgeHubNodesResponse, Dict[str, Any]]:
    """
    Get children of a specific node.

    parent_type must be one of: app, recordGroup, folder, record
    """
    valid_types = {"app", "recordGroup", "folder", "record"}
    if parent_type not in valid_types:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid parent_type. Must be one of: {', '.join(valid_types)}"
        )
    return _serialized(await _handle_get_nodes(
        request=request,
        knowledge_hub_service=knowledge_hub_service,
        parent_id=parent_id,
        parent_type=parent_type,
        only_containers=only_containers,
        page=page,
        limit=limit,
        sort_by=sort_by,
        sort_order=sort_order,
        q=q,
        node_types=node_types,
        record_types=record_types,
        origins=origins,
        connector_ids=connector_ids,
        author_ids=author_ids,
        modifier_ids=modifier_ids,
        indexing_status=indexing_status,
        created_at=created_at,
        updated_at=updated_at,
        size=size,
        flattened=flattened,
        include=include,
        cursor=cursor,
    ))


async def _handle_get_nodes(
    request: Request,
    knowledge_hub_service: KnowledgeHubService,
    parent_id: Optional[str],
    parent_type: Optional[str],
    only_containers: bool,
    page: int,
    limit: int,
    sort_by: str,
    sort_order: str,
    q: Optional[str],
    node_types: Optional[str],
    record_types: Optional[str],
    origins: Optional[str],
    connector_ids: Optional[str],
    indexing_status: Optional[str],
    created_at: Optional[str],
    updated_at: Optional[str],
    size: Optional[str],
    flattened: Optional[bool],
    include: Optional[str],
    cursor: Optional[str] = None,
    author_ids: Optional[str] = None,
    modifier_ids: Optional[str] = None,
) -> Union[KnowledgeHubNodesResponse, Dict[str, Any]]:
    """Shared handler for both root and children node retrieval."""
    try:
        user_id = request.state.user.get("userId")
        org_id = request.state.user.get("orgId")

        if not user_id or not org_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="userId and orgId are required"
            )

        # Validate parent_id format if provided
        if parent_id:
            _validate_uuid_format(parent_id, "parent_id")
            await refuse_outside_connection(
                request, request.app.state.graph_provider, org_id, user_id, parent_id,
            )

        # A limited root's own cursor decides the listing as the service's
        # cursors do; what it carries is checked below like any request.
        bounded: BoundedCursor | None = None
        outer_ext: str | None = None
        # Below a parent a bounded cursor is read only when a listing hook is installed (without one the
        # service answers it as it always has).
        if is_bounded_cursor(cursor) and (parent_id is None or await _hook_installed(
            request, knowledge_hub_service, user_id, org_id, cursor,
        )):
            try:
                bounded = decode_bounded_cursor(cursor)
            except ValueError:
                raise _bad_cursor() from None
            if bounded.mode == "named" and (parent_id is not None or not await _hook_installed(
                request, knowledge_hub_service, user_id, org_id, cursor,
            )):
                # Only a listing read from named nodes, at the root, hands such a cursor out: with no hook installed
                # it is as unreadable as it was before the mode existed.
                raise _bad_cursor()
            if bounded.bound != bound_key(connection_limit(request.state.user)):
                # Its offset and position count rows of another limit's listing.
                raise _bad_cursor()
            carried = bounded.params
            if bounded.mode == "named" and carried.get("q"):
                raise _bad_cursor()             # a listing read from named nodes never searches
            q, node_types, record_types = carried.get("q"), carried.get("node_types"), carried.get("record_types")
            origins, connector_ids = carried.get("origins"), carried.get("connector_ids")
            author_ids = carried.get("author_ids")
            modifier_ids = carried.get("modifier_ids")
            outer_ext = carried.get("listing_ext")
            if outer_ext is not None and (bounded.issued_at <= 0 or time.time() - bounded.issued_at > EXT_CURSOR_MAX_AGE):
                # As short-lived as the service's extended cursor: its offset counts rows of a scope read long ago.
                raise _bad_cursor()
            indexing_status, size = carried.get("indexing_status"), carried.get("size")
            created_at, updated_at = carried.get("created_at"), carried.get("updated_at")
            sort_by, sort_order = carried.get("sort_by", sort_by), carried.get("sort_order", sort_order)
            only_containers, flattened = carried.get("only_containers", False), carried.get("flattened")

        # Validate and sanitize search query
        if q:
            q = q.strip()
            if len(q.encode("utf-16-le")) // 2 < MIN_SEARCH_QUERY_LENGTH:      # as the web app counts: one emoji is two
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Search query must be at least {MIN_SEARCH_QUERY_LENGTH} characters"
                )
            if len(q) > MAX_SEARCH_QUERY_LENGTH:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Search query too long (max: {MAX_SEARCH_QUERY_LENGTH} characters)"
                )

        # Parse comma-separated parameters
        parsed_node_types = _parse_comma_separated_str(node_types)
        parsed_record_types = _parse_comma_separated_str(record_types)
        parsed_origins = _parse_comma_separated_str(origins)
        parsed_connector_ids = _parse_comma_separated_str(connector_ids)
        parsed_author_ids = _parse_author_ids(author_ids)
        parsed_modifier_ids = _parse_author_ids(modifier_ids, "modifier")
        parsed_indexing_status = _parse_comma_separated_str(indexing_status)
        parsed_include = _parse_comma_separated_str(include)

        # Validate enum-based filters (lenient - invalid values are filtered out)
        parsed_node_types = _validate_enum_values(
            parsed_node_types, _get_enum_values(NodeType), "node_types"
        )
        parsed_record_types = _validate_enum_values(
            parsed_record_types, _get_enum_values(RecordType), "record_types"
        )
        parsed_origins = _validate_enum_values(
            parsed_origins, _get_enum_values(OriginType), "origins"
        )
        # kb:read admits this listing, and collections and connectors are listed together: a token
        # without connector:read lists collections only.
        family_origins = origins_for_family(request.state.user, READ)
        if family_origins is not None:
            if not parsed_origins and flattened is None:
                # An origin filter alone would turn a browse into a search; the listing stays the one asked for.
                flattened = bool(
                    q or parsed_node_types or parsed_record_types or parsed_connector_ids or parsed_author_ids
                    or parsed_modifier_ids or parsed_indexing_status or created_at or updated_at or size
                )
            parsed_origins = [o for o in (parsed_origins or family_origins) if o in family_origins]
            if not parsed_origins:
                refuse_uncovered_family(request.state.user, CONNECTOR, READ)
            origins = ",".join(parsed_origins)  # what a cursor of this listing carries
            if cursor and bounded is None:
                # The service resumes a cursor with the filters it carries, not the request's: one issued to a listing
                # of every origin, or of the other family, must not widen this token's.
                carried_origins = await knowledge_hub_service.cursor_origins(cursor, user_id, org_id)
                if carried_origins is not None and not (carried_origins and set(carried_origins) <= set(family_origins)):
                    raise _bad_cursor()
        # connector_ids is dynamic, no enum validation needed
        parsed_indexing_status = _validate_enum_values(
            parsed_indexing_status, _get_enum_values(ProgressStatus), "indexing_status"
        )
        parsed_include = _validate_enum_values(
            parsed_include, _get_enum_values(IncludeOption), "include"
        )

        # A silent fallback here sorts by something the caller did not ask for,
        # and paging then resumes against that other order.
        if sort_by not in _get_enum_values(SortField):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Invalid sort_by: {sort_by}. "
                    f"Allowed: {', '.join(sorted(_get_enum_values(SortField)))}"
                ),
            )
        if sort_order.lower() not in _get_enum_values(SortOrder):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Invalid sort_order: {sort_order}. "
                    f"Allowed: {', '.join(sorted(_get_enum_values(SortOrder)))}"
                ),
            )
        sort_order = sort_order.lower()

        # Parse date and size ranges
        parsed_created_at = _parse_date_range(created_at)
        parsed_updated_at = _parse_date_range(updated_at)
        parsed_size = _parse_size_range(size)
        listing, url_ext, ext = await _resolve_listing(
            request, knowledge_hub_service, user_id, org_id, cursor, bounded, outer_ext,
        )
        if bounded is not None and bounded.mode == "named" and not listing.active:
            raise _bad_cursor()
        listing_params = {
            "q": (q or None) if listing.active else q, "sort_by": sort_by, "sort_order": sort_order, "node_types": node_types,
            "record_types": record_types, "origins": origins, "connector_ids": connector_ids,
            "author_ids": ",".join(parsed_author_ids) if parsed_author_ids else None,
            "modifier_ids": ",".join(parsed_modifier_ids) if parsed_modifier_ids else None,
            "indexing_status": indexing_status, "created_at": created_at, "updated_at": updated_at,
            "size": size, "only_containers": only_containers, "flattened": flattened,
            "listing_ext": ext if listing.active else None,
        }

        if listing.active:
            _refuse_unrefillable(cursor, bounded, page, (parent_id, parent_type))
        query: dict[str, Any] = {
            "user_id": user_id,
            "org_id": org_id,
            "parent_id": parent_id,
            "parent_type": parent_type,
            "only_containers": only_containers,
            "page": page,
            "limit": limit,
            "sort_by": sort_by,
            "sort_order": sort_order,
            "q": q,
            "node_types": parsed_node_types,
            "record_types": parsed_record_types,
            "origins": parsed_origins,
            "connector_ids": parsed_connector_ids,
            "author_ids": parsed_author_ids,
            "modifier_ids": parsed_modifier_ids,
            "indexing_status": parsed_indexing_status,
            "created_at": parsed_created_at,
            "updated_at": parsed_updated_at,
            "size": parsed_size,
            "flattened": flattened,
            "include": parsed_include,
            "cursor": cursor,
            "is_org_admin": is_request_admin(request),
        }
        if listing.active:
            query.update(listing=listing, ext=url_ext, outer_ext=outer_ext)
        with _constant_unavailable(listing):
            limit_sources = connection_limit(request.state.user)
            # Past this the web app has stopped waiting: what the listing still asks the graph is ended there.
            with deadline_after(_deadline_seconds(listing)):
                async with _in_listing(listing, ext) as prepared:
                    page_read = None
                    if listing.active:
                        limited = limit_sources is not None
                        named = NO_NAMED
                        held: dict[str, Any] = {}
                        leads = _leads_with_apps(query)
                        _refuse_phase(bounded, query["sort_by"], leads=leads)
                        leading: list[NodeItem] | None = None
                        # A search page of a walk whose leading apps were cut says so again (its cursor carries it).
                        capped = bool(bounded is not None and bounded.mode == "search" and bounded.capped)
                        if leads and (bounded is None or bounded.mode in ("named", "apps")):
                            leading, capped = await _leading_apps(request, knowledge_hub_service, query, org_id, listing, prepared, limited=limited, held=held)
                        if _named_candidate(query, bounded):
                            named = await _named_set(request, knowledge_hub_service, query, org_id, listing, prepared, limited=limited, held=held)
                        result = None
                        if named.nodes is not None:
                            # Listed from the nodes the listing names: each already admitted, so only the request's own
                            # filters, the connection limit and the page remain.
                            try:
                                result = await _listing_named(
                                    request, knowledge_hub_service, query, org_id, named.nodes,
                                    bounded=bounded, params=listing_params, limited=limited, arrows=named.arrows, fields=named.fields,
                                    record_types_hold_folders=named.record_types_hold_folders,
                                    leading=leading, capped=capped,
                                )
                            except NamedFallback:
                                named = NamedSet(None, True)         # the page's arrows ran out of time: read as a listing that cannot be named is read
                        if result is not None:
                            pass
                        elif bounded is not None and bounded.mode == "named":
                            # The nodes can no longer be named (the listing grew, or ran out of time): the listing starts again at
                            # its first page, and says so.
                            result = await _listing_refill(
                                request, knowledge_hub_service, {**query, "cursor": None, "page": 1}, listing,
                                bounded=None, params=listing_params, limited=limited, no_422=True, gate=held.get("gate"),
                                leading=leading, capped=capped,
                            )
                            result.listingRestarted = True
                        else:
                            # Every row of the other way an active listing is read is admitted by the listing before it is paged.
                            result = await _listing_refill(
                                request, knowledge_hub_service, query, listing,
                                bounded=bounded, params=listing_params, limited=limited, no_422=named.no_422 or bool(leading), gate=held.get("gate"),
                                leading=leading, capped=capped,
                            )
                    elif parent_id is None and limit_sources is not None:
                        page_read = _root_inside_connection(
                            request, knowledge_hub_service, query, bounded=bounded, params=listing_params,
                        )
                    else:
                        page_read = knowledge_hub_service.get_nodes(**query)
                    if page_read is not None:
                        result = await (_until_client_left(request, page_read) if IncludeOption.EXACT_TOTAL.value in (parsed_include or []) else page_read)
            if limit_sources is not None:
                _offer_whole_apps_only(result, limit_sources.get("apps") or [])

            if not result.success:
                # The service flags what it wrote for a person with a 4xx code (a node
                # that is gone, a link that asks for the wrong kind of thing). Anything
                # else is ours to explain, so its text never reaches the toast — and
                # the words themselves decide nothing, since an exception's text can
                # read like anything.
                said = result.error or ""
                code = result.errorCode or 0
                if said and HTTP_CLIENT_ERROR_MIN <= code < HTTP_SERVER_ERROR_MIN:
                    status_code = code
                    error_detail = said
                elif said and code == status.HTTP_503_SERVICE_UNAVAILABLE:
                    # Busy, not broken: the caller is told when to come back.
                    raise HTTPException(status_code=code, detail=said, headers={"Retry-After": "5"})
                else:
                    status_code = status.HTTP_500_INTERNAL_SERVER_ERROR
                    error_detail = action_failed("open this collection")

                raise HTTPException(
                    status_code=status_code,
                    detail=error_detail
                )

            if parent_id:
                # Asked only once the node opened for this caller: one they cannot open answers as missing above,
                # whatever its family.
                await refuse_node_outside_family(request.state.user, request.app.state.graph_provider, parent_id, READ)
            available = result.filters.available if family_origins is not None and result.filters else None
            if available is not None:
                # The filter options are read from everything the user can open: a token of one family is offered
                # that family's origin and sources alone.
                available.origins = [o for o in available.origins if o.id in family_origins]
                hidden = await ids_outside_family(
                    request.state.user, request.app.state.graph_provider, [c.id for c in available.connectors], READ,
                )
                available.connectors = [c for c in available.connectors if c.id not in hidden]

            # Every listing above keeps to the limit before it is paged; this only
            # guards against a row that should not have reached it. A node inside
            # the limit can sit in a folder outside it, as a file or folder the
            # limit names does: that folder is left out of the row's parent, the
            # browsed node's parent and the breadcrumbs rather than named.
            named_ids = [i for item in result.items for i in (item.id, item.parentId, item.parent and item.parent.id)]
            named_ids += [crumb.id for crumb in result.breadcrumbs or []]
            named_ids.append(result.parentNode.id if result.parentNode else None)
            outside = await ids_outside_connection(
                request, request.app.state.graph_provider, org_id, user_id, [i for i in named_ids if i],
            )
            if outside:
                result.items = [item for item in result.items if item.id not in outside]
                for item in result.items:
                    if item.parentId in outside or (item.parent and item.parent.id in outside):
                        item.parentId = None
                        item.parent = None
                if result.breadcrumbs:
                    result.breadcrumbs = [crumb for crumb in result.breadcrumbs if crumb.id not in outside]
                if result.parentNode and result.parentNode.id in outside:
                    result.parentNode = None
                if result.typed_records:
                    result.typed_records = {k: v for k, v in result.typed_records.items() if k not in outside}

            return result

    except HTTPException as he:
        raise he
    except Exception as e:
        raise_if_unavailable(e)
        _log.error("_handle_get_nodes failed: %s", e, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=action_failed("open this collection")
        ) from e




async def _hook_installed(
    request: Request, service: KnowledgeHubService, user_id: str, org_id: str, cursor: str | None,
) -> bool:
    """Whether a listing hook is installed, asked with the extension a bounded cursor carries. The cursor is only
    peeked at: nothing of it is trusted or kept, and a token that does not decode asks with no extension."""
    try:
        peeked = decode_bounded_cursor(cursor or "").params.get("listing_ext")
    except Exception:  # whatever makes it unreadable, the decode that follows answers it
        peeked = None
    listing = await edition_services.knowledge_hub_listing(
        request.query_params, user_id, org_id, request.app.state.graph_provider,
        getattr(service, "config_service", None), cursor_ext=peeked,
    )
    return listing is not NO_LISTING


def _refuse_unrefillable(
    cursor: str | None, bounded: BoundedCursor | None, page: int, place: tuple[str | None, str | None],
) -> None:
    """An active listing is read only through ``_listing_refill``, which resumes only its own cursor, under the node it
    was issued for, and reads at most one page's rows per request: any other way in is a 400."""
    if cursor:
        if bounded is None or bounded.mode not in ("search", "named", "apps") or bounded.parent != place:
            raise _bad_cursor()
        if bounded.mode in ("named", "apps") and place != (None, None):
            raise _bad_cursor()                 # a listing is read from named nodes, and leads with apps, at the root only
    elif page > 1:
        raise _page_walk_refused(1)


async def _until_client_left(request: Request, work: Coroutine[Any, Any, KnowledgeHubNodesResponse]) -> KnowledgeHubNodesResponse:
    """``work``, ended when its client leaves (another filter, a closed tab): an exact total can take seconds and holds one of
    few turns (``exact_turn``), so one that nobody waits for any more would keep the next one waiting. The disconnect is
    awaited: behind a ``BaseHTTPMiddleware``, as here, ``request.is_disconnected()`` always answers False."""
    async def left() -> None:
        while (await request.receive())["type"] != "http.disconnect":
            pass
    task, gone = spawn_in_request(work, name="kh-exact-total"), spawn_in_request(left(), name="kh-client-left")
    try:
        await asyncio.wait({task, gone}, return_when=asyncio.FIRST_COMPLETED)
        if not task.done() and gone.exception() is None:
            raise HTTPException(status_code=499, detail="Client closed request")
        return await task
    finally:
        task.cancel()
        gone.cancel()
        await asyncio.gather(task, gone, return_exceptions=True)


def _deadline_seconds(listing: KnowledgeHubListing) -> float | None:
    """The request deadline: the listing's own while it is active, else the plain listing's."""
    return (listing.deadline_seconds() if listing.active else None) or knowledge_hub_deadline_seconds()


async def _resolve_listing(
    request: Request, service: KnowledgeHubService, user_id: str, org_id: str, cursor: Optional[str],
    bounded: BoundedCursor | None, outer_ext: str | None,
) -> tuple[KnowledgeHubListing, str | None, str | None]:
    """The request's listing extension, the ``ext`` of its own parameters and the one it runs under (its own, else its
    cursor's). Without a hook nothing is read from the cursor. Two that differ are a 400."""
    params = request.query_params
    config_service = getattr(service, "config_service", None)
    graph_provider = request.app.state.graph_provider
    listing = await edition_services.knowledge_hub_listing(
        params, user_id, org_id, graph_provider, config_service, cursor_ext=outer_ext,
    )
    if listing is NO_LISTING:
        if outer_ext is not None:
            raise _bad_cursor()                 # with no extension a carried ext was edited in: refused as before it was a carried key
        return listing, None, None
    # A hook is installed: a failure resolving the cursor's ext answers the listing's 503 even before it is known active.
    with _constant_unavailable(listing, hooked=True):
        url_ext = listing.canonical(params)
        if bounded is not None and url_ext is not None and outer_ext is None:
            # A bounded cursor issued without the extension: its offset counts rows of another listing.
            raise _bad_cursor()
        cursor_ext = outer_ext
        if cursor_ext is None and cursor and bounded is None:
            cursor_ext = await service.cursor_ext(cursor, user_id, org_id)
            if cursor_ext is not None:
                listing = await edition_services.knowledge_hub_listing(
                    params, user_id, org_id, graph_provider, config_service, cursor_ext=cursor_ext,
                )
        if url_ext is not None and cursor_ext is not None and url_ext != cursor_ext:
            raise _bad_cursor()
    return listing, url_ext, url_ext if url_ext is not None else cursor_ext


@contextlib.asynccontextmanager
async def _in_listing(listing: KnowledgeHubListing, ext: str | None) -> AsyncIterator[object]:
    """Every read of an active listing runs inside its boundary, over what ``prepare`` built once for the request (which it
    hands to the block)."""
    if not listing.active:
        yield None
        return
    with listing.boundary():
        prepared = await listing.prepare(ext) if ext is not None else None
        async with listing.scope(prepared):
            yield prepared


@contextlib.contextmanager
def _constant_unavailable(listing: KnowledgeHubListing, *, hooked: bool = False) -> Iterator[None]:
    """While a listing is active (or, with ``hooked``, while a hook's cursor is resolved), every failure but a deliberate
    4xx answers the listing's one constant 503, so the answer says nothing of the cause."""
    if not (listing.active or hooked):
        yield
        return
    try:
        yield
    except HTTPException as exc:
        if exc.status_code < HTTP_SERVER_ERROR_MIN:
            raise
        if exc.__cause__ is not None:
            # A 5xx made from a failure (a permission check the graph could not answer) that nobody logged.
            error_class.log_failure(_log, "knowledge_hub.listing.failed", exc.__cause__, include_error_text=False)
        # A 5xx without a cause is the service's refusal, logged there first: replaced, not logged again.
        raise listing.unavailable() from None
    except Exception as exc:
        # Logged here, once, because the constant answer below replaces it (`from None` keeps its text out of the answer).
        error_class.log_failure(_log, "knowledge_hub.listing.failed", exc, include_error_text=False)
        raise listing.unavailable() from None


# The service refuses a page number past this; a later page is reached by cursor.
_MAX_PAGE_WALK = 50
# A search inside a limit below app level reads every page before the one asked
# for, up to BOUNDED_MAX_BATCHES listing reads each, so a page number is walked
# only this far; past it the caller pages by cursor, one page per request.
_MAX_BOUNDED_SEARCH_PAGE = 5
# The service's largest page.
_APP_BATCH = 200
# What an active listing reads per call, and the rows one request scans at most (REFILL_BATCH x BOUNDED_MAX_BATCHES).
REFILL_BATCH = _APP_BATCH
REFILL_SCAN_ROWS = REFILL_BATCH * BOUNDED_MAX_BATCHES
_INVALID_LIMIT_CURSOR = "Invalid cursor: issued for a different listing"
# The includes of a total that a listing assembled here counts itself: none of the pages it reads is asked for them.
_COUNTED = ("counts", "exactTotal")
_COUNT_LABELS = {"app": "apps", "folder": "folders", "recordGroup": "groups", "record": "records"}
# None is a missing value: `_sorted_like_the_providers` puts it last.
_SORT_KEYS = {
    "name": lambda item: None if item.name is None else item.name.lower(),
    "createdAt": lambda item: item.createdAt,
    "updatedAt": lambda item: item.updatedAt,
    "size": lambda item: item.sizeInBytes,
    "type": lambda item: str(item.nodeType),
    "origin": lambda item: str(item.origin),
}


def _sorted_like_the_providers(rows: list, sort_by: str, direction: str) -> list:
    """The graph providers' page order: rows with no value last in either
    direction, the value in the asked direction, then id ascending. Rows sorted
    here sit beside rows the providers sorted, so the two orders must agree."""
    key = _SORT_KEYS.get(sort_by, _SORT_KEYS["name"])
    # Stable passes, least significant first, so only the value term is reversed.
    by_id = sorted(rows, key=lambda item: sort_order(item.id))
    with_value = [item for item in by_id if key(item) is not None]
    without = [item for item in by_id if key(item) is None]
    return sorted(with_value, key=lambda item: sort_order(key(item)), reverse=direction == "desc") + without


def _bad_cursor() -> HTTPException:
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=_INVALID_LIMIT_CURSOR)


def _page_walk_refused(most: int = _MAX_PAGE_WALK) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail=f"Invalid page: page must not exceed {most}. Use the cursor from a previous response.",
    )


async def _root_inside_connection(
    request: Request, service: KnowledgeHubService, query: dict[str, Any],
    *, bounded: BoundedCursor | None, params: dict[str, Any],
) -> KnowledgeHubNodesResponse:
    """The root listing or global search of a connected app with a limit, paged
    over what the limit admits only.

    A limit of whole apps narrows the listing query itself. A limit that also
    names folders or files cannot be put in the query: a browse lists what the
    limit names, and a search reads the query's pages and keeps what it admits.
    """
    limit_sources = connection_limit(request.state.user) or {}
    whole, partial = await connection_apps(
        request, request.app.state.graph_provider, query["org_id"], query["user_id"],
    )
    cursor = query["cursor"]
    # The service's own cursor checks it was issued to a listing narrowed the same way.
    if not names_below_apps(limit_sources) or (cursor and bounded is None):
        return await service.get_nodes(**query, within_app_ids=whole)

    if bounded is not None:
        mode, seen, position = bounded.mode, bounded.seen, bounded.position
    else:
        if query["page"] > _MAX_PAGE_WALK:
            raise _page_walk_refused()
        flattened = query["flattened"]
        # As the service decides it: a people filter always searches.
        searching = True if query["author_ids"] or query["modifier_ids"] or "listing" in query else flattened if flattened is not None else service._has_flattening_filters(
            query["q"], query["node_types"], query["record_types"], query["origins"],
            query["connector_ids"], query["indexing_status"], query["created_at"],
            query["updated_at"], query["size"], author_ids=query["author_ids"], modifier_ids=query["modifier_ids"],
        )
        mode, seen, position = ("search" if searching else "browse"), 0, Position()
    if mode == "search" and not cursor and query["page"] > _MAX_BOUNDED_SEARCH_PAGE:
        raise _page_walk_refused(_MAX_BOUNDED_SEARCH_PAGE)
    if mode == "search":
        response = await _search_inside_connection(
            request, service, query, whole | partial, seen=seen, position=position, by_cursor=bool(cursor),
            params=params,
        )
    else:
        offset = seen if cursor else (query["page"] - 1) * query["limit"]
        response = await _named_root(request, service, query, whole | partial, offset=offset, params=params)
    return response


def _offer_whole_apps_only(response: KnowledgeHubNodesResponse, whole_apps: list[str]) -> None:
    """A filter option carries its app's or collection's own name, so a
    connected app with a limit is offered only those its limit covers whole:
    not one it covers in part, nor one outside it. The root listing is read
    over every app the limit touches, and a node below it over the user's
    whole gate."""
    filters = getattr(response, "filters", None)
    available = filters.available if filters is not None else None
    if available is not None:
        whole = set(whole_apps)
        available.connectors = [option for option in available.connectors if option.id in whole]


def _admits(
    item: NodeItem, query: dict[str, Any], authored: frozenset[str] = frozenset(), admitted: frozenset[str] | None = None, *, record_types_hold_folders: bool = True,
) -> bool:
    """Whether ``item`` passes the request's filters, as the listing query applies them. ``authored``: the
    records among the items with an Author-facet edge to one of ``author_ids`` and a Last modified by edge to one of ``modifier_ids``, for each one sent (:func:`_authored`). ``admitted``: with an
    active listing, the ids its scope admits; a row outside it is never listed."""
    if admitted is not None and item.id not in admitted:
        return False
    if (query.get("author_ids") or query.get("modifier_ids")) and not (item.nodeType == "record" and item.id in authored):
        return False
    q = query["q"]
    if q and q.casefold() not in (item.name or "").casefold():
        return False
    for allowed, value in (
        (query["node_types"], item.nodeType), (query["record_types"], item.recordType),
        (query["origins"], item.origin), (query["indexing_status"], item.indexingStatus),
    ):
        if allowed and value not in allowed:
            return False
    if query["record_types"] and not record_types_hold_folders and item.nodeType != "record":
        return False          # the store's own rule: a record type narrows to the rows that are records (a folder is none)
    connector_ids = query["connector_ids"]
    if connector_ids and item.connectorId not in connector_ids and item.id not in connector_ids:
        return False
    if query["only_containers"] and not (item.hasChildren or item.nodeType in ("app", "recordGroup", "folder")):
        return False
    for bounds, value in (
        (query["created_at"], item.createdAt), (query["updated_at"], item.updatedAt), (query["size"], item.sizeInBytes),
    ):
        if not bounds:
            continue
        if value is None:
            return False
        if bounds.get("gte") is not None and value < bounds["gte"]:
            return False
        if bounds.get("lte") is not None and value > bounds["lte"]:
            return False
    return True


async def _authored(graph_provider: Any, query: dict[str, Any], org_id: str, items: list[NodeItem]) -> frozenset[str]:  # noqa: ANN401
    """The record items with an Author-facet edge to one of the request's ``author_ids`` and a Last modified by edge to one of its
    ``modifier_ids`` (each clause only when sent), read as the listing reads them: of the request's org, to a user or a person node of it."""
    people = [*(author_people(query["author_ids"]) if query.get("author_ids") else []),
              *(modifier_people(query["modifier_ids"]) if query.get("modifier_ids") else [])]
    record_ids = [item.id for item in items if item.nodeType == "record"]
    if not people or not record_ids:
        return frozenset()
    found: set[str] = set()
    for start in range(0, len(record_ids), RECORDS_MATCHING_MAX_IDS):
        found |= await graph_provider.get_record_ids_matching(
            record_ids[start:start + RECORDS_MATCHING_MAX_IDS], org_id, people=people,
        )
    return frozenset(found)


def _counts(items: list[NodeItem]) -> CountsInfo:
    by_type: dict[str, int] = {}
    for item in items:
        by_type[str(item.nodeType)] = by_type.get(str(item.nodeType), 0) + 1
    return CountsInfo(
        items=[CountItem(label=_COUNT_LABELS.get(t, t), count=n) for t, n in sorted(by_type.items())],
        total=len(items),
    )


async def _named_root(
    request: Request, service: KnowledgeHubService, query: dict[str, Any], apps: frozenset,
    *, offset: int, params: dict[str, Any],
) -> KnowledgeHubNodesResponse:
    """The root of a connection limited below app level: each app, record
    group, folder and file its limit names that the user can read, as one
    listing with exact totals."""
    include = query["include"] or []
    org_id = query["org_id"]
    bound = bound_key(connection_limit(request.state.user))
    named = await named_inside_connection(
        request, request.app.state.graph_provider, org_id, query["user_id"],
    )
    named_apps = {node.id for node in named if node.node_type == "app"}
    # Read over every app the limit touches; an app reached only through some
    # of its folders is neither listed nor offered as a filter option.
    listing = await service.get_nodes(
        **{**query, "page": 1, "limit": _APP_BATCH, "cursor": None, "flattened": False,
           "include": [i for i in include if i not in _COUNTED] or None},
        within_app_ids=apps,
    )
    if not listing.success:
        return listing
    rows = [item for item in listing.items if item.id in named_apps]
    batch, number = listing, 1
    while named_apps - {item.id for item in rows} and batch.pagination and batch.pagination.hasNext:
        number += 1
        following = batch.pagination.nextCursor
        batch = await service.get_nodes(
            **{**query, "page": 1 if following else number, "limit": _APP_BATCH, "cursor": following,
               "flattened": False, "include": None},
            within_app_ids=apps,
        )
        if not batch.success:
            return batch
        rows += [item for item in batch.items if item.id in named_apps]
    named_items = await service.named_node_items(query["user_id"], org_id, named)
    authored = await _authored(request.app.state.graph_provider, query, org_id, named_items)
    admitted = await query["listing"].admits(named_items) if "listing" in query else None
    rows += [item for item in named_items if _admits(item, query, authored, admitted)]
    rows = _sorted_like_the_providers(rows, query["sort_by"], query["sort_order"])
    limit = query["limit"]
    page = rows[offset:offset + limit]
    # The named rows are not from get_nodes: their records get their people here, for this page only.
    await service.attach_people_for_user(page, query["user_id"], org_id)
    end = offset + len(page)
    return KnowledgeHubNodesResponse(
        success=True,
        items=page,
        pagination=PaginationInfo(
            limit=limit,
            totalItems=len(rows),
            hasNext=end < len(rows),
            hasPrev=offset > 0,
            startIndex=offset + 1 if page else 0,
            endIndex=end,
            currentPageItems=len(page),
            nextCursor=encode_bounded_cursor("browse", end, params=params, bound=bound) if end < len(rows) else None,
            prevCursor=(
                encode_bounded_cursor("browse", max(0, offset - limit), params=params, bound=bound)
                if offset > 0 else None
            ),
            page=query["page"] if query["cursor"] is None else None,
            totalPages=(len(rows) + limit - 1) // limit if query["cursor"] is None else None,
        ),
        filters=listing.filters,
        permissions=listing.permissions,
        breadcrumbs=[] if "breadcrumbs" in include else None,
        counts=_counts(rows) if "counts" in include else None,
    )


def _resume(read: BoundedRead, limit: int) -> Position | None:
    """Where the page after a read's first ``limit`` rows starts; None when none follows."""
    if len(read.kept) > limit:
        return read.after[limit - 1]
    return read.stop


async def _search_inside_connection(
    request: Request, service: KnowledgeHubService, query: dict[str, Any], apps: frozenset,
    *, seen: int, position: Position, by_cursor: bool, params: dict[str, Any],
) -> KnowledgeHubNodesResponse:
    """A global search of a connection limited below app level: the search's
    own pages, narrowed to the apps the limit touches, refilled with what the
    limit admits. The total counts what has been found so far, and is final
    once no page follows."""
    graph_provider = request.app.state.graph_provider
    org_id, user_id, limit = query["org_id"], query["user_id"], query["limit"]
    include = query["include"] or []
    extras = [i for i in include if i not in _COUNTED] or None
    final = False

    async def fetch(at: Position, *, first: bool) -> KnowledgeHubNodesResponse:
        return await service.get_nodes(
            **{**query, "page": 1 if at.cursor else at.page, "limit": BOUNDED_BATCH, "cursor": at.cursor,
               "flattened": True, "include": extras if first and final else None},
            within_app_ids=apps,
        )

    async def inside(ids: list[str]) -> set[str]:
        return set(ids) - await ids_outside_connection(request, graph_provider, org_id, user_id, ids)

    pages = 1 if by_cursor else query["page"]
    for number in range(1, pages + 1):
        final = number == pages
        read = await read_inside(fetch, inside, start=position, want=limit + 1)
        if read.failed:
            return read.first
        if final:
            break
        following = _resume(read, limit)
        seen += min(len(read.kept), limit)
        if following is None:
            # Asked for a page past the last one.
            read.kept, read.after, read.stop, read.exhausted = [], [], None, True
            break
        position = following
    items = read.kept[:limit]
    following = _resume(read, limit)
    return KnowledgeHubNodesResponse(
        success=True,
        items=items,
        pagination=PaginationInfo(
            limit=limit,
            totalItems=seen + len(read.kept),
            hasNext=following is not None,
            hasPrev=seen > 0,
            startIndex=seen + 1 if items else 0,
            endIndex=seen + len(items),
            currentPageItems=len(items),
            nextCursor=(
                encode_bounded_cursor(
                    "search", seen + len(items), following, params,
                    bound=bound_key(connection_limit(request.state.user)),
                )
                if following is not None else None
            ),
            page=None if by_cursor else query["page"],
        ),
        filters=read.first.filters,
        permissions=read.first.permissions,
        breadcrumbs=[] if "breadcrumbs" in include else None,
        # Counted only when this one read covered the whole answer.
        counts=_counts(read.kept) if "counts" in include and seen == 0 and read.exhausted else None,
    )


def _named_candidate(query: dict[str, Any], bounded: BoundedCursor | None) -> bool:
    """Whether the listing may be read from named nodes: at the root, with no search text, and not on a page of the refill
    (a refill's cursor stays a refill's)."""
    return query["parent_id"] is None and not query["q"] and (bounded is None or bounded.mode == "named")


async def _named_set(
    request: Request, service: KnowledgeHubService, query: dict[str, Any], org_id: str, listing: KnowledgeHubListing, prepared: object,
    *, limited: bool, held: dict[str, Any] | None = None,
) -> NamedSet:
    """What the listing names for this request. The root gate is read only if the listing asks for it."""
    hook = getattr(listing, "named_nodes", None)
    if hook is None:
        return NO_NAMED                          # a listing written before this hook existed names nothing

    async def gate() -> RootGate | None:
        return _hook_view(await _shared_gate(request, service, query, org_id, limited=limited, held=held if held is not None else {}))

    return await hook(prepared, gate)


def _hook_view(gate: RootGate | None) -> RootGate | None:
    """A listing hook's own copy of the root gate: whatever the hook does to it, the server keeps deciding access from its snapshot."""
    return copy.deepcopy(gate)


async def _shared_gate(
    request: Request, service: KnowledgeHubService, query: dict[str, Any], org_id: str, *, limited: bool, held: dict[str, Any],
) -> RootGate | None:
    """The root gate of the request, read once however often it is asked for and however many of the listing's hooks ask at the same time: the first ask starts the read, the
    others wait for that one (an answer of None is an answer too). A listing that has to start again reads from ``held["gate"]``, not from the graph again."""
    if "gate_read" not in held:
        async def read() -> RootGate | None:
            user_id = query["user_id"]
            within = await _within_apps(request, org_id, user_id) if limited else None
            gate = await service.named_gate(user_id, org_id, within_app_ids=within, connector_ids=query["connector_ids"])
            if gate is not None:
                held["gate"] = gate
            return gate

        held["gate_read"] = spawn_in_request(read(), name="kh-shared-gate")
    return await held["gate_read"]


async def _listing_named(
    request: Request, service: KnowledgeHubService, query: dict[str, Any], org_id: str, nodes: list[Any],
    *, bounded: BoundedCursor | None, params: dict[str, Any], limited: bool,
    arrows: Callable[[list[str]], Awaitable[dict[str, bool]]] | None = None,
    fields: Callable[[list[str]], Awaitable[dict[str, Mapping[str, Any]]]] | None = None,
    record_types_hold_folders: bool = True, leading: list[NodeItem] | None = None, capped: bool = False,
) -> KnowledgeHubNodesResponse:
    """The root of an active listing read from the nodes it names, each already readable and admitted: the request's filters,
    the connection limit, the providers' order and one page of the rest, with exact totals. Read again on every page."""
    graph_provider = request.app.state.graph_provider
    user_id, limit = query["user_id"], query["limit"]
    include = query["include"] or []
    extras = [i for i in include if i not in _COUNTED] or None
    items = await service.named_node_items(user_id, org_id, nodes)
    fielded = False
    if fields is not None and items and _fields_decide(query):
        # A value the filters or the order read (the size, the connector) that the node's own document lacks is settled BEFORE the page is cut: a row is not dropped
        # (or placed among those with no value) for a value only the listing's fields carry. The rest of the fields are read for the page's rows only.
        await service.apply_named_fields(items, await fields([item.id for item in items]), user_id, org_id)
        fielded = True
    authored = await _authored(graph_provider, query, org_id, items)
    rows = [item for item in items if _admits(item, query, authored, record_types_hold_folders=record_types_hold_folders)]
    if limited and rows:
        outside = await ids_outside_connection(request, graph_provider, org_id, user_id, [item.id for item in rows])
        rows = [item for item in rows if item.id not in outside]
    rows = _sorted_like_the_providers(rows, query["sort_by"], query["sort_order"])
    front = len(leading or [])
    if leading:
        rows = [*leading, *rows]            # the leading apps first, then the request's order
    if bounded is not None and bounded.key is not None:
        # Resumed by the sort value and id of the last row handed out, so a row that stopped matching in between neither repeats nor hides another one (an offset would).
        # The leading apps are their own run at the front: a cursor from there (``apps_done`` unset) continues them, one from after them continues the rest.
        if _leads_with_apps(query) and not bounded.apps_done:
            tail = [*_apps_after(rows[:front], bounded.key, query), *rows[front:]]
        else:
            tail = _apps_after(rows[front:], bounded.key, query)
        offset = len(rows) - len(tail)
    else:
        offset = bounded.seen if bounded is not None else (query["page"] - 1) * limit
    page = rows[offset:offset + limit]
    if arrows is not None and page:
        # The arrows of the rows of THIS page only (as the providers read them), after the filters, the order and the offset.
        settled = await arrows([item.id for item in page])
        for item in page:
            if item.id in settled:
                item.hasChildren = settled[item.id]
    if fields is not None and page and not fielded:
        # The fields the provider's rows carry beyond the node's document, of THIS page's rows only.
        await service.apply_named_fields(page, await fields([item.id for item in page]), user_id, org_id)
    await service.attach_people_for_user(page, user_id, org_id)
    end = offset + len(page)
    bound = bound_key(connection_limit(request.state.user))
    place = (query["parent_id"], query["parent_type"])
    leads = _leads_with_apps(query)

    def after(index: int) -> dict[str, Any]:
        """The cursor arguments that resume after ``rows[index]``; none (resumed by its offset) when there is no such row."""
        if not 0 <= index < len(rows):
            return {}
        row = rows[index]
        return {"key": (getattr(row, _SORT_ATTR.get(query["sort_by"], "name")), row.id), "apps_done": leads and index >= front}

    filters, permissions = await _page_meta(request, service, query, org_id, extras, limited=limited)
    return KnowledgeHubNodesResponse(
        success=True,
        items=page,
        pagination=PaginationInfo(
            limit=limit,
            totalItems=len(rows),
            totalCapped=capped,
            hasNext=end < len(rows),
            hasPrev=offset > 0,
            startIndex=offset + 1 if page else 0,
            endIndex=end,
            currentPageItems=len(page),
            nextCursor=(
                encode_bounded_cursor("named", end, params=params, bound=bound, parent=place, **after(end - 1)) if end < len(rows) else None
            ),
            prevCursor=(
                encode_bounded_cursor("named", max(0, offset - limit), params=params, bound=bound, parent=place, **after(offset - limit - 1))
                if offset > 0 else None
            ),
            page=None if bounded is not None else query["page"],
        ),
        filters=filters,
        permissions=permissions,
        breadcrumbs=[] if "breadcrumbs" in include else None,
        counts=_counts(rows) if "counts" in include and not capped else None,     # (leading apps left out are not counted)
    )


def _fields_decide(query: dict[str, Any]) -> bool:
    """Whether a value the listing's ``fields`` supply decides which rows are listed or in what order: a size, a connector."""
    return bool(query["size"] or query["connector_ids"] or query["sort_by"] == "size")


# The sort value of a row that the providers' order reads, by the request's ``sort_by`` (the same keys as ``_SORT_KEYS``).
_SORT_ATTR = {"name": "name", "createdAt": "createdAt", "updatedAt": "updatedAt", "size": "sizeInBytes", "type": "nodeType", "origin": "origin"}


def _leads_with_apps(query: dict[str, Any]) -> bool:
    """Whether an active listing may put apps first: at the root, and only when the request names the app type. Decided from the request's own parameters (a cursor
    carries them), never from what the listing finds, so a page that continues one stays the same kind of page."""
    return query["parent_id"] is None and "app" in (query["node_types"] or [])


_NUMERIC_SORTS = ("createdAt", "updatedAt", "size")


def _key_fits(key: tuple[object, str], sort_by: str) -> bool:
    """Whether the sort value a cursor carries is of the kind the request's sort reads (a number, or text, or none): an edited one is a bad cursor, not a failed sort."""
    value = key[0]
    if value is None:
        return True
    if sort_by in _NUMERIC_SORTS:
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return isinstance(value, str)


def _refuse_phase(bounded: BoundedCursor | None, sort_by: str, *, leads: bool) -> None:
    """The cursor must be the kind this request reads: a page of the leading apps (or a search page, which resumes where it was) when apps lead; neither a page of apps
    nor a search page that says apps were handed out when not."""
    if bounded is None:
        return
    if bounded.mode in ("apps", "named") and bounded.key is not None and not _key_fits(bounded.key, sort_by):
        raise _bad_cursor()
    if leads:
        # (A search cursor with no phase flag was issued before the leading apps existed: it is already in the search phase and resumes there.)
        if bounded.mode == "apps" and bounded.key is None:
            raise _bad_cursor()
    elif bounded.mode == "apps" or bounded.apps_done:
        raise _bad_cursor()


async def _leading_apps(
    request: Request, service: KnowledgeHubService, query: dict[str, Any], org_id: str, listing: KnowledgeHubListing, prepared: object,
    *, limited: bool, held: dict[str, Any],
) -> tuple[list[NodeItem], bool]:
    """``(rows, capped)``: the apps the listing puts first, as the hub's root listing shows them to this viewer, in the request's order. The ids are the listing's; the rows
    come from the root read over those ids inside the viewer's gate (``root_app_rows``), the connection limit keeps only apps it names WHOLE (an app reached through some
    of its folders is not offered), and each row passes the listing's admission again (its fields) and the connection check. ``capped``: the listing named more than
    ``LEADING_APPS_MAX``."""
    app_ids = getattr(listing, "app_ids", None)
    if app_ids is None:
        return [], False                         # a listing written before this hook existed puts no app first
    graph_provider = request.app.state.graph_provider
    user_id = query["user_id"]
    whole: frozenset | None = None
    if limited:
        whole = frozenset((await connection_apps(request, graph_provider, org_id, user_id))[0])
    gate = await _shared_gate(request, service, query, org_id, limited=limited, held=held)
    if gate is None:
        return [], False

    async def read_gate() -> RootGate | None:
        return _hook_view(gate)

    ids = sorted(await app_ids(prepared, read_gate))
    capped = len(ids) > LEADING_APPS_MAX
    ids = ids[:LEADING_APPS_MAX]
    if whole is not None:
        ids = [i for i in ids if i in whole]
    rows = await service.root_app_rows(
        user_id, org_id, gate, ids, sort_by=query["sort_by"], sort_order=query["sort_order"], q=query["q"],
        node_types=query["node_types"], record_types=query["record_types"], origins=query["origins"],
        connector_ids=query["connector_ids"], indexing_status=query["indexing_status"], created_at=query["created_at"],
        updated_at=query["updated_at"], size=query["size"], only_containers=query["only_containers"], author_ids=query["author_ids"],
        modifier_ids=query["modifier_ids"],
    )
    if rows:
        admitted = await listing.admits(rows)
        rows = [row for row in rows if row.id in admitted]
    if limited and rows:
        outside = await ids_outside_connection(request, graph_provider, org_id, user_id, [row.id for row in rows])
        rows = [row for row in rows if row.id not in outside]
    return _sorted_like_the_providers(rows, query["sort_by"], query["sort_order"]), capped


def _apps_after(rows: list[NodeItem], key: tuple[object, str], query: dict[str, Any]) -> list[NodeItem]:
    """The leading apps that come after the one a cursor ended on, found by its sort value and id in the order the rows are sorted in, so an app that was untagged or
    removed in between neither repeats nor loses another one (a position by offset would)."""
    value, last_id = key
    probe = SimpleNamespace(id=last_id, name=None, createdAt=None, updatedAt=None, sizeInBytes=None, nodeType=None, origin=None)
    setattr(probe, _SORT_ATTR.get(query["sort_by"], "name"), value)
    ordered = _sorted_like_the_providers([*[row for row in rows if row.id != last_id], probe], query["sort_by"], query["sort_order"])
    return ordered[next(i for i, row in enumerate(ordered) if row is probe) + 1:]


async def _page_meta(
    request: Request, service: KnowledgeHubService, query: dict[str, Any], org_id: str, extras: list[str] | None, *, limited: bool,
) -> tuple[FiltersInfo, Any]:
    """``(filters, permissions)`` of a page no search read answered: the applied filters are the request's own, with no read; the options and the permissions come from one row
    read, only when asked. That row is read without the Author filter: the options and the permissions do not depend on it, and a read narrowed by it can be too wide to answer
    (the page itself was assembled already). When that read fails the page stands, with the request's applied filters and no options or permissions."""
    user_id = query["user_id"]
    filters = FiltersInfo(applied=await service._applied_filters(
        None, user_id, org_id, q=query["q"], node_types=query["node_types"], record_types=query["record_types"],
        origins=query["origins"], connector_ids=query["connector_ids"], author_ids=query["author_ids"], modifier_ids=query["modifier_ids"],
        indexing_status=query["indexing_status"], created_at=query["created_at"], updated_at=query["updated_at"],
        size=query["size"], sort_by=query["sort_by"], sort_order=query["sort_order"],
    ))
    if not extras:
        return filters, None
    first = await service.get_nodes(
        **{**query, "page": 1, "limit": 1, "cursor": None, "flattened": True, "include": extras, "author_ids": None, "modifier_ids": None},
        **({"within_app_ids": await _within_apps(request, org_id, user_id)} if limited else {}),
    )
    if not first.success:
        _log.warning("knowledge_hub.page_meta.unavailable code=%s", first.errorCode)
        return filters, None
    if first.filters is not None:
        filters.available = first.filters.available
    return filters, first.permissions


async def _within_apps(request: Request, org_id: str, user_id: str) -> frozenset:
    whole, partial = await connection_apps(request, request.app.state.graph_provider, org_id, user_id)
    return frozenset(whole | partial)


async def _listing_refill(
    request: Request, service: KnowledgeHubService, query: dict[str, Any], listing: KnowledgeHubListing,
    *, bounded: BoundedCursor | None, params: dict[str, Any], limited: bool, no_422: bool = False, gate: RootGate | None = None,
    leading: list[NodeItem] | None = None, capped: bool = False,
) -> KnowledgeHubNodesResponse:
    """A listing the extension narrows, read from the service's own search pages (under the browsed node, or from the
    root, narrowed to the connection's apps when it has a limit), each page kept to the rows ``listing.admits`` passes.

    The pages are refilled until full or ``BOUNDED_MAX_BATCHES`` reads were made, so a request reads at most
    ``REFILL_SCAN_ROWS`` rows whatever follows: a short page, or an empty one, still carries ``hasNext`` and a cursor.
    The total counts the rows found so far and is never exact while a page follows. ``no_422``: the first page never answers
    the 422 of a listing too wide to scan; it is the short or empty page with ``hasNext``.

    ``leading``: apps the listing puts first (``_leading_apps``), already admitted and in the request's order. They are their own phase, read outside the scan budget: the
    pages hand them out by key (a cursor of mode ``apps``), then the search starts from its first row (a cursor that says ``apps_done``).
    """
    graph_provider = request.app.state.graph_provider
    org_id, user_id, limit = query["org_id"], query["user_id"], query["limit"]
    include = query["include"] or []
    extras = [i for i in include if i not in _COUNTED] or None
    within: frozenset | None = None
    if limited:
        whole, partial = await connection_apps(request, graph_provider, org_id, user_id)
        within = frozenset(whole | partial)
    rows_by_id: dict[str, NodeItem] = {}
    scanned = 0
    preparing = False
    not_ready: list[str] = []

    async def fetch(at: Position, *, first: bool) -> KnowledgeHubNodesResponse:
        nonlocal scanned, preparing
        response = await service.get_nodes(
            **{**query, "page": 1 if at.cursor else at.page, "limit": REFILL_BATCH, "cursor": at.cursor,
               "flattened": True, "include": extras if first else None},
            **({"within_app_ids": within} if within is not None else {}),
            **({"gate": gate} if gate is not None else {}),
        )
        if response.success:
            preparing = preparing or bool(response.preparing)
            not_ready.extend(name for name in response.notReady or [] if name not in not_ready)
            scanned += max(len(response.items or []) - at.skip, 0)
            rows_by_id.update({item.id: item for item in response.items or []})
        return response

    async def inside(ids: list[str]) -> set[str]:
        admitted = set(await listing.admits([rows_by_id[i] for i in ids if i in rows_by_id])) & set(ids)
        if limited and admitted:
            admitted -= await ids_outside_connection(request, graph_provider, org_id, user_id, sorted(admitted))
        return admitted

    seen = bounded.seen if bounded is not None else 0
    start = bounded.position if bounded is not None else Position()
    apps_done = bounded is not None and bounded.apps_done
    lead_rows: list[NodeItem] = []
    if leading is not None and (bounded is None or bounded.mode == "apps"):
        remaining = leading if bounded is None or bounded.key is None else _apps_after(leading, bounded.key, query)
        lead_rows = remaining[:limit]
        if len(remaining) > limit:
            # A page of apps only, and more apps follow: no search read answers it, so its filters come as a named page's do.
            end = seen + len(lead_rows)
            filters, permissions = await _page_meta(request, service, query, org_id, extras, limited=limited)
            last = lead_rows[-1]
            return KnowledgeHubNodesResponse(
                success=True,
                items=lead_rows,
                pagination=PaginationInfo(
                    limit=limit, totalItems=seen + len(remaining), totalCapped=True, hasNext=True, hasPrev=False,
                    startIndex=seen + 1, endIndex=end, currentPageItems=len(lead_rows),
                    nextCursor=encode_bounded_cursor(
                        "apps", end, None, params, bound=bound_key(connection_limit(request.state.user)),
                        parent=(query["parent_id"], query["parent_type"]),
                        key=(getattr(last, _SORT_ATTR.get(query["sort_by"], "name")), last.id),
                    ),
                    page=None if bounded is not None else query["page"],
                ),
                filters=filters,
                permissions=permissions,
                breadcrumbs=[] if "breadcrumbs" in include else None,
                counts=None,                         # the search rows that follow are not read: the whole answer is not covered
            )
        start, apps_done = Position(), True
    room = limit - len(lead_rows)
    read = await read_inside(fetch, inside, start=start, want=room + 1, anchored=True)
    if read.failed:
        return read.first
    if bounded is None and not no_422 and not read.kept and read.stop is not None and scanned >= REFILL_SCAN_ROWS:
        # Page 1 read every row it may and none is the listing's: asked to be narrowed or opened at a folder.
        raise HTTPException(status_code=422, detail=str(KnowledgeHubListingTooLarge()))
    items = [*lead_rows, *read.kept[:room]]
    # With no room left (the leading apps filled the page) the search still answers whether anything follows, from its first row.
    following = _resume(read, room) if room >= 1 else (Position() if read.kept or read.stop is not None else None)
    if following is not None and following.cursor:
        # The service cursor kept on the one handed out is stamped as issued now, so a walk stays alive while each hop is
        # within the age limit of the last answer; the bounded cursor around it cannot revive an older one.
        try:
            following = replace(following, cursor=await service.renewed_cursor(following.cursor, user_id, org_id))
        except BrowseRequestError:
            raise _bad_cursor() from None
    first = read.first
    return KnowledgeHubNodesResponse(
        success=True,
        id=first.id,
        currentNode=first.currentNode,
        parentNode=first.parentNode,
        items=items,
        pagination=PaginationInfo(
            limit=limit,
            totalItems=seen + len(lead_rows) + len(read.kept),
            totalCapped=following is not None or capped,
            hasNext=following is not None,
            hasPrev=False,
            startIndex=seen + 1 if items else 0,
            endIndex=seen + len(items),
            currentPageItems=len(items),
            nextCursor=(
                encode_bounded_cursor(
                    "search", seen + len(items), following, params,
                    bound=bound_key(connection_limit(request.state.user)),
                    parent=(query["parent_id"], query["parent_type"]), apps_done=apps_done, capped=capped,
                )
                if following is not None else None
            ),
            page=None if bounded is not None else query["page"],
        ),
        filters=first.filters,
        permissions=first.permissions,
        breadcrumbs=first.breadcrumbs,
        # What the service says of its source, over every batch read: still being prepared, or sources left out.
        preparing=True if preparing else None,
        notReady=not_ready or None,
        # Counted only when this one read covered the whole answer.
        # (Not when leading apps were left out: an exhausted search does not cover them.)
        counts=_counts([*lead_rows, *read.kept]) if "counts" in include and seen == 0 and read.exhausted and not capped else None,
    )
