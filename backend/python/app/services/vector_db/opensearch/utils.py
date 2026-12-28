from typing import Any, Dict, List

import numpy as np

from app.services.permissions.scope_fields import SCOPE_KEYS
from app.services.vector_db import scope_expr as sx
from app.services.vector_db.const.const import (
    CONNECTOR_IDS_FIELD,
    RECORD_GROUP_IDS_FIELD,
    ROOT_RECORD_GROUP_IDS_FIELD,
)
from app.services.vector_db.filters import FilterTooLarge, build_generic_conditions
from app.services.vector_db.models import (
    FieldCondition,
    FilterExpression,
    HybridSearchRequest,
    SearchResult,
    VectorPoint,
)

PAGE_CONTENT_FIELD = "page_content"
STEMMED_SUBFIELD = "stemmed"
STEMMED_PAGE_CONTENT_FIELD = f"{PAGE_CONTENT_FIELD}.{STEMMED_SUBFIELD}"

# The parent field keeps the standard analyzer so IDs and error codes match as
# written; the English sub-field stems, so "running" finds "run". Both are
# queried, which ranks a word matching in both forms above one that only
# matches once stemmed.
PAGE_CONTENT_MAPPING: Dict[str, Any] = {
    "type": "text",
    "fields": {STEMMED_SUBFIELD: {"type": "text", "analyzer": "english"}},
}
LEXICAL_QUERY_FIELDS = (PAGE_CONTENT_FIELD, STEMMED_PAGE_CONTENT_FIELD)
# k1 = 1.2, Lucene's default.
_WORDS_SCORE = (
    "double s = 0; for (int f = 0; f < params.fields.length; f++) { def words = params.words[f]; for (int i = 0; i < words.length; i++) {"
    " double n = termFreq(params.fields[f], words[i]); if (n > 0) { s += params.weights[f][i] * n * 2.2 / (n + 1.2); } } } return s;"
)


#: Up to this many points holding a query word, every one is scored by ``_WORDS_SCORE``. The script visits each match, so a query of common
#: words over a large scope would take seconds. Past it the index's own score picks ``WORDS_WINDOW`` points a shard and the script orders
#: those: the scores still depend only on readable points, and only which points reach the window depends on the whole index.
WORDS_SCORED_MAX = 10_000
WORDS_WINDOW = 1_000

#: Clauses of a scoped query other than the connector list (the request's filter, the rest of the scope tree): measured at 4 to 14 on a real
#: cluster, kept generously.
CLAUSE_RESERVE = 64

#: ``index.max_terms_count`` unless the index sets it: a ``terms`` query with more values is refused with HTTP 400.
DEFAULT_MAX_TERMS_COUNT = 65_536
#: Most values one filter list may hold, however it is split. A search's cost grows with its request body (about 37 bytes
#: an id): 2.1 s at 200k ids and 6.4 s at 500k when measured, so a longer list is refused.
MAX_FILTER_TERMS = 200_000


class OpenSearchUtils:
    @staticmethod
    def nest_dotted_keys(payload: dict) -> dict:
        """``{"metadata.status": 1, "connectorIds": [...]}`` as the nested
        document a partial update expects."""
        nested: dict = {}
        for key, value in payload.items():
            target = nested
            *parents, leaf = key.split(".")
            for parent in parents:
                target = target.setdefault(parent, {})
            target[leaf] = value
        return nested


    @staticmethod
    def build_conditions(filters: Dict[str, Any]) -> List[FieldCondition]:
        """Build generic FieldCondition list from a key→value dict.

        Keys are automatically prefixed with ``metadata.`` except top-level
        membership arrays (``connectorIds``, ``recordGroupIds``).
        """
        return build_generic_conditions(filters)

    @staticmethod
    def filter_expression_to_bool_query(expr: FilterExpression, max_terms: int = DEFAULT_MAX_TERMS_COUNT) -> Dict[str, Any]:
        """Convert a FilterExpression to an OpenSearch bool query dict. ``max_terms``: the index's ``index.max_terms_count``."""
        bool_query: Dict[str, Any] = {}

        if expr.must:
            bool_query["must"] = [
                OpenSearchUtils._field_condition_to_clause(c, max_terms) for c in expr.must
            ]
        if expr.should:
            bool_query["should"] = [
                OpenSearchUtils._field_condition_to_clause(c, max_terms) for c in expr.should
            ]
            if expr.min_should_match is not None:
                bool_query["minimum_should_match"] = expr.min_should_match
            elif expr.must:
                # Match Qdrant semantics: when both must and should are present,
                # at least one should clause must match.  Without this, OpenSearch
                # treats should as purely optional (score-boosting only).
                bool_query["minimum_should_match"] = 1
        if expr.must_not:
            bool_query["must_not"] = [
                OpenSearchUtils._field_condition_to_clause(c, max_terms) for c in expr.must_not
            ]

        return {"bool": bool_query} if bool_query else {"match_all": {}}

    @staticmethod
    def terms_clause(key: str, values: list, max_terms: int = DEFAULT_MAX_TERMS_COUNT) -> dict[str, Any]:
        """``key`` is any of ``values``: one ``terms`` query, or an OR of ``terms`` queries of at most ``max_terms`` values each
        when the list is longer than the index takes in one. Above ``MAX_FILTER_TERMS`` it raises ``FilterTooLarge``."""
        if len(values) > MAX_FILTER_TERMS:
            raise FilterTooLarge("OpenSearch", len(values), MAX_FILTER_TERMS)
        step = max(1, max_terms)
        if len(values) <= step:
            return {"terms": {key: values}}
        values = list(values)
        return {"bool": {
            "should": [{"terms": {key: values[i : i + step]}} for i in range(0, len(values), step)],
            "minimum_should_match": 1,
        }}

    @staticmethod
    def _field_condition_to_clause(cond: FieldCondition, max_terms: int = DEFAULT_MAX_TERMS_COUNT) -> dict[str, Any]:
        if cond.is_range():
            bounds = {k: v for k, v in (("gte", cond.gte), ("lt", cond.lt)) if v is not None}
            return {"range": {cond.key: bounds}}
        if cond.values_count_lte is not None:
            # No native array-length filter; doc values on a keyword field give
            # the count. A field with no values counts as zero, which is why
            # this is only ever ANDed with a match on the same key.
            script = {
                "script": {
                    "script": {
                        "source": (
                            "doc.containsKey(params.field) "
                            "&& doc[params.field].size() <= params.limit"
                        ),
                        "params": {
                            "field": cond.key,
                            "limit": cond.values_count_lte,
                        },
                    }
                }
            }
            if cond.values is not None:
                return {"bool": {"must": [OpenSearchUtils.terms_clause(cond.key, cond.values, max_terms), script]}}
            if cond.value is not None:
                return {"bool": {"must": [{"term": {cond.key: cond.value}}, script]}}
            return script
        if cond.values is not None:
            return OpenSearchUtils.terms_clause(cond.key, cond.values, max_terms)
        return {"term": {cond.key: cond.value}}

    @staticmethod
    def scope_query(node: "sx.Node") -> dict[str, Any]:
        """A scope tree (:mod:`~app.services.vector_db.scope_expr`) as a query. A ``bool`` with no clause matches everything, so FALSE is
        ``match_none``. "Every connector is current" is a ``terms_set`` that needs as many matches as the point has values."""
        if isinstance(node, sx.Has):
            return {"terms": {node.field: list(node.values)}} if node.values else {"match_none": {}}
        if isinstance(node, sx.Is):
            return {"term": {node.field: node.value}}
        if isinstance(node, sx.Within):
            return {"terms_set": {node.field: {"terms": list(node.values), "minimum_should_match_script": {
                "source": "doc[params.f].size()", "params": {"f": node.field}}}}}
        if isinstance(node, sx.All):
            return {"bool": {"filter": [OpenSearchUtils.scope_query(p) for p in node.parts]}} if node.parts else {"match_all": {}}
        if isinstance(node, sx.Some):
            if not node.parts:
                return {"match_none": {}}
            return {"bool": {"should": [OpenSearchUtils.scope_query(p) for p in node.parts], "minimum_should_match": 1}}
        return {"bool": {"must_not": [OpenSearchUtils.scope_query(node.part)]}}

    @staticmethod
    def with_scope(filter_query: dict[str, Any], request: HybridSearchRequest, clause_limit: int = 1024) -> dict[str, Any]:
        """``filter_query`` ANDed with the request's scope filter (if any), the request's own filter kept whole inside a ``must``.
        ``clause_limit``: the cluster's ``indices.query.bool.max_clause_count``. "Every connector is current" is a ``terms_set`` with one clause per
        current connector, and the cluster counts the clauses of the whole query against the limit, so ``CLAUSE_RESERVE`` of them are kept for
        everything else in it; a longer list is refused here instead of making the cluster fail the search."""
        if request.scope_filter is None:
            return filter_query
        sx.check_size(request.scope_filter, "OpenSearch")
        room = max(0, clause_limit - CLAUSE_RESERVE)
        if len(request.scope_filter.current) > room and not request.scope_filter.trusts_nothing:
            from app.services.vector_db.filters import ScopeFilterTooLarge

            raise ScopeFilterTooLarge(
                f"OpenSearch: the filter names {len(request.scope_filter.current)} current connectors; at most {room} fit under the cluster's "
                f"indices.query.bool.max_clause_count ({clause_limit}) once {CLAUSE_RESERVE} clauses are kept for the rest of the query")
        scope = OpenSearchUtils.scope_query(sx.admits(request.scope_filter))
        base = [] if not filter_query or filter_query == {"match_all": {}} else [filter_query]
        return {"bool": {"must": base, "filter": [scope]}} if base else {"bool": {"filter": [scope]}}

    @staticmethod
    def _wrap_with_filter(
        base_query: Dict[str, Any], filter_query: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Embed the filter inside a bool wrapper that also contains the base query.

        This keeps the filter inside each sub-query so that the k-NN engine
        correctly pre-filters candidates rather than using post_filter (which
        reduces k-NN recall).
        """
        if filter_query and filter_query != {"match_all": {}}:
            return {
                "bool": {
                    "must": [base_query],
                    "filter": [filter_query],
                }
            }
        return base_query

    @staticmethod
    def build_hybrid_query(
        request: HybridSearchRequest, clause_limit: int = 1024, max_terms: int = DEFAULT_MAX_TERMS_COUNT,
    ) -> Dict[str, Any]:
        """Build an OpenSearch query body for the request: both legs under ``query.hybrid.queries``, or the one leg as ``query``.
        :meth:`leg_bodies` turns it into one search per leg, fused by the caller.

        Filters are placed **inside** each sub-query:
        - BM25 leg: wrapped in ``bool.filter`` to preserve relevance scoring.
        - k-NN leg: placed inside ``knn.<field>.filter`` for **pre-filtering**,
          which ensures the Lucene k-NN engine only scans qualifying documents
          rather than post-filtering the top-k results (which loses recall).

        Per-leg k is raised to ``limit * 2`` so that the RRF merger has enough
        candidates from each leg to produce ``limit`` high-quality final results.
        """
        filter_query: Dict[str, Any] = {}
        if request.filter is not None and not request.filter.is_empty():
            filter_query = OpenSearchUtils.filter_expression_to_bool_query(request.filter, max_terms)
        filter_query = OpenSearchUtils.with_scope(filter_query, request, clause_limit)

        # Give the RRF merger enough candidates from each leg to produce
        # ``limit`` high-quality final results.  limit*2 with a floor of 20
        # keeps k-NN scan cost proportional to the requested result size.
        per_leg_k = max(request.limit * 2, 20)
        queries: List[Dict[str, Any]] = []

        # BM25 text leg — wrap filter around the match query
        if request.text_query:
            bm25: Dict[str, Any] = {
                "multi_match": {
                    "query": request.text_query,
                    "fields": list(LEXICAL_QUERY_FIELDS),
                    "type": "most_fields",
                }
            }
            queries.append(OpenSearchUtils._wrap_with_filter(bm25, filter_query))

        # Dense k-NN leg — embed filter *inside* the knn clause for pre-filtering
        if request.dense_query is not None:
            knn_params: Dict[str, Any] = {
                "vector": request.dense_query,
                "k": per_leg_k,
            }
            if filter_query and filter_query != {"match_all": {}}:
                knn_params["filter"] = filter_query
            knn: Dict[str, Any] = {"knn": {"dense_embedding": knn_params}}
            queries.append(knn)

        body: Dict[str, Any] = {
            "size": request.limit,
            "_source": {"exclude": ["dense_embedding"]},
        }

        if len(queries) >= 2:
            body["query"] = {"hybrid": {"queries": queries}}
        elif len(queries) == 1:
            body["query"] = queries[0]
        else:
            body["query"] = filter_query if filter_query else {"match_all": {}}

        return body

    @staticmethod
    def word_counts_body(words: dict[str, list[str]], filter_query: dict[str, Any]) -> dict[str, Any]:
        """How many points ``filter_query`` admits, and how many of them hold each word of each field."""
        filters = {f"{field} {i}": {"term": {field: word}} for field, held in words.items() for i, word in enumerate(held)}
        return {"size": 0, "track_total_hits": True, "query": {"bool": {"filter": [filter_query]}},
                "aggs": {"words": {"filters": {"filters": filters}}}}

    @staticmethod
    def readable_words_leg(words: dict[str, list[str]], weights: dict[str, list[float]], filter_query: dict[str, Any]) -> dict[str, Any]:
        """The lexical leg scored without a statistic of the index: BM25's term frequency at ``b = 0`` (its length norm needs the average
        length of every document) times the given weights, summed over the fields as ``most_fields`` does."""
        return {"script_score": {
            "query": OpenSearchUtils._holding_any(words, filter_query),
            "script": OpenSearchUtils._words_script(words, weights),
        }}

    @staticmethod
    def _holding_any(words: dict[str, list[str]], filter_query: dict[str, Any]) -> dict[str, Any]:
        held = [{"terms": {field: values}} for field, values in words.items() if values]
        return {"bool": {"filter": [filter_query, {"bool": {"should": held, "minimum_should_match": 1}}]}}

    @staticmethod
    def words_matched_body(words: dict[str, list[str]], filter_query: dict[str, Any], up_to: int) -> dict[str, Any]:
        """How many points ``readable_words_leg`` would score, counted no further than ``up_to``."""
        return {"size": 0, "track_total_hits": up_to, "query": OpenSearchUtils._holding_any(words, filter_query)}

    @staticmethod
    def _words_script(words: dict[str, list[str]], weights: dict[str, list[float]]) -> dict[str, Any]:
        return {"source": _WORDS_SCORE, "params": {"fields": list(words), "words": list(words.values()), "weights": [weights[f] for f in words]}}

    @staticmethod
    def readable_words_rescore(words: dict[str, list[str]], weights: dict[str, list[float]]) -> dict[str, Any]:
        """``readable_words_leg``'s score for the best points of a leg the index scored itself."""
        script = {"script_score": {"query": {"match_all": {}}, "script": OpenSearchUtils._words_script(words, weights)}}
        return {"window_size": WORDS_WINDOW, "query": {"query_weight": 0, "rescore_query_weight": 1, "rescore_query": script}}

    @staticmethod
    def leg_bodies(
        body: dict[str, Any], size: int, rescore_space: str | None = None, *, exact_space: str | None = None,
        words_rescore: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """``build_hybrid_query``'s body as one search per leg (lexical, then dense), each for its best ``size`` points.

        ``rescore_space``: the space type of an index that quantizes its vectors. Lucene quantizes each segment on its own, so the k-NN
        scores of one point differ with how the index was written and merged; the dense leg's points are then scored again on the stored
        vectors (the k-NN plugin's exact ``knn_score``, on the same scale), which every copy of the corpus scores the same.

        ``exact_space``: the index's space type, for ``HybridSearchRequest.exact``. The dense leg is then a ``script_score`` with
        ``knn_score`` over every document the filter admits (no graph walk, no rescore window), so it reads every admitted vector.

        ``words_rescore``: ``readable_words_rescore``, for the lexical leg.
        """
        query = body["query"]
        out = []
        for leg in query["hybrid"]["queries"] if "hybrid" in query else [query]:
            if "knn" not in leg:
                search = {**body, "size": size, "query": leg}
                if words_rescore is not None:
                    search["rescore"] = {**words_rescore, "window_size": max(words_rescore["window_size"], size)}
                out.append(search)
                continue
            knn = leg["knn"]["dense_embedding"]
            if exact_space is not None:
                # A document written with no vector is one the k-NN leg never returns; admitting it would leave its
                # score to how the plug-in treats a missing field.
                vector_held = {"exists": {"field": "dense_embedding"}}
                admitted = {"bool": {"filter": [knn["filter"], vector_held] if knn.get("filter") else [vector_held]}}
                script = {"source": "knn_score", "lang": "knn",
                          "params": {"field": "dense_embedding", "query_value": knn["vector"], "space_type": exact_space}}
                out.append({**body, "size": size, "query": {"script_score": {"query": admitted, "script": script}}})
                continue
            search = {**body, "size": size, "query": {"knn": {"dense_embedding": {**knn, "k": size}}}}
            if rescore_space is not None:
                exact = {"source": "knn_score", "lang": "knn",
                         "params": {"field": "dense_embedding", "query_value": knn["vector"], "space_type": rescore_space}}
                search["rescore"] = {"window_size": size, "query": {"query_weight": 0, "rescore_query_weight": 1, "rescore_query": {
                    "script_score": {"query": {"match_all": {}}, "script": exact}}}}
            out.append(search)
        return out

    @staticmethod
    def vector_point_to_document(point: VectorPoint) -> Dict[str, Any]:
        """Convert a VectorPoint to an OpenSearch document dict.

        ``point_id`` duplicates the document ``_id`` as an ordinary keyword so
        scroll can sort on it. Sorting on ``_id`` itself needs fielddata, which
        is disabled by default, and there is no other unique stable field to
        anchor a search_after cursor to.
        """
        doc: Dict[str, Any] = {
            "point_id": str(point.id),
            "metadata": point.payload.get("metadata", {}),
            "page_content": point.payload.get("page_content", ""),
            CONNECTOR_IDS_FIELD: list(point.payload.get(CONNECTOR_IDS_FIELD) or []),
            RECORD_GROUP_IDS_FIELD: list(point.payload.get(RECORD_GROUP_IDS_FIELD) or []),
            ROOT_RECORD_GROUP_IDS_FIELD: list(
                point.payload.get(ROOT_RECORD_GROUP_IDS_FIELD) or []
            ),
        }
        for key in SCOPE_KEYS:  # only when the writer stamped them: an absent key must not blank a stamped point
            if key in point.payload:
                doc[key] = point.payload[key]
        if point.dense_vector is not None:
            vector = point.dense_vector
            doc["dense_embedding"] = vector.tolist() if isinstance(vector, np.ndarray) else vector
        return doc

    @staticmethod
    def hit_to_search_result(hit: Dict[str, Any]) -> SearchResult:
        """Convert an OpenSearch hit to a generic SearchResult."""
        source = hit.get("_source", {})
        raw_score = hit.get("_score")
        return SearchResult(
            id=str(hit.get("_id", "")),
            score=float(raw_score) if raw_score is not None else 0.0,
            payload={
                "metadata": source.get("metadata", {}),
                "page_content": source.get("page_content", ""),
                CONNECTOR_IDS_FIELD: list(source.get(CONNECTOR_IDS_FIELD) or []),
                RECORD_GROUP_IDS_FIELD: list(source.get(RECORD_GROUP_IDS_FIELD) or []),
                ROOT_RECORD_GROUP_IDS_FIELD: list(
                    source.get(ROOT_RECORD_GROUP_IDS_FIELD) or []
                ),
            },
        )
