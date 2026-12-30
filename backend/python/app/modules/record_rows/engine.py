"""Record rows and counts over the documents the caller can open.

One row per document (virtual record id): copies of the same content count once. The rows are exactly what the access
check admits for this request, and no figure in the answer depends on a record the caller cannot open:

1. The caller's reach (``record_filter_readable``, the search enumeration read live, never from a cache, plus every
   member of a Collection or app whose gate the caller passes) names every document in the request's connectors and
   collections the caller may open. It may name more than the caller can open; it decides nothing.
2. The document's copies (``get_vrid_copies``, in pages of ``CHECK_BATCH``) go to ``check_access`` by node id, with the
   request's ``access``, at most ``CHECK_BATCH`` ids a call; a document with a copy the caller can open that is indexed
   and in scope is admitted, and the smallest such copy is cited.
3. Only the documents with no copy admitted go to ``check_access`` by virtual record id, limited to the request's
   connectors, which cites the smallest readable indexed copy, if any.
4. Type, date and extension filters run in Python on the fields read for the admitted record; they only narrow.

The total counts the documents left after the filters. More than ``record_rows_max`` admitted documents (readable
ones only, never the listing's count) answers ``RowsTooMany``; the work stops there. Every other failure raises
``RowsUnavailable`` (or the read's own error); the route answers it at a fixed time. Nothing is cached, and no read
answers from a cache.
"""
from __future__ import annotations

import base64
import binascii
import functools
import json
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import Connectors
from app.models.entities import learn_app_types, shown_web_url
from app.modules.record_rows.ext import RecordRowsExt, RowsExtras
from app.services.graph_db.common.record_visibility import is_searchable_record
from app.utils.store_deadline import store_deadline

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

CHECK_BATCH = 5_000
PROJECT_BATCH = CHECK_BATCH  # one projection read per checked page: the reads' round trips, not their rows, were the cost
_REACH_CEILING = 1 << 30  # no cut: the walk reads every row it reaches (an int every store's LIMIT takes)
MAX_GROUPS = 1_000
MAX_LIMIT = 200
DEFAULT_LIMIT = 20
MAX_GROUP_BY = 2
MAX_IDS = 1_000  # ids in one filter list
DEFAULT_COLUMNS = ("recordName", "webUrl", "connector", "updatedAt")
HUMAN_LINE = "Counts and rows cover only the documents you can open; copies count once."


class RowsInvalid(Exception):
    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


class RowsTooMany(Exception):
    def __init__(self, limit: int) -> None:
        super().__init__(limit)
        self.limit = limit


class RowsUnavailable(Exception):
    """The answer could not be computed in time, or a read failed."""


def _ms(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _updated(doc: Mapping[str, Any]) -> int | None:
    return _ms(doc.get("sourceLastModifiedTimestamp")) or _ms(doc.get("updatedAtTimestamp"))


def _created(doc: Mapping[str, Any]) -> int | None:
    return _ms(doc.get("sourceCreatedAtTimestamp")) or _ms(doc.get("createdAtTimestamp"))


def _month(ms: int | None) -> str | None:
    return None if ms is None else datetime.fromtimestamp(ms / 1000, tz=UTC).strftime("%Y-%m")


def _rid(doc: Mapping[str, Any]) -> str:
    return str(doc.get("_key") or doc.get("id") or "")


#: Shared columns: the stored fields each reads, and its scalar value (connector and webUrl are built apart).
_SCALARS: dict[str, tuple[tuple[str, ...], Any]] = {
    "recordName": (("recordName",), lambda d: _text(d.get("recordName"))),
    "recordType": (("recordType",), lambda d: _text(d.get("recordType"))),
    "mimeType": (("mimeType",), lambda d: _text(d.get("mimeType"))),
    "origin": (("origin",), lambda d: _text(d.get("origin"))),
    "createdAt": (("sourceCreatedAtTimestamp", "createdAtTimestamp"), _created),
    "updatedAt": (("sourceLastModifiedTimestamp", "updatedAtTimestamp"), _updated),
    "sizeInBytes": (("sizeInBytes",), lambda d: _ms(d.get("sizeInBytes"))),
}
COLUMNS = frozenset({"recordId", "connector", "webUrl", *_SCALARS})
SORTABLE = frozenset(_SCALARS)
GROUP_KEYS: dict[str, Any] = {
    "connector": lambda d: _text(d.get("connectorId")),
    "recordType": _SCALARS["recordType"][1],
    "mimeType": _SCALARS["mimeType"][1],
    "origin": _SCALARS["origin"][1],
    "month(updatedAt)": lambda d: _month(_updated(d)),
    "month(createdAt)": lambda d: _month(_created(d)),
}
#: The record fields every rows read asks the store for, whatever the request's columns: one statement text per store,
#: which the start-up warm-up plans and real calls reuse. The identity, the scope and indexed state, and every field a
#: column, filter, group or sort reads.
ROW_FIELDS = frozenset({
    "_key", "id", "virtualRecordId", "connectorId", "indexingStatus", "hasIndexedCopy",
    *(f for fields, _ in _SCALARS.values() for f in fields), "webUrl", "hideWeburl", "connectorName",
})
_SHARED_FILTERS = frozenset({"apps", "kb", "recordTypes", "mimeTypes", "updatedAfterMs", "updatedBeforeMs"})
_TOP_KEYS = frozenset({"columns", "filters", "groupBy", "distinct", "sort", "limit", "cursor"})


@dataclass(frozen=True)
class RowsRequest:
    columns: tuple[str, ...]
    apps: tuple[str, ...]
    kb: tuple[str, ...]
    record_types: frozenset[str] | None
    mime_types: frozenset[str] | None
    updated_after: int | None
    updated_before: int | None
    group_by: tuple[str, ...]
    sort_column: str
    sort_desc: bool
    limit: int
    cursor: tuple[Any, str] | None
    extras: RowsExtras = field(default_factory=RowsExtras)

    @classmethod
    def parse(cls, body: object, ext: RecordRowsExt) -> RowsRequest:
        if not isinstance(body, dict):
            raise RowsInvalid("The request must be a JSON object.")
        _known(body, _TOP_KEYS, "request")
        extra_keys = ext.filter_keys()
        filters = body.get("filters") or {}
        if not isinstance(filters, dict):
            raise RowsInvalid("filters must be an object.")
        _known(filters, _SHARED_FILTERS | extra_keys, "filters")
        columns = _strings(body.get("columns", list(DEFAULT_COLUMNS)), "columns", 50)
        prefixes = ext.column_prefixes()
        ext_columns = tuple(c for c in columns if c not in COLUMNS and _ext_column(c, prefixes))
        unknown = [c for c in columns if c not in COLUMNS and c not in ext_columns]
        if unknown:
            raise RowsInvalid(f"Unknown column: {unknown[0][:80]}.")
        distinct = body.get("distinct", "content")
        if distinct == "record":
            raise RowsInvalid('distinct "record" is not available yet; use "content".')
        if distinct != "content":
            raise RowsInvalid('distinct must be "content".')
        group_by = _strings(body.get("groupBy", []), "groupBy", MAX_GROUP_BY)
        bad = [g for g in group_by if g not in GROUP_KEYS and not _ext_column(g, prefixes)]
        if bad or len(set(group_by)) != len(group_by):
            raise RowsInvalid(f"groupBy takes at most {MAX_GROUP_BY} of: {', '.join(GROUP_KEYS)}.")
        sort = body.get("sort", {"column": "updatedAt", "order": "desc"})
        if not isinstance(sort, dict):
            raise RowsInvalid("sort must be an object.")
        _known(sort, frozenset({"column", "order"}), "sort")
        sort_column, order = sort.get("column", "updatedAt"), sort.get("order", "desc")
        if not isinstance(sort_column, str) or sort_column not in SORTABLE or order not in ("asc", "desc"):
            raise RowsInvalid(f"sort.column must be one of {', '.join(sorted(SORTABLE))}; order asc or desc.")
        limit = body.get("limit", DEFAULT_LIMIT)
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= MAX_LIMIT:
            raise RowsInvalid(f"limit must be a whole number from 1 to {MAX_LIMIT}.")
        extras = RowsExtras(
            filters={k: v for k, v in filters.items() if k in extra_keys},
            columns=tuple(dict.fromkeys((*ext_columns, *(g for g in group_by if g not in GROUP_KEYS)))),
        )
        if (why := ext.validate(extras)) is not None:
            raise RowsInvalid(why)
        types = filters.get("recordTypes")
        mimes = filters.get("mimeTypes")
        return cls(
            columns=tuple(dict.fromkeys(columns)),
            apps=tuple(_strings(filters.get("apps", []), "filters.apps", MAX_IDS)),
            kb=tuple(_strings(filters.get("kb", []), "filters.kb", MAX_IDS)),
            record_types=None if types is None else frozenset(_strings(types, "filters.recordTypes", 50)),
            mime_types=None if mimes is None else frozenset(_strings(mimes, "filters.mimeTypes", 50)),
            updated_after=_optional_ms(filters, "updatedAfterMs"),
            updated_before=_optional_ms(filters, "updatedBeforeMs"),
            group_by=tuple(group_by),
            sort_column=sort_column,
            sort_desc=order == "desc",
            limit=limit,
            cursor=_decode_cursor(body.get("cursor"), sort_column, order),
            extras=extras,
        )


def _ext_column(name: str, prefixes: frozenset[str]) -> bool:
    return name in prefixes or any(p.endswith(":") and name.startswith(p) and len(name) > len(p) for p in prefixes)


def _known(obj: Mapping[str, Any], allowed: frozenset[str], where: str) -> None:
    unknown = sorted(k for k in obj if k not in allowed)
    if unknown:
        raise RowsInvalid(f"Unknown key in {where}: {str(unknown[0])[:80]}.")


def _strings(value: object, where: str, most: int) -> list[str]:
    if not isinstance(value, list) or len(value) > most or not all(isinstance(v, str) and 0 < len(v) <= 300 for v in value):
        raise RowsInvalid(f"{where} must be a list of at most {most} non-empty strings.")
    return value


def _optional_ms(filters: Mapping[str, Any], key: str) -> int | None:
    value = filters.get(key)
    if value is not None and _ms(value) is None:
        raise RowsInvalid(f"filters.{key} must be epoch milliseconds.")
    return value


def encode_cursor(sort_column: str, value: object, record_id: str, *, desc: bool) -> str:
    raw = json.dumps({"s": sort_column, "o": "desc" if desc else "asc", "k": value, "id": record_id}, separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def _decode_cursor(cursor: object, sort_column: str, order: str) -> tuple[Any, str] | None:
    """The last row of the previous page. Not signed: every page is recomputed for the caller who presents it, so a
    forged cursor only moves where that caller's own rows start."""
    if cursor is None:
        return None
    try:
        if not isinstance(cursor, str) or len(cursor) > 4_096:
            raise ValueError
        data = json.loads(base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True))
        value, record_id = data["k"], data["id"]
        if (data["s"], data["o"]) != (sort_column, order) or not isinstance(record_id, str) \
                or not (value is None or isinstance(value, (str, int)) and not isinstance(value, bool)):
            raise ValueError
    except (ValueError, KeyError, TypeError, binascii.Error, UnicodeDecodeError):
        raise RowsInvalid("cursor is not one this request's sort issued.") from None
    return value, record_id


def _order(*, desc: bool) -> Any:  # noqa: ANN401
    """Rows by (value, record id), the sort direction on the value, record id ascending on ties, no value last."""

    def cmp(a: tuple[Any, str], b: tuple[Any, str]) -> int:
        (va, ia), (vb, ib) = a, b
        if (va is None) != (vb is None):
            return 1 if va is None else -1
        if va is not None and va != vb:
            if type(va) is not type(vb):
                va, vb = str(va), str(vb)
            return (-1 if va < vb else 1) * (-1 if desc else 1)
        return (ia > ib) - (ia < ib)

    return cmp


@dataclass
class _Scope:
    apps: tuple[str, ...] = ()
    kb: tuple[str, ...] = ()
    empty: bool = False

    @property
    def ids(self) -> frozenset[str] | None:
        return frozenset((*self.apps, *self.kb)) if (self.apps or self.kb) else None


async def _scope(graph: IGraphDBProvider, org_id: str, req: RowsRequest, bound: Sequence[str] | None) -> _Scope:
    """The connectors and collections the request reads: the ones it names, cut to a connected app's whole-connector
    limit (``bound``), or the limit when it names none. Each id is filed as a collection or a connector by its stored
    type, as a client may send either in either list; an id that is not an app of the org names nothing."""
    named = [*req.apps, *req.kb]
    if bound is not None:
        named = [i for i in named if i in set(bound)] if named else list(bound)
        if not named:
            return _Scope(empty=True)
    if not named:
        return _Scope()
    apps = await graph.get_org_apps(org_id, active_only=False, raise_on_error=True, app_ids=sorted(set(named)))
    types = {str(a.get("_key") or a.get("id")): a.get("type") for a in apps or []}
    kb = tuple(sorted(i for i in set(named) if types.get(i) == Connectors.KNOWLEDGE_BASE.value))
    conn = tuple(sorted(i for i in set(named) if i in types and i not in kb))
    return _Scope(apps=conn, kb=kb, empty=not (conn or kb))


async def _org_app_ids(graph: IGraphDBProvider, org_id: str) -> list[str]:
    """Every connector and collection of the org: what an unscoped request reads."""
    apps = await graph.get_org_apps(org_id, active_only=False, raise_on_error=True)
    return sorted({str(a.get("_key") or a.get("id")) for a in apps or [] if a.get("_key") or a.get("id")})


def _empty_answer(req: RowsRequest, columns_unavailable: Iterable[str]) -> dict[str, Any]:
    return _answer(req, [], [], columns_unavailable)


def _answer(req: RowsRequest, page: list[dict[str, Any]], admitted: list[Mapping[str, Any]],
            columns_unavailable: Iterable[str], next_cursor: str | None = None,
            groups: list[dict[str, Any]] | None = None, *, groups_truncated: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {"asOf": int(time.time() * 1000), "distinct": "content"}
    if req.cursor is None:
        out.update(total=len(admitted), groups=groups or [], groupsTruncated=groups_truncated)
    out.update(rows=page, nextCursor=next_cursor, columnsUnavailable=list(columns_unavailable), unavailableSources=[])
    return out


async def compute_rows(
    graph: IGraphDBProvider,
    ext: RecordRowsExt,
    req: RowsRequest,
    *,
    org_id: str,
    user_id: str,
    config_service: Any,  # noqa: ANN401 - an untyped dependency-injection object
    deadline: float,
    bound: Sequence[str] | None = None,
    excluded_app_ids: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """The answer for ``user_id`` of ``org_id`` (both from the verified token). ``deadline`` is a ``time.monotonic()``
    instant, and every store statement this answer runs ends there on the store (``store_deadline``), so none of
    its own reads goes on after the route has answered (the plans Neo4j makes behind a refused check do: they are for the
    checks that follow). ``bound``: the whole connectors and collections a connected app is limited to (None: no
    limit). ``excluded_app_ids``: demo connectors the caller switched off."""
    with store_deadline(deadline):
        return await _compute_rows(graph, ext, req, org_id=org_id, user_id=user_id, config_service=config_service,
                                   deadline=deadline, bound=bound, excluded_app_ids=excluded_app_ids)


async def _compute_rows(
    graph: IGraphDBProvider,
    ext: RecordRowsExt,
    req: RowsRequest,
    *,
    org_id: str,
    user_id: str,
    config_service: Any,  # noqa: ANN401
    deadline: float,
    bound: Sequence[str] | None,
    excluded_app_ids: frozenset[str],
) -> dict[str, Any]:

    def left() -> float:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RowsUnavailable()
        return remaining

    pre = await ext.preflight(config_service, org_id, req.extras)
    scope = await _scope(graph, org_id, req, bound)
    user = await graph.get_user_by_user_id(user_id, raise_on_error=True, org_id=org_id)
    user_key = str((user or {}).get("id") or (user or {}).get("_key") or "")
    if scope.empty or not user_key:
        return _empty_answer(req, pre.columns_unavailable)
    access = await graph.get_knowledge_hub_access_v3(user_key, org_id, timeout=left())
    # unscoped reads every app of the org; a copy in no app of the org is never a row, whichever document it carries
    in_scope = scope.ids if scope.ids is not None else frozenset(await _org_app_ids(graph, org_id))
    rows_max = int(getattr(graph, "record_rows_max", 25_000))
    # The search enumeration's walk plus every member of a Collection or app the viewer passes the gate of (a group's
    # grant to a Collection included): one vrid per document. Not cut at the ceiling: the walk may name records the
    # caller cannot open, and the too-broad answer must never depend on one.
    connector_ids = sorted(in_scope)
    vrids, complete = await graph.record_filter_readable(
        user_id, org_id, connector_ids=connector_ids, filters=None, time_range=None,
        exclude_app_ids=excluded_app_ids, ceiling=_REACH_CEILING,
    )
    if not complete:
        raise RowsUnavailable()
    keep = ROW_FIELDS | ext.projection_fields(req.extras)
    fields = sorted(keep)

    def usable(doc: Mapping[str, Any], vrid: str) -> bool:
        connector = doc.get("connectorId")
        # shortcut: a fallback citation in a switched-off demo connector drops the document even when another copy is
        # readable; pass the allowed connectors to the fallback if demo data ever holds copies of real documents.
        # A stub is never a row: the node check names it (placeholder_ids) and the check by document never cites one.
        return (doc.get("virtualRecordId") == vrid and is_searchable_record(doc)
                and connector not in excluded_app_ids and connector in in_scope)

    async def project(record_ids: Iterable[str]) -> list[dict[str, Any]]:
        ids = sorted(set(record_ids))
        out: list[dict[str, Any]] = []
        for i in range(0, len(ids), PROJECT_BATCH):
            docs = await graph.get_records_by_record_ids(ids[i:i + PROJECT_BATCH], org_id, raise_on_error=True, fields=fields,
                                                        timeout=left())
            out.extend({k: v for k, v in d.items() if k in keep} for d in docs or [])
        return out

    cited: dict[str, dict[str, Any]] = {}

    def cite(vrid: str, doc: dict[str, Any]) -> None:
        if vrid not in cited or _rid(doc) < _rid(cited[vrid]):
            cited[vrid] = doc

    vrids = sorted(set(vrids))
    for i in range(0, len(vrids), CHECK_BATCH):
        batch = vrids[i:i + CHECK_BATCH]
        after: tuple[str, str] | None = None
        while True:
            # Copies in pages of CHECK_BATCH: one node check never carries more ids, and no more copies are held at once. A row past
            # the page says whether another page follows, so a batch whose copies fill one page exactly needs no second read.
            read = await graph.get_vrid_copies(org_id, batch, metadata_filters=None, time_range=None, after=after,
                                               limit=CHECK_BATCH + 1)
            copies = read[:CHECK_BATCH]
            if not copies:
                break
            after = (copies[-1][1], copies[-1][0])
            by_record = {rid: v for rid, v, connector, _ in copies
                         if connector not in excluded_app_ids and connector in in_scope
                         and (v not in cited or rid < _rid(cited[v]))}
            if by_record:
                check = await graph.check_access(user_key, org_id, node_ids=list(by_record), access=access, timeout=left())
                passed = check.node_ids - check.placeholder_ids
                for doc in await project(r for r in by_record if r in passed):
                    vrid = by_record.get(_rid(doc))
                    if vrid is not None and usable(doc, vrid):
                        cite(vrid, doc)
            if len(read) <= CHECK_BATCH:
                break
        rest = {v for v in batch if v not in cited}
        if rest:
            check = await graph.check_access(
                user_key, org_id, virtual_record_ids=sorted(rest), indexed_only=True, connector_ids=in_scope,
                access=access, timeout=left(),
            )
            chosen = {rid: v for v, rid in check.records_by_vrid.items() if v in rest}
            for doc in await project(chosen):
                vrid = chosen.get(_rid(doc))
                if vrid is not None and usable(doc, vrid):
                    cited[vrid] = doc
        if len(cited) > rows_max:
            raise RowsTooMany(rows_max)

    admitted = [d for d in cited.values() if _passes(d, req)]
    kept = {_rid(d) for d in ext.admit(admitted, req.extras)}
    admitted = [d for d in admitted if _rid(d) in kept]  # an extension's filter only narrows
    ext_values = ext.columns(admitted, req.extras)

    groups: list[dict[str, Any]] = []
    truncated = False
    if req.cursor is None and req.group_by:
        counts: Counter[tuple[Any, ...]] = Counter(
            tuple(_group_value(d, g, ext_values) for g in req.group_by) for d in admitted
        )
        ordered = sorted(counts.items(), key=lambda kv: (-kv[1], json.dumps(kv[0], default=str)))
        truncated = len(ordered) > MAX_GROUPS
        groups = [{"key": dict(zip(req.group_by, key, strict=True)), "count": n} for key, n in ordered[:MAX_GROUPS]]

    sort_value = _SCALARS[req.sort_column][1]
    cmp = _order(desc=req.sort_desc)
    keyed = [((sort_value(d), _rid(d)), d) for d in admitted]
    if req.cursor is not None:
        keyed = [kd for kd in keyed if cmp(kd[0], req.cursor) > 0]
    by_key = functools.cmp_to_key(cmp)
    keyed.sort(key=lambda kd: by_key(kd[0]))
    page_docs = keyed[: req.limit]
    next_cursor = None
    if len(keyed) > req.limit:
        (value, record_id), _ = page_docs[-1]
        next_cursor = encode_cursor(req.sort_column, value, record_id, desc=req.sort_desc)

    names = await _connector_names(graph, org_id, [d for _, d in page_docs]) if "connector" in req.columns else {}
    frontend = await _frontend(config_service) if "webUrl" in req.columns and page_docs else None
    if "webUrl" in req.columns:
        await learn_app_types(graph, [d.get("connectorId") for _, d in page_docs])  # the link rule reads the record's app
    page = [_row(d, req, names, frontend, ext_values.get(_rid(d), {})) for _, d in page_docs]
    return _answer(req, page, admitted, pre.columns_unavailable, next_cursor, groups, groups_truncated=truncated)


def _passes(doc: Mapping[str, Any], req: RowsRequest) -> bool:
    if req.record_types is not None and doc.get("recordType") not in req.record_types:
        return False
    if req.mime_types is not None and doc.get("mimeType") not in req.mime_types:
        return False
    if req.updated_after is not None or req.updated_before is not None:
        updated = _updated(doc)
        if updated is None:
            return False
        if req.updated_after is not None and updated < req.updated_after:
            return False
        if req.updated_before is not None and updated > req.updated_before:
            return False
    return True


def _group_value(doc: Mapping[str, Any], key: str, ext_values: Mapping[str, Mapping[str, Any]]) -> Any:  # noqa: ANN401
    if key in GROUP_KEYS:
        return GROUP_KEYS[key](doc)
    value = ext_values.get(_rid(doc), {}).get(key)
    return value if value is None or isinstance(value, (str, int)) else json.dumps(value, sort_keys=True)


async def _connector_names(graph: IGraphDBProvider, org_id: str, docs: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    ids = sorted({str(d["connectorId"]) for d in docs if d.get("connectorId")})
    if not ids:
        return {}
    apps = await graph.get_org_apps(org_id, active_only=False, raise_on_error=True, app_ids=ids)
    return {str(a.get("_key") or a.get("id")): str(a.get("name") or "") for a in apps or []}


async def _frontend(config_service: Any) -> str | None:  # noqa: ANN401
    from app.utils.chat_helpers import resolve_frontend_url

    return await resolve_frontend_url(config_service)


def _row(doc: Mapping[str, Any], req: RowsRequest, names: Mapping[str, str], frontend: str | None,
         ext_values: Mapping[str, Any]) -> dict[str, Any]:
    row: dict[str, Any] = {"recordId": _rid(doc)}
    for column in req.columns:
        if column == "recordId":
            continue
        if column == "connector":
            cid = _text(doc.get("connectorId"))
            row[column] = None if cid is None else {"id": cid, "name": names.get(cid)}
        elif column == "webUrl":
            row[column] = shown_web_url(doc.get("webUrl"), doc.get("hideWeburl"), doc.get("connectorName"), _rid(doc), frontend,
                                        connector_id=doc.get("connectorId"))
        elif column in _SCALARS:
            row[column] = _SCALARS[column][1](doc)
        else:
            row[column] = ext_values.get(column)
    return row
