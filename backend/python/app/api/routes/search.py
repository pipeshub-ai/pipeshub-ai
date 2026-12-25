import asyncio
import json
import logging
import math
import re
import time
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Literal, Optional

from dependency_injector.wiring import inject
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator

from app import platform_events
from app.agents.actions.knowledge_graph.ops.outside_dates import (
    OUTSIDE_DATES_SEARCH_LIMIT,
    outside_dates_payload,
    pick_outside_dates,
    quietly,
    shown_ids,
    wants_outside_dates,
)
from app.agents.actions.knowledge_graph.ops.time_range import (
    parse_time_range,
    with_request_field_names,
)
from app.agents.actions.knowledge_graph.ops.timeline import (
    PERIOD_SEARCH_LIMIT,
    auto_timeline_field,
    timeline_search_response,
    timeline_summaries_enabled,
)
from app.api.connection_limit import (
    hide_record_parents_outside_connection,
    hide_record_source_paths,
)
from app.api.middlewares.auth import (
    connection_limit,
    deny_service_tokens,
    require_scopes,
)
from app.api.record_parents import hide_record_parents_from_reader
from app.api.routes.chatbot import load_entity_vector_store
from app.config.configuration_service import ConfigurationService
from app.config.constants.service import OAuthScopes
from app.core.org_context import (
    bound_org_id,
    current_org_id,
    peek,
    spawn_in_request,
)
from app.edition_config import resolve_llm_for_search
from app.exceptions.fastapi_responses import Status
from app.models.blocks import BlockSubType, BlockType
from app.modules.artifacts.reader import record_artifact_reader
from app.modules.demo_data.chat import demo_exclusions_for_run
from app.modules.retrieval.allowed_scope import is_record_level
from app.modules.retrieval.context.evidence import select_evidence
from app.modules.retrieval.context.ranking import carrying_order
from app.modules.retrieval.degraded_notice import STORAGE_INCOMPLETE_MESSAGE
from app.modules.retrieval.entity_permissions import (
    SEARCH_DEADLINE_SECONDS as ENTITY_SEARCH_DEADLINE_SECONDS,
)
from app.modules.retrieval.entity_permissions import get_entity_access_context
from app.modules.retrieval.evidence_plan import hosted_rerank_plan
from app.modules.retrieval.filter_schema import (
    ENTITY_FILTERS_KEY,
    TAXONOMY_FILTER_KEYS,
    validate_request_filters,
)
from app.modules.retrieval.narrowing_chunks import (
    is_storage_outage,
    lost_to_storage,
    said_incomplete,
)
from app.modules.retrieval.query_embedding_cache import QueryEmbeddingCache
from app.modules.retrieval.retrieval_service import (
    SEARCH_TIMED_OUT_MESSAGE,
    RetrievalService,
)
from app.modules.retrieval.selection_scope import (
    has_selection,
    limits_rows,
    resolve_request_scopes,
    resolve_user_key,
    unreached_source_ids,
    within_connection,
)
from app.modules.retrieval.title_hits import (
    NameMatches,
    UnindexedMatch,
    find_unindexed_matches,
    is_named,
)
from app.services.graph_db.common.utils import shown_api_records
from app.services.graph_db.interface.graph_db_provider import (
    STRICT_SCOPE_FILTER_KEY,
    IGraphDBProvider,
)
from app.services.model_identity.boundary import principal_from_request_user
from app.services.model_identity.runtime import call_scope
from app.services.model_identity.workload import Workload
from app.services.paid_cache.keys import model_identity
from app.utils.email_domain import domain_from_email
from app.utils.error_class import classify_error, error_text, log_failure
from app.utils.opik import get_llm_invoke_config
from app.utils.query_transform import setup_query_transformation
from app.utils.request_context import current_request_id
from app.utils.request_deadline import (
    deadline_after,
    search_deadline_seconds,
    seconds_left,
)
from app.utils.stage_timer import StageTimer, collect_spans, format_spans
from app.utils.stage_timer import span as timed
from app.utils.user_errors import provider_error_code
from app.utils.user_messages import action_failed

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from logging import Logger

    from langchain_core.runnables import Runnable

    from app.containers.query import QueryAppContainer
    from app.modules.retrieval.context.evidence import EvidencePlan

router = APIRouter()

# The rewrite and expansion are optional, and the LLM's own timeout is minutes long;
# past this the search goes on with what the user typed.
QUERY_TRANSFORM_TIMEOUT_SECONDS = 20.0

# The model words a query differently on every call, so a repeated search ran on other text and found
# other records in another order. Its versions of a query are kept, and reused, for a while.
_model_queries: QueryEmbeddingCache[str] = QueryEmbeddingCache()

# A longer query is a pasted text: nobody types it again, and keeping it would leave the memory unbounded.
_MAX_KEPT_QUERY_CHARS = 1000
_MAX_KEPT_VERSIONS_CHARS = 4000

# Reading the passages of the records a search found by name adds to the answer; past this it goes out without them.
NAMED_SEARCH_TIMEOUT_SECONDS = 5.0
# What the lookup by name leaves of the request's deadline, so results already found still go out.
BY_NAME_MARGIN_SECONDS = 2.0


# Pydantic models
DEFAULT_SEARCH_RESULT_LIMIT = 10
MAX_SEARCH_RESULT_LIMIT = 100


class SearchQuery(BaseModel):
    query: str
    # Most passages (entries of ``searchResults``) the response holds, however
    # many queries and expansions ran. Same default and bounds as the public API.
    limit: Optional[int] = Field(DEFAULT_SEARCH_RESULT_LIMIT, ge=1, le=MAX_SEARCH_RESULT_LIMIT)
    filters: Optional[dict[str, Any]] = {}
    # Optional date bounds on the source's own created / last-modified time,
    # named as on the knowledge-graph navigate endpoint (createdAfter, modifiedAfter):
    # "YYYY-MM-DD" (a whole day, UTC) or an ISO 8601 datetime with an offset.
    # Both ends are inclusive.
    createdAfter: Optional[str] = None
    createdBefore: Optional[str] = None
    modifiedAfter: Optional[str] = None
    modifiedBefore: Optional[str] = None
    # False searches the query exactly as sent: no model rewrite and no
    # expanded variants. For callers that write their own search queries,
    # such as an agent. Left out, the rewrite and expansion run as before.
    rewriteQuery: bool = True
    # Set, the search runs period by period over the span the matching date
    # bounds give (createdAfter/createdBefore for "created"), as the
    # assistant's timeline tool does, and returns the matches in date order,
    # each labelled with its period. ``limit`` is then the matches per period.
    # Left out, bounds on one date over more than a month run as a timeline
    # on that date, and a plain ranked search otherwise. "off" is always the
    # plain ranked search.
    timeline: Literal["created", "modified", "off"] | None = None
    # Experiment: "summary" searches a code file by its record-summary point alone (no per-symbol
    # points); other records are searched as usual. Absent or "units": every point, as before.
    codeVectorScope: Literal["units", "summary"] | None = None

    _validate_filters = field_validator("filters")(validate_request_filters)


def _code_scope_kwargs(body: "SearchQuery | RetrieveQuery") -> dict[str, str]:
    """``code_vector_scope`` for the search, only when the request set it, so other requests make the call they always made."""
    return {"code_vector_scope": body.codeVectorScope} if body.codeVectorScope else {}


DEFAULT_RETRIEVE_LIMIT = 8
MAX_RETRIEVE_LIMIT = 50
# With maxChunksPerRecord set, a page of `limit` passages is often only a couple
# of records (knowledge search keeps up to four each). Read this many times
# `limit`, bounded, so the cap can fill the page from later records.
RETRIEVE_CAP_OVERFETCH = 4
MAX_RETRIEVE_CANDIDATES = 200


def _retrieve_fetch_limit(limit: int, max_per_record: int | None) -> int:
    """How many passages to read for a page of ``limit`` chunks."""
    if max_per_record is None:
        return limit
    return min(limit * RETRIEVE_CAP_OVERFETCH, MAX_RETRIEVE_CANDIDATES)


class RetrieveQuery(BaseModel):
    """``POST /retrieve``: ranked chunks with citations for a developer's own RAG or agent."""

    query: str = Field(min_length=1)
    limit: int = Field(DEFAULT_RETRIEVE_LIMIT, ge=1, le=MAX_RETRIEVE_LIMIT)
    filters: dict[str, Any] | None = {}
    createdAfter: str | None = None
    createdBefore: str | None = None
    modifiedAfter: str | None = None
    modifiedBefore: str | None = None
    maxChunksPerRecord: int | None = Field(None, ge=1, le=MAX_RETRIEVE_LIMIT)
    # Off by default, unlike /search: a retrieval call is latency-bound, and the
    # caller usually wrote the query itself.
    rewriteQuery: bool = False
    # Experiment: "summary" searches a code file by its record-summary point alone (no per-symbol
    # points); other records are searched as usual. Absent or "units": every point, as before.
    codeVectorScope: Literal["units", "summary"] | None = None

    _validate_filters = field_validator("filters")(validate_request_filters)

    @field_validator("query")
    @classmethod
    def _query_has_text(cls, query: str) -> str:
        # Spaces alone would run a search for nothing; refused like an empty query.
        if not query.strip():
            raise ValueError("Query is required.")
        return query


# The request fields that bound a timeline's span, and the time-range keys
# they parse to, by the date the timeline places records by.
_TIMELINE_SPAN = {
    "created": ("createdAfter", "createdBefore", "source_created_after_ms", "source_created_before_ms"),
    "modified": ("modifiedAfter", "modifiedBefore", "source_updated_after_ms", "source_updated_before_ms"),
}


def _search_time_range(body: "SearchQuery | RetrieveQuery") -> dict[str, int] | None:
    """The request's date bounds as the retrieval service's ``time_range``.

    Parsed by the same function as the assistant's search tool and the
    navigate endpoint, so all three accept and refuse the same dates. A bad
    date is a 400 that says what is wrong.
    """
    time_range, error = parse_time_range(
        created_after=body.createdAfter,
        created_before=body.createdBefore,
        modified_after=body.modifiedAfter,
        modified_before=body.modifiedBefore,
    )
    if error is not None:
        message = json.loads(error).get("message", "Invalid date filter.")
        raise HTTPException(status_code=400, detail=with_request_field_names(message))
    return time_range


class SimilarDocumentQuery(BaseModel):
    document_id: str
    limit: Optional[int] = 5
    filters: Optional[dict[str, Any]] = None


class SearchRequest(BaseModel):
    query: str
    topK: int = 20
    filtersV1: list[dict[str, list[str]]]


async def get_retrieval_service(request: Request) -> RetrievalService:
    container: QueryAppContainer = request.app.container
    return await container.retrieval_service()

async def get_graph_provider(request: Request) -> IGraphDBProvider:
    container: QueryAppContainer = request.app.container
    return await container.graph_provider()


async def get_config_service(request: Request) -> ConfigurationService:
    container: QueryAppContainer = request.app.container
    return container.config_service()


async def _transform_query(
    chain: "Runnable", query: str, step: str, logger: "Logger", config: dict | None = None
) -> str | None:
    """The model's output for one query-transformation step, or None if it failed.

    Retrieval needs only the embedding model, so a rewrite the LLM could not do
    (provider down, content filter, timeout) must not cost the whole search.
    """
    try:
        call = chain.ainvoke(query, config=config) if config else chain.ainvoke(query)
        return await asyncio.wait_for(call, timeout=QUERY_TRANSFORM_TIMEOUT_SECONDS)
    except HTTPException:
        raise
    except Exception as exc:
        # Provider errors can quote the prompt, so only the error's kind is logged.
        logger.warning(
            "Query %s failed (%s, %s); continuing the search without it",
            step,
            type(exc).__name__,
            provider_error_code(exc),
        )
        return None


def _queries_for_search(
    original: str, rewritten: str | None, expanded: str | None
) -> list[str]:
    """The queries to retrieve with: what the user typed, then the model's versions."""
    # The typed query is always searched. A rewrite can paraphrase away an
    # exact identifier (an invoice number, a ticket key, a made-up word), and
    # then no leg of the hybrid search matches the one file that holds it.
    queries: list[str] = []
    for candidate in [original, rewritten or "", *(expanded or "").split("\n")]:
        q = candidate.strip()
        if q and q not in queries:
            queries.append(q)
    return queries


def _typed_text_pattern(typed: str) -> re.Pattern[str] | None:
    words = typed.split()
    if not words:
        return None
    return re.compile(r"(?<!\w)" + r"\s+".join(map(re.escape, words)) + r"(?!\w)", re.IGNORECASE)


def _apply_result_limit(results: dict[str, Any], limit: int, typed: str = "") -> dict[str, Any]:
    """Cut ``searchResults`` to ``limit`` passages, best first, and drop what they no longer cite.

    Retrieval over several queries, and the expansion of a matched section into
    its passages, can return more than ``limit``; ranking is left as it is.
    A passage holding ``typed`` word for word is kept before one that does not.
    """
    hits = results.get("searchResults")
    if not isinstance(hits, list) or len(hits) <= limit:
        return results
    # Children of an expanded section share its score; a matched passage goes
    # before its own context, so the cut never keeps a neighbour over the match.
    def ranked(h: dict | None) -> tuple:
        return (-((h or {}).get("score") or 0), (h or {}).get("distanceFromMatch") or 0)

    hits = sorted(hits, key=ranked)
    pattern = _typed_text_pattern(typed)
    if pattern is not None:
        # Hybrid scores are RRF ranks within each rewritten query, so passages
        # that rank well for every rewrite outscore the one keyword hit for a
        # code or name the person typed, and the cut dropped exactly that file.
        def holds_typed(h: dict | None) -> bool:
            content = (h or {}).get("content")
            return isinstance(content, str) and pattern.search(content) is not None

        def section_of(h: dict | None) -> tuple:
            h = h or {}
            record_id = (h.get("metadata") or {}).get("recordId")
            group = h.get("block_group_index")
            # Equal RRF scores are common, so the score names a section only when
            # retrieval did not say which group a passage came from.
            return (record_id, "group", group) if group is not None else (record_id, "score", h.get("score"))

        typed_hits = {id(h) for h in hits if holds_typed(h)}
        # A neighbour holding the text brings its section's match with it, and
        # the stable sort keeps that match ahead of the neighbour.
        typed_sections = {
            section_of(h) for h in hits
            if id(h) in typed_hits and ((h or {}).get("distanceFromMatch") or 0) > 0
        }

        def promoted(h: dict | None) -> bool:
            return id(h) in typed_hits or (
                (h or {}).get("distanceFromMatch") == 0 and section_of(h) in typed_sections
            )

        chosen = sorted(hits, key=lambda h: not promoted(h))[:limit]
        chosen_ids = {id(h) for h in chosen}
        kept = [h for h in hits if id(h) in chosen_ids]
        dropped = [h for h in hits if id(h) not in chosen_ids]
    else:
        kept, dropped = hits[:limit], hits[limit:]

    def record_id(hit: dict | None) -> object:
        return ((hit or {}).get("metadata") or {}).get("recordId")

    kept_ids = {record_id(hit) for hit in kept}
    omitted = dict(results.get("omittedPassages") or {})
    for hit in dropped:
        if record_id(hit) in kept_ids:
            omitted[record_id(hit)] = omitted.get(record_id(hit), 0) + 1
    results["searchResults"] = kept
    if omitted:
        results["omittedPassages"] = {k: v for k, v in omitted.items() if k in kept_ids}
    if isinstance(results.get("records"), list):
        results["records"] = [r for r in results["records"] if (r or {}).get("_key") in kept_ids]
    if isinstance(results.get("virtual_to_record_map"), dict):
        results["virtual_to_record_map"] = {
            vid: r for vid, r in results["virtual_to_record_map"].items()
            if (r or {}).get("_key") in kept_ids
        }
    return results


async def _rerank_plan(
    config_service: ConfigurationService, org_id: str | None, query: str, limit: int, logger: "Logger",
) -> "EvidencePlan | None":
    """How the deployment's hosted reranker reorders this search; None, the search as it always was, unless the
    deployment names a rerank service, ``ENABLE_SEARCH_RERANK`` is on and the org is outside a Private mode."""
    if not org_id:
        return None  # no org is bound to the request: the search answers that itself, as it always did
    try:
        return await hosted_rerank_plan(config_service, org_id, query, limit)
    except Exception as exc:
        # The org's mode could not be read. Nothing is sent while it is unknown, and the search does not need it.
        logger.warning("Search rerank skipped: %s", type(exc).__name__)
        return None


async def _reranked(results: dict[str, Any], plan: "EvidencePlan | None") -> tuple[dict[str, Any], bool]:
    """``results`` with its passages in the order the hosted reranker gives them, and whether it gave one. Nothing
    is added or dropped, and ``results`` comes back as it is without a plan, with nothing to order, or when the
    reranker scored nothing (it failed, timed out or was refused)."""
    hits = results.get("searchResults")
    if plan is None or not isinstance(hits, list) or len(hits) < 2:  # one passage has no order
        return results, False
    left = seconds_left()
    # The rest of the request keeps the margin the lookup by name leaves it: a slow reranker never costs the answer.
    budget = plan.rerank_timeout_s if left is None else min(plan.rerank_timeout_s, left - BY_NAME_MARGIN_SECONDS)
    if budget <= 0:
        return results, False
    with timed("rerank"):
        selection = await select_evidence(
            [{**hit, "virtual_record_id": _virtual_id(hit), "hit": at} for at, hit in enumerate(hits)],
            readable=results.get("virtual_to_record_map") or {},
            records={_virtual_id(hit): {"record_name": (hit.get("metadata") or {}).get("recordName")} for hit in hits},
            # Every passage found is ordered, none cut: the route's own cut follows.
            plan=replace(plan, first_stage=len(hits), keep_max=None, rerank_timeout_s=budget),
        )
    if not selection.rerank.get("scored"):
        return results, False
    order = [unit["hit"] for unit in selection.units]
    # What follows (the cut, a per-record cap, the callers) sorts by score, as a record found by name's does.
    ordered = carrying_order([hits[at] for at in (*order, *sorted(set(range(len(hits))) - set(order)))])
    reranked = {**results, "searchResults": ordered}
    if isinstance(results.get("records"), list):
        # Records stay in the order of their best passage.
        first_seen: dict[object, int] = {}
        for hit in ordered:
            first_seen.setdefault(_record_id(hit), len(first_seen))
        reranked["records"] = sorted(results["records"], key=lambda r: first_seen.get((r or {}).get("_key"), len(first_seen)))
    return reranked, True


async def _rewritten_queries(
    request: Request, retrieval_service: RetrievalService, query: str, logger: "Logger"
) -> list[str]:
    """The query rewritten and expanded by the model, for retrieval."""
    llm = await resolve_llm_for_search(request, retrieval_service)
    if llm is None:
        # Retrieval needs only the embedding model, so search runs on the typed query.
        return _queries_for_search(query, None, None)
    # The versions depend on the query and the model alone, so an organization's people share them.
    org_id = ctx.org_id if (ctx := peek()) is not None else None
    model = model_identity(llm)
    if org_id and (kept := _model_queries.get(org_id, model, query)):
        return kept
    rewrite_chain, expansion_chain = setup_query_transformation(llm)

    # OpikTracer is invoke-config only (not a constructor callback); without
    # this, rewrite/expand LLM calls never appear in Opik.
    invoke_config = get_llm_invoke_config(llm)

    # Run query transformations in parallel
    rewritten_query, expanded_queries = await asyncio.gather(
        _transform_query(rewrite_chain, query, "rewrite", logger, invoke_config),
        _transform_query(expansion_chain, query, "expansion", logger, invoke_config),
    )

    queries = _queries_for_search(query, rewritten_query, expanded_queries)
    logger.debug(
        "Query transformed: rewritten_len=%d queries=%d",
        len(rewritten_query or ""), len(queries),
    )
    if (
        org_id and rewritten_query is not None and expanded_queries is not None
        and len(query) <= _MAX_KEPT_QUERY_CHARS and sum(map(len, queries)) <= _MAX_KEPT_VERSIONS_CHARS
    ):
        # A search that started beside this one may have kept its versions first: both then use those.
        if kept := _model_queries.get(org_id, model, query):
            return kept
        _model_queries.put(org_id, model, query, queries)
    return queries


def _timeline_choice(requested: str | None, time_range: dict[str, int] | None) -> tuple[str | None, bool]:
    """The date the search runs as a timeline by, or None, and whether it
    was chosen here rather than by the caller."""
    if requested == "off" or not timeline_summaries_enabled():
        return None, False
    if requested:
        return requested, False
    date_field = auto_timeline_field(time_range)
    return date_field, date_field is not None


@dataclass(frozen=True)
class _TimelineSpan:
    date_field: str
    start_ms: int | None
    end_ms: int | None
    other_bounds: dict[str, int]
    """Bounds on the other date, kept on every search of the timeline."""


def _timeline_span(date_field: str, time_range: dict[str, int] | None) -> _TimelineSpan:
    """The span the request's bounds on ``date_field`` give, checked before
    any search runs. An inverted range was already refused by the parser."""
    after_field, _, after_key, before_key = _TIMELINE_SPAN[date_field]
    bounds = time_range or {}
    start_ms = bounds.get(after_key)
    # A timeline ends today at the latest, so its start cannot be later.
    if start_ms is not None and start_ms > time.time() * 1000:
        raise HTTPException(
            status_code=400,
            detail=f"{after_field} is in the future, so the timeline has no span to search.",
        )
    return _TimelineSpan(
        date_field=date_field,
        start_ms=start_ms,
        end_ms=bounds.get(before_key),
        other_bounds={k: v for k, v in bounds.items() if k not in (after_key, before_key)},
    )


async def _timeline_search(
    span: _TimelineSpan,
    period_limit: int,
    run_search: "Callable[[dict[str, int] | None, int | None], Awaitable[dict[str, Any]]]",
    logger: "Logger",
    *,
    automatic: bool,
) -> dict[str, Any]:
    """The timeline tool's period-by-period search, each search being
    ``run_search``: the plain search, with its permission check and filters."""

    async def search_span(bounds: dict[str, int] | None, limit: int) -> dict[str, Any]:
        return await run_search({**span.other_bounds, **(bounds or {})} or None, limit)

    results = await timeline_search_response(
        search_span,
        start_ms=span.start_ms,
        end_ms=span.end_ms,
        date_field=span.date_field,
        period_limit=period_limit,
        automatic=automatic,
        log=logger,
    )
    if results is None:
        raise HTTPException(status_code=500, detail=action_failed("run this search"))
    return results


# Said when a search is stopped at SEARCH_DEADLINE_SECONDS. A vector store that
# timed out answers SEARCH_INDEX_UNAVAILABLE before this, from retrieval. One
# fixed sentence: Node passes a 503's message on only when it is listed word for
# word in READER_WRITTEN_MESSAGES (backend/nodejs/apps/src/libs/errors/
# reader-friendly.ts), so the deadline itself is logged, not said.
# (``SEARCH_TIMED_OUT_MESSAGE`` lives in retrieval_service: a search under people that runs out of time says it too.)


def _timed_out_response(seconds: float) -> dict[str, Any]:
    return {
        "searchResults": [],
        "records": [],
        "status": Status.SEARCH_TIMED_OUT.value,
        "status_code": 503,
        "message": SEARCH_TIMED_OUT_MESSAGE,
    }


# Fixed, matching EMBEDDING_RATE_LIMITED_MESSAGE: the provider's own wait tells how busy the provider account is.
_RATE_LIMITED_RETRY_AFTER_SECONDS = 60


def _failed_search_headers(results: dict[str, Any]) -> dict[str, str] | None:
    """Retry-After for a search the embedding provider refused as rate limited, else None."""
    if results.get("status") != Status.EMBEDDING_RATE_LIMITED.value:
        return None
    return {"Retry-After": str(_RATE_LIMITED_RETRY_AFTER_SECONDS)}


# A date-bounded search that found nothing in its dates answers 404 (no
# accessible records); with matches from outside them it answers 200.
_NOTHING_IN_DATES_STATUS = 404
_NOTHING_IN_DATES_MESSAGE = (
    "Nothing in your dates matched. The best matches written outside them are "
    "in outsideDates."
)


def _after_storage_notice(results: dict[str, Any], message: str) -> str:
    """``message``, written over that of ``results``, after the storage notice when ``results`` lost matches to storage."""
    return f"{STORAGE_INCOMPLETE_MESSAGE} {message}" if lost_to_storage(results) else message


def _with_outside_dates(
    results: dict[str, Any], unbounded: Any, time_range: dict[str, int],  # noqa: ANN401
) -> dict[str, Any]:
    """``results`` with ``outsideDates``: the best matches of ``unbounded``,
    the same search without dates, that the bounds ``time_range`` left out
    (``ops/outside_dates``). Unchanged when there are none or either search
    failed."""
    status_code = results.get("status_code", 500)
    if status_code not in (200, _NOTHING_IN_DATES_STATUS):
        return results
    shown_virtual_ids, shown_record_ids = shown_ids(
        results.get("searchResults") or [], results.get("virtual_to_record_map"),
    )
    picked = pick_outside_dates(
        unbounded, time_range, shown_virtual_ids=shown_virtual_ids, shown_record_ids=shown_record_ids,
    )
    if not picked:
        return results
    payload = {**results, "outsideDates": outside_dates_payload(picked, unbounded)}
    if status_code == _NOTHING_IN_DATES_STATUS:
        payload.update(
            status="success", status_code=200, message=_after_storage_notice(results, _NOTHING_IN_DATES_MESSAGE),
        )
    return payload


async def _with_search_without_dates(
    searched: "Awaitable[dict[str, Any]]",
    run_search: "Callable[[dict[str, int] | None, int | None], Awaitable[dict[str, Any]]]",
    time_range: dict[str, int] | None,
    logger: "Logger",
) -> dict[str, Any]:
    """``searched``, a ranked or timeline search. With date bounds the same
    search runs once more without them, one ranked search alongside, and the
    best matches the dates left out are added (``outsideDates``); a failure of
    that search leaves the result as it would have been."""
    if not time_range or not wants_outside_dates(time_range):
        return await searched
    results, unbounded = await asyncio.gather(
        searched, quietly(run_search(None, OUTSIDE_DATES_SEARCH_LIMIT), logger),
    )
    return _with_outside_dates(results, unbounded, time_range)


# Said with the matches a search found only by name, when no content matched.
_ONLY_BY_NAME_MESSAGE = (
    "{n} record(s) matched by name only, content not indexed yet. They are in unindexedMatches."
)


async def _unindexed_matches(
    request: Request, graph_provider: IGraphDBProvider, filter_groups: dict[str, Any], query: str, logger: "Logger",
) -> list[UnindexedMatch] | None:
    """Records matching the query by name whose content is not indexed yet,
    for the caller's sources and limits. None when the lookup failed: the
    search answers without it."""
    user = request.state.user
    user_id = user.get("userId")
    try:
        org_id = current_org_id()
        container = request.app.container
        store = await load_entity_vector_store(container, logger, org_id)
        if store is None:
            return []
        source_ids = [*(filter_groups.get("apps") or []), *(filter_groups.get("kb") or [])]
        strict = bool(filter_groups.get(STRICT_SCOPE_FILTER_KEY))
        if strict and not source_ids and not has_selection(filter_groups):
            # A strict search that picks nothing (a project left with no source) reaches nothing:
            # a connected app's limit only bounds a pick, it never stands in for one.
            return []
        if limits_rows(filter_groups):
            # Apps a selection or limit reaches only through folders or records
            # are not in ``apps``; without them a strict scope reaches nothing.
            user_key = await resolve_user_key(graph_provider, user_id, org_id)
            if user_key:
                _, scopes = await resolve_request_scopes(graph_provider, user_key, org_id, filter_groups)
                source_ids += unreached_source_ids(scopes)
        context = await get_entity_access_context(
            None,
            graph_provider,
            org_id=org_id,
            user_id=user_id,
            source_ids=source_ids,
            strict=strict,
            exclude_app_ids=await demo_exclusions_for_run(graph_provider, container.config_service(), user, logger),
            filters=filter_groups,
        )
        return await asyncio.wait_for(
            find_unindexed_matches(store, graph_provider, context, query),
            timeout=ENTITY_SEARCH_DEADLINE_SECONDS + 2.0,
        )
    except Exception as exc:
        # The search answers without it. Text-free: the title check's embedding error is the provider's body.
        log_failure(logger, "title_lookup.failed", exc, include_error_text=False)
        return None


def _with_unindexed_matches(results: dict[str, Any], matches: list[UnindexedMatch]) -> dict[str, Any]:
    """The results with an ``unindexedMatches`` field: the records found by name
    only, apart from the passages and without a record the passages already cite.
    A search that found no indexed content (404, or an empty 200) answers a 200 success instead, as a search
    with matches outside its dates does. So does one whose matches storage could not read: names are not read from
    storage, and the answer says it is incomplete."""
    outage = is_storage_outage(results)
    if results.get("status_code") not in (200, 404) and not outage:
        return results
    _, shown_record_ids = shown_ids(results.get("searchResults") or [], results.get("virtual_to_record_map"))
    shown_record_ids |= {r.get("_key") for r in results.get("records") or [] if isinstance(r, dict)}
    by_name = [m for m in matches if m.record_id not in shown_record_ids]
    if not by_name:
        return results
    payload = {**results, "unindexedMatches": [m.payload() for m in by_name]}
    if outage or results.get("status_code") == 404 or (
        results.get("status") == Status.EMPTY_RESPONSE.value and not results.get("searchResults")
    ):
        by_name_only = _ONLY_BY_NAME_MESSAGE.format(n=len(by_name))
        # Content that could not be read may have matched, so "none matched" is said only of a search that read it all.
        payload.update(status="success", status_code=200, message=(
            _after_storage_notice(results, by_name_only) if lost_to_storage(results)
            else f"No indexed content matched; {by_name_only}"
        ))
    return payload


def _record_id(hit: dict[str, Any]) -> object:
    return (hit.get("metadata") or {}).get("recordId")


def _virtual_id(hit: dict[str, Any]) -> object:
    return (hit.get("metadata") or {}).get("virtualRecordId")


def _answered(results: dict[str, Any]) -> bool:
    """Whether the search ran: a 404 is one that found nothing."""
    return results.get("status_code") in (200, 404)


async def _named_passages(
    run_named: "Callable[[list[str]], Awaitable[dict[str, Any]]]", virtual_ids: tuple[str, ...], logger: "Logger",
) -> dict[str, Any]:
    """The answers of ``run_named``, the content search held to the records it is given, as one.

    One long file can take every passage of a search, so the records that got none are searched again without the
    ones that did, until none is left or none is found. A failure is an answer with its status: the records exist,
    so it must not read as nothing found. What was found before it is kept, and marked as partial."""
    left = seconds_left()
    budget = NAMED_SEARCH_TIMEOUT_SECONDS
    if left is not None:
        # Ends before the route stops waiting for it, which would lose what it found.
        budget = max(0.0, min(budget, left - 1.5 * BY_NAME_MARGIN_SECONDS))
    until = time.monotonic() + budget
    found: dict[str, Any] | None = None
    missing = list(virtual_ids)
    while missing:
        try:
            answer = await asyncio.wait_for(run_named(missing), timeout=max(0.0, until - time.monotonic()))
        except TimeoutError:
            logger.warning("Search of the records found by name stopped after %gs", budget)
            answer = _timed_out_response(budget)
        except Exception as exc:
            log_failure(logger, "named_search.failed", exc, include_error_text=False)
            answer = {
                "searchResults": [], "records": [], "status": Status.ERROR.value, "status_code": 500,
                "message": action_failed("run this search"),
            }
        if found is None:
            found = answer
        elif not _answered(answer):
            kept = {**found, **_partial_flags(found, answer), "searchDegraded": True}
            return said_incomplete(kept) if lost_to_storage(answer) else kept
        else:
            lost = lost_to_storage(found) or lost_to_storage(answer)
            found = {
                **found, **_partial_flags(found, answer),
                "searchResults": [*found["searchResults"], *(answer.get("searchResults") or [])],
                "records": [*(found.get("records") or []), *(answer.get("records") or [])],
                "virtual_to_record_map": {
                    **(found.get("virtual_to_record_map") or {}), **(answer.get("virtual_to_record_map") or {}),
                },
            }
            if lost:
                said_incomplete(found)
        got = {_virtual_id(hit) for hit in answer.get("searchResults") or []}
        still = [vid for vid in missing if vid not in got]
        if not _answered(answer) or len(still) == len(missing):
            break
        missing = still
    return found or {}


def _partial_flags(*answers: dict[str, Any]) -> dict[str, Any]:
    """What any of ``answers`` says about having read only part of the index."""
    return {
        flag: value for flag in ("searchIncomplete", "searchDegraded", "narrowingIncomplete")
        if (value := next((a[flag] for a in answers if a.get(flag)), None))
    }


def _with_named_records(
    results: dict[str, Any], named: dict[str, Any], virtual_ids: tuple[str, ...], limit: int, typed: str,
    cut_by: str | None = None,
) -> dict[str, Any]:
    """``results`` cut to ``limit``, led by the best passage of each record of ``named``, in the order of ``virtual_ids``.

    The content search ranks text, and a file's text seldom repeats its name. ``named`` is an answer of the same
    search, so its records passed the same access check, filters and limits. One text can belong to several records,
    and the search cites one of them: only a record that has the typed name itself leads."""
    # ``cut_by``: the typed text the cut keeps first; empty after a rerank, whose order the cut follows.
    cut_by = typed if cut_by is None else cut_by
    partial = _partial_flags(results, named)
    lost = lost_to_storage(results) or lost_to_storage(named)
    if not _answered(named):
        out = {**_apply_result_limit(results, limit, cut_by), **partial, "searchDegraded": True}
        return said_incomplete(out) if lost and _answered(out) else out
    best: dict[object, dict[str, Any]] = {}
    for hit in sorted(
        named.get("searchResults") or [], key=lambda h: (-(h.get("score") or 0), h.get("distanceFromMatch") or 0),
    ):
        metadata = hit.get("metadata") or {}
        if is_named(metadata.get("recordName"), metadata.get("mimeType"), typed):
            best.setdefault(_virtual_id(hit), hit)
    leading = [best[vid] for vid in virtual_ids if vid in best][:limit]
    if not leading:
        out = {**_apply_result_limit(results, limit, cut_by), **partial}
        return said_incomplete(out) if lost and _answered(out) else out
    leading_ids = {_record_id(hit) for hit in leading}
    shown = {(_record_id(hit), hit.get("content")) for hit in leading}
    rest = [hit for hit in results.get("searchResults") or [] if (_record_id(hit), hit.get("content")) not in shown]
    # Callers sort by score, so each leading passage scores just above everything after it.
    top = max((hit.get("score") or 0.0 for hit in rest), default=0.0)
    for hit in reversed(leading):
        top = math.nextafter(max(top, hit.get("score") or 0.0), math.inf)
        hit["score"] = top
    # Nothing matched by content: the answer is the search that did match.
    cut = _apply_result_limit({**results, "searchResults": rest}, limit - len(leading), cut_by) if rest else {}
    named_records = {r.get("_key"): r for r in named.get("records") or []}
    records = {key: named_records[key] for hit in leading if (key := _record_id(hit)) in named_records}
    by_virtual_id = {
        vid: r for vid, r in (named.get("virtual_to_record_map") or {}).items() if (r or {}).get("_key") in leading_ids
    }
    out = {
        **(cut or {k: v for k, v in named.items() if k != "omittedPassages"}),
        **partial,
        "searchResults": [*leading, *(cut.get("searchResults") or [])],
        "records": [*records.values(), *(r for r in cut.get("records") or [] if r.get("_key") not in records)],
        "virtual_to_record_map": {**by_virtual_id, **(cut.get("virtual_to_record_map") or {})},
    }
    return said_incomplete(out) if lost else out


_logger = logging.getLogger(__name__)


async def _model_rewrite_allowed(config_service: ConfigurationService) -> bool:
    """Whether the org's AI mode lets a model rewrite and expand the query. A Private mode that keeps those side
    calls off, or a mode that cannot be decided now, searches the query as typed: retrieval needs no chat model."""
    from app.agents.chat_modes.private_mode import chat_profile

    try:
        profile = await chat_profile(config_service, bound_org_id())
    except Exception:
        _logger.warning("search.rewrite_skipped", extra={"reason": "ai_mode_unavailable"})
        return False
    return profile.side_call("rewrite") and profile.side_call("expansion")
def _announce_search_end(
    user: dict[str, Any], search_type: str, started: float, *,
    status_code: int = 200, count: int = 0, exc: BaseException | None = None,
) -> None:
    """Announce how a search or retrieval ended. A 404 is a search that found nothing, not a failure."""
    if not platform_events.has_listeners("search.completed"):
        return
    failed = exc is not None or (status_code >= 400 and status_code != 404)
    platform_events.emit(
        "search.completed",
        org_id=ctx.org_id if (ctx := peek()) is not None else None,
        user_id=user.get("userId"),
        email_domain=domain_from_email(user.get("email")),
        search_type=search_type,
        outcome="failure" if failed else "success",
        duration_seconds=time.monotonic() - started,
        # A 500 the search answered is its own failure; the status table would call it an upstream one.
        error_class=(classify_error(exc) if exc is not None else "internal" if status_code == 500
                     else classify_error(status_code)) if failed else None,
        count=0 if failed else count,
        request_id=current_request_id(),
    )


# Node's POST /search accepts semantic:read or semantic:write.
@router.post("/search", dependencies=[Depends(require_scopes(OAuthScopes.SEMANTIC_WRITE, OAuthScopes.SEMANTIC_READ))])
@inject
async def search(
    request: Request,
    body: SearchQuery,
    retrieval_service: RetrievalService = Depends(get_retrieval_service),
    graph_provider: IGraphDBProvider = Depends(get_graph_provider),
)-> JSONResponse :
    """Perform semantic search across documents"""
    started = time.monotonic()
    container = request.app.container
    logger = container.logger()
    time_range = _search_time_range(body)
    timeline, automatic = _timeline_choice(body.timeline, time_range)
    span = _timeline_span(timeline, time_range) if timeline else None
    timer = StageTimer()
    limit = body.limit or DEFAULT_SEARCH_RESULT_LIMIT
    # Inside the MCP server's wait for an answer (PIPESHUB_MCP_TIMEOUT_MS), so a
    # slow search still answers: the vector search fits its budget inside it
    # (app/services/vector_db/search_retry.py), and the rest is stopped here.
    deadline = search_deadline_seconds()
    guard = asyncio.timeout(deadline)
    stages: dict[str, list[float]] = {}
    by_name_task: asyncio.Future[tuple[list[UnindexedMatch] | None, dict[str, Any] | None]] | None = None
    try:
        with collect_spans() as stages, deadline_after(deadline):
            async with guard, call_scope(
                principal_from_request_user(request.state.user),
                Workload.SEARCH,
                config_service=container.config_service(),
                container=container,
            ):
                if body.rewriteQuery and await _model_rewrite_allowed(container.config_service()):
                    queries = await _rewritten_queries(request, retrieval_service, body.query, logger)
                else:
                    queries = _queries_for_search(body.query, None, None)
                timer.mark("query_transform")
                filter_groups = within_connection(body.filters, connection_limit(request.state.user))
                org_id = request.state.user.get("orgId")
                # A ranked search only: a timeline's limit is per period, and its order is by date. The reranker
                # reads what the person typed, not the model's rewrites of it.
                rerank = None if span is not None else await _rerank_plan(
                    container.config_service(), org_id, body.query, limit, logger,
                )

                async def run_search(bounds: dict[str, int] | None, limit: int | None) -> dict[str, Any]:
                    return await retrieval_service.search_with_filters(
                        queries=queries,
                        org_id=org_id,
                        user_id=request.state.user.get("userId"),
                        limit=limit,
                        filter_groups=filter_groups,
                        knowledge_search=True,
                        time_range=bounds,
                        **_code_scope_kwargs(body),
                    )

                async def search_names() -> tuple[list[UnindexedMatch] | None, dict[str, Any] | None]:
                    """The unindexed records found by name, and the passages of the indexed ones named as the query."""
                    matches = await _unindexed_matches(request, graph_provider, filter_groups, body.query, logger)
                    if not isinstance(matches, NameMatches) or not matches.exact:
                        return matches, None
                    return matches, await _named_passages(lambda virtual_ids: retrieval_service.search_with_filters(
                        queries=_queries_for_search(body.query, None, None),
                        org_id=org_id,
                        user_id=request.state.user.get("userId"),
                        # Room for a passage of each record, however few the caller asked for.
                        limit=max(limit, DEFAULT_SEARCH_RESULT_LIMIT),
                        filter_groups=filter_groups,
                        knowledge_search=True,
                        time_range=None,
                        virtual_record_ids_from_tool=virtual_ids,
                        **_code_scope_kwargs(body),
                    ), matches.exact, logger)

                # Names are not matched by date, entity, people or type filters, so a search
                # with any of them would list records outside it. Runs beside the content search.
                if span is None and not time_range and not is_record_level(filter_groups) and not any(
                    filter_groups.get(key) for key in (ENTITY_FILTERS_KEY, *TAXONOMY_FILTER_KEYS)
                ):
                    by_name_task = spawn_in_request(search_names())
                reranked = False
                if rerank is not None:
                    # Before the records found by name are put first, so they stay first.
                    async def ranked_search() -> dict[str, Any]:
                        nonlocal reranked
                        answer, reranked = await _reranked(await run_search(time_range, rerank.search_limit), rerank)
                        return answer

                    searched = ranked_search()
                elif span is None:
                    searched = run_search(time_range, limit)
                else:
                    # ``limit`` is the matches per period when the caller set it. A
                    # caller who did not ask for a timeline meant it for the whole
                    # search, so it does not raise each period's above the default.
                    period_limit = body.limit if "limit" in body.model_fields_set and body.limit else PERIOD_SEARCH_LIMIT
                    if automatic:
                        period_limit = min(period_limit, PERIOD_SEARCH_LIMIT)
                    searched = _timeline_search(span, period_limit, run_search, logger, automatic=automatic)
                results = await _with_search_without_dates(searched, run_search, time_range, logger)
                matches = named = None
                # The reranker's order is the cut's: a passage holding the typed words is not kept ahead of its best.
                cut_by = "" if reranked else body.query
                if by_name_task is not None and not _answered(results) and not is_storage_outage(results):
                    # An error (a filter too broad, an index that is down) lists no titles: the lookup stops here. Stored
                    # text that could not be read is not one: a name is matched without it.
                    by_name_task.cancel()
                elif by_name_task is not None:
                    left = seconds_left()
                    # Not wait_for: it waits for a cancelled task to end, and the deadline would pass meanwhile.
                    done, _ = await asyncio.wait(
                        {by_name_task}, timeout=None if left is None else max(0.0, left - BY_NAME_MARGIN_SECONDS),
                    )
                    matches, named = by_name_task.result() if done else (None, _timed_out_response(deadline or 0.0))
                if named is not None and not _answered(named) and not results.get("searchResults") and not matches:
                    # Records of this name may exist and could not be read: not the same as nothing found.
                    results = results if is_storage_outage(results) else named
                elif named is not None:
                    exact = matches.exact if isinstance(matches, NameMatches) else ()
                    results = _with_named_records(results, named, exact, limit, body.query, cut_by)
                elif span is None:
                    # A timeline's ``limit`` is per period, so only a ranked search is cut.
                    results = _apply_result_limit(results, limit, cut_by)
                if matches:
                    results = _with_unindexed_matches(results, matches)
                # The reader's own answer first: the limit then narrows it, and never sees a parent it did not judge.
                # The org the request is bound to: none (an unbound call) answers no parent at all.
                await hide_record_parents_from_reader(
                    graph_provider, ctx.org_id if (ctx := peek()) is not None else None, request.state.user.get("userId"),
                    results,
                )
                await hide_record_parents_outside_connection(
                    request, graph_provider, request.state.user.get("orgId"), request.state.user.get("userId"), results,
                )
                hide_record_source_paths(request, results)
                for key in ("records", "virtual_to_record_map"):
                    if results.get(key):
                        results[key] = await shown_api_records(results[key])
                outside_dates = results.get("outsideDates")
                if isinstance(outside_dates, dict) and outside_dates.get("records"):
                    results["outsideDates"] = {**outside_dates, "records": await shown_api_records(outside_dates["records"])}
                timer.mark("retrieval")
                timer.emit(
                    logger, "search", detail=format_spans(stages),
                    rewrite="on" if body.rewriteQuery else "off", queries=len(queries),
                    timeline=timeline, timeline_auto=automatic or None,
                )
                custom_status_code = results.get("status_code", 500)
                logger.info(f"Custom status code: {custom_status_code}")

                _su_email = request.state.user.get("email")
                platform_events.emit(
                    "search.performed",
                    org_id=request.state.user.get("orgId"),
                    user_id=request.state.user.get("userId"),
                    user_email=_su_email,
                    email_domain=domain_from_email(_su_email),
                    status_code=custom_status_code,
                    query_count=len(queries),
                    search_type="timeline" if timeline else "search",
                )
                _announce_search_end(
                    request.state.user, "timeline" if timeline else "search", started,
                    status_code=custom_status_code, count=len(results.get("searchResults") or []),
                )

                return JSONResponse(
                    status_code=custom_status_code, content=results, headers=_failed_search_headers(results),
                )

    except (HTTPException, asyncio.CancelledError) as e:
        _announce_search_end(request.state.user, "timeline" if timeline else "search", started, exc=e)
        raise
    except TimeoutError as e:
        _announce_search_end(request.state.user, "timeline" if timeline else "search", started, exc=e)
        if deadline is None or not guard.expired():
            # Not this route's deadline: a step's own timeout that got out.
            logger.error("Search failed: %s", error_text(e), exc_info=True)
            raise HTTPException(status_code=500, detail=action_failed("run this search")) from e
        timer.mark("retrieval")
        timer.emit(logger, "search", detail=format_spans(stages), timed_out=f"{deadline:g}s")
        logger.warning("Search stopped at its %gs deadline", deadline)
        return JSONResponse(status_code=503, content=_timed_out_response(deadline))
    except Exception as e:
        _announce_search_end(request.state.user, "timeline" if timeline else "search", started, exc=e)
        logger.error("Search failed: %s", error_text(e), exc_info=True)
        raise HTTPException(status_code=500, detail=action_failed("run this search")) from e
    finally:
        if by_name_task is not None and not by_name_task.done():
            by_name_task.cancel()


@router.get("/health", dependencies=[Depends(deny_service_tokens)])
async def health_check() -> dict[str, str]:
    """Health check endpoint"""
    return {"status": "healthy"}


_EMPTY_RETRIEVAL_STATUSES = {
    Status.EMPTY_RESPONSE.value,
    Status.ACCESSIBLE_RECORDS_NOT_FOUND.value,
    Status.VECTOR_DB_EMPTY.value,
}


# A passage that is one Markdown heading and nothing else, e.g. "# New Hire Guide".
_HEADING_ONLY = re.compile(r"#{1,6}[ \t]+\S[^\n]*")


def _is_heading_only(hit: dict[str, Any]) -> bool:
    """A heading block of its document, or a passage that is one Markdown heading line."""
    text = hit.get("content")
    if not isinstance(text, str) or "\n" in text.strip():
        return False
    if hit.get("block_sub_type") == BlockSubType.HEADING.value:
        return True
    # "# configuration" in a code block is a comment, not a heading.
    if hit.get("block_type") not in (None, BlockType.TEXT.value):
        return False
    return _HEADING_ONLY.fullmatch(text.strip()) is not None


def _chunk_id(hit: dict[str, Any], md: dict[str, Any]) -> str:
    """``<virtual record id>:<block>``, stable across calls for the same indexed block."""
    block = hit.get("block_index")
    if block is None:
        # A record's summary is not one block of the record, so it has no index.
        block = "summary" if hit.get("block_type") == BlockType.RECORD_SUMMARY.value else "record"
    return f"{hit.get('virtual_record_id') or md.get('virtualRecordId')}:{block}"


def _block_key(hit: dict[str, Any]) -> tuple[str, int] | None:
    vid = hit.get("virtual_record_id") or (hit.get("metadata") or {}).get("virtualRecordId")
    block = hit.get("block_index")
    if not vid or not isinstance(block, int) or isinstance(block, bool):
        return None
    return str(vid), block


def _fold_headings(hits: list[dict[str, Any]]) -> list[tuple[dict[str, Any], str, Any]]:
    """``(hit, text, score)`` per passage, in rank order, with heading-only passages folded forward.

    A passage that is only a heading answers nothing and takes a slot. When the
    passage after it in the same record is in the result too, the heading is put
    at the start of that passage instead, which then ranks where the better of
    the two ranked. A heading whose next passage is not in the result is kept.
    """
    by_block: dict[tuple[str, int], dict[str, Any]] = {}
    for hit in hits:
        key = _block_key(hit)
        if key is not None:
            by_block.setdefault(key, hit)
    # Last block first, so a run of headings ends at the passage they head.
    target: dict[tuple[str, int], tuple[str, int]] = {}
    for key in sorted(by_block, key=lambda k: (k[0], -k[1])):
        after = (key[0], key[1] + 1)
        target[key] = target[after] if after in by_block and _is_heading_only(by_block[key]) else key
    texts: dict[tuple[str, int], list[str]] = {}
    for key in sorted(by_block):
        texts.setdefault(target[key], []).append(by_block[key]["content"])

    entries: list[tuple[int, dict[str, Any], str, Any]] = []
    placed: dict[tuple[str, int], int] = {}
    for position, hit in enumerate(hits):
        key = _block_key(hit)
        if key is None or by_block[key] is not hit:
            # Not an indexed block, or a repeat of one: passed on as it is.
            entries.append((position, hit, hit["content"], hit.get("score")))
            continue
        final = target[key]
        if final in placed:
            continue
        placed[final] = len(entries)
        # Hits are in rank order, so the first member seen holds the best rank and score.
        entries.append((position, by_block[final], "\n\n".join(texts[final]), hit.get("score")))
    return [(hit, text, score) for _, hit, text, score in entries]


# How many blocks after a lone heading are read to give it its section's opening text.
_HEADING_FOLLOW_BLOCKS = 3


def _block_text(block: Any) -> str | None:  # noqa: ANN401
    """A text block's text, or a table row's sentence; None for any other block."""
    if not isinstance(block, dict):
        return None
    data = block.get("data")
    if block.get("type") == BlockType.TABLE_ROW.value and isinstance(data, dict):
        data = data.get("row_natural_language_text")
    elif block.get("type") != BlockType.TEXT.value:
        return None
    return data.strip() if isinstance(data, str) and data.strip() else None


def _markdown_heading_level(text: str) -> int | None:
    """The level of a one-line Markdown heading ("## Setup" is 2), else None."""
    stripped = text.strip()
    if _HEADING_ONLY.fullmatch(stripped) is None:
        return None
    return len(stripped) - len(stripped.lstrip("#"))


def _heading_level(block: Any, text: str) -> int | None:  # noqa: ANN401 - a stored block dict
    """A heading block's level: the ``heading_level`` its parser stored, else its Markdown mark."""
    level = block.get("heading_level") if isinstance(block, dict) else None
    if isinstance(level, int) and not isinstance(level, bool):
        return level
    return _markdown_heading_level(text)


def _section_opening(blocks: list[Any], index: int) -> list[str]:
    """The text after the heading at ``index``: the first text block under it or the
    first rows of a table, through any sub-headings. Nothing when no such text follows.

    A following heading is read as a sub-heading only when both headings have a level and it is
    deeper ("## Setup" under "# Guide"). The level is the block's ``heading_level`` when the
    parser stored one, else its Markdown mark. Any other heading may be a peer ("# Employees"
    after "# Contractors") and ends the section: its text belongs to another one.
    """
    texts: list[str] = []
    in_rows = False
    level = _heading_level(blocks[index], _block_text(blocks[index]) or "") if index < len(blocks) else None
    for block in blocks[index + 1 : index + 1 + _HEADING_FOLLOW_BLOCKS]:
        text = _block_text(block)
        is_row = isinstance(block, dict) and block.get("type") == BlockType.TABLE_ROW.value
        if text is None or (in_rows and not is_row):
            break
        is_heading = not is_row and (
            block.get("sub_type") == BlockSubType.HEADING.value or _markdown_heading_level(text) is not None
        )
        if is_heading:
            deeper = _heading_level(block, text)
            if level is None or deeper is None or deeper <= level:
                break
            level = deeper
            texts.append(text)
            continue
        texts.append(text)
        if is_row:
            in_rows = True
        else:
            return texts
    # Rows are content; sub-headings alone are not.
    return texts if in_rows else []


async def _complete_lone_headings(
    results: dict[str, Any], blob_store: Any, logger: "Logger",  # noqa: ANN401
) -> dict[str, Any]:
    """Give a heading that matched alone the opening text of its section.

    ``_fold_headings`` joins a heading to the passage after it when that passage
    is in the result too. When it is not, the heading is all the chunk would hold:
    the passage after it in the stored record is read and added, so the chunk
    answers something. The heading keeps its id and citation. A record that cannot
    be read leaves the heading as it is.
    """
    hits = [h for h in results.get("searchResults") or [] if isinstance(h, dict)]
    present = {key for h in hits if (key := _block_key(h)) is not None}
    lone = [
        h for h in hits
        if (key := _block_key(h)) is not None and (key[0], key[1] + 1) not in present and _is_heading_only(h)
    ]
    ctx = peek()
    org_id = ctx.org_id if ctx is not None else None
    if not lone or not org_id:
        return results

    async def blocks_of(vid: str) -> list[Any]:
        try:
            record = await record_artifact_reader(blob_store).read_record(vid, org_id)
            return list(((record or {}).get("block_containers") or {}).get("blocks") or [])
        except Exception as exc:
            logger.debug("Retrieve: could not read a record to complete a heading (%s)", type(exc).__name__)
            return []

    vids = sorted({key[0] for h in lone if (key := _block_key(h)) is not None})
    blocks_by_vid = dict(zip(vids, await asyncio.gather(*(blocks_of(v) for v in vids)), strict=True))
    completed: dict[int, dict[str, Any]] = {}
    for hit in lone:
        vid, index = _block_key(hit)  # type: ignore[misc]
        opening = _section_opening(blocks_by_vid.get(vid, []), index)
        if opening:
            completed[id(hit)] = {**hit, "content": "\n\n".join([hit["content"].strip(), *opening])}
    if not completed:
        return results
    return {**results, "searchResults": [completed.get(id(h), h) for h in results.get("searchResults") or []]}


def _retrieve_chunks(results: dict[str, Any], max_per_record: int | None) -> list[dict[str, Any]]:
    """The search response as a flat, ranked chunk list with a citation each."""
    records = {r.get("_key"): r for r in results.get("records") or [] if isinstance(r, dict)}
    per_record: dict[str, int] = {}
    chunks: list[dict[str, Any]] = []
    # Ordered by score only, an expanded section's passages share its score in
    # document order; the passage that matched (distanceFromMatch 0) goes first
    # so a per-record cap keeps it over its neighbours.
    hits = sorted(
        (
            h for h in results.get("searchResults") or []
            if (h.get("metadata") or {}).get("recordId") and h.get("content")
        ),
        key=lambda h: (-(h.get("score") or 0.0), h.get("distanceFromMatch") or 0),
    )
    for hit, text, score in _fold_headings(hits):
        md = hit.get("metadata") or {}
        record_id = md.get("recordId")
        if max_per_record is not None and per_record.get(record_id, 0) >= max_per_record:
            continue
        per_record[record_id] = per_record.get(record_id, 0) + 1
        doc = records.get(record_id) or {}
        # Object-store records (S3, Azure Blob/Files, GCS) store a console URL
        # naming bucket and key; search links to the record page instead.
        hidden = bool(md.get("hideWeburl") or doc.get("hideWeburl"))
        record_page = f"/record/{record_id}"
        # Records without pages are indexed with pageNum [None]; older indexes stored
        # a bare page number. The contract is a list of integers, or null.
        pages = md.get("pageNum")
        pages = [p for p in (pages if isinstance(pages, list) else [pages]) if p is not None] or None
        chunks.append({
            # Stable across calls for the same indexed block, so callers can dedupe and cache.
            "id": _chunk_id(hit, md),
            "text": text,
            "score": score,
            "record": {
                "recordId": record_id,
                "name": doc.get("recordName") or md.get("recordName"),
                "connector": doc.get("connectorName") or md.get("connector"),
                "mimeType": md.get("mimeType"),
                "updatedAt": md.get("updatedAt"),
            },
            "citation": {
                # Built by app/utils/text_fragments; never rebuilt here.
                "url": record_page if hidden else md.get("webUrl"),
                "recordUrl": record_page if hidden else (doc.get("webUrl") or md.get("webUrl")),
                "pageNum": pages,
                "blockIndex": hit.get("block_index"),
            },
        })
    return chunks


# Said, in place of "nothing is indexed yet", when the caller's own filters
# leave nothing to search: the filters are what to check.
FILTERS_MATCH_NOTHING_MESSAGE = (
    "No documents you can access match these filters. Check the ids in filters, "
    "or search without them."
)


def _incomplete(results: dict) -> bool:
    """A retrieve answer is partial when a search source did not run or a filter's narrowing read stopped early (it then matched only part of the filter)."""
    return bool(results.get("searchIncomplete") or results.get("narrowingIncomplete"))


def _has_filters(filters: dict[str, Any] | None) -> bool:
    return any(bool(values) for values in (filters or {}).values())


@router.post("/retrieve", dependencies=[Depends(require_scopes(OAuthScopes.SEMANTIC_WRITE))])
@inject
async def retrieve(
    request: Request,
    body: RetrieveQuery,
    retrieval_service: RetrievalService = Depends(get_retrieval_service),
    graph_provider: IGraphDBProvider = Depends(get_graph_provider),
) -> JSONResponse:
    """Permission-filtered chunks with citations. Unlike /search, nothing is
    stored: no search history and no citation documents."""
    started = time.monotonic()
    container = request.app.container
    logger = container.logger()
    time_range = _search_time_range(body)
    user = request.state.user
    fetch_limit = _retrieve_fetch_limit(body.limit, body.maxChunksPerRecord)
    timer = StageTimer()
    # The same bound as /search: a slow call answers within it, with what was
    # found or a 503 that says to retry, instead of holding the caller open.
    deadline = search_deadline_seconds()
    guard = asyncio.timeout(deadline)
    stages: dict[str, list[float]] = {}
    try:
        with collect_spans() as stages, deadline_after(deadline):
            async with guard, call_scope(
                principal_from_request_user(user),
                Workload.SEARCH,
                config_service=container.config_service(),
                container=container,
            ):
                if body.rewriteQuery and await _model_rewrite_allowed(container.config_service()):
                    queries = await _rewritten_queries(request, retrieval_service, body.query, logger)
                else:
                    queries = _queries_for_search(body.query, None, None)
                timer.mark("query_transform")
                rerank = await _rerank_plan(
                    container.config_service(), bound_org_id(), body.query, body.limit, logger,
                )
                if rerank is not None:
                    fetch_limit = max(fetch_limit, rerank.search_limit)
                results = await retrieval_service.search_with_filters(
                    queries=queries,
                    org_id=user.get("orgId"),
                    user_id=user.get("userId"),
                    limit=fetch_limit,
                    filter_groups=within_connection(body.filters, connection_limit(user)),
                    knowledge_search=True,
                    time_range=time_range,
                    **_code_scope_kwargs(body),
                )
                # Before the cut and the per-record cap. After a rerank both follow its order, and the cut does not
                # keep a passage holding the typed words ahead of the reranker's best.
                results, reranked = await _reranked(results, rerank)
                if body.maxChunksPerRecord is None:
                    results = _apply_result_limit(results, body.limit, "" if reranked else body.query)
                # With a cap, nothing is cut here: _retrieve_chunks caps each record
                # over every candidate, then the page is cut to `limit`. Cutting first
                # lets one expanded section fill the window and leaves the page short.
                # The reader's own answer first, as /search does: the limit then narrows it.
                await hide_record_parents_from_reader(
                    graph_provider, ctx.org_id if (ctx := peek()) is not None else None, user.get("userId"), results,
                )
                await hide_record_parents_outside_connection(
                    request, graph_provider, user.get("orgId"), user.get("userId"), results,
                )
                hide_record_source_paths(request, results)
                results = await _complete_lone_headings(
                    results, getattr(retrieval_service, "blob_store", None), logger,
                )
                timer.mark("retrieval")
                timer.emit(
                    logger, "retrieve", detail=format_spans(stages),
                    rewrite="on" if body.rewriteQuery else "off", queries=len(queries),
                )
                status_code = results.get("status_code", 500)
                platform_events.emit(
                    "retrieval.performed",
                    org_id=user.get("orgId"),
                    user_id=user.get("userId"),
                    email_domain=domain_from_email(user.get("email")),
                    status_code=status_code,
                    query_count=len(queries),
                )
                if not results.get("searchResults"):
                    # Nothing matched, nothing accessible, nothing indexed yet: still an
                    # answer. A failure (index or permission check down, bad filter) is not.
                    if status_code == 200 or results.get("status") in _EMPTY_RETRIEVAL_STATUSES:
                        message = results.get("message")
                        if (
                            results.get("status") == Status.ACCESSIBLE_RECORDS_NOT_FOUND.value
                            and _has_filters(body.filters)
                        ):
                            message = _after_storage_notice(results, FILTERS_MATCH_NOTHING_MESSAGE)
                        _announce_search_end(user, "retrieve", started)
                        return JSONResponse(status_code=200, content={
                            "chunks": [],
                            # A source that did not run, or a filter read that was cut short, makes "nothing found" unreliable.
                            "incomplete": _incomplete(results),
                            "message": message,
                        })
                    _announce_search_end(user, "retrieve", started, status_code=status_code)
                    return JSONResponse(
                        status_code=status_code, content={"message": results.get("message")},
                        headers=_failed_search_headers(results),
                    )
                chunks = _retrieve_chunks(results, body.maxChunksPerRecord)[: body.limit]
                _announce_search_end(user, "retrieve", started, count=len(chunks))
                content: dict[str, Any] = {"chunks": chunks, "incomplete": _incomplete(results)}
                if isinstance(notice := results.get("searchIncomplete"), str):
                    # Why the chunks may be incomplete (a source that could not be read), said, not only flagged.
                    content["message"] = (
                        notice if notice == STORAGE_INCOMPLETE_MESSAGE else _after_storage_notice(results, notice)
                    )
                return JSONResponse(status_code=200, content=content)
    except (HTTPException, asyncio.CancelledError) as e:
        _announce_search_end(user, "retrieve", started, exc=e)
        raise
    except TimeoutError as e:
        _announce_search_end(user, "retrieve", started, exc=e)
        if deadline is None or not guard.expired():
            # Not this route's deadline: a step's own timeout that got out.
            logger.error("Retrieve failed: %s", error_text(e), exc_info=True)
            raise HTTPException(status_code=500, detail=action_failed("retrieve passages")) from e
        timer.mark("retrieval")
        timer.emit(logger, "retrieve", detail=format_spans(stages), timed_out=f"{deadline:g}s")
        logger.warning("Retrieve stopped at its %gs deadline", deadline)
        return JSONResponse(status_code=503, content={"message": SEARCH_TIMED_OUT_MESSAGE})
    except Exception as e:
        _announce_search_end(user, "retrieve", started, exc=e)
        logger.error("Retrieve failed: %s", error_text(e), exc_info=True)
        raise HTTPException(status_code=500, detail=action_failed("retrieve passages")) from e
