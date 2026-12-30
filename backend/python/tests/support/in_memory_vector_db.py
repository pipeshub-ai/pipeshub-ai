"""An in-memory ``IVectorDBService`` for tests.

It keeps the contract the real providers share, so code under test sees the
same behaviour it would on Qdrant, OpenSearch or Redis, without a server:

- filters: MUST all, MUST_NOT none, SHOULD at least ``min_should_match`` (1
  by default); a list field matches when any element matches; a
  ``values_count_lte`` bound passes an absent field;
- ``retrieve_points`` and ``update_payload_by_ids`` work by id and ignore ids
  with no point; ``set_payload`` and ``delete_points`` refuse an empty filter;
- ``scroll`` pages in id order with an id cursor;
- search fuses a dense cosine ranking and a lexical one (term overlap with
  ``page_content``) by reciprocal rank, like the server-side text search
  providers, so scores are rank-fused, not similarities.

``tests/unit/modules/transformers/test_entity_vectorstore_contract.py`` runs
the real-backend entity store suite against it, which keeps the fake honest.
"""
from __future__ import annotations

import copy
import math
import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

from app.services.permissions.scope_fields import SCOPE_FENCE_FIELD
from app.services.vector_db.errors import OrgRequired
from app.services.vector_db.filters import (
    ScopeFilterUnsupported,
    build_filter_expression,
    canonical_filter_key,
    forbid_org_in_payload,
    is_missing,
    keep_org_in_overwrite,
    nested_payload_parts,
    require_filter_org,
    split_metadata_keys,
)
from app.services.vector_db.interface.vector_db import IVectorDBService
from app.services.vector_db.models import (
    CollectionConfig,
    FieldCondition,
    FilterExpression,
    FilterMode,
    FilterValue,
    HealthStatus,
    HybridSearchRequest,
    ScoreSemantics,
    ScrollResult,
    SearchResult,
    VectorCollectionInfo,
    VectorDBCapabilities,
    VectorDBHealth,
    VectorPoint,
)

_RRF_K = 60
_TOKEN = re.compile(r"\w+")
_ABSENT = object()


def _conditions(filters: dict[str, FilterValue]) -> list[FieldCondition]:
    conditions = []
    for key, value in filters.items():
        if value is None or (isinstance(value, str) and not value.strip()):
            continue
        if isinstance(value, (list, tuple, set, frozenset)):
            values = [v for v in value if v is not None]
            if values:
                conditions.append(FieldCondition(key=canonical_filter_key(key), values=values))
        else:
            conditions.append(FieldCondition(key=canonical_filter_key(key), value=value))
    return conditions


def _reader(dotted: str) -> Callable[[dict[str, Any]], object]:
    parts = dotted.split(".")

    def read(payload: dict[str, Any]) -> object:
        node: object = payload
        for part in parts:
            if not isinstance(node, dict) or part not in node:
                return _ABSENT
            node = node[part]
        return node

    return read


def _matcher(condition: FieldCondition) -> Callable[[dict[str, Any]], bool]:
    """The condition as a check of one payload; what depends on the condition alone is worked out once."""
    read = _reader(condition.key)
    if condition.is_range():
        gte, lt = condition.gte, condition.lt

        def in_range(payload: dict[str, Any]) -> bool:
            # Closed-open, integers only, as every provider reads it; a point without the field is outside.
            found = read(payload)
            return type(found) is int and (gte is None or found >= gte) and (lt is None or found < lt)

        return in_range
    most = condition.values_count_lte
    count_only = most is not None and condition.value is None and condition.values is None
    wanted = condition.values if condition.values is not None else [condition.value]

    def matches(payload: dict[str, Any]) -> bool:
        found = read(payload)
        absent = found is _ABSENT or found is None
        # A single value counts as one, as every provider counts it.
        if most is not None and not absent and (len(found) if isinstance(found, list) else 1) > most:
            return False
        if count_only:
            return True
        if absent:
            return False
        if isinstance(found, list):
            return any(item in wanted for item in found)
        return found in wanted

    return matches


def _project(payload: dict[str, Any], fields: list[str] | None) -> dict[str, Any]:
    """The payload a store returns for ``with_payload=fields``: only those (dotted) keys, as the real stores do; all of it for None."""
    if fields is None:
        return copy.deepcopy(payload)
    out: dict[str, Any] = {}
    for dotted in fields:
        parts, src = dotted.split("."), payload
        for part in parts:
            if not isinstance(src, dict) or part not in src:
                break
            src = src[part]
        else:  # every step was there: the leaf is returned under its own path
            dst = out
            for part in parts[:-1]:
                dst = dst.setdefault(part, {})
            dst[parts[-1]] = copy.deepcopy(src)
    return out


def _selector(expr: FilterExpression | None) -> Callable[[dict[str, Any]], bool]:
    """The filter as a check of one payload, prepared once for all points of a read: a purge reads the whole collection per record."""
    if expr is None:
        return lambda _payload: True
    must, must_not, should = ([_matcher(c) for c in cs] for cs in (expr.must, expr.must_not, expr.should))
    # Qdrant's reading: at least one SHOULD must match even beside MUST.
    # OpenSearch makes SHOULD optional with min_should_match=0 and Redis
    # rejects the argument, so this is the strictest common behaviour.
    needed = expr.min_should_match or 1

    def passes(payload: dict[str, Any]) -> bool:
        for match in must:
            if not match(payload):
                return False
        for match in must_not:
            if match(payload):
                return False
        return not should or sum(match(payload) for match in should) >= needed

    return passes


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    norm = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return dot / norm if norm else 0.0


def _tokens(text: str) -> set[str]:
    return set(_TOKEN.findall(text.casefold()))


class InMemoryVectorDBService(IVectorDBService):
    def __init__(self) -> None:
        self.collections: dict[str, dict[str, VectorPoint]] = {}
        self.configs: dict[str, CollectionConfig] = {}
        self.existence_calls: list[list[str]] = []

    # ---- lifecycle and identity --------------------------------------

    async def connect(self) -> None:
        return None

    async def disconnect(self) -> None:
        return None

    def get_service_name(self) -> str:
        return "memory"

    def get_service(self) -> IVectorDBService:
        return self

    def get_service_client(self) -> object:
        return self

    def get_capabilities(self) -> VectorDBCapabilities:
        return VectorDBCapabilities(
            supports_sparse_vectors=False,
            supports_server_side_text_search=True,
            score_semantics=ScoreSemantics.RANK_FUSED,
        )

    async def health_check(self) -> VectorDBHealth:
        return VectorDBHealth(status=HealthStatus.HEALTHY)

    # ---- collections -------------------------------------------------

    async def create_collection(
        self, collection_name: str = "records", config: CollectionConfig | None = None,
    ) -> None:
        self.collections.setdefault(collection_name, {})
        self.configs[collection_name] = config or CollectionConfig()

    async def get_collections(self) -> object:
        return list(self.collections)

    async def get_collection(self, collection_name: str) -> object:
        return self.collections.get(collection_name)

    async def get_collection_info(self, collection_name: str) -> VectorCollectionInfo:
        if collection_name not in self.collections:
            return VectorCollectionInfo(name=collection_name, exists=False)
        return VectorCollectionInfo(
            name=collection_name,
            exists=True,
            dense_dimension=self.configs[collection_name].embedding_size,
            points_count=len(self.collections[collection_name]),
        )

    async def collection_exists(self, collection_name: str) -> bool:
        return collection_name in self.collections

    async def delete_collection(self, collection_name: str) -> None:
        self.collections.pop(collection_name, None)
        self.configs.pop(collection_name, None)

    async def create_index(self, collection_name: str, field_name: str, field_schema: dict) -> None:
        if collection_name not in self.collections:
            raise ValueError(f"no collection {collection_name!r}")

    # ---- filters -----------------------------------------------------

    async def filter_collection(
        self,
        filter_mode: str | FilterMode = FilterMode.MUST,
        must: dict[str, FilterValue] | None = None,
        should: dict[str, FilterValue] | None = None,
        must_not: dict[str, FilterValue] | None = None,
        min_should_match: int | None = None,
        max_values: dict[str, int] | None = None,
        ranges: Mapping[str, tuple[int | None, int | None]] | None = None,
        **filters: FilterValue,
    ) -> FilterExpression:
        return build_filter_expression(
            filter_mode,
            must=must, should=should, must_not=must_not,
            min_should_match=min_should_match, max_values=max_values, ranges=ranges,
            extra_kwargs=filters, build_conditions=_conditions,
        )

    # ---- data --------------------------------------------------------

    def _points(self, collection_name: str) -> dict[str, VectorPoint]:
        if collection_name not in self.collections:
            raise ValueError(f"no collection {collection_name!r}")
        return self.collections[collection_name]

    async def scroll(
        self,
        collection_name: str,
        scroll_filter: FilterExpression,
        limit: int,
        offset: str | None = None,
        with_payload: list[str] | None = None,
    ) -> ScrollResult:
        passes = _selector(scroll_filter)
        matching = sorted(
            (p for p in self._points(collection_name).values() if passes(p.payload)),
            key=lambda p: p.id,
        )
        if offset is not None:
            matching = [p for p in matching if p.id >= offset]
        page = matching[: max(0, limit)]
        next_offset = matching[limit].id if len(matching) > limit else None
        return ScrollResult(
            points=[VectorPoint(id=p.id, payload=_project(p.payload, with_payload)) for p in page],
            next_offset=next_offset,
        )

    async def scroll_with_vectors(
        self, collection_name: str, scroll_filter: FilterExpression, limit: int, offset: str | None = None,
    ) -> ScrollResult:
        page = await self.scroll(collection_name, scroll_filter, limit, offset)
        stored = self._points(collection_name)
        for point in page.points:
            point.dense_vector = list(stored[point.id].dense_vector) if stored[point.id].dense_vector is not None else None
            point.sparse_vector = copy.deepcopy(stored[point.id].sparse_vector)
        return page

    async def retrieve_points(self, collection_name: str, ids: list[str]) -> list[VectorPoint]:
        points = self._points(collection_name)
        return [
            VectorPoint(id=i, payload=copy.deepcopy(points[i].payload)) for i in ids if i in points
        ]

    async def existing_point_ids(self, collection_name: str, ids: list[str]) -> set[str]:
        self.existence_calls.append(list(ids))
        points = self._points(collection_name)
        return {i for i in ids if i in points}

    #: Off here (a subclass turns it on): older spies replace `update_payload_by_ids` with a narrower signature that takes no fence.
    generation_fence = False

    async def update_payload_by_ids(self, collection_name: str, point_ids: list[str], payload: dict, *, org_id: str,
                                    fence: int | None = None) -> None:
        if is_missing(org_id):
            raise OrgRequired("update_payload_by_ids needs the org of the points")
        forbid_org_in_payload(payload)
        points = self._points(collection_name)
        for point_id in point_ids:
            if point_id in points and points[point_id].payload.get("metadata", {}).get("orgId") == org_id:
                if fence is not None:
                    if int(points[point_id].payload.get(SCOPE_FENCE_FIELD) or 0) > fence:
                        continue  # a later reader's point: refused, as the real stores refuse it
                    payload = {**payload, SCOPE_FENCE_FIELD: fence}
                top, nested = split_metadata_keys(copy.deepcopy(payload))
                points[point_id].payload.update(top)
                points[point_id].payload.setdefault("metadata", {}).update(nested)

    async def count_points(self, collection_name: str, count_filter: FilterExpression) -> int:
        passes = _selector(count_filter)
        return sum(passes(p.payload) for p in self._points(collection_name).values())

    async def query_nearest_points(
        self, collection_name: str, requests: list[HybridSearchRequest],
    ) -> list[list[SearchResult]]:
        for request in requests:
            if request.scope_filter is not None:          # a double that ignored the filter would answer more than the real stores do
                raise ScopeFilterUnsupported(f"{type(self).__name__} does not evaluate a scope filter")
        return [self._search(collection_name, request) for request in requests]

    def _search(self, collection_name: str, request: HybridSearchRequest) -> list[SearchResult]:
        config = self.configs.get(collection_name)
        if (
            request.dense_query is not None and config is not None and self._points(collection_name)
            and len(request.dense_query) != config.embedding_size
        ):
            # As every real backend does once the collection holds points
            # (Redis lets an empty one pass).
            raise ValueError(
                f"query vector dimension {len(request.dense_query)} does not match "
                f"the collection's {config.embedding_size}"
            )
        passes = _selector(request.filter)
        candidates = [p for p in self._points(collection_name).values() if passes(p.payload)]
        fused: dict[str, float] = {}
        if request.dense_query is not None:
            ranked = sorted(
                (p for p in candidates if p.dense_vector is not None),
                key=lambda p: (-_cosine(request.dense_query, p.dense_vector), p.id),
            )
            for rank, point in enumerate(ranked, start=1):
                fused[point.id] = fused.get(point.id, 0.0) + 1.0 / (_RRF_K + rank)
        if request.text_query:
            query_terms = _tokens(request.text_query)
            scored = [
                (len(query_terms & _tokens(str(p.payload.get("page_content") or ""))), p)
                for p in candidates
            ]
            ranked = sorted((s for s in scored if s[0] > 0), key=lambda s: (-s[0], s[1].id))
            for rank, (_, point) in enumerate(ranked, start=1):
                fused[point.id] = fused.get(point.id, 0.0) + 1.0 / (_RRF_K + rank)
        by_id = {p.id: p for p in candidates}
        best = sorted(fused.items(), key=lambda item: (-item[1], item[0]))[: request.limit]
        return [
            SearchResult(
                id=point_id,
                score=score,
                payload=copy.deepcopy(by_id[point_id].payload) if request.with_payload else {},
            )
            for point_id, score in best
        ]

    async def upsert_points(self, collection_name: str, points: list[VectorPoint]) -> None:
        config = self.configs.get(collection_name)
        if config is not None:
            for point in points:
                if point.dense_vector is not None and len(point.dense_vector) != config.embedding_size:
                    # Qdrant and OpenSearch refuse the batch; Redis stores the
                    # hash but never indexes it, so search would not find it.
                    raise ValueError(
                        f"point {point.id} has dimension {len(point.dense_vector)}, "
                        f"the collection's is {config.embedding_size}"
                    )
        stored = self._points(collection_name)
        for point in points:
            kept = copy.deepcopy(point)
            if kept.dense_vector is not None and not isinstance(kept.dense_vector, list):
                kept.dense_vector = kept.dense_vector.tolist()  # a float32 row, stored as a store returns it: a list
            stored[point.id] = kept

    async def delete_points(
        self, collection_name: str, filter: FilterExpression, refresh: bool = False,  # noqa: A002 - interface name
    ) -> None:
        if filter.is_empty():
            raise ValueError("refusing to delete with an empty filter")
        if not filter.has_positive_match():
            # A length bound alone also matches every point without the field.
            raise ValueError("refusing to delete with a filter that matches no value")
        require_filter_org(filter)
        stored = self._points(collection_name)
        passes = _selector(filter)
        for point_id in [i for i, p in stored.items() if passes(p.payload)]:
            del stored[point_id]

    async def overwrite_payload(self, collection_name: str, payload: dict, points: FilterExpression) -> None:
        if points.is_empty():
            raise ValueError("refusing to overwrite payload with an empty filter")
        require_filter_org(points)
        keep_org_in_overwrite(payload, points)
        passes = _selector(points)
        for point in self._points(collection_name).values():
            if passes(point.payload):
                point.payload = copy.deepcopy(payload)

    async def set_payload(
        self, collection_name: str, payload: dict, filter: FilterExpression, refresh: bool = False,  # noqa: A002
    ) -> None:
        if filter.is_empty():
            raise ValueError("refusing to set payload with an empty filter")
        require_filter_org(filter)
        forbid_org_in_payload(payload)
        passes = _selector(filter)
        for point in self._points(collection_name).values():
            if passes(point.payload):
                # A dotted key is a path, merged into the object it names, as on the real stores.
                for parent, part in nested_payload_parts(copy.deepcopy(payload)):
                    target = point.payload
                    for key in (parent.split(".") if parent else ()):
                        target = target.setdefault(key, {})
                    target.update(part)
