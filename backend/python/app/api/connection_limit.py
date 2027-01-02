"""Keeps a connected app (an OAuth app or a personal access token) to what its
user let it see, on the routes that reach a node by id or list nodes."""

from collections.abc import Awaitable, Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from typing import Any, TypeVar

from fastapi import HTTPException, Request

from app.api.middlewares.auth import connection_limit
from app.config.constants.arangodb import CollectionNames
from app.config.constants.http_status_code import HttpStatusCode
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.modules.retrieval.selection_scope import (
    CONNECTION_LIMIT_TOO_LARGE_MESSAGE,
    CONNECTION_OUTSIDE_MESSAGE,
    NamedNode,
    SelectionTooLargeError,
    connection_coverage,
    connection_named_nodes,
    groups_outside_connection,
    names_below_apps,
    outside_connection,
)
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from app.utils.user_messages import not_found

_T = TypeVar("_T")


#: On a refusal made before anything is saved, so the gateway can put back a file it has already replaced.
NOTHING_SAVED_HEADER = "X-Nothing-Saved"


@contextmanager
def before_saving() -> Iterator[None]:
    """Mark a refusal raised inside as one that saved nothing; a 5xx alone does not say."""
    try:
        yield
    except HTTPException as exc:
        exc.headers = {**(exc.headers or {}), NOTHING_SAVED_HEADER: "true"}
        raise


async def _resolved(work: Awaitable[_T]) -> _T:
    """``work``, with a limit too large to resolve answered as a 422 and a graph
    that could not answer as a 503: never as a node outside the limit."""
    try:
        return await work
    except PermissionVerificationUnavailableError as exc:
        from app.modules.retrieval.retrieval_service import (
            PERMISSION_CHECK_UNAVAILABLE_MESSAGE,
        )

        raise HTTPException(
            status_code=HttpStatusCode.SERVICE_UNAVAILABLE.value, detail=PERMISSION_CHECK_UNAVAILABLE_MESSAGE,
            headers={"Retry-After": "5"},
        ) from exc
    except SelectionTooLargeError as exc:
        raise HTTPException(
            status_code=HttpStatusCode.UNPROCESSABLE_ENTITY.value, detail=CONNECTION_LIMIT_TOO_LARGE_MESSAGE,
        ) from exc


async def ids_outside_connection(
    request: Request, graph_provider: IGraphDBProvider, org_id: str, user_id: str, node_ids: Iterable[str],
    *, fresh: bool = False,
) -> set[str]:
    """Of ``node_ids``, those the calling app may not see; none without a limit.
    A change passes ``fresh``: what a limit's folders hold is remembered for a
    while, and an item moved out of them must not be written to meanwhile."""
    return await _resolved(outside_connection(
        graph_provider, user_id, org_id, node_ids, connection_limit(request.state.user), use_memo=not fresh,
    ))


async def groups_outside_limit(
    request: Request, graph_provider: IGraphDBProvider, org_id: str, user_id: str, groups: dict[str, str],
) -> set[str]:
    """Of ``groups`` (record group id -> app id), those the calling app's limit
    does not cover, by where they sit and not by the user's grant on the group."""
    return await _resolved(groups_outside_connection(
        graph_provider, user_id, org_id, groups, connection_limit(request.state.user),
    ))


async def connection_apps(
    request: Request, graph_provider: IGraphDBProvider, org_id: str, user_id: str,
) -> tuple[frozenset[str], frozenset[str]]:
    """The apps and collections the calling app's limit names whole, and those
    it reaches only through the folders and files it names. Call it only for a
    request that carries a limit."""
    return await _resolved(connection_coverage(
        graph_provider, user_id, org_id, connection_limit(request.state.user) or {},
    ))


async def named_inside_connection(
    request: Request, graph_provider: IGraphDBProvider, org_id: str, user_id: str,
) -> list[NamedNode]:
    """What the calling app's limit names that its user can read: the items a
    browse of its root lists. Call it only for a request that carries a limit."""
    return await _resolved(connection_named_nodes(
        graph_provider, user_id, org_id, connection_limit(request.state.user) or {},
    ))


def root_lists_what_the_limit_names(limit: dict[str, list[str]] | None) -> bool:
    """Whether a browse of the root lists the items a limit names: any limit
    that names a folder or file. A limit beside whole apps lists those apps as
    items too, as the chat agent's list_files does."""
    return names_below_apps(limit)


async def ids_outside_connection_on_restore(
    request: Request,
    graph_provider: IGraphDBProvider,
    org_id: str,
    user_id: str,
    kb_id: str,
    live_ids: Sequence[str],
    trashed: Sequence[dict[str, Any]],
) -> set[str]:
    """Of a restore's ids, those the calling app may not reach.

    ``check_access`` never returns a deleted node, so a member of a delete
    batch (``trashed``, as ``get_records_in_delete_batch`` returns it) is judged
    by where it sits: a limit that names it or a folder above it admits it,
    else the live folder its batch root came from, else the collection.
    """
    limit = connection_limit(request.state.user)
    if limit is None:
        return set()
    by_id = {item["record"]["_key"]: item for item in trashed}
    named = {*(limit.get("recordGroups") or ()), *(limit.get("records") or ())}
    anchors = {item.get("parentId") or kb_id for item in trashed if item.get("parentId") not in by_id}
    outside = await ids_outside_connection(
        request, graph_provider, org_id, user_id, [*live_ids, *anchors], fresh=True,
    )

    def inside(key: str) -> bool:
        for _ in range(len(by_id)):
            parent = by_id[key].get("parentId")
            if key in named:
                return True
            if parent not in by_id:
                return (parent or kb_id) not in outside
            key = parent
        return False

    return {i for i in live_ids if i in outside} | {key for key in by_id if not inside(key)}


async def refuse_outside_connection(
    request: Request, graph_provider: IGraphDBProvider, org_id: str, user_id: str, node_id: str,
    *, fresh: bool = False,
) -> None:
    """403 when the calling app may not see ``node_id``."""
    if await ids_outside_connection(request, graph_provider, org_id, user_id, [node_id], fresh=fresh):
        raise HTTPException(status_code=HttpStatusCode.FORBIDDEN.value, detail=CONNECTION_OUTSIDE_MESSAGE)


async def refuse_new_version_outside_connection(
    request: Request, graph_provider: IGraphDBProvider, org_id: str, user_id: str, record_id: str,
) -> None:
    """403 when the folder the file is in now (at the root, its collection) is outside the calling
    app's limit: a limit that only names a file reads it and adds no version to it."""
    if connection_limit(request.state.user) is None:
        return

    async def folder_now() -> str | None:
        try:
            parent = await graph_provider.get_record_parent_info(record_id, raise_on_error=True)
            if parent:
                return parent.get("id")
            record = await graph_provider.get_document(record_id, CollectionNames.RECORDS.value, raise_on_error=True)
            return (record or {}).get("connectorId")  # at the root, the collection decides
        except Exception as exc:
            raise PermissionVerificationUnavailableError from exc

    parent_id = await _resolved(folder_now())
    if not parent_id:
        raise HTTPException(status_code=HttpStatusCode.FORBIDDEN.value, detail=CONNECTION_OUTSIDE_MESSAGE)
    await refuse_outside_connection(request, graph_provider, org_id, user_id, parent_id, fresh=True)


async def refuse_any_connection_limit(request: Request) -> None:
    """Router dependency for a view of the whole organisation, which no limit
    can bound: a connected app that is limited to some connections is refused."""
    if connection_limit(request.state.user) is not None:
        raise HTTPException(status_code=HttpStatusCode.FORBIDDEN.value, detail=CONNECTION_OUTSIDE_MESSAGE)


def connector_outside_connection(request: Request, connector_id: str) -> bool:
    """Whether the calling app's limit leaves out the connector or collection as
    a whole. Its settings, counts and syncs cover everything in it, so a limit
    that names only folders or files in it does not reach it. Whether the user
    may open it is the route's own check, and nothing is asked of the graph."""
    limit = connection_limit(request.state.user)
    return limit is not None and connector_id not in (limit.get("apps") or ())


async def keep_connector_inside_connection(connector_id: str, request: Request) -> None:
    """Route dependency for every route that takes a ``connector_id``, in the
    path or the query: a connector outside the calling app's limit answers as
    one that does not exist. Declare it before any dependency that reads the
    connector, whose answer would tell the two apart."""
    if connector_outside_connection(request, connector_id):
        raise HTTPException(status_code=HttpStatusCode.NOT_FOUND.value, detail=not_found("This connector"))


CANNOT_ADD_SOURCE_MESSAGE = (
    "This connected app is limited to some of your sources, so it cannot add a new one. "
    "Add it in PipesHub, or use a token without a limit."
)


async def refuse_new_source_with_connection_limit(request: Request) -> None:
    """Route dependency for a route that creates a connector or a collection: a limit names only
    what exists, so an app with one could not reach what it had just made."""
    if connection_limit(request.state.user) is not None:
        raise HTTPException(status_code=HttpStatusCode.FORBIDDEN.value, detail=CANNOT_ADD_SOURCE_MESSAGE)


def connectors_inside_connection(request: Request, connectors: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """The connector instances of a listing that the calling app's limit names; all of them without a limit."""
    return [c for c in connectors if not connector_outside_connection(request, str(c.get("_key") or c.get("id") or ""))]


_LISTING_BATCH = 100


async def page_inside_connection(
    request: Request,
    read: Callable[..., Awaitable[dict[str, Any]]],
    keep: Callable[[list[dict[str, Any]]], Awaitable[list[dict[str, Any]]]] | None = None,
    *,
    key: str,
    page: int,
    limit: int,
) -> dict[str, Any]:
    """One page of a listing of connectors or collections, whose rows are under
    ``key`` of what ``read(page=, limit=)`` answers; without a limit it is the
    read itself. For a calling app with a limit the page and the totals cover
    only the rows its limit names whole (and ``keep``, when given, returns).

    A connector or collection is inside a limit only when ``apps`` names it: it
    lies in no record group or folder. So the listing is read until every named
    one was seen, and only once, for its shape, when the limit names none."""
    bound = connection_limit(request.state.user)
    if bound is None:
        return await read(page=page, limit=limit)
    unseen = set(bound.get("apps") or ())
    kept: dict[str, dict[str, Any]] = {}  # by id: a row that moved between two batches is listed once
    batch, more = 1, True
    while more:
        result = await read(page=batch, limit=_LISTING_BATCH)
        if key not in result:
            return result  # the read's own refusal
        named = connectors_inside_connection(request, result[key])
        rows = await keep(named) if keep and named else named
        kept |= {str(row.get("_key") or row.get("id") or ""): row for row in rows}
        unseen -= {str(row.get("_key") or row.get("id") or "") for row in named}
        more = bool(unseen and result["pagination"].get("hasNext"))
        batch += 1
    end = page * limit
    has_prev, has_next = page > 1, end < len(kept)
    paging = {
        **result["pagination"], "page": page, "limit": limit, "totalCount": len(kept),
        "totalPages": (len(kept) + limit - 1) // limit, "hasPrev": has_prev, "hasNext": has_next,
    }
    if "nextPage" in paging:
        paging |= {"prevPage": page - 1 if has_prev else None, "nextPage": page + 1 if has_next else None}
    return {**result, key: list(kept.values())[end - limit:end], "pagination": paging}


async def connector_page_inside_connection(
    request: Request, read: Callable[..., Awaitable[dict[str, Any]]], *, page: int, limit: int,
) -> dict[str, Any]:
    """``page_inside_connection`` for a listing of connector instances."""
    return await page_inside_connection(request, read, key="connectors", page=page, limit=limit)


#: Path parameters that name a knowledge base, record group, folder or record.
_INNER_PATH_PARAMS = ("folder_id", "parent_folder_id", "record_id")
_NODE_PATH_PARAMS = ("kb_id", "record_group_id", *_INNER_PATH_PARAMS)


async def keep_path_inside_connection(request: Request) -> None:
    """Router dependency: a connected app reaches no knowledge base, folder or
    record outside its limit by id, to read it or to change it."""
    # A restore names an item in the trash, which check_access never returns;
    # the restore itself checks everything it brings back.
    route = str(getattr(request.scope.get("route"), "path", ""))
    if route.endswith("/restore"):
        return
    ids = [str(request.path_params[key]) for key in _NODE_PATH_PARAMS if request.path_params.get(key)]
    if not ids:
        return
    user = request.state.user
    graph_provider = request.app.state.graph_provider
    # /validate is the check an upload makes before it stores a file.
    fresh = request.method != "GET" or route.endswith("/validate")
    with before_saving():
        outside = await ids_outside_connection(
            request, graph_provider, user.get("orgId"), user.get("userId"), ids, fresh=fresh,
        )
    if outside and not await _only_the_collection_outside(request, graph_provider, outside):
        raise HTTPException(status_code=HttpStatusCode.FORBIDDEN.value, detail=CONNECTION_OUTSIDE_MESSAGE)


async def _only_the_collection_outside(
    request: Request, graph_provider: IGraphDBProvider, outside: set[str],
) -> bool:
    """A limit that names a folder admits it though not the collection above it,
    as long as the folder or record in the path lies in that collection."""
    kb_id = request.path_params.get("kb_id")
    inner = [str(request.path_params[key]) for key in _INNER_PATH_PARAMS if request.path_params.get(key)]
    if not kb_id or outside != {str(kb_id)} or not inner:
        return False
    for node_id in inner:
        node = await graph_provider.get_document(node_id, CollectionNames.RECORDS.value)
        if not node or node.get("connectorId") != str(kb_id):
            return False
    return True


# A record document's parents, each with the source system's id for the same
# parent: both name it, so both go when it lies outside the limit.
_RECORD_PARENT_FIELDS = {
    "recordGroupId": ("externalGroupId",),
    "rootRecordGroupId": (),
    "parentNodeId": ("externalParentId",),
}


# Neo4j stores no null property, so a record in no record group and under no
# parent node comes back without those keys and is known by its source ids.
_RECORD_DOC_KEYS = frozenset(
    (*_RECORD_PARENT_FIELDS, *(key for keys in _RECORD_PARENT_FIELDS.values() for key in keys))
)


def _record_docs(value: object) -> Iterable[dict[str, Any]]:
    """Every dict under ``value`` that carries a record's parent fields."""
    if isinstance(value, dict):
        if any(key in value for key in _RECORD_DOC_KEYS):
            yield value
        for child in value.values():
            yield from _record_docs(child)
    elif isinstance(value, list):
        for child in value:
            yield from _record_docs(child)


async def hide_record_parents_outside_connection(
    request: Request, graph_provider: IGraphDBProvider, org_id: str, user_id: str, payload: object,
    *, containers: Sequence[str] = (),
) -> None:
    """Clear, in every record document under ``payload``, each parent the
    calling app's limit leaves out, with its source id: a file the limit names
    does not name the folder above it. ``containers`` names keys of
    ``payload`` that hold an ``{id, name}`` above the record, set to None the
    same way. Nothing changes without a limit."""
    if connection_limit(request.state.user) is None:
        return
    docs = list(_record_docs(payload))
    parents = {doc[key] for doc in docs for key in _RECORD_PARENT_FIELDS if isinstance(doc.get(key), str) and doc[key]}
    # A collection file's source parent is its folder's own id, so it is
    # checked like a parent node; a connector's is the source's id, which no
    # node has, so it comes back outside.
    unplaced = {doc["externalParentId"] for doc in docs if _unplaced_source_parent(doc)}
    holder = payload if isinstance(payload, dict) else {}
    above = {key: holder[key].get("id") for key in containers if isinstance(holder.get(key), dict)}
    outside = await ids_outside_connection(
        request, graph_provider, org_id, user_id, [*parents, *unplaced, *(i for i in above.values() if i)],
    )
    for key, node_id in above.items():
        if node_id in outside:
            holder[key] = None
    whole_apps = set((connection_limit(request.state.user) or {}).get("apps") or ())
    for doc in docs:
        for key, source_keys in _RECORD_PARENT_FIELDS.items():
            if doc.get(key) in outside:
                for field in (key, *source_keys):
                    if field in doc:
                        doc[field] = None
        # A source parent with no parent node is inside when the limit covers
        # the record's whole app, or shares that parent by its id.
        if (
            _unplaced_source_parent(doc)
            and doc.get("connectorId") not in whole_apps
            and doc["externalParentId"] in outside
        ):
            doc["externalParentId"] = None


def _unplaced_source_parent(doc: dict[str, Any]) -> bool:
    parent = doc.get("externalParentId")
    return isinstance(parent, str) and bool(parent) and not doc.get("parentNodeId")


def hide_record_parents_unchecked(request: Request, payload: object) -> None:
    """For a limited caller when the limit check cannot run: clear every
    parent and source path under ``payload``, inside the limit or not. Names
    are lost, never shown unchecked. Nothing changes without a limit."""
    if connection_limit(request.state.user) is None:
        return
    for doc in _record_docs(payload):
        for key, source_keys in _RECORD_PARENT_FIELDS.items():
            for field in (key, *source_keys):
                if field in doc:
                    doc[field] = None
    _clear_source_paths(payload)


#: A file's path in its source system, which names every folder above it.
SOURCE_PATH_FIELDS = ("path", "filePath", "localFsRelativePath")
SOURCE_TRAIL_FIELD = "location"


def _clear_source_paths(value: object) -> None:
    if isinstance(value, dict):
        for key in SOURCE_PATH_FIELDS:
            if isinstance(value.get(key), str):
                value[key] = None
        # A hit's displayed folder trail names the same folders a path does.
        if isinstance(value.get(SOURCE_TRAIL_FIELD), list):
            value[SOURCE_TRAIL_FIELD] = None
        for child in value.values():
            _clear_source_paths(child)
    elif isinstance(value, list):
        for child in value:
            _clear_source_paths(child)


def _docs_with_an_app(value: object) -> Iterable[dict[str, Any]]:
    """Every dict under ``value`` that names its app (a record document)."""
    if isinstance(value, dict):
        if "connectorId" in value:
            yield value
        for child in value.values():
            yield from _docs_with_an_app(child)
    elif isinstance(value, list):
        for child in value:
            yield from _docs_with_an_app(child)


def hide_record_source_paths(request: Request, payload: object) -> None:
    """``hide_source_paths`` for a payload of record documents from many apps
    (a search response): each one keeps its source paths only when the limit
    covers its own app whole. Nothing changes without a limit, and nothing is
    asked of the graph."""
    limit = connection_limit(request.state.user)
    if limit is None:
        return
    whole_apps = set(limit.get("apps") or ())
    for doc in list(_docs_with_an_app(payload)):
        if doc.get("connectorId") not in whole_apps:
            _clear_source_paths(doc)


def hide_source_paths(request: Request, payload: object, app_id: str | None) -> None:
    """Clear every source path under ``payload``, all of it in app ``app_id``,
    unless the calling app's limit covers that app whole: a path names the
    folders above a file, which a narrower limit leaves out. Nothing changes
    without a limit, and nothing is asked of the graph."""
    limit = connection_limit(request.state.user)
    if limit is None or (app_id and app_id in (limit.get("apps") or ())):
        return
    _clear_source_paths(payload)
