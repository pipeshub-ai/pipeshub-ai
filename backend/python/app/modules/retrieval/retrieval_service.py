import asyncio
import contextvars
import dataclasses
import functools
import logging
import math
import os
import time
from collections.abc import (
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final, ParamSpec, TypeVar

from langchain_core.documents import Document
from langchain_core.embeddings import Embeddings
from langchain_core.language_models.chat_models import BaseChatModel

from app.config.configuration_service import ConfigurationService
from app.config.constants.ai_models import (
    LOCAL_QUERY_EMBEDDING_DEADLINE_SECONDS,
    QUERY_EMBEDDING_ATTEMPT_TIMEOUT_SECONDS,
    embedder_in_use,
    fallback_embedding_model,
)

# from langchain_cohere import CohereEmbeddings
from app.config.constants.arangodb import (
    CollectionNames,
    RecordTypes,
)
from app.config.constants.service import config_node_constants
from app.core.db.errors import DbTimeout
from app.core.org_context import spawn_in_request
from app.edition import EXTRA_REQUEST_FILTER_KEYS
from app.exceptions.fastapi_responses import Status
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.harness.knowledge.service import KnowledgePublications, PublishedMap
from app.models.blocks import GroupType
from app.models.entities import substitute_user_email
from app.modules.demo_data.access import excluded_demo_connector_ids
from app.modules.pipeline.first_use import classify_on_first_use_later
from app.modules.retrieval import degraded_notice, search_trace
from app.modules.retrieval.entity_filters import (
    TOO_BROAD_MESSAGE,
    EntityFilterResolver,
    EntityFilterUnavailableError,
)
from app.modules.retrieval.exact_match import pin_exact_matches
from app.modules.retrieval.lexical_search import (
    LexicalHit,
    LexicalSearchResult,
    LexicalSearchUnavailableError,
)
from app.modules.retrieval.narrowing_chunks import (
    candidate_virtual_ids,
    join_flags,
    merge_chunk_responses,
)
from app.modules.retrieval.query_embed_rate import (
    apply_query_limits,
    reporting_throttles,
)
from app.modules.retrieval.query_embedding_cache import QueryEmbeddingCache
from app.modules.retrieval.record_cut import (
    RecordCut,
    active_record_cut,
    cap_passages_per_record,
    hit_record_id,
    passages_per_record,
    point_record_id,
)
from app.modules.retrieval.result_merging import (
    CollectionResults,
    ResultMerger,
    merge_collection_results,
    merger_for,
)
from app.modules.retrieval.selection_scope import (
    SELECTION_EMPTY_MESSAGE,
    SELECTION_NOT_READY_MESSAGE,
    SELECTION_TOO_LARGE_MESSAGE,
    SelectionNotReadyError,
    SelectionScope,
    SelectionTooLargeError,
    VectorNarrowing,
    connection_bound_scope,
    connection_sources_of,
    require_membership_ready,
    resolve_request_scopes,
)
from app.modules.retrieval.source_diversity import (
    SourceDiversity,
    active_source_diversity,
    record_source,
)
from app.modules.transformers.blob_storage import BlobStorage
from app.services.graph_db.arango.arango_http_client import (
    ArangoQueryError,
    describe_arango_error,
)
from app.services.graph_db.common.transaction_timeout import (
    accepts_timeout,
    is_neo4j_transaction_timeout,
)
from app.services.graph_db.interface.graph_db_provider import (
    ALLOWED_FILTER_KEYS,
    CONTAINER_SCOPE_FILTER_KEYS,
    SELECTION_APPS_FILTER_KEY,
    SELECTION_FILTER_KEYS,
    STRICT_SCOPE_FILTER_KEY,
    AccessibleContainers,
    IGraphDBProvider,
    _unsupported_container_filters,
    requested_scope_ids,
)
from app.services.llm_gateway.embedding_gateway import EmbeddingGateway
from app.services.llm_gateway.fleet_breaker import install_secret_bound
from app.services.model_identity.call_context import narrow_workload
from app.services.model_identity.workload import Workload
from app.services.permissions import access_status
from app.services.permissions.metrics import SERVING_DEGRADED
from app.services.spend_guard.retry_policy import RetryKind
from app.services.vector_db.code_scope import summary_only_for_code
from app.services.vector_db.collection_registry import CollectionRegistry
from app.services.vector_db.const.const import (
    CONNECTOR_IDS_FIELD,
    RECORD_GROUP_IDS_FIELD,
    ROOT_RECORD_GROUP_IDS_FIELD,
)
from app.services.vector_db.embedder_fingerprint import EmbedderMismatchError
from app.services.vector_db.interface.vector_db import IVectorDBService
from app.services.vector_db.models import (
    FusionMethod,
    HybridSearchRequest,
    SearchFailureKind,
)
from app.services.vector_db.search_retry import (
    VectorSearchUnavailableError,
    query_nearest_points_with_retry,
)
from app.services.vector_db.sparse_embeddings import SparseEmbedder
from app.services.vector_db.strategy import ContextAxis, QueryContext
from app.sources.client.http.exception.exception import VectorDBEmptyError
from app.utils.aimodels import (
    embedding_client_key,
    is_local_cpu_embedding_provider,
    rate_limit_of,
)
from app.utils.chat_helpers import (
    GRAPH_BATCH_CHUNK_SIZE,
    attach_connector_instance_names,
    describe_search_records,
    get_flattened_results,
    get_record,
    group_child_results,
    valid_group_labels,
)
from app.utils.concurrency import GRAPH_FANOUT_CONCURRENCY, gather_with_concurrency
from app.utils.embedding_retry import await_with_retry, is_quota_exhausted
from app.utils.error_class import log_failure
from app.utils.image_utils import get_extension_from_mimetype
from app.utils.llm import (
    LLMUnavailableError,
    ModelNotAllowedError,
    build_embeddings,
    get_llm,
    require_embeddings_placement,
)
from app.utils.query_instruction import instruct_query
from app.utils.request_deadline import (
    await_bounded,
    search_access_deadline_seconds,
    seconds_left,
    track_detached_task,
)
from app.utils.stage_timer import nested_spans, span, spanned
from app.utils.turn_memo import optional_turn_lookups
from app.utils.user_lookup import get_caller_user
from harness_core.knowledge.publications import (
    Publication,
    ScopeInputs,
    effective_scope,
)

# OPTIMIZATION: User data cache with TTL
_user_cache: dict[tuple[str, str], tuple] = {}  # {(user_id, org_id): (user_data, timestamp)}
USER_CACHE_TTL = 300  # 5 minutes
MAX_USER_CACHE_SIZE = 1000  # Max number of users to keep in cache

_P = ParamSpec("_P")
_R = TypeVar("_R")
_T = TypeVar("_T")

# Maximum share of the outer request deadline access checks may claim before
# failing fast so vector search and response formatting keep their budget.
_ACCESS_DEADLINE_SHARE = 0.4
# Share of the initial access budget given to a remembered record-ID lookup so
# a slow/failing remembered scope leaves time for strict container recovery.
_REMEMBERED_SCOPE_BUDGET_SHARE = 0.5
# Minimum seconds still offered to post-vector hit verification even when scope
# resolution used nearly all of the access budget (scaled for tiny budgets).
_POST_VECTOR_CHECK_MIN_SECONDS = 2.0
# Reserve before the request deadline when running post-vector hit checks.
_RESPONSE_RESERVE_SECONDS = 1.0
# Small bounded allowance for optional access-status notices so slow notice
# reads never starve required hit verification or delay the response.
_NOTICE_LOOKUP_TIMEOUT_SECONDS = 2.0
# Minimum buffer left at the end of a narrowing pass for response finalization
# so blocked notice lookups cancel before the pass timeout races the answer.
_NOTICE_FINALIZE_RESERVE_SECONDS = 0.15


@dataclass
class _AccessBudget:
    """Per-search wall-time budget shared by permission resolution and hit verification."""

    total: float | None
    deadline: float | None
    cap_deadline: float | None = None
    timed_out: bool = False
    completed_answer: dict[str, Any] | None = None
    post_vector_remaining: float | None = None

    @classmethod
    def from_request(cls, *, cap_seconds: float | None = None) -> "_AccessBudget":
        configured = search_access_deadline_seconds()
        now = time.monotonic()
        cap_deadline = None if cap_seconds is None else now + max(0.0, cap_seconds)
        if configured is None:
            return cls(total=None, deadline=None, cap_deadline=cap_deadline)
        outer = seconds_left()
        effective_left = (
            outer
            if cap_seconds is None
            else (cap_seconds if outer is None else min(outer, cap_seconds))
        )
        total = (
            configured
            if effective_left is None
            else min(configured, max(0.0, effective_left * _ACCESS_DEADLINE_SHARE))
        )
        return cls(total=total, deadline=now + total, cap_deadline=cap_deadline)

    def remaining_cap(self) -> float | None:
        return None if self.cap_deadline is None else max(0.0, self.cap_deadline - time.monotonic())

    def _bound_by_deadlines(self, left: float, *, with_reserve: bool = False) -> float:
        now = time.monotonic()
        if (req_left := seconds_left()) is not None:
            reserve = min(_RESPONSE_RESERVE_SECONDS, max(0.0, req_left) * 0.25) if with_reserve else 0.0
            left = min(left, max(0.0, req_left - reserve))
        if self.cap_deadline is not None:
            cap_left = self.cap_deadline - now
            reserve = min(_RESPONSE_RESERVE_SECONDS, max(0.0, cap_left) * 0.25) if with_reserve else 0.0
            left = min(left, max(0.0, cap_left - reserve))
        return max(0.0, left)

    def pre_vector_timeout(self) -> float | None:
        if self.deadline is None:
            return None
        return self._bound_by_deadlines(max(0.0, self.deadline - time.monotonic()))

    def post_vector_timeout(self) -> float | None:
        if self.deadline is None or self.total is None:
            return None
        if self.post_vector_remaining is None:
            floor = min(_POST_VECTOR_CHECK_MIN_SECONDS, self.total * 0.25)
            # One shared post-vector permission-check allowance for the search:
            # whatever remains of the primary access deadline, or one bounded floor
            # once that deadline is spent. Time spent awaiting vector retries is not
            # charged here; request and narrowing deadlines remain enforced below.
            self.post_vector_remaining = max(max(0.0, self.deadline - time.monotonic()), floor)
        return self._bound_by_deadlines(max(0.0, self.post_vector_remaining), with_reserve=True)

    def spend_post_vector(self, elapsed: float) -> None:
        if self.post_vector_remaining is not None and elapsed > 0.0:
            self.post_vector_remaining = max(0.0, self.post_vector_remaining - elapsed)

    def fallback_timeout(self) -> tuple[float | None, bool]:
        """Return ``(allowance, bounded)`` for a ``query_failed`` record-id fallback.

        When the local access deadline is enabled, uses ``pre_vector_timeout()``.
        When disabled, derives a finite allowance from remaining request/pass deadlines
        (minus response reserve), or returns ``(None, False)`` if no finite deadline exists.
        """
        if self.deadline is not None:
            return self.pre_vector_timeout(), True
        bounds: list[float] = []
        if (req_left := seconds_left()) is not None:
            reserve = min(_RESPONSE_RESERVE_SECONDS, max(0.0, req_left) * 0.25)
            bounds.append(max(0.0, req_left - reserve))
        if (cap_left := self.remaining_cap()) is not None:
            reserve = min(_RESPONSE_RESERVE_SECONDS, max(0.0, cap_left) * 0.25)
            bounds.append(max(0.0, cap_left - reserve))
        if not bounds:
            return None, False
        return max(0.0, min(bounds)), True


_ACCESS_BUDGET: contextvars.ContextVar[_AccessBudget | None] = contextvars.ContextVar(
    "retrieval_access_budget", default=None,
)
_NOTICE_DEADLINE: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "retrieval_notice_deadline", default=None,
)
_DEFER_UNAVAILABLE_NOTICE: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "retrieval_defer_unavailable_notice", default=False,
)


def _mark_access_budget_timed_out(exc: BaseException | None = None) -> None:
    """Record a pass-local access budget timeout without conflating non-timeout failures."""
    if (budget := _ACCESS_BUDGET.get()) is None:
        return
    if exc is None or _caused_by_timeout(exc):
        budget.timed_out = True


def _caused_by_timeout(exc: BaseException) -> bool:
    """Whether ``exc`` or anything in its ``__cause__`` chain is a wait or statement timeout.

    A store's statement timeout reaches here wrapped more than once (``PermissionVerificationUnavailableError`` from a
    provider error from ``DbTimeout``, Arango ``ArangoQueryError`` timeout, or Neo4j ``TransactionTimedOut*``), so the
    whole chain is read; a chain that loops back on itself stops at the repeat."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if (
            isinstance(current, (TimeoutError, DbTimeout))
            or (isinstance(current, ArangoQueryError) and describe_arango_error(current)[1] == "timeout")
            or is_neo4j_transaction_timeout(current)
        ):
            return True
        seen.add(id(current))
        current = current.__cause__
    return False


@contextmanager
def _access_budget_scope(*, fresh: bool = False, cap_seconds: float | None = None) -> Iterator[_AccessBudget | None]:
    """Bind one ``_AccessBudget`` for the current search if none is already open."""
    if not fresh and (existing := _ACCESS_BUDGET.get()) is not None:
        yield existing
        return
    budget = _AccessBudget.from_request(cap_seconds=cap_seconds)
    token = _ACCESS_BUDGET.set(budget)
    try:
        yield budget
    finally:
        _ACCESS_BUDGET.reset(token)


def _with_access_budget(fn: Callable[_P, Awaitable[_R]]) -> Callable[_P, Awaitable[_R]]:
    """Bind one ``_AccessBudget`` for ``fn`` without changing its qualified log function name."""

    @functools.wraps(fn)
    async def wrapped(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        with _access_budget_scope():
            return await fn(*args, **kwargs)

    return wrapped


@contextmanager
def _access_timeout_as_unavailable(*, charge_post_vector: bool = False) -> Iterator[None]:
    """Map an access-wait ``TimeoutError`` to ``PermissionVerificationUnavailableError``."""
    started = time.monotonic() if charge_post_vector else 0.0
    try:
        yield
    except TimeoutError as exc:
        _mark_access_budget_timed_out()
        raise PermissionVerificationUnavailableError("Permission verification timed out") from exc
    except PermissionVerificationUnavailableError as exc:
        _mark_access_budget_timed_out(exc)
        raise
    finally:
        if charge_post_vector and (budget := _ACCESS_BUDGET.get()) is not None:
            budget.spend_post_vector(time.monotonic() - started)


def _require_post_vector_access(
    asked: Collection[str],
    target: Any,  # noqa: ANN401
    *,
    via: search_trace.Via = "check",
    form: search_trace.Form = "vrid",
    nodes: Iterable[str] = (),
) -> tuple[dict[str, float], dict[str, float]]:
    """Return ``(provider_timeout_kw, watch_timeout_kw)`` or fail closed when exhausted."""
    budget = _ACCESS_BUDGET.get()
    if budget is None:
        return {}, {}
    limit = budget.post_vector_timeout()
    if limit is None:
        return {}, {}
    if limit <= 0.0:
        _mark_access_budget_timed_out()
        if asked:
            search_trace.note_access_check(
                asked, (), unavailable=True, via=via, form=form, nodes=nodes, issued=False,
            )
        raise PermissionVerificationUnavailableError("Permission verification budget exhausted")
    provider_kw = {"timeout": limit} if accepts_timeout(target) else {}
    return provider_kw, {"timeout": limit}


async def _run_access_call(
    call: Callable[[dict[str, float]], Awaitable[_T]],
    target: Any = None,  # noqa: ANN401
    *,
    post_vector: bool = False,
    budget_share: float | None = None,
) -> _T:
    """Await ``call(timeout_kw)`` within the active access budget, failing closed on timeout."""
    budget = _ACCESS_BUDGET.get()
    if budget is None:
        return await call({})
    limit = budget.post_vector_timeout() if post_vector else budget.pre_vector_timeout()
    if limit is None:
        return await call({})
    if limit <= 0.0:
        _mark_access_budget_timed_out()
        raise PermissionVerificationUnavailableError("Permission verification budget exhausted")
    if budget_share is not None:
        limit = min(limit, limit * budget_share)
    timeout_kw = {"timeout": limit} if target is None or accepts_timeout(target) else {}
    with _access_timeout_as_unavailable(charge_post_vector=post_vector):
        return await await_bounded(
            call(timeout_kw),
            limit,
            timeout_message="Permission verification timed out",
            task_pool=_BACKGROUND_ACCESS_TASKS,
        )


def _notice_timeout() -> float:
    """Separate bounded allowance for optional access-status notices, independent of SEARCH_ACCESS_DEADLINE_SECONDS."""
    now = time.monotonic()
    bounds: list[float] = []
    if (notice_deadline := _NOTICE_DEADLINE.get()) is not None:
        bounds.append(max(0.0, notice_deadline - now))
    if (req_left := seconds_left()) is not None:
        reserve = min(_RESPONSE_RESERVE_SECONDS, max(0.0, req_left) * 0.25)
        bounds.append(max(0.0, req_left - reserve))
    budget = _ACCESS_BUDGET.get()
    if budget is not None and (cap_left := budget.remaining_cap()) is not None:
        reserve = min(_RESPONSE_RESERVE_SECONDS, max(_NOTICE_FINALIZE_RESERVE_SECONDS, cap_left * 0.25))
        bounds.append(max(0.0, cap_left - reserve))
    if bounds:
        return max(0.0, min(_NOTICE_LOOKUP_TIMEOUT_SECONDS, *bounds))
    return _NOTICE_LOOKUP_TIMEOUT_SECONDS


_BACKGROUND_ACCESS_TASKS: set[asyncio.Task[Any]] = set()
_BACKGROUND_NOTICE_TASKS: set[asyncio.Task[Any]] = set()


if TYPE_CHECKING:
    from app.modules.retrieval.context.evidence import EvidencePlan


@dataclass(frozen=True)
class _PublicationScope:
    """What a principal's publications add (P2.13); ``caller_own`` is set when the search runs as an agent's
    creator on a caller's behalf, and then bounds the creator's scope."""

    published: PublishedMap
    caller_own: dict[str, str] | None


# Applied when a caller passes no limit at all. Matches `search_with_filters`'s
# own default so the None path and the omitted path retrieve the same amount.
DEFAULT_SEARCH_LIMIT = 20
#: Seconds one search may spend running chunked narrowing (the chunks after the first are skipped past it, and the answer says it may be incomplete).
_NARROWING_REQUEST_SECONDS = 30.0


class _ChunkSink(dict):
    """Receives the edition's chunked narrowing from the first run (``sink["narrowing"] = plan``) and says so, so the caller can put that run under the deadline."""

    def __init__(self, *, deadline: float | None = None) -> None:
        super().__init__()
        self.chunked = asyncio.Event()
        self.deadline = deadline

    def __setitem__(self, key: Any, value: Any) -> None:  # noqa: ANN401
        super().__setitem__(key, value)
        if key == "narrowing" and value is not None:
            self.chunked.set()


#: Most records the one search that fuses the chunks' answers may name (the best of what the chunks found; a chunk's own list is as long).
_NARROWING_FUSE_CANDIDATES = 5_000

_RETRIEVAL_EMBED_MAX_RETRIES = 3
# All a hit is read for (`_point_to_result`, `point_record_id`); the membership
# arrays beside them are only filtered on, and converting them cost CPU per hit.
_SEARCH_PAYLOAD_FIELDS = ["page_content", "metadata"]

# Caps concurrent per-collection queries during search fan-out. One under the
# default SingleCollectionStrategy; a multi-collection strategy must not turn
# one user search into an unbounded burst against the vector DB.
def _fanout_concurrency() -> int:
    """Read at import; a malformed value must not take the service down."""
    raw = os.getenv("SEARCH_FANOUT_CONCURRENCY", "5")
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        return 5


SEARCH_FANOUT_CONCURRENCY = _fanout_concurrency()


# One retry. A shortfall the first over-fetch did not cover is rare by design;
# a user who can see a sliver of a huge record-level group would never converge,
# and an uncapped loop turns a recall problem into a latency one as well.
MAX_SEARCH_ATTEMPTS = 2

# Fraction of `verify` containers assumed to be denied when sizing the first
# fetch. Assuming all of them (1.0) makes the multiplier diverge as the verify
# share approaches 1; half is a defensible prior and the retry covers the tail.
_ASSUMED_DENY_RATE = 0.5

# Ceiling on the first fetch's multiplier and the growth factor for the retry.
# Note the first fetch never reaches it: with a deny rate of 0.5 the multiplier
# is 1/(1 - p/2), which tops out at 2x as the verify share approaches 1. It
# binds only on the retry.
_OVERFETCH_MAX_MULTIPLIER = 3.0

# The vector limit is already amplified downstream — OpenSearch takes
# `max(limit*2, 20)` per leg, Redis `max(k*2, 20)`, Qdrant `limit*2` per prefetch
# leg — and `_fan_out_searches` asks *each* collection for the full limit. This
# bounds one leg; the product is bounded by the retry cap. The record cut's
# deeper fusion (`record_cut.py`) stays under it as well.
_OVERFETCH_ABSOLUTE_CAP = 300
_OVERFETCH_MAX_MULTIPLIER_INT = int(_OVERFETCH_MAX_MULTIPLIER)

# How long a search scope that the container filter could not fill keeps going
# straight to the record-id filter. Matches the accessible-records cache TTL, so
# the enumeration it needs is usually still warm.
NARROW_ACCESS_MEMO_TTL_SECONDS = 300
_NARROW_ACCESS_MEMO_MAX_ENTRIES = 10_000
# Share of container-filtered hits the access check must admit for the
# container search to stand. Below it, the search moves to the record-id filter.
_NARROW_ACCESS_MIN_SURVIVAL = 0.8


def narrow_access_fallback_enabled() -> bool:
    """``SEARCH_NARROW_ACCESS_FALLBACK``: on unless set to a false value.

    Read on every search, so a change needs no restart. Off restores the plain
    container search with its single wider retry.
    """
    raw = os.getenv("SEARCH_NARROW_ACCESS_FALLBACK", "true").strip().lower()
    return raw not in ("0", "false", "no", "off")


class _NarrowAccessMemo:
    """Search scopes whose container filter recently came back mostly unreadable.

    A user who can read a small share of the connectors they can enter gets
    candidates under the container filter that the access check then denies,
    so a page cannot be filled within the over-fetch cap. For such a scope the
    record-id filter is both cheaper and complete. This remembers that, per
    process, for a few minutes.

    It only ever routes a search to the record-id path, which ends in the same
    access check, so a stale or wrong entry costs latency and never access.
    """

    def __init__(self) -> None:
        self._entries: dict[tuple, float] = {}

    @staticmethod
    def key(org_id: str, user_id: str, filters: dict[str, Any] | None) -> tuple:
        scope = requested_scope_ids(filters)
        return (org_id, user_id, frozenset(scope) if scope is not None else None)

    def mark(self, key: tuple, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        if len(self._entries) >= _NARROW_ACCESS_MEMO_MAX_ENTRIES and key not in self._entries:
            # Drop the entry closest to expiry; a forgotten entry only costs one
            # container attempt on that scope's next search.
            del self._entries[min(self._entries, key=self._entries.__getitem__)]
        self._entries[key] = now + NARROW_ACCESS_MEMO_TTL_SECONDS

    def is_narrow(self, key: tuple, now: float | None = None) -> bool:
        expires = self._entries.get(key)
        if expires is None:
            return False
        if (time.monotonic() if now is None else now) >= expires:
            self._entries.pop(key, None)
            return False
        return True

    def forget(self, key: tuple) -> None:
        self._entries.pop(key, None)

    def clear(self) -> None:
        self._entries.clear()


narrow_access_memo = _NarrowAccessMemo()

@dataclass
class _RecordIdSearch:
    """What the record-id search after a container shortfall found.

    ``empty_scope`` when the user's record list was empty, so no vector query
    ran: an empty id list would be dropped by every backend and leave an
    org-wide search.
    """

    results: list[dict[str, Any]] = field(default_factory=list)
    accessible: dict[str, str] = field(default_factory=dict)
    empty_scope: bool = False


# The scope filter of the shadow comparison's search, set only inside that task: a real search never sees one.
_SHADOW_SCOPE_FILTER: contextvars.ContextVar[Any] = contextvars.ContextVar("acl_shadow_scope_filter", default=None)


def _served(plan: "_QueryPlan", scope_connector_ids: Collection[str] | None) -> bool:
    """Whether the real search went through the serving plan's filter: it carried one and, for a request limited to some connectors, the filter
    decides at least one of them (a request that reaches only connectors on the classic check was not filtered, so its comparison stays valid)."""
    flt = plan.scope_filter
    if flt is None:
        return False
    return scope_connector_ids is None or bool(set(scope_connector_ids) & set(flt.current))


@dataclass
class _QueryPlan:
    """Per-search cache so a re-query does not pay for embeddings twice.

    Owned by the caller and filled in by ``_execute_parallel_searches``,
    rather than hoisting the embedding step into its own method: ~40 tests
    replace that method with an ``AsyncMock``, and a hoisted helper would
    become real code running in every one of them, building a real embedding
    client. Passing state through keeps the expensive work inside the mocked
    boundary.
    """

    dense: list | None = None
    sparse: list | None = None
    # The model that produced ``dense``: a settings refresh during the embed may already have replaced the cached one.
    embedding_model: str | None = None
    collections: list[str] | None = None
    access_notices: list[dict[str, str]] = field(default_factory=list)  # codes for the viewer; the client words them
    access_apps: list[dict[str, Any]] = field(default_factory=list)  # the connectors those codes came from, for the empty-result variant
    # Largest single-query batch of the last attempt, before the cross-query
    # dedupe. Exhaustion is a per-query property: the merged total cannot show
    # it, because overlapping queries shrink it for a reason that has nothing
    # to do with the corpus running out.
    max_batch: int | None = None
    # Collections the kept attempt could not search, of how many it asked.
    failed_collections: list[str] = field(default_factory=list)
    collections_searched: int = 0
    # Set by `_search_and_adjudicate` when the container filter could not fill
    # the page because the access check denied too much of it: the caller
    # searches again with the record-id filter.
    narrow_shortfall: bool = False
    # A provider answered some search of this request with less than its full search (``SearchResult.degraded``), and the reasons it gave.
    degraded: bool = False
    degraded_reasons: set[str] = field(default_factory=set)
    # The viewer's deferring scope filter (``ServingPlanner``): set only for the main container search, and cleared by the record-id path,
    # whose own filter is the enumerated ids.
    scope_filter: Any = None
    # Every connector the viewer is gated into is served and exact (``ServingPlanner.plan_exact``): the filter decides every point, so the first fetch is
    # exactly the limit asked. Meaningless without ``scope_filter``.
    served_exact: bool = False
    #: An edition's narrowing of the vector filter could not be built in full, so the search ran without it (the access check still decided every hit).
    narrowing_incomplete: bool = False
    # Under an evidence plan the record-id searches fetch past the page and cut it after the access check, so the
    # page holds that many readable passages however many denied ones ranked above them.
    fill_after_check: bool = False

    def incomplete_notice(self) -> str | None:
        if self.failed_collections:
            return SEARCH_INCOMPLETE_MESSAGE.format(
                failed=len(self.failed_collections), total=self.collections_searched,
            )
        # A store that stopped short can answer with nothing at all: said in words, so no reader takes it for "nothing matched". An answer that is complete
        # though flagged (an exact read of a space whose bit index is off) says nothing.
        reasons = self.degraded_reasons - _COMPLETE_DEGRADED_REASONS
        if reasons & _OUT_OF_TIME_REASONS:
            return SEARCH_DEGRADED_MESSAGE
        return SEARCH_PARTIAL_MESSAGE if reasons else None

# User-facing guidance when the graph/permissions yield no searchable corpus
ACCESSIBLE_RECORDS_NOT_FOUND_MESSAGE = (
    "No documents are available for you to search yet. Upload files in Collections "
    "and/or connect a data source under Connectors so content can be indexed."
)

# When the graph could not say what this user may read. Nothing is shown, and
# the reader is told why, so "no results" is not mistaken for "no documents".
# The Node gateway passes a 503's message through only when it is on its list
# (libs/errors/reader-friendly.ts), so a change here must be made there too.
PERMISSION_CHECK_UNAVAILABLE_MESSAGE = (
    "We couldn't check which documents you have access to just now, so no results "
    "are shown. Please try again in a minute."
)

# The vector store could not answer, after a retry. Written for the reader, and
# read by the agent too: it must not take this for "nothing matched". Like the
# message above, the Node gateway allowlists these.
SEARCH_INDEX_TIMEOUT_MESSAGE = (
    "The search index took too long to respond, so no results are shown. "
    "Please try again in a minute."
)
SEARCH_INDEX_UNREACHABLE_MESSAGE = (
    "We couldn't reach the search index just now, so no results are shown. "
    "Please try again in a minute."
)
EMBEDDER_MISMATCH_MESSAGE = (
    "Search can't run because the knowledge base was indexed with a different embedding model than the one now "
    "configured. An admin can switch back to that model, or reindex."
)
_SEARCH_INDEX_FAILURE_MESSAGES = {
    SearchFailureKind.TIMEOUT: SEARCH_INDEX_TIMEOUT_MESSAGE,
    SearchFailureKind.UNAVAILABLE: SEARCH_INDEX_UNREACHABLE_MESSAGE,
}
# The embedding provider refused the query because its account has no credit left (OpenAI's insufficient_quota, a 429
# that no retry fixes). Allowlisted by the Node gateway like the messages above.
EMBEDDING_OUT_OF_CREDIT_MESSAGE = (
    "Search can't run because the embedding model's provider account is out of credit. "
    "An admin can add credit with the provider, or choose another embedding model in Workspace > AI Models."
)
# The embedding provider kept refusing the query as rate limited (another workload can be using the same limit).
# Allowlisted by the Node gateway like the messages above.
EMBEDDING_RATE_LIMITED_MESSAGE = (
    "Search is busy right now because the embedding model's provider is limiting requests, so no results are shown. "
    "Please try again in a minute."
)
# Some collections answered and some failed (timed out, or any other error):
# the results stand, with this said.
SEARCH_INCOMPLETE_MESSAGE = (
    "{failed} of {total} parts of the search index could not be searched, so this "
    "search may have missed documents."
)
# The search index answered from less than its full search: it ran out of time or was too busy (pgvector's ``timeout``, ``admission``, ``overload``) ...
SEARCH_DEGRADED_MESSAGE = (
    "The search index could not finish this search in time, so this search may have "
    "missed documents."
)
# ... or part of it could not run in full for another reason (the word search failed or hit its row cap, the candidates could not be counted, or a reason
# this service does not know).
SEARCH_PARTIAL_MESSAGE = (
    "Part of this search could not run in full, so this search may have missed documents."
)
SEARCH_NARROWING_CUTOFF_MESSAGE = (
    "This search did not finish before its time limit, so it may have missed documents."
)
_OUT_OF_TIME_REASONS = frozenset({"timeout", "admission", "overload"})
# Flagged but complete: with the bit index off pgvector reads exactly (or the index with a deeper rerank), and misses nothing a full search finds.
_COMPLETE_DEGRADED_REASONS = frozenset({"quantization"})

# Every empty outcome of an entity-filtered search reads the same, whether nothing
# matched or the matches are in records this user cannot read.
ENTITY_FILTER_NO_MATCH_MESSAGE = "No documents match this search and its entity filter."
ENTITY_FILTER_UNAVAILABLE_MESSAGE = (
    "We couldn't apply the entity filter just now. Please try again in a minute."
)


def _record_cut_for(scope_virtual_ids: list[str] | None) -> RecordCut | None:
    """The record cut for a search, or None when it is off or has nothing to spread.

    A search confined to one record (block selection inside a fetched record,
    say) keeps the plain depth: there are no other records to reach, so the
    deeper vector reads would buy nothing.
    """
    record_cut = active_record_cut()
    if record_cut is None or scope_virtual_ids is None:
        return record_cut
    first = scope_virtual_ids[0] if scope_virtual_ids else None
    if all(vid == first for vid in scope_virtual_ids):
        return None
    return record_cut


def _record_id_fetch(limit: int, plan: "_QueryPlan") -> int:
    """What a record-id search asks the vector store for: the page, or past it when the page is cut after the check."""
    return min(limit * _OVERFETCH_MAX_MULTIPLIER_INT, max(limit, _OVERFETCH_ABSOLUTE_CAP)) if plan.fill_after_check else limit


def _vary_sources(
    diversity: SourceDiversity,
    hits: list[dict[str, Any]],
    virtual_to_record_map: dict[str, Any],
    plain_points: set[Any],
) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, int]]:
    """The plain search's hits, first page varied across sources.

    ``hits`` are the plain search's hits (point ids in ``plain_points``) and
    the deeper candidates. Every record of the plain search is kept with the
    hits it had; a candidate record is kept only when it fills a first-page
    place a capped source gave up, and brings its own hits. Returns those hits
    (in their order), the record map narrowed to the records kept, and each
    kept record's place by record id.
    """
    ranked = sorted(
        (hit for hit in hits if isinstance(hit, dict)),
        key=lambda hit: hit.get("score") or 0.0,
        reverse=True,
    )
    in_plain = {
        id(hit) for hit in ranked
        if (hit.get("metadata") or {}).get("point_id") in plain_points
    }
    plain_vids = {
        vid for hit in ranked
        if id(hit) in in_plain and (vid := hit_record_id(hit)) is not None
        and virtual_to_record_map.get(vid)
    }
    # Records best first: a plain record placed by its plain hits only.
    vids: list[str] = []
    known: set[str] = set()
    for hit in ranked:
        vid = hit_record_id(hit)
        if vid is None or vid in known or not virtual_to_record_map.get(vid):
            continue
        if vid in plain_vids and id(hit) not in in_plain:
            continue
        known.add(vid)
        vids.append(vid)
    order = diversity.order(
        vids,
        plain=plain_vids,
        source_of=lambda vid: record_source(virtual_to_record_map[vid]),
    )
    brought_up = set(order) - plain_vids
    plain_hit_vids = {hit_record_id(hit) for hit in ranked if id(hit) in in_plain}
    dropped = {
        hit_record_id(hit) for hit in ranked if id(hit) not in in_plain
    } - plain_hit_vids - brought_up
    kept_hits = [
        hit for hit in hits
        if not isinstance(hit, dict) or id(hit) in in_plain or hit_record_id(hit) in brought_up
    ]
    kept_map = {vid: record for vid, record in virtual_to_record_map.items() if vid not in dropped}
    if order == [vid for vid in vids if vid in plain_vids]:
        # No source over its share: the plain result, as it was.
        return kept_hits, kept_map, {}
    record_rank: dict[str, int] = {}
    for vid in order:
        record_rank.setdefault(virtual_to_record_map[vid].get("_key"), len(record_rank))
    return kept_hits, kept_map, record_rank


def _graph_filters(filter_groups: dict[str, Any] | None) -> dict[str, Any]:
    """``filter_groups`` in the shape ``get_accessible_virtual_record_ids`` expects."""
    filters: dict[str, Any] = {}
    for key, values in (filter_groups or {}).items():
        # Lowercased it would become a metadata term the graph does not understand.
        if key == "entityFilters":
            continue
        # strictScope is a control flag, not a metadata filter
        # key — lowercasing it to "strictscope" would silently
        # break the empty-project-scope short-circuit in
        # get_accessible_virtual_record_ids.
        if key == "strictScope":
            filters[key] = values
            continue
        # A selection or an allow-list is resolved apart, never a metadata term.
        if key in _SELECTION_REQUEST_KEYS:
            continue
        # Convert key to match collection naming
        filters[key.lower()] = values  # e.g., 'departments', 'categories', etc.
    return filters


_ORG_KEYS = frozenset({"orgId", "metadata.orgId"})


def _with_narrowing(must: dict[str, Any], narrowing: VectorNarrowing | None) -> dict[str, Any] | None:
    """``must`` with an edition's narrowing ANDed in as one more condition, so it can only narrow; ``must`` as it is when there is
    none (or an incomplete one that names no condition). ``incomplete`` only flags the answer: a coarser condition still applies.
    None when the narrowing leaves nothing to match: no values, a key that could name the org, or a field ``must`` already
    bounds whose ids it shares none of."""
    if narrowing is None or (narrowing.incomplete and not (narrowing.key and narrowing.values)):
        return must
    if not narrowing.key or narrowing.key in _ORG_KEYS or not narrowing.values:
        return None
    ids = list(dict.fromkeys(narrowing.values))
    if narrowing.key in must:
        current = must[narrowing.key]
        current = current if isinstance(current, (list, tuple)) else [current]
        wanted = set(ids)
        ids = [i for i in current if i in wanted]
        if not ids:
            return None
    return {**must, narrowing.key: ids}


def _narrow_virtual_ids(current: list[str] | None, allowed: list[str]) -> list[str]:
    if not current:
        return allowed
    keep = set(allowed)
    return [vid for vid in dict.fromkeys(current) if vid in keep]


# Filter keys that carry a selection below app level or an allow-list. They
# keep their case and never reach the permission queries as metadata filters.
_SELECTION_REQUEST_KEYS = frozenset(
    (*SELECTION_FILTER_KEYS, *ALLOWED_FILTER_KEYS, SELECTION_APPS_FILTER_KEY, *EXTRA_REQUEST_FILTER_KEYS)
)

class QueryEmbeddingRateLimitedError(Exception):
    """The embedding provider refused the query with a rate limit (429), after any retries."""

    def __init__(self) -> None:
        super().__init__("the embedding provider is rate limiting queries")


@contextmanager
def _naming_rate_limits() -> Iterator[None]:
    """Raise a provider's rate limit inside the block as ``QueryEmbeddingRateLimitedError``, anything else as it is."""
    try:
        yield
    except Exception as exc:
        if EmbeddingGateway.retry_kind(exc) is not RetryKind.THROTTLE:
            raise
        raise QueryEmbeddingRateLimitedError from exc



# The search's spans an evidence plan reports, as the names its log fields take.
_EVIDENCE_STAGES: Final = {"embed": "query_embed_ms", "vector": "first_stage_ms", "access": "permission_check_ms"}


def _evidence_timed(search: Callable[..., Awaitable[dict[str, Any]]]) -> Callable[..., Awaitable[dict[str, Any]]]:
    """For a search with an evidence plan, the time of its query embedding, vector search and permission checks on
    the plan (``EvidencePlan.timings_ms``), which ``evidence.selected`` logs. Any other search runs as before."""

    @functools.wraps(search)
    async def timed(self: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:  # noqa: ANN401
        if not kwargs.get("evidence_for"):
            return await search(self, *args, **kwargs)
        with nested_spans() as spans:
            result = await search(self, *args, **kwargs)
        plan = result.get("evidencePlan") if isinstance(result, dict) else None
        if plan is not None:
            plan.timings_ms.update(
                {field: round(sum(spans.get(name, ()))) for name, field in _EVIDENCE_STAGES.items()}
            )
        return result

    return timed

class RetrievalService:
    # Local models may load or download on first use, so their queries get no deadline.
    # A class default, so an instance built without __init__ (as some tests do) has it too.
    _cached_embedding_is_local = True
    # What the cached client was built under: whether its config carried a limit, and whether the install secret was bound.
    _cached_embedding_limited = False
    _cached_rate_secret_bound = False
    _shadow = None
    _planner = None
    _ai_mode_resolver = None

    def __init__(
        self,
        logger,
        config_service: ConfigurationService,
        collection_registry: CollectionRegistry,
        vector_db_service: IVectorDBService,
        graph_provider: IGraphDBProvider,
        blob_store: BlobStorage,
    ) -> None:
        """
        Initialize the retrieval service with necessary configurations.

        Args:
            collection_registry: Resolves which collection(s) a search fans out to
            vector_db_service: Vector DB service
            config_service: Configuration service
            graph_provider: Graph database provider
        """

        self.logger = logger
        self.config_service = config_service
        self.llm = None
        self.graph_provider = graph_provider
        self.blob_store = blob_store
        self.vector_db_service = vector_db_service
        self.collection_registry = collection_registry
        self.publications = KnowledgePublications(graph_provider, config_service)
        # Compares the scope filter with the post-check on the side (ACL_FILTER_MODE=shadow); None in every other mode.
        self._shadow = self._build_shadow(graph_provider)
        # Reads a container search with the viewer's scope filter (ACL_FILTER_MODE scopes, or shadow for a connector an admin switched); None in legacy.
        self._planner = self._build_planner(graph_provider)

        # Capability negotiation — determines which embedding legs are needed.
        self._capabilities = vector_db_service.get_capabilities()

        # Sparse embeddings — only for providers that store client-side sparse vectors.
        # SparseEmbedder lazy-initialises in a worker thread on first use.
        self._sparse_embedder: SparseEmbedder | None = None
        self._sparse_embedder_lock = asyncio.Lock()

        # Dense embedding model cache: re-read config on every call to detect
        # provider changes, but reuse the built instance when config is stable.
        self._cached_dense_embeddings: Embeddings | None = None
        self._cached_embedding_config_hash: str | None = None
        self._embedding_model_lock = asyncio.Lock()
        self._query_embeddings = QueryEmbeddingCache()

        self.logger.info(
            f"Retrieval service initialised: strategy='{collection_registry.strategy_name}', "
            f"provider='{vector_db_service.get_service_name()}', "
            f"supports_sparse={self._capabilities.supports_sparse_vectors}, "
            f"supports_text_search={self._capabilities.supports_server_side_text_search}"
        )

    def _build_shadow(self, graph_provider: IGraphDBProvider) -> object | None:
        """The shadow comparator in shadow mode, else None. An invalid setting raises ValueError here, at start-up, naming the setting."""
        from app.services.permissions.wiring import build_shadow_comparator

        return build_shadow_comparator(graph_provider)

    def _build_planner(self, graph_provider: IGraphDBProvider) -> object | None:
        from app.services.permissions.wiring import build_serving_planner

        return build_serving_planner(graph_provider)

    def _submit_shadow(
        self, queries, filter, asked: int, org_id: str, user_id: str | None, user_key: str | None,  # noqa: A002, ANN001
        scope_connector_ids: frozenset[str] | None, scopes: Sequence[SelectionScope], plan: "_QueryPlan",
        returned_vids: set[str], accessible: dict[str, str],
    ) -> None:
        """Hand the finished search to the shadow comparator (once per search, from the attempt that was kept), which repeats it with
        the viewer's scope filter in a detached task. It gets a plan of its own (the embeddings are reused, nothing of the real plan is written) and never changes what this call returns."""
        from app.services.permissions.shadow import ShadowIncomplete

        shadow_plan = _QueryPlan(dense=plan.dense, sparse=plan.sparse, collections=plan.collections)

        @search_trace.isolated_call     # the comparator's own searches are not the traced search's
        async def run_scoped(flt: Any) -> list[dict[str, Any]]:  # noqa: ANN401
            token = _SHADOW_SCOPE_FILTER.set(flt)
            try:
                # its partial search is its own: it reaches neither the request's answer nor a search running beside it
                with degraded_notice.isolated():
                    found = await self._execute_parallel_searches(queries, filter, asked, org_id, user_id, plan=shadow_plan)
            finally:
                _SHADOW_SCOPE_FILTER.reset(token)
            if shadow_plan.failed_collections:      # a collection that failed to answer would read as recall loss
                raise ShadowIncomplete
            return found

        async def check(vrids: set[str]) -> set[str]:
            found = await self.graph_provider.check_access(
                user_key or "", org_id, virtual_record_ids=vrids, indexed_only=True, connector_ids=scope_connector_ids, scopes=scopes)
            return set(found.records_by_vrid)

        try:
            self._shadow.submit(org_id, user_key or "", returned_vids, set(accessible), run_scoped, check, served=_served(plan, scope_connector_ids))
        except Exception as exc:  # the shadow must never cost a search
            self.logger.warning("acl shadow comparison not started: %s", type(exc).__name__)

    async def evidence_plan(self, org_id: str, query: str) -> "EvidencePlan | None":
        """How the chat path should rerank and cut this query's results; None (today's behaviour) outside a Private
        mode. Raises what chat raises when the org's mode cannot be read: nothing is sent while it is unknown."""
        from app.ai_mode.probe import CapsBudgetProbe
        from app.modules.reranker.factory import reranker_for_class
        from app.modules.retrieval.evidence_plan import evidence_plan_for

        if self._ai_mode_resolver is None:
            from app.ai_mode.runtime import shared_resolver

            # The process's one resolver: it holds each org's last mode and listens for changes.
            self._ai_mode_resolver = shared_resolver(self.config_service)
        resolved = await self._ai_mode_resolver.resolve_for_chat(org_id)
        return await evidence_plan_for(
            resolved, query, reranker_for=lambda cls: reranker_for_class(cls, self.config_service),
            probe=CapsBudgetProbe(self.config_service),
        )

    @property
    def _result_merger(self) -> ResultMerger:
        """How several collections' results may be combined.

        Derived from the provider's declared score semantics rather than stored
        alongside them: two copies of the same fact drift, and this one decides
        whether a multi-collection search is ranked correctly. Memoised because
        the answer cannot change for a live service — capabilities are read
        once at construction.
        """
        merger = getattr(self, "_merger_cache", None)
        if merger is None:
            merger = merger_for(self._capabilities.score_semantics)
            self._merger_cache = merger
        return merger

    async def _ensure_sparse_embedder(self) -> SparseEmbedder | None:
        """Return the SparseEmbedder if this provider uses client-side sparse vectors."""
        if not self._capabilities.supports_sparse_vectors:
            return None
        if self._sparse_embedder is not None:
            return self._sparse_embedder
        async with self._sparse_embedder_lock:
            if self._sparse_embedder is None:
                embedder = SparseEmbedder()
                await embedder._ensure_initialized()
                self._sparse_embedder = embedder
        return self._sparse_embedder

    async def get_llm_instance(self, use_cache: bool = False) -> BaseChatModel | None:
        """The default LLM (else the first), built inside the org's region pin; ``None`` when none is set up or
        it cannot be built."""
        try:
            self.logger.debug("Getting LLM")
            ai_models = await self.config_service.get_config(
                config_node_constants.AI_MODELS.value,
                use_cache=use_cache
            )
            llm_configs = (ai_models or {}).get("llm") or []
            if not llm_configs:
                # The normal state until an admin configures a model, not an error.
                self.logger.info("No LLM configured")
                return self.llm
            self.llm, _ = await get_llm(self.config_service, llm_configs)
            self.logger.info("LLM created successfully")
            return self.llm
        except Exception as e:
            self.logger.error(f"Error getting LLM: {str(e)}")
            return None

    async def get_embedding_model_instance(self, use_cache: bool = False) -> Embeddings | None:
        """Return the dense embedding model, cached across calls while config is stable.

        The config is re-read every call so a provider/model change in the admin
        UI takes effect immediately; but when the config hash hasn't changed the
        previously-built model instance is reused, avoiding the heavy
        construction cost on every query.
        """
        try:
            ai_models = await self.config_service.get_config(
                config_node_constants.AI_MODELS.value, use_cache=use_cache
            )
            embedding_configs = (ai_models or {}).get("embedding")
            config_hash = embedding_client_key(embedding_configs)

            selected_config = (
                next((c for c in embedding_configs if c.get("isDefault", False)), embedding_configs[0])
                if embedding_configs
                else None
            )
            # Limits are applied in place and never rebuild a client. A failed read (None) leaves the registry alone: only a
            # successful read without a limit clears one.
            limited = (
                apply_query_limits(self.config_service, selected_config)
                if ai_models is not None and selected_config is not None
                else False
            )
            if (
                self._cached_dense_embeddings is not None
                and self._cached_embedding_config_hash == config_hash
                # Rebuilt only when a limit flips the local classification, or when the install secret was bound after
                # the client was built (its bucket key was made without it).
                and self._cached_embedding_limited == limited
                and self._cached_rate_secret_bound == install_secret_bound()
            ):
                # A pin saved after the client was built binds it from the next query on (MG-15).
                await require_embeddings_placement(self.config_service, selected_config)
                return self._cached_dense_embeddings

            async with self._embedding_model_lock:
                if (
                    self._cached_dense_embeddings is not None
                    and self._cached_embedding_config_hash == config_hash
                    and self._cached_embedding_limited == limited
                    and self._cached_rate_secret_bound == install_secret_bound()
                ):
                    return self._cached_dense_embeddings
                secret_bound = install_secret_bound()

                if selected_config is None:
                    self.logger.info("No embedding config found; using default embedding model")
                    dense_embeddings = await build_embeddings(self.config_service, None)
                    is_local = True
                else:
                    provider = selected_config["provider"]
                    self.logger.info(f"Using embedding provider: {provider}")
                    # A client with a limit does not repeat a throttled request inside its SDK: the retry loop
                    # that resends it reports each 429, so the pause reaches indexing.
                    dense_embeddings = await build_embeddings(
                        self.config_service, selected_config, sdk_retries=0 if limited else None
                    )
                    is_local = is_local_cpu_embedding_provider(
                        provider,
                        (selected_config.get("configuration") or {}).get("endpoint"),
                        rate_limit=rate_limit_of(selected_config.get("configuration")),
                    )

                if selected_config is not None and install_secret_bound() != secret_bound:
                    # The secret was bound while the client was being built: the limits above were registered under the key
                    # made without it, and this query would go out uncounted. Register them under the key it resolves now.
                    apply_query_limits(self.config_service, selected_config)

                self._cached_dense_embeddings = dense_embeddings
                self._cached_embedding_config_hash = config_hash
                self._cached_embedding_is_local = is_local
                self._cached_embedding_limited = limited
                self._cached_rate_secret_bound = secret_bound
                return dense_embeddings
        except (ModelNotAllowedError, LLMUnavailableError):
            # Says why nothing was embedded; folded into ``None`` it would read as "no embedding model".
            raise
        except Exception as e:
            self.logger.error(f"Error getting embedding model: {str(e)}")
            return None

    async def get_current_embedding_model_name(self, use_cache: bool = False) -> str | None:
        """Get the current embedding model name from configuration or instance."""
        try:
            # First try to get from AI_MODELS config
            ai_models = await self.config_service.get_config(
                config_node_constants.AI_MODELS.value,
                use_cache=use_cache
            )
            # The default entry, else the first, as get_embedding_model_instance picks it; none saved: the default model.
            return embedder_in_use(ai_models)[1]
        except Exception as e:
            self.logger.error(f"Error getting current embedding model name: {str(e)}")
            return fallback_embedding_model()

    def _query_embedding_model(self, dense: Embeddings | None = None) -> str | None:
        """The model this search's query vectors come from: the given instance, else the one built just before."""
        if dense is None:
            dense = getattr(self, "_cached_dense_embeddings", None)
        if dense is None:
            return None
        # Named as the write path names it: an embedder that names no model matches no collection of a known model.
        return self.get_embedding_model_name(dense) or "unknown"

    def get_embedding_model_name(self, dense_embeddings: Embeddings) -> str | None:
        # Bedrock's embeddings name their model in ``model_id`` only.
        return (
            getattr(dense_embeddings, "model_name", None)
            or getattr(dense_embeddings, "model", None)
            or getattr(dense_embeddings, "model_id", None)
        )

    @staticmethod
    def to_qdrant_sparse(sparse: Any) -> Any:
        """Convert a sparse embedding to Qdrant SparseVector format.

        Kept for backward compatibility with callers that pre-date the generic
        ``to_generic_sparse_vector`` helper.  New code should use
        ``app.services.vector_db.models.to_generic_sparse_vector`` instead.
        """
        try:
            from qdrant_client import models as qdrant_models  # type: ignore
            SparseVector = qdrant_models.SparseVector
        except Exception:
            SparseVector = None  # type: ignore[assignment]

        if SparseVector is not None and isinstance(sparse, SparseVector):
            return sparse
        if hasattr(sparse, "indices") and hasattr(sparse, "values"):
            if SparseVector is not None:
                return SparseVector(indices=list(sparse.indices), values=list(sparse.values))
            return sparse
        if isinstance(sparse, dict) and "indices" in sparse and "values" in sparse:
            if SparseVector is not None:
                return SparseVector(indices=sparse["indices"], values=sparse["values"])
            return sparse
        raise ValueError("Cannot convert sparse embedding to Qdrant SparseVector")

    def _format_results(self, results: list[tuple]) -> list[dict[str, Any]]:
        """Format search results into a consistent structure with flattened metadata."""
        formatted_results = []
        for doc, score in results:
            formatted_result = {
                "score": float(score),
                "citationType": "vectordb|document",
                "metadata": doc.metadata,
                "content": doc.page_content
            }
            formatted_results.append(formatted_result)
        return formatted_results

    @search_trace.traced_call
    @_evidence_timed
    async def search_with_filters(
        self,
        queries: list[str],
        user_id: str,
        org_id: str,
        filter_groups: dict[str, list[str]] | None = None,
        limit: int | None = 20,
        virtual_record_ids_from_tool: list[str] | None = None,
        knowledge_search: bool = False,
        time_range: dict[str, int] | None = None,
        caller_user_id: str | None = None,
        code_vector_scope: str | None = None,
        evidence_for: str | None = None,
    ) -> dict[str, Any]:
        """Perform semantic search on records the given user may access (graph permission checks).

        ``caller_user_id``: whom the search answers when ``user_id`` is not them (a service-account agent
        retrieving as its creator). With knowledge publications on it bounds the creator's scope (D21).

        ``code_vector_scope``: ``"summary"`` leaves a code file's unit, class and residue points out of this
        search, so only its record-summary point can match (every other record is searched as before).
        ``"units"`` or None changes nothing. It only narrows: access is decided as it always was.

        ``evidence_for``: the question the results will be evidence for (the chat path). In a Private mode the
        search then returns the first stage's readable passages and, under ``evidencePlan``, how the context
        builder is to rerank and cut them; elsewhere it changes nothing.

        An edition's narrowing whose ids do not fit one query (``VectorNarrowing.chunks``) makes this run the search once per chunk, inside one deadline
        (``NARROWING_REQUEST_SECONDS``), and merge the answers; each chunk is a full search under the same permission filter."""
        started = time.monotonic()
        deadline = started + _NARROWING_REQUEST_SECONDS
        sink = _ChunkSink(deadline=deadline)
        args = (queries, user_id, org_id, filter_groups, limit, virtual_record_ids_from_tool)
        opts = {"knowledge_search": knowledge_search, "time_range": time_range, "caller_user_id": caller_user_id,
                "code_vector_scope": code_vector_scope,
                # Only when set, so a search without it makes the calls it always made.
                **({"evidence_for": evidence_for} if evidence_for else {})}
        # The first chunk runs inside the same deadline as the others, but only once the narrowing is known to be chunked (the sink says so):
        # a search without chunks keeps its own timing.
        first_run = spawn_in_request(self._search_with_filters_once(*args, **opts, _chunk_sink=sink), name="narrowing-first-chunk")
        chunked = spawn_in_request(sink.chunked.wait(), name="narrowing-chunked")
        timed_out_first = False
        try:
            await asyncio.wait({first_run, chunked}, return_when=asyncio.FIRST_COMPLETED)
            if not first_run.done():
                first_remaining = max(deadline - time.monotonic(), 0.0)
                if first_remaining > 0.0:
                    await asyncio.wait({first_run}, timeout=first_remaining)
                if not first_run.done():
                    timed_out_first = True
        finally:
            chunked.cancel()
            if not first_run.done():
                first_run.cancel()
                if timed_out_first:
                    track_detached_task(first_run)
                else:
                    await asyncio.gather(first_run, return_exceptions=True)
        if timed_out_first or first_run.cancelled():
            completed = sink.get("completed_answer")
            if completed is not None and sink.get("narrowing") is not None:
                first = completed
            else:
                # The first chunk did not finish inside the deadline: the search was cut, not empty, and the answer says so.
                return {**self._create_empty_response(
                    "The search did not finish in time. Please try again.", Status.EMPTY_RESPONSE,
                ), "narrowingIncomplete": True, "narrowingIncompleteReason": "cutoff"}
        else:
            first = first_run.result()
        plan = sink.get("narrowing")
        if plan is None:
            return first

        def _pass_remaining() -> float:
            left = deadline - time.monotonic()
            if (req_left := seconds_left()) is not None:
                # Leave a small reserve before the request deadline so verified hits can be merged and returned.
                reserve = min(_RESPONSE_RESERVE_SECONDS, max(0.0, req_left) * 0.25)
                left = min(left, max(0.0, req_left - reserve))
            return left

        def _has_verified_hits(responses: list[dict[str, Any]]) -> bool:
            return any(
                r.get("status") == Status.SUCCESS.value and bool(r.get("searchResults"))
                for r in responses
            )

        def _finish_narrowing(selected: dict[str, Any], *, cutoff: bool = False) -> dict[str, Any]:
            if selected.get("status") == Status.PERMISSION_CHECK_UNAVAILABLE.value:
                degraded_notice.note_access([{"code": "check_unavailable"}])
                return selected
            if not cutoff:
                return selected
            existing = selected.get("searchIncomplete")
            note = (
                f"{existing} {SEARCH_NARROWING_CUTOFF_MESSAGE}"
                if isinstance(existing, str) and existing and SEARCH_NARROWING_CUTOFF_MESSAGE not in existing
                else (existing if isinstance(existing, str) and existing else SEARCH_NARROWING_CUTOFF_MESSAGE)
            )
            return {
                **selected,
                "narrowingIncomplete": True,
                "narrowingIncompleteReason": "cutoff",
                "searchIncomplete": note,
            }

        async def _run_pass(narrowing_arg: VectorNarrowing, pass_budget: float) -> tuple[dict[str, Any], bool]:
            # Each later chunk/fusion pass gets a fresh access budget bounded by the remaining narrowing and request time.
            # Defer publishing check_unavailable to the shared chat turn until the outer narrowing loop selects the answer.
            defer_token = _DEFER_UNAVAILABLE_NOTICE.set(True)
            try:
                with _access_budget_scope(fresh=True, cap_seconds=pass_budget) as budget:
                    try:
                        answer = await await_bounded(
                            self._search_with_filters_once(*args, **opts, _narrowing=narrowing_arg),
                            pass_budget,
                            timeout_message="Narrowing pass timed out",
                        )
                        return answer, bool(budget is not None and budget.timed_out)
                    except TimeoutError:
                        if budget is not None and budget.completed_answer is not None:
                            return budget.completed_answer, False
                        raise
            finally:
                _DEFER_UNAVAILABLE_NOTICE.reset(defer_token)

        size = DEFAULT_SEARCH_LIMIT if limit is None else limit
        answers = [first]
        cut = False
        rest = plan.alternatives[1:] if plan.alternatives else [dataclasses.replace(plan, values=chunk, chunks=[]) for chunk in plan.chunks[1:]]
        for narrowing in rest:
            remaining = _pass_remaining()
            if remaining <= 0:
                cut = True
                break
            try:
                answer, budget_timed_out = await _run_pass(narrowing, remaining)
            except TimeoutError:
                cut = True                              # one slow chunk is bounded by what is left of the deadline
                break
            if (
                answer.get("status") == Status.PERMISSION_CHECK_UNAVAILABLE.value
                and budget_timed_out
                and _has_verified_hits(answers)
            ):
                cut = True
                break
            answers.append(answer)
        # The first stage's depth, as each run widened its own limit to it: the reranker is to see every readable passage found.
        evidence = next((a["evidencePlan"] for a in answers if a.get("evidencePlan") is not None), None)
        if evidence is not None:
            size = max(size, evidence.search_limit)
        merged = merge_chunk_responses(answers, size, incomplete=cut)
        if cut:
            return _finish_narrowing(merged, cutoff=True)
        candidates = candidate_virtual_ids(answers, _NARROWING_FUSE_CANDIDATES)
        # Only a record-level narrowing can be fused by the records the chunks found; any other key would lose its own condition. Alternatives are fused too:
        # each of their keys is a field every point of a virtual record carries alike (see VectorNarrowing.alternatives), so the points of the records they
        # found all meet the alternative that found them.
        if candidates is None or (plan.key != "virtualRecordId" and not plan.alternatives) or merged.get("status") != Status.SUCCESS.value:
            return _finish_narrowing(merged)
        # The chunks' scores do not compare when the fusion is rank based: the records they found are searched ONCE together, so the dense and the sparse ranks are
        # fused over all of them in one query (the one-query answer).
        remaining = _pass_remaining()
        if remaining <= 0:
            return _finish_narrowing(merged, cutoff=True)
        try:
            final, final_timed_out = await _run_pass(
                dataclasses.replace(plan, key="virtualRecordId", values=candidates, chunks=[], alternatives=[]),
                remaining,
            )
        except TimeoutError:
            return _finish_narrowing(merged, cutoff=True)
        if (
            final.get("status") == Status.PERMISSION_CHECK_UNAVAILABLE.value
            and final_timed_out
            and _has_verified_hits([merged])
        ):
            return _finish_narrowing(merged, cutoff=True)
        if final.get("status") != Status.SUCCESS.value:
            selected = join_flags(merged, final) if final.get("status") in (Status.EMPTY_RESPONSE.value, Status.ACCESSIBLE_RECORDS_NOT_FOUND.value) else final
            return _finish_narrowing(selected)
        return _finish_narrowing(join_flags(final, merged))

    @_with_access_budget
    async def _search_with_filters_once(
        self,
        queries: list[str],
        user_id: str,
        org_id: str,
        filter_groups: dict[str, list[str]] | None = None,
        limit: int | None = 20,
        virtual_record_ids_from_tool: list[str] | None = None,
        *,
        knowledge_search: bool = False,
        time_range: dict[str, int] | None = None,
        caller_user_id: str | None = None,
        code_vector_scope: str | None = None,
        evidence_for: str | None = None,
        _narrowing: VectorNarrowing | None = None,
        _chunk_sink: _ChunkSink | None = None,
    ) -> dict[str, Any]:
        """One search; ``_narrowing`` stands in for the edition's, and ``_chunk_sink`` receives a chunked narrowing (this run takes its first chunk)."""
        try:
            # Get accessible records
            if not self.graph_provider:
                raise ValueError("GraphProvider is required for permission checking")

            # `None` reaches here from the prefetch path, which forwards the
            # request's optional `limit` verbatim (chat_modes/setup.py ->
            # prefetch.py). A default argument cannot cover that -- an explicit
            # None overrides it -- and HybridSearchRequest is a plain dataclass,
            # so the None survived all the way to `req.limit * 2` in
            # qdrant/utils.py and took the whole search down with a TypeError
            # that the except below logged as `search.failed`,
            # returning an empty result set. The turn then answered with no
            # retrieved context and no visible error.
            if limit is None:
                limit = DEFAULT_SEARCH_LIMIT
            evidence_plan = await self.evidence_plan(org_id, evidence_for) if evidence_for else None
            if evidence_plan is not None:
                # The first stage is a count of readable passages: the permission filter below fills it.
                limit = max(limit, evidence_plan.search_limit)

            filter_groups = filter_groups or {}
            # Read, not popped: callers reuse their filter_groups across searches.
            entity_filters = filter_groups.get("entityFilters")

            # Extract KB IDs for response metadata
            kb_ids = filter_groups.get('kb', None) if filter_groups else None

            filters = _graph_filters(filter_groups)
            scope_request: dict[str, Any] = {
                key: values for key, values in (filter_groups or {}).items() if key in _SELECTION_REQUEST_KEYS
            }

            # A selection below app level. The permission queries below keep
            # seeing app ids only: the apps the selection touches.
            selection: SelectionScope | None = None
            scopes: list[SelectionScope] = []
            if scope_request:
                resolved = await self._resolve_selection(user_id, org_id, filters, scope_request)
                if isinstance(resolved, dict):
                    return resolved
                selection, scopes = resolved
                if selection is not None:
                    filters = {k: v for k, v in filters.items() if k not in CONTAINER_SCOPE_FILTER_KEYS}
                    filters["apps"] = sorted(selection.connector_ids)

            published_via: dict[str, Publication] = {}
            fallback_on = narrow_access_fallback_enabled()
            memo_key = narrow_access_memo.key(org_id, user_id, filters)
            remembered = fallback_on and narrow_access_memo.is_narrow(memo_key)
            try:
                publication_scope = await self._publication_scope(
                    user_id, org_id, caller_user_id, filters, time_range
                )
                if publication_scope is not None:
                    # The exact record-id path: the publication union (or the caller's bound) is built up
                    # front, so the narrow-access memo, which only picks a route for own access, has no say.
                    remembered = False
                    containers = None
                    accessible_virtual_id_to_record_id, user, published_via = (
                        await self._resolve_published_scope(
                            user_id, org_id, filters, time_range, publication_scope
                        )
                    )
                else:
                    try:
                        containers, accessible_virtual_id_to_record_id, user = (
                            await self._resolve_search_scope(
                                user_id, org_id, filters, time_range, prefer_record_ids=remembered,
                            )
                        )
                    except PermissionVerificationUnavailableError as exc:
                        if not remembered:
                            raise
                        # The remembered record-id route could not read the record
                        # list; the container route checks hits without it. Forget
                        # the scope and try that once.
                        narrow_access_memo.forget(memo_key)
                        remembered = False
                        if (budget := _ACCESS_BUDGET.get()) is not None:
                            budget.timed_out = False
                        log_failure(self.logger, "search.remembered_scope_unreadable", exc, include_error_text=False)
                        containers, accessible_virtual_id_to_record_id, user = (
                            await self._resolve_search_scope(user_id, org_id, filters, time_range)
                        )
                    if remembered and containers is None and not accessible_virtual_id_to_record_id:
                        # The remembered route found an empty record list. Access
                        # changes, and the list can lag a grant: forget the scope and
                        # let the containers decide, rather than answering "nothing"
                        # from the memo for minutes. A demo-app exclusion still takes
                        # the record-id path there, as it does without the memo.
                        narrow_access_memo.forget(memo_key)
                        self.logger.info(
                            "empty record list for remembered scope (user=%s org=%s); "
                            "trying the container search", user_id, org_id,
                        )
                        containers, accessible_virtual_id_to_record_id, user = (
                            await self._resolve_search_scope(user_id, org_id, filters, time_range)
                        )
            except PermissionVerificationUnavailableError as exc:
                _mark_access_budget_timed_out(exc)
                log_failure(self.logger, "search.access_unreadable", exc, include_error_text=False)
                return self._create_empty_response(
                    PERMISSION_CHECK_UNAVAILABLE_MESSAGE, Status.PERMISSION_CHECK_UNAVAILABLE
                )
            use_containers = containers is not None
            search_trace.note_path("container" if use_containers else "record_id", memo=remembered)
            # Optional access notices are resolved lazily so they neither consume
            # the permission-check budget nor run before required hit verification.
            notice_apps_cache: list[dict[str, Any]] | None = None

            async def _get_notice_apps() -> list[dict[str, Any]]:
                nonlocal notice_apps_cache
                if notice_apps_cache is None:
                    budget = _notice_timeout()
                    if budget is not None and budget <= 0.0:
                        notice_apps_cache = []
                        return notice_apps_cache
                    token = _NOTICE_DEADLINE.set(None if budget is None else time.monotonic() + budget)
                    try:
                        notice_apps_cache = await self._notice_apps(
                            await self._notice_app_ids(containers, user, org_id, filters), user_id, org_id
                        )
                    finally:
                        _NOTICE_DEADLINE.reset(token)
                return notice_apps_cache

            async def _with_optional_notices(
                response: dict[str, Any],
                *,
                target_plan: _QueryPlan | None = None,
                is_empty: bool = False,
            ) -> dict[str, Any]:
                if (active_budget := _ACCESS_BUDGET.get()) is not None:
                    active_budget.completed_answer = response
                if _chunk_sink is not None and _chunk_sink.get("narrowing") is not None:
                    _chunk_sink["completed_answer"] = response
                notice_apps = await _get_notice_apps()
                notices = access_status.notices(notice_apps, empty=is_empty)
                if target_plan is not None:
                    target_plan.access_apps = notice_apps
                    target_plan.access_notices = notices
                if notices:
                    degraded_notice.note_access(notices)
                    response["accessNotices"] = notices
                return response

            async def nothing_found(message: str, status: Status = Status.ACCESSIBLE_RECORDS_NOT_FOUND) -> dict[str, Any]:
                response = self._create_empty_response(message, status)
                return await _with_optional_notices(response, is_empty=True)

            # Under container scoping the accessible map is not built up front —
            # it is the *output* of adjudicating what the search returned. So
            # "reaches nothing" is a property of the containers instead.
            #
            # warning, not error, on both legs: #3254 downgraded this for the
            # record-id path because a user who reaches nothing is not a system
            # fault. The container leg states the same condition, so it matches.
            if use_containers:
                if containers.is_empty:
                    response = await nothing_found(ACCESSIBLE_RECORDS_NOT_FOUND_MESSAGE)
                    self.logger.warning(f"No accessible containers for user {user_id} and org {org_id}")
                    return response
            elif not accessible_virtual_id_to_record_id:
                response = await nothing_found(ACCESSIBLE_RECORDS_NOT_FOUND_MESSAGE)
                self.logger.warning(f"No accessible documents found for user {user_id} and org {org_id}")
                return response

            # The entity filter runs inside the permission scope: what it matches in
            # records this user cannot read must change neither the answer nor "too broad".
            entity_filtered = False
            if entity_filters is not None:
                entity_vids, early = await self._entity_filter_virtual_ids(
                    org_id, user_id, entity_filters, filters, time_range,
                    None if use_containers else accessible_virtual_id_to_record_id,
                )
                if early is not None:
                    return early
                if entity_vids is not None:
                    entity_filtered = True
                    virtual_record_ids_from_tool = _narrow_virtual_ids(virtual_record_ids_from_tool, entity_vids)
                    if not virtual_record_ids_from_tool:
                        return await nothing_found(ENTITY_FILTER_NO_MATCH_MESSAGE, Status.EMPTY_RESPONSE)

            plan = _QueryPlan()
            plan.fill_after_check = evidence_plan is not None

            async def empty(message: str, status: Status) -> dict[str, Any]:
                if entity_filtered and status in (Status.EMPTY_RESPONSE, Status.ACCESSIBLE_RECORDS_NOT_FOUND):
                    message, status = ENTITY_FILTER_NO_MATCH_MESSAGE, Status.EMPTY_RESPONSE
                response = self._create_empty_response(message, status)
                incomplete = plan.incomplete_notice()
                if incomplete:
                    # Nothing matched where the search ran; that is not the same
                    # as nothing matching.
                    response["message"] = f"{incomplete} {message}"
                    response["searchIncomplete"] = incomplete
                if plan.degraded:
                    response["searchDegraded"] = True
                if plan.narrowing_incomplete:
                    response["narrowingIncomplete"] = True
                    response["narrowingIncompleteReason"] = "coarser"
                # Nothing found: a syncing connector is now worth saying, whatever its history.
                return await _with_optional_notices(response, target_plan=plan, is_empty=True)

            # Graph key for KH permission_role checks (Location trails).
            user_key = (user.get("_key") or user.get("id")) if user else None
            if not user_key:
                # The scope above was read for this user: no key means the lookup did not answer.
                self.logger.warning(
                    "No graph user key for user %s in org %s; hits cannot be checked", user_id, org_id
                )
                return self._create_empty_response(
                    PERMISSION_CHECK_UNAVAILABLE_MESSAGE, Status.PERMISSION_CHECK_UNAVAILABLE
                )

            narrowing: VectorNarrowing | None = None
            whole_incomplete = False
            if scope_request:
                from app import edition_services

                if _narrowing is not None:
                    narrowing = _narrowing
                else:
                    narrowing = await edition_services.extra_vector_narrowing(self.graph_provider, org_id, user_key, scope_request)
                    if narrowing is not None and (narrowing.chunks or narrowing.alternatives):
                        if _chunk_sink is not None:
                            _chunk_sink["narrowing"] = narrowing
                            # Once chunking is known, cap this pass's optional notices against the narrowing deadline.
                            if (
                                _chunk_sink.deadline is not None
                                and (active_budget := _ACCESS_BUDGET.get()) is not None
                            ):
                                active_budget.cap_deadline = (
                                    _chunk_sink.deadline
                                    if active_budget.cap_deadline is None
                                    else min(active_budget.cap_deadline, _chunk_sink.deadline)
                                )
                        # The whole narrowing's flag marks the first answer (every answer's flag reaches the merged one); it is not folded into the first
                        # alternative, whose own condition must stay as it is: an incomplete condition that names nothing is not applied at all.
                        whole_incomplete = narrowing.incomplete
                        narrowing = narrowing.alternatives[0] if narrowing.alternatives else dataclasses.replace(narrowing, values=narrowing.chunks[0], chunks=[])
                plan.narrowing_incomplete = bool(narrowing is not None and (narrowing.incomplete or whole_incomplete))
                if narrowing is not None and not narrowing.incomplete and not narrowing.values:
                    # What the edition narrows to names nothing: no vector query, and the answer of a search that matched nothing.
                    return await empty(
                        "No relevant documents found for your search query. Try using different keywords or broader search terms.",
                        Status.EMPTY_RESPONSE,
                    )
            permission_filter = await self._permission_filter(
                org_id, containers, accessible_virtual_id_to_record_id, virtual_record_ids_from_tool, selection, narrowing,
                code_vector_scope=code_vector_scope,
            )
            if permission_filter is None:
                return await empty(ACCESSIBLE_RECORDS_NOT_FOUND_MESSAGE, Status.ACCESSIBLE_RECORDS_NOT_FOUND)
            filter, scope_virtual_ids = permission_filter
            if use_containers and self._planner is not None and self.vector_db_service.supports_scope_filter:
                plan.scope_filter, plan.served_exact = await self._planner.plan_exact(org_id, user_key)

            record_cut = _record_cut_for(scope_virtual_ids)
            # The search API's first page, varied across sources: the plain
            # search runs as always, and a deeper read supplies candidates for
            # the places a capped source gives up (SEARCH_SOURCE_DIVERSITY).
            # Not under a publication scope: the deeper read checks own access only, and would neither
            # admit what a publication discloses nor hold a delegated search to its caller's access.
            diversity = (
                active_source_diversity(
                    scope_ids=requested_scope_ids(filters),
                    scope_virtual_ids=scope_virtual_ids,
                )
                if knowledge_search and publication_scope is None
                else None
            )
            enumerated_map: dict[str, str] | None = None
            # The narrow-access fallback replaced the container page.
            replaced_by_record_ids = False
            if use_containers:
                (
                    search_results,
                    accessible_virtual_id_to_record_id,
                    verification_degraded,
                ) = await self._search_and_adjudicate(
                    queries, filter, limit, org_id, user_id, containers,
                    allow_requery=not virtual_record_ids_from_tool,
                    scope_connector_ids=containers.scope_connector_ids,
                    record_cut=record_cut,
                    plan=plan,
                    user_key=user_key,
                    scopes=scopes,
                )
                if verification_degraded:
                    # The graph could not answer. Telling this user to upload
                    # documents would be wrong and unactionable.
                    return self._create_empty_response(
                        PERMISSION_CHECK_UNAVAILABLE_MESSAGE,
                        Status.PERMISSION_CHECK_UNAVAILABLE,
                    )
                if plan.narrow_shortfall:
                    # This user reads too small a share of these containers for
                    # their filter to serve the page. Search again under the
                    # record-id filter, hits checked the same way; and send this
                    # scope's next searches straight there for a while. If that
                    # cannot run, the page the access check already admitted
                    # stands.
                    adjudicated = (search_results, accessible_virtual_id_to_record_id)
                    kept_failed, kept_searched = plan.failed_collections, plan.collections_searched
                    # the replacement's partial search is its own: the page that is served, kept or replaced, says only what its own search said
                    kept_partial = (plan.degraded, set(plan.degraded_reasons))
                    plan.degraded, plan.degraded_reasons = False, set()
                    try:
                        replacement = await self._search_by_record_ids(
                            queries, limit, org_id, user_id, user_key, filters, time_range,
                            virtual_record_ids_from_tool, selection, scopes, plan, code_vector_scope,
                        )
                    except Exception as exc:
                        if not search_results:
                            # Nothing was admitted to keep: report the failure as
                            # the record-id path would, never as "no match".
                            if isinstance(exc, PermissionVerificationUnavailableError):
                                _mark_access_budget_timed_out(exc)
                                log_failure(self.logger, "search.access_unreadable", exc, include_error_text=False)
                                return self._create_empty_response(
                                    PERMISSION_CHECK_UNAVAILABLE_MESSAGE,
                                    Status.PERMISSION_CHECK_UNAVAILABLE,
                                )
                            raise
                        log_failure(self.logger, "search.record_id_retry_failed", exc, include_error_text=False)
                        replacement = None
                        plan.failed_collections, plan.collections_searched = kept_failed, kept_searched
                        plan.degraded, plan.degraded_reasons = kept_partial
                        if isinstance(exc, PermissionVerificationUnavailableError) or _caused_by_timeout(exc):
                            plan.degraded = True
                            plan.degraded_reasons.add("permission_check_incomplete")
                    if replacement is None:
                        search_results, accessible_virtual_id_to_record_id = adjudicated
                    elif replacement.empty_scope:
                        # The record list is empty. No vector query: an empty id
                        # list is dropped by every backend, which would leave an
                        # org-wide search. What the access check admitted stands.
                        plan.degraded, plan.degraded_reasons = kept_partial
                        if not search_results:
                            return await empty(ACCESSIBLE_RECORDS_NOT_FOUND_MESSAGE, Status.ACCESSIBLE_RECORDS_NOT_FOUND)
                    elif not replacement.results:
                        # The record list over-admits (RESTRICTED pages, a revoked
                        # grant still cached), so its search can be denied
                        # wholesale. A servable answer is never replaced by
                        # nothing, and the scope is not remembered for a route
                        # that served nothing.
                        self.logger.info(
                            "record-id search admitted no hits, the container search %d "
                            "(user=%s org=%s); keeping the container results",
                            len(search_results), user_id, org_id,
                        )
                        search_results, accessible_virtual_id_to_record_id = adjudicated
                        plan.failed_collections, plan.collections_searched = kept_failed, kept_searched
                        plan.degraded, plan.degraded_reasons = kept_partial
                    else:
                        search_results = replacement.results
                        accessible_virtual_id_to_record_id = replacement.accessible
                        replaced_by_record_ids = True
                        search_trace.note_path("container_record_id")
                        narrow_access_memo.mark(memo_key)
                        self.logger.info(
                            "container search denied too much (user=%s org=%s); "
                            "using the record-id filter for this scope for %ds",
                            user_id, org_id, NARROW_ACCESS_MEMO_TTL_SECONDS,
                        )
            if not use_containers:
                search_results = await self._execute_parallel_searches(
                    queries, filter, _record_id_fetch(limit, plan), org_id, user_id, plan=plan, record_cut=record_cut
                )
                try:
                    enumerated = enumerated_map = accessible_virtual_id_to_record_id
                    # Own access is decided hit by hit by the one access check, within every scope; what a
                    # publication discloses is not the reader's own and is admitted apart (SYNC4 S9).
                    accessible_virtual_id_to_record_id = await self._keep_permitted_hits(
                        search_results,
                        {vrid: rid for vrid, rid in enumerated.items() if vrid not in published_via},
                        user_key, org_id,
                        scope_connector_ids=requested_scope_ids(filters),
                        scopes=scopes,
                    )
                    if publication_scope is not None and publication_scope.caller_own is not None:
                        accessible_virtual_id_to_record_id = await self._within_caller_access(
                            accessible_virtual_id_to_record_id, caller_user_id, org_id,
                        )
                    published_via = await self._published_hits(
                        search_results, enumerated, published_via, scopes, org_id,
                    )
                    accessible_virtual_id_to_record_id.update(
                        {vrid: enumerated[vrid] for vrid in published_via}
                    )
                    denied = enumerated.keys() - accessible_virtual_id_to_record_id.keys()
                    # A denied hit is gone, so all of them denied reads as no match.
                    search_results = [
                        result for result in search_results
                        if not isinstance(result, dict)
                        or (result.get("metadata") or {}).get("virtualRecordId") not in denied
                    ]
                    if plan.fill_after_check:
                        search_results = search_results[:limit]
                except Exception as exc:
                    _mark_access_budget_timed_out(exc)
                    log_failure(self.logger, "search.hit_check_failed", exc, include_error_text=False)
                    return self._create_empty_response(
                        "Could not verify document permissions right now. "
                        "Please retry shortly.",
                        Status.PERMISSION_CHECK_UNAVAILABLE,
                    )

            if not search_results:
                self.logger.debug("No search results found")
                return await empty("No relevant documents found for your search query. Try using different keywords or broader search terms.", Status.EMPTY_RESPONSE)

            plain_points: set[Any] = set()
            if diversity is not None:
                plain_points = {
                    (hit.get("metadata") or {}).get("point_id")
                    for hit in search_results if isinstance(hit, dict)
                }
            candidates: list[dict[str, Any]] = []
            candidate_map: dict[str, str] = {}
            if diversity is not None and diversity.fetch_limit(limit) > limit:
                # Read deeper only when the caller asked for less than the pool;
                # otherwise the plain result is the pool.

                async def read_by_record_ids(depth: int, candidate_plan: _QueryPlan) -> "_RecordIdSearch":
                    return await self._search_by_record_ids(
                        queries, depth, org_id, user_id, user_key, filters, time_range,
                        virtual_record_ids_from_tool, selection, scopes, candidate_plan, code_vector_scope,
                    )

                candidates, candidate_map = await self._diversity_candidates(
                    queries, filter, diversity.fetch_limit(limit), org_id, user_id, plan,
                    containers=containers if use_containers else None,
                    enumerated=enumerated_map,
                    by_record_ids=read_by_record_ids,
                    record_ids_first=replaced_by_record_ids,
                    record_cut=record_cut,
                    allow_requery=not virtual_record_ids_from_tool,
                    user_key=user_key,
                    scope_connector_ids=requested_scope_ids(filters),
                    scopes=scopes,
                )
            if candidates:
                search_results = [
                    *search_results,
                    *(
                        hit for hit in candidates
                        if (hit.get("metadata") or {}).get("point_id") not in plain_points
                        and hit_record_id(hit) in candidate_map
                    ),
                ]
                for vid, record_id in candidate_map.items():
                    accessible_virtual_id_to_record_id.setdefault(vid, record_id)

            self.logger.debug(f"Search results count: {len(search_results) if search_results else 0}")

            self.logger.debug("Extracting virtualRecordIds from search results")
            returned_virtual_record_ids = list({
                result["metadata"]["virtualRecordId"]
                for result in search_results
                if result
                and isinstance(result, dict)
                and result.get("metadata")
                and result["metadata"].get("virtualRecordId") is not None
            })

            self.logger.debug(f"Vector DB returned {len(returned_virtual_record_ids)} unique virtualRecordIds")

            if not returned_virtual_record_ids:
                return await empty(ACCESSIBLE_RECORDS_NOT_FOUND_MESSAGE, Status.ACCESSIBLE_RECORDS_NOT_FOUND)

            # Resolve only the permission-verified recordIds for the returned virtual IDs.
            # This prevents cross-connector leakage: if multiple connectors share the same
            # virtualRecordId, we only fetch the specific record the user has access to.
            record_ids_to_fetch = list({
                accessible_virtual_id_to_record_id[vid]
                for vid in returned_virtual_record_ids
                if vid in accessible_virtual_id_to_record_id
            })

            self.logger.debug(f"Fetching {len(record_ids_to_fetch)} records by permission-verified record IDs")
            with span("records"):
                fetched_records = await self.graph_provider.get_records_by_record_ids(
                    record_ids_to_fetch, org_id
                )

            if not fetched_records:
                self.logger.error("Failed to fetch records by record IDs")
                return await empty(ACCESSIBLE_RECORDS_NOT_FOUND_MESSAGE, Status.ACCESSIBLE_RECORDS_NOT_FOUND)

            # Resolve the viewer's email here, before the maps below start sharing
            # these dicts: `virtual_to_record_map` reaches the citation builders via
            # `get_record`, which copies `webUrl` verbatim onto the blob record.
            user_email = user.get("email") if user else None
            for r in fetched_records:
                if r and r.get("webUrl"):
                    r["webUrl"] = substitute_user_email(
                        r["webUrl"], user_email, r.get("connectorName")
                    )

            with span("records"):
                await attach_connector_instance_names(
                    self.graph_provider, fetched_records, connection_sources_of(filter_groups)
                )

            record_id_to_record_map = {}
            for r in fetched_records:
                if r:
                    record_id_to_record_map[r["_key"]] = r

            virtual_to_record_map = {}
            try:
                self.logger.debug("Creating virtual_to_record_mapping from fetched records")
                virtual_to_record_map = self._create_virtual_to_record_mapping(
                    fetched_records, returned_virtual_record_ids
                )
            except Exception as e:
                self.logger.error("Error in _create_virtual_to_record_mapping: %s", e, exc_info=True)
                raise

            record_rank: dict[str, int] | None = None
            if plain_points:
                search_results, virtual_to_record_map, record_rank = _vary_sources(
                    diversity, search_results, virtual_to_record_map, plain_points,
                )
            for vid, publication in published_via.items():
                entry = virtual_to_record_map.get(vid)
                if entry:
                    # Copied, not mutated: the fetched record may be shared by other vids.
                    virtual_to_record_map[vid] = {
                        **entry, "publicationId": publication.id, "publicationMode": publication.mode,
                    }

            unique_record_ids = {r.get("_key") for r in virtual_to_record_map.values() if r}

            if not unique_record_ids:
                return await empty(ACCESSIBLE_RECORDS_NOT_FOUND_MESSAGE, Status.ACCESSIBLE_RECORDS_NOT_FOUND)
            self.logger.info(f"Unique record IDs count: {len(unique_record_ids)}")

            file_record_ids_to_fetch = []
            mail_record_ids_to_fetch = []
            result_to_record_map = {}  # Map result index to record_id for later URL assignment
            virtual_record_id_to_record = {}
            new_type_results = []
            final_search_results = []
            for idx, result in enumerate(search_results):
                if not result or not isinstance(result, dict):
                    continue
                # Normalisation gives every hit metadata, and a payload without it cannot pass
                # the metadata.orgId filter; a hit lacking it has no record and falls to the else.
                virtual_id = (result.get("metadata") or {}).get("virtualRecordId")
                if virtual_id is not None and virtual_id in virtual_to_record_map:
                    record_id = virtual_to_record_map[virtual_id].get("_key")
                    record = record_id_to_record_map.get(record_id)

                    result["metadata"]["recordId"] = record_id
                    publication = published_via.get(virtual_id)
                    if publication is not None:
                        # The label and every raw read key off these (P2.13).
                        result["metadata"]["publicationId"] = publication.id
                        result["metadata"]["publicationMode"] = publication.mode
                    if record:
                        result["metadata"]["origin"] = record.get("origin")
                        result["metadata"]["connector"] = record.get("connectorName", None)
                        result["metadata"]["connectorId"] = record.get("connectorId", None)
                        result["metadata"]["connectorInstanceName"] = record.get("connectorInstanceName")
                        result["metadata"]["kbId"] = record.get("kbId", None)
                        weburl = record.get("webUrl")
                        result["metadata"]["webUrl"] = weburl
                        result["metadata"]["recordName"] = record.get("recordName")
                        result["metadata"]["previewRenderable"] = record.get("previewRenderable", True)
                        result["metadata"]["hideWeburl"] = record.get("hideWeburl", False)

                        mime_type = record.get("mimeType")
                        if not mime_type:
                            if record.get("recordType", "") == RecordTypes.FILE.value:
                                file_record_ids_to_fetch.append(record_id)
                                result_to_record_map[idx] = (record_id, "file")
                            elif record.get("recordType", "") == RecordTypes.MAIL.value:
                                mail_record_ids_to_fetch.append(record_id)
                                result_to_record_map[idx] = (record_id, "mail")
                            continue
                        else:
                            result["metadata"]["mimeType"] = record.get("mimeType")
                            ext = get_extension_from_mimetype(record.get("mimeType"))
                            if ext:
                                result["metadata"]["extension"] = ext

                        # Only files and mails can find a link elsewhere; any other record
                        # without one (a SQL table when FRONTEND_PUBLIC_URL is unset) is
                        # still a hit, and dropping it here hid it from search and chat.
                        if not weburl:
                            if record.get("recordType", "") == RecordTypes.FILE.value:
                                file_record_ids_to_fetch.append(record_id)
                                result_to_record_map[idx] = (record_id, "file")
                                continue
                            if record.get("recordType", "") == RecordTypes.MAIL.value:
                                mail_record_ids_to_fetch.append(record_id)
                                result_to_record_map[idx] = (record_id, "mail")
                                continue

                        if knowledge_search:
                            meta = result.get("metadata")
                            is_block_group = meta.get("isBlockGroup")
                            if is_block_group is not None:
                                # Fetch the record once, but flatten every hit on it:
                                # a later hit left raw was neither expanded nor known
                                # as a match, and could repeat a passage already shown.
                                if virtual_id not in virtual_record_id_to_record:
                                    with span("content"):
                                        await get_record(virtual_id, virtual_record_id_to_record, self.blob_store, org_id, virtual_to_record_map)
                                if virtual_record_id_to_record[virtual_id] is None:
                                    continue
                                new_type_results.append(result)
                                continue
                else:
                    # A vid absent from the map did not survive permission
                    # resolution, so there is no record to attribute this chunk
                    # to. The completeness filter below would drop it anyway for
                    # want of recordId/origin/mimeType — but that is a metadata
                    # check standing in for a permission boundary, which one
                    # refactor could quietly remove.
                    continue

                final_search_results.append(result)

            files_map = {}
            mails_map = {}

            async def _fetch_by_ids(record_ids: list[str], collection: str) -> dict:
                """One query per collection instead of one per chunk.

                The id lists are appended per search result, so a record matched
                by several chunks was previously fetched once per chunk.
                """
                if not record_ids:
                    return {}
                unique_ids = list(dict.fromkeys(record_ids))
                try:
                    nodes: list[dict] = []
                    for start in range(0, len(unique_ids), GRAPH_BATCH_CHUNK_SIZE):
                        nodes.extend(
                            await self.graph_provider.get_nodes_by_field_in(
                                collection, "id", unique_ids[start:start + GRAPH_BATCH_CHUNK_SIZE]
                            )
                            or []
                        )
                except Exception as exc:
                    log_failure(
                        self.logger, "search.batch_fetch_failed", exc, include_error_text=False, collection=collection,
                    )
                    nodes = []

                resolved = {}
                for node in nodes:
                    key = (node or {}).get("id") or (node or {}).get("_key")
                    if key:
                        resolved[key] = node

                # Losing the batch strips webUrl/mimeType from every record in
                # it, and a result without mimeType is dropped outright by the
                # required_fields filter below -- the citation disappears from
                # the answer with no error. The except above cannot catch that:
                # get_nodes_by_field_in swallows its own errors and returns [],
                # so a failure looks exactly like "no rows". Recover on which
                # ids actually came back instead.
                missing = [rid for rid in unique_ids if rid not in resolved]
                if missing:
                    per_id = await gather_with_concurrency(
                        GRAPH_FANOUT_CONCURRENCY,
                        *[
                            self.graph_provider.get_document(rid, collection)
                            for rid in missing
                        ],
                        return_exceptions=True,
                    )
                    resolved.update({
                        rid: doc
                        for rid, doc in zip(missing, per_id)
                        if doc and not isinstance(doc, BaseException)
                    })
                return resolved

            async def fetch_files() -> dict:
                return await _fetch_by_ids(
                    file_record_ids_to_fetch, CollectionNames.FILES.value
                )

            async def fetch_mails() -> dict:
                return await _fetch_by_ids(
                    mail_record_ids_to_fetch, CollectionNames.MAILS.value
                )

            async def fetch_locations() -> dict[str, str]:
                """Resolve permission-aware Location trails for retrieved records.

                One adjacency query + KH permission_role batch on ancestors.
                Soft-fail is App-only (never unfiltered RG/parent ids).
                """
                try:
                    from app.agents.actions.knowledge_graph.location import (
                        resolve_ancestor_locations,
                    )

                    rids = list(unique_record_ids)
                    if not rids:
                        return {}

                    limit = _notice_timeout()
                    if limit <= 0.0:
                        return {}

                    async def _resolve() -> dict[str, str]:
                        # A connected app's limit trims the trail to what it shares;
                        # past it, the trail names nothing rather than everything.
                        try:
                            limit_scope = await connection_bound_scope(
                                self.graph_provider, user_key or "", org_id, filter_groups,
                            )
                        except Exception as limit_exc:
                            self.logger.warning("fetch_locations: limit unresolved — %s", limit_exc)
                            return {}

                        return await resolve_ancestor_locations(
                            rids,
                            graph_provider=self.graph_provider,
                            org_id=org_id,
                            user_key=user_key or "",
                            record_docs=record_id_to_record_map,
                            connection_limit=limit_scope,
                        )

                    result = await await_bounded(
                        _resolve(),
                        limit,
                        timeout_message="Location enrichment timed out",
                        task_pool=_BACKGROUND_NOTICE_TASKS,
                    )
                    self.logger.debug(
                        "fetch_locations: %d/%d trails resolved",
                        len(result),
                        len(rids),
                    )
                    return result
                except TimeoutError as loc_exc:
                    log_failure(self.logger, "search.location_timed_out", loc_exc, include_error_text=False)
                    return {}
                except Exception as loc_exc:
                    self.logger.warning("fetch_locations: skipped — %s", loc_exc, exc_info=True)
                    return {}

            locations_map: dict[str, str] = {}
            if file_record_ids_to_fetch or mail_record_ids_to_fetch or unique_record_ids:
                files_map, mails_map, locations_map = await asyncio.gather(
                    fetch_files(), fetch_mails(), fetch_locations()
                )
            else:
                files_map, mails_map = await asyncio.gather(fetch_files(), fetch_mails())

            for idx, (record_id, record_type) in result_to_record_map.items():
                result = search_results[idx]
                record = record_id_to_record_map.get(record_id)
                if not record:
                    continue

                weburl = None
                fallback_mimetype = None
                if record_type == "file" and record_id in files_map:
                    files = files_map[record_id]
                    weburl = files.get("webUrl")
                    fallback_mimetype = files.get("mimeType")
                elif record_type == "mail" and record_id in mails_map:
                    mail = mails_map[record_id]
                    weburl = mail.get("webUrl")
                    fallback_mimetype = "text/html"

                if weburl:
                    resolved_weburl = substitute_user_email(
                        weburl, user_email, record.get("connectorName")
                    )
                    result["metadata"]["webUrl"] = resolved_weburl
                    # `record` is the same object virtual_to_record_map holds (see
                    # record_id_to_record_map / _create_virtual_to_record_mapping),
                    # so citation building via chat_helpers.get_record() needs this too.
                    record["webUrl"] = resolved_weburl

                if fallback_mimetype:
                    result["metadata"]["mimeType"] = fallback_mimetype
                    fallback_ext = get_extension_from_mimetype(fallback_mimetype)
                    if fallback_ext:
                        result["metadata"]["extension"] = fallback_ext

                final_search_results.append(result)

            # Inject location into virtual_to_record_map entries so get_record()
            # (chat_helpers.py) can forward it to Record.to_llm_context().
            if locations_map:
                for vr_entry in virtual_to_record_map.values():
                    if vr_entry is None:
                        continue
                    rid = vr_entry.get("_key")
                    if rid and rid in locations_map:
                        vr_entry["location"] = locations_map[rid]

            # OPTIMIZATION: Get full record documents from Arango using list comprehension
            records = [
                record_id_to_record_map[record_id]
                for record_id in unique_record_ids
                if record_id in record_id_to_record_map
            ]

            # The score of the hit on each matched passage of an expanded section.
            match_scores: dict[int, float] = {}
            if new_type_results:
                is_multimodal_llm = False   #doesn't matter for retrieval service
                with span("content"):
                    flattened_results = await get_flattened_results(new_type_results, self.blob_store, org_id, is_multimodal_llm, virtual_record_id_to_record, from_retrieval_service=True)
                for result in flattened_results:
                    block_type = result.get("block_type")
                    child_results = group_child_results(result)
                    if (
                        block_type == GroupType.TABLE.value or block_type in valid_group_labels
                    ) and child_results is not None:
                        matched = {
                            i: score
                            for i, score in (result.get("hit_block_scores") or {}).items()
                            if isinstance(i, int)
                        }
                        for child in child_results:
                            child_index = child.get("block_index")
                            # RRF scores tie, so two sections of one record can share
                            # a score; this is what tells their passages apart.
                            if result.get("block_group_index") is not None:
                                child["block_group_index"] = result["block_group_index"]
                            if matched and isinstance(child_index, int):
                                # 0 is a passage the search matched; the per-record
                                # cap below keeps those first, then their neighbours.
                                child["distanceFromMatch"] = min(abs(child_index - i) for i in matched)
                                if child_index in matched:
                                    # Every child carries the section's best score; a
                                    # matched one is ranked by its own hit's score.
                                    match_scores[id(child)] = matched[child_index]
                            final_search_results.append(child)
                    else:
                        final_search_results.append(result)

            final_search_results = sorted(
                final_search_results,
                key=lambda x: x.get("score") or 0,
                reverse=True,
            )
            if record_rank:
                # The varied first page, then the records it demoted; each
                # record's passages stay in score order.
                last = len(record_rank)
                final_search_results.sort(
                    key=lambda x: record_rank.get((x.get("metadata") or {}).get("recordId"), last)
                )

            # Filter out incomplete results to prevent citation validation failures
            required_fields = ['origin', 'recordName', 'recordId', 'mimeType', "orgId"]
            complete_results = []

            for result in final_search_results:
                if result.get("content") is None or result.get("content") == "":
                    continue
                metadata = result.get('metadata', {})
                if all(field in metadata and metadata[field] is not None for field in required_fields):
                    complete_results.append(result)
                else:
                    self.logger.warning(f"Filtering out result with incomplete metadata. Virtual ID: {metadata.get('virtualRecordId')}, Missing fields: {[f for f in required_fields if f not in metadata]}")

            search_results = complete_results
            omitted_passages: dict[str, int] = {}
            if knowledge_search:
                # A match inside a thread, a pull request or a table brings back
                # every passage of that section; one long record could fill the
                # response with thousands of them. Each record keeps the passages
                # the search matched first, best score first, then the passages
                # nearest them. A hit that was not expanded is a match itself.
                search_results, omitted_passages = cap_passages_per_record(
                    search_results,
                    passages_per_record(limit),
                    record_of=lambda r: (r.get("metadata") or {}).get("recordId"),
                    priority=lambda r: (
                        (r.get("distanceFromMatch") or 0) > 0,
                        -match_scores.get(id(r), r.get("score") or 0.0),
                        r.get("distanceFromMatch") or 0,
                    ),
                )
                if omitted_passages:
                    self.logger.debug(
                        "search passages capped at %d per record: %d records lost %d passages",
                        passages_per_record(limit),
                        len(omitted_passages),
                        sum(omitted_passages.values()),
                    )
                # The assistant reads each record's state in its header, and
                # the records it links to under it; an API caller (the MCP
                # search tool) gets the same on each record document.
                await describe_search_records(
                    records, self.graph_provider, org_id, user_id=user_id,
                    connection_sources=connection_sources_of(filter_groups),
                )
            if search_results or records:
                response_data = {
                    "searchResults": search_results,
                    "records": records,
                    "status": Status.SUCCESS.value,
                    "status_code": 200,
                    "message": "Query processed successfully. Relevant records retrieved.",
                    "virtual_to_record_map": virtual_to_record_map,
                }
                if evidence_plan is not None:
                    response_data["evidencePlan"] = evidence_plan
                if omitted_passages:
                    # recordId -> passages left out, so a caller can say how many
                    # each record matched in all.
                    response_data["omittedPassages"] = omitted_passages
                incomplete = plan.incomplete_notice()
                if incomplete:
                    response_data["searchIncomplete"] = incomplete
                if plan.degraded:
                    response_data["searchDegraded"] = True
                if plan.narrowing_incomplete:
                    response_data["narrowingIncomplete"] = True
                    response_data["narrowingIncompleteReason"] = "coarser"
                # Add KB filtering info to response if KB filtering was applied
                if kb_ids:
                    response_data["appliedFilters"] = {
                        "kb": kb_ids,
                        "kb_count": len(kb_ids)
                    }

                classify_on_first_use_later(response_data, org_id, self.config_service, self.logger)
                return await _with_optional_notices(response_data, target_plan=plan)
            else:
                return await empty("No relevant documents found for your search query. Try using different keywords or broader search terms.", Status.EMPTY_RESPONSE)
        except VectorSearchUnavailableError as exc:
            self.logger.error("Filtered search could not reach the vector store: %s", exc)
            return self._create_empty_response(
                _SEARCH_INDEX_FAILURE_MESSAGES[exc.kind], Status.SEARCH_INDEX_UNAVAILABLE,
            )
        except EmbedderMismatchError:
            self.logger.error("search.embedder_mismatch", extra={"org_id": org_id})
            return self._create_empty_response(EMBEDDER_MISMATCH_MESSAGE, Status.SEARCH_INDEX_UNAVAILABLE)
        except VectorDBEmptyError:
            self.logger.error("VectorDBEmptyError")
            return self._create_empty_response(
                "No records indexed yet. Please upload documents or enable connectors to index content",
                Status.VECTOR_DB_EMPTY,
            )
        except ValueError as e:
            self.logger.error("Filtered search failed with a ValueError: %s", e, exc_info=True)
            return self._create_empty_response("Unexpected server error during search.", Status.ERROR)
        except QueryEmbeddingRateLimitedError as e:
            log_failure(self.logger, "search.failed", e, include_error_text=False)
            return self._create_empty_response(EMBEDDING_RATE_LIMITED_MESSAGE, Status.EMBEDDING_RATE_LIMITED)
        except Exception as e:
            # A refused query embedding lands here too, its text the provider's body.
            log_failure(self.logger, "search.failed", e, include_error_text=False)
            if is_quota_exhausted(e):
                return self._create_empty_response(EMBEDDING_OUT_OF_CREDIT_MESSAGE, Status.EMBEDDING_OUT_OF_CREDIT)
            return self._create_empty_response("Unexpected server error during search.", Status.ERROR)

    async def _publication_scope(
        self,
        user_id: str,
        org_id: str,
        caller_user_id: str | None,
        filters: dict[str, list[str]],
        time_range: dict[str, int] | None,
    ) -> _PublicationScope | None:
        """``None``: today's search (publications off, or none disclose anything here to a principal reading
        as itself). For a search on a caller's behalf the caller always bounds it, even with nothing published."""
        if not await self.publications.enabled():
            return None
        delegated = bool(caller_user_id) and caller_user_id != user_id
        audience_user = caller_user_id if delegated else user_id
        try:
            principal = await self.publications.principal(audience_user, org_id)
            published = (
                await self.publications.published_map(principal, filters, time_range)
                if principal is not None
                else {}
            )
        except Exception as exc:
            if delegated:
                raise PermissionVerificationUnavailableError() from exc
            self.logger.warning(
                "publications.read_failed orgId=%s errorType=%s choice=own_access_only",
                org_id, type(exc).__name__,
            )
            return None
        if not delegated:
            return _PublicationScope(published, None) if published else None
        if principal is None:
            self.logger.warning(
                "publications.caller_unresolved orgId=%s choice=empty_scope", org_id
            )
            return _PublicationScope({}, {})
        excluded = await _run_access_call(
            lambda _: self._excluded_demo_apps(audience_user, org_id),
            target=self._excluded_demo_apps,
        )
        caller_own = await self._get_accessible_virtual_ids_task(
            audience_user, org_id, filters, self.graph_provider, time_range=time_range,
            exclude_app_ids=excluded,
        )
        return _PublicationScope(published, caller_own)

    async def _resolve_published_scope(
        self,
        user_id: str,
        org_id: str,
        filters: dict[str, list[str]],
        time_range: dict[str, int] | None,
        scope: _PublicationScope,
    ) -> tuple[dict[str, str], dict[str, Any] | None, dict[str, Publication]]:
        """The record-id path with the union (or the caller's bound) applied: exact, so the vector filter is
        built from exactly what the principal may see."""
        excluded = await _run_access_call(
            lambda _: self._excluded_demo_apps(user_id, org_id),
            target=self._excluded_demo_apps,
        )
        own, user = await asyncio.gather(
            self._get_accessible_virtual_ids_task(
                user_id, org_id, filters, self.graph_provider, time_range=time_range,
                exclude_app_ids=excluded,
            ),
            self._get_user_cached(user_id, org_id),
        )
        admitted = effective_scope(
            ScopeInputs(principal_own=own, published=scope.published, caller_own=scope.caller_own)
        )
        accessible = {vid: entry.value for vid, entry in admitted.items()}
        via = {vid: entry.publication for vid, entry in admitted.items() if entry.publication is not None}
        self.logger.info(
            "publications.scope_applied orgId=%s delegated=%s own=%d published=%d admitted=%d viaPublication=%d",
            org_id, scope.caller_own is not None, len(own), len(scope.published), len(accessible), len(via),
        )
        return accessible, user, via
    @search_trace.in_phase(search_trace.CANDIDATES)     # the deeper read's checks are not the page's
    async def _diversity_candidates(
        self,
        queries: list[str],
        filter: Any,  # noqa: A002, ANN401
        depth: int,
        org_id: str,
        user_id: str,
        plan: "_QueryPlan",
        *,
        containers: "AccessibleContainers | None",
        enumerated: dict[str, str] | None,
        by_record_ids: "Callable[[int, _QueryPlan], Awaitable[_RecordIdSearch]]",
        record_ids_first: bool,
        record_cut: RecordCut | None,
        allow_requery: bool,
        user_key: str | None,
        scope_connector_ids: "tuple[str, ...] | None",
        scopes: Sequence[SelectionScope],
    ) -> tuple[list[dict[str, Any]], dict[str, str]]:
        """Hits from a deeper read of the same search, checked the same way.

        Candidates for the first page only: the plain result is not changed by
        them. The read takes the path the page took (``record_ids_first`` when
        the narrow-access fallback replaced a container page, or when this
        read falls short the same way), with the same record cut and retry.
        Reuses the plain search's embeddings. Returns the hits the user may
        read and their ``{vrid: recordId}``; nothing when the read or its
        check fails, so the plain result stands.
        """
        candidate_plan = _QueryPlan(
            dense=plan.dense, sparse=plan.sparse, collections=plan.collections,
        )
        try:
            if containers is None:
                if enumerated is None:
                    return [], {}
                hits = await self._execute_parallel_searches(
                    queries, filter, depth, org_id, user_id, plan=candidate_plan,
                    record_cut=record_cut,
                )
                accessible = await self._keep_permitted_hits(
                    hits, enumerated, user_key, org_id,
                    scope_connector_ids=scope_connector_ids, scopes=scopes,
                )
            else:
                if not record_ids_first:
                    hits, accessible, degraded = await self._search_and_adjudicate(
                        queries, filter, depth, org_id, user_id, containers,
                        allow_requery=allow_requery,
                        scope_connector_ids=containers.scope_connector_ids,
                        record_cut=record_cut,
                        plan=candidate_plan,
                        user_key=user_key,
                        scopes=scopes,
                        compare=False,
                    )
                    if degraded:
                        return [], {}
                    record_ids_first = candidate_plan.narrow_shortfall
                if record_ids_first:
                    # As for the page: the record-id search, with its own cut and check. Its hits replace the container search's, and so does its
                    # partial search: only what this search said joins the response.
                    candidate_plan.degraded, candidate_plan.degraded_reasons = False, set()
                    search_trace.note_path("record_id")     # the candidates depend on the user's own record list (kept apart from the page's route)
                    found = await by_record_ids(depth, candidate_plan)
                    hits, accessible = found.results, found.accessible
        except Exception as exc:
            log_failure(self.logger, "search.diversity_read_failed", exc, include_error_text=False)
            return [], {}
        # These hits can join the response, so a partial search behind them is the response's too.
        plan.degraded = plan.degraded or candidate_plan.degraded
        plan.degraded_reasons |= candidate_plan.degraded_reasons
        kept = [
            hit for hit in hits
            if isinstance(hit, dict) and hit_record_id(hit) in accessible
        ]
        return kept, {vid: accessible[vid] for vid in {hit_record_id(hit) for hit in kept}}

    async def _entity_filter_virtual_ids(
        self,
        org_id: str,
        user_id: str,
        raw: object,
        filters: dict[str, list[str]],
        time_range: dict[str, int] | None,
        accessible: dict[str, str] | None,
    ) -> tuple[list[str] | None, dict[str, Any] | None]:
        """Virtual record ids the entity filter matches among records this user may
        read (None when it constrains nothing), or a response to return instead.

        ``accessible`` is the user's vrid -> recordId map when the search already
        built one; under container scoping it is None and the search adjudicates
        the hits afterwards. A match too broad across the org is counted again over
        the records the user may read, so "too broad" never reflects what they cannot.
        """
        resolver = EntityFilterResolver(self.graph_provider)
        try:
            match = await resolver.match(org_id, raw)
            if match.error == TOO_BROAD_MESSAGE:
                if accessible is None:
                    excluded = await _run_access_call(
                        lambda _: self._excluded_demo_apps(user_id, org_id),
                        target=self._excluded_demo_apps,
                    )
                    accessible = await self._get_accessible_virtual_ids_task(
                        user_id, org_id, filters, self.graph_provider, time_range=time_range,
                        exclude_app_ids=excluded,
                    )
                match = await resolver.match(org_id, raw, within=list(dict.fromkeys(accessible.values())))
        except EntityFilterUnavailableError as exc:
            log_failure(self.logger, "search.entity_filter_unavailable", exc, include_error_text=False)
            return None, self._create_empty_response(ENTITY_FILTER_UNAVAILABLE_MESSAGE, Status.ERROR)
        except PermissionVerificationUnavailableError as exc:
            _mark_access_budget_timed_out(exc)
            log_failure(self.logger, "search.access_unreadable", exc, include_error_text=False)
            return None, self._create_empty_response(PERMISSION_CHECK_UNAVAILABLE_MESSAGE, Status.PERMISSION_CHECK_UNAVAILABLE)
        if match.error:
            return None, self._create_empty_response(match.error, Status.INVALID_FILTER)
        if not match.constrained:
            return None, None
        vids = match.virtual_record_ids
        if accessible is not None:
            vids = [vid for vid in vids if vid in accessible]
        return vids, None

    async def _resolve_selection(
        self,
        user_id: str,
        org_id: str,
        filters: dict[str, list[str]],
        scope_request: dict[str, Any],
    ) -> "tuple[SelectionScope | None, list[SelectionScope]] | dict[str, Any]":
        """The request's selection below app level and every scope a cited
        record must lie in (the selection, and an agent's or project's
        allow-list), or the response to return when there is nothing to search.
        """
        requested = {key: filters.get(key) for key in CONTAINER_SCOPE_FILTER_KEYS}
        requested.update(scope_request)
        try:
            with span("access"):
                user = await self._get_user_cached(user_id, org_id)
                user_key = (user.get("_key") or user.get("id")) if user else None
                if not user_key:
                    return self._create_empty_response(
                        PERMISSION_CHECK_UNAVAILABLE_MESSAGE, Status.PERMISSION_CHECK_UNAVAILABLE
                    )
                selection, scopes = await _run_access_call(
                    lambda kw: resolve_request_scopes(self.graph_provider, user_key, org_id, requested, **kw),
                    target=resolve_request_scopes,
                )
                if selection is not None:
                    if selection.is_empty:
                        return self._create_empty_response(SELECTION_EMPTY_MESSAGE, Status.SELECTION_EMPTY)
                    await _run_access_call(
                        lambda _: require_membership_ready(self.graph_provider, selection),
                        target=require_membership_ready,
                    )
        except SelectionTooLargeError:
            return self._create_empty_response(SELECTION_TOO_LARGE_MESSAGE, Status.SELECTION_TOO_LARGE)
        except SelectionNotReadyError:
            return self._create_empty_response(SELECTION_NOT_READY_MESSAGE, Status.SELECTION_NOT_READY)
        except PermissionVerificationUnavailableError as exc:
            _mark_access_budget_timed_out(exc)
            log_failure(self.logger, "search.selection_unreadable", exc, include_error_text=False)
            return self._create_empty_response(
                PERMISSION_CHECK_UNAVAILABLE_MESSAGE, Status.PERMISSION_CHECK_UNAVAILABLE
            )
        return selection, scopes

    @spanned("access")
    async def _resolve_search_scope(
        self,
        user_id: str,
        org_id: str,
        filters: dict[str, list[str]],
        time_range: dict[str, int] | None,
        *,
        prefer_record_ids: bool = False,
    ) -> tuple["AccessibleContainers | None", dict[str, str], dict[str, Any] | None]:
        """Decide how this search's permission filter is built.

        Returns ``(containers, accessible_map, user)``. ``containers`` is None
        whenever the record-id path is in force — the request carries a
        record-level predicate no container can express, or the graph declined
        (an unbacklogged connector, a filter too large). The two are never both
        authoritative.
        """
        excluded = await _run_access_call(
            lambda _: self._excluded_demo_apps(user_id, org_id),
            target=self._excluded_demo_apps,
        )

        # Built on demand, never eagerly: an un-awaited coroutine is a
        # RuntimeWarning on every search, and the ON path does not want one.
        def _legacy(*, budget_share: float | None = None):
            return self._get_accessible_virtual_ids_task(
                user_id, org_id, filters, self.graph_provider, time_range=time_range,
                exclude_app_ids=excluded,
                budget_share=budget_share,
            )

        # Before the access reads, not beside them: for a brand-new caller this lookup is what writes their graph
        # user, and a read that ran first would answer for a user who is not there yet.
        user = await self._get_user_cached(user_id, org_id)

        # A container scope cannot leave one app out, so an exclusion keeps the
        # record-id path. So does a scope the container filter recently could
        # not serve (``narrow_access_memo``): the record-id path is the exact
        # one, so preferring it never widens what a search may return.
        if excluded or prefer_record_ids:
            share = None if excluded else _REMEMBERED_SCOPE_BUDGET_SHARE
            return None, await _legacy(budget_share=share), user

        # Recognised locally, without asking the graph: no container expresses a
        # date range or a per-record metadata term, so those keep the record-id
        # path. This is a capability gap, not a preference. `apps` and `kb` are
        # containers and do not land here.
        if _unsupported_container_filters(filters, time_range):
            return None, await _legacy(), user

        containers = await _run_access_call(
            lambda kw: self.graph_provider.get_accessible_containers(user_id, org_id, filters, time_range, **kw),
            target=self.graph_provider.get_accessible_containers,
        )
        if containers.fallback_reason == "query_failed":
            budget = _ACCESS_BUDGET.get()
            if budget is None:
                req_left = seconds_left()
                if req_left is None:
                    rem, bounded = None, False
                else:
                    reserve = min(_RESPONSE_RESERVE_SECONDS, max(0.0, req_left) * 0.25)
                    rem, bounded = max(0.0, req_left - reserve), True
            else:
                rem, bounded = budget.fallback_timeout()
            if not bounded:
                raise PermissionVerificationUnavailableError("Container access verification query failed")
            if rem is None or rem <= 0.0:
                if budget is not None:
                    budget.timed_out = True
                raise PermissionVerificationUnavailableError("Container access verification query failed")
            self.logger.warning(
                "container filter failed (query_failed); falling back to bounded record ids for user=%s org=%s",
                user_id,
                org_id,
            )
            if budget is not None and budget.deadline is not None:
                return None, await _legacy(), user
            fallback_budget = _AccessBudget(
                total=rem,
                deadline=time.monotonic() + rem,
                cap_deadline=budget.cap_deadline if budget is not None else None,
            )
            token = _ACCESS_BUDGET.set(fallback_budget)
            try:
                return None, await _legacy(), user
            finally:
                if budget is not None and fallback_budget.timed_out:
                    budget.timed_out = True
                _ACCESS_BUDGET.reset(token)
        if containers.fallback_reason:
            # A data-readiness condition, not a rollout switch: an app whose
            # vector membership arrays were never built cannot be filtered by
            # container without silently dropping its records.
            self.logger.info(
                "container filter declined (%s); using record ids for user=%s org=%s",
                containers.fallback_reason,
                user_id,
                org_id,
            )
            return None, await _legacy(), user

        # The scope is read from the request here as well as by the provider,
        # and the two must agree. Everything downstream — the vector filter and
        # the verifier — narrows by what the provider echoes, so a provider that
        # ignored the scope would otherwise widen a Collection-scoped search to
        # the user's whole corpus without any error.
        requested = requested_scope_ids(filters)
        expected = frozenset(requested) if requested is not None else None
        if containers.scope_connector_ids != expected or (
            expected is not None and not containers.app_ids <= expected
        ):
            self.logger.warning(
                "container filter declined (scope_mismatch: requested=%s echoed=%s); "
                "using record ids for user=%s org=%s",
                sorted(expected) if expected is not None else None,
                sorted(containers.scope_connector_ids)
                if containers.scope_connector_ids is not None
                else None,
                user_id,
                org_id,
            )
            return None, await _legacy(), user
        return containers, {}, user

    @spanned("access")
    async def _permission_filter(
        self,
        org_id: str,
        containers: "AccessibleContainers | None",
        accessible_virtual_id_to_record_id: dict[str, str],
        virtual_record_ids: list[str] | None,
        selection: SelectionScope | None = None,
        narrowing: VectorNarrowing | None = None,
        *,
        code_vector_scope: str | None = None,
    ) -> tuple[Any, list[str] | None] | None:
        """The vector filter confining a search to what this user may reach, and
        the virtual record ids it is confined to (None when the containers decide
        and any number of records may match). None when nothing is reachable.
        ``code_vector_scope`` may narrow it further (``summary_only_for_code``), never widen it.
        """
        reach = await self._reachable_filter(
            org_id, containers, accessible_virtual_id_to_record_id, virtual_record_ids, selection, narrowing
        )
        if reach is None:
            return None
        vector_filter, scope_ids = reach
        return summary_only_for_code(vector_filter, code_vector_scope), scope_ids

    async def _reachable_filter(
        self,
        org_id: str,
        containers: "AccessibleContainers | None",
        accessible_virtual_id_to_record_id: dict[str, str],
        virtual_record_ids: list[str] | None,
        selection: SelectionScope | None,
        narrowing: VectorNarrowing | None = None,
    ) -> tuple[Any, list[str] | None] | None:
        if containers is not None:
            clauses = self._build_container_clauses(org_id, containers, virtual_record_ids, selection, narrowing)
            if clauses is None:
                return None
            must, should = clauses
            vector_filter = await self.vector_db_service.filter_collection(must=must, should=should)
            return vector_filter, virtual_record_ids or None
        if virtual_record_ids:
            # Intersect before the vector query: rows outside the
            # accessible set are dropped afterwards anyway, and letting
            # them into the top-k crowds out the ones that survive.
            scoped_virtual_ids = [
                vid for vid in dict.fromkeys(virtual_record_ids)
                if vid in accessible_virtual_id_to_record_id
            ]
            if not scoped_virtual_ids:
                return None
            must = _with_narrowing({"orgId": org_id, "virtualRecordId": scoped_virtual_ids}, narrowing)
            if must is None:
                return None
            vector_filter = await self.vector_db_service.filter_collection(
                must=must,
                **({"should": selection.should_clauses()} if selection else {}),
            )
            return vector_filter, scoped_virtual_ids
        scope_virtual_ids = list(accessible_virtual_id_to_record_id.keys())
        must = _with_narrowing({"orgId": org_id, "virtualRecordId": scope_virtual_ids}, narrowing)
        if must is None:
            return None
        vector_filter = await self.vector_db_service.filter_collection(
            must=must,
            **({"should": selection.should_clauses()} if selection else {}),
        )
        return vector_filter, scope_virtual_ids

    def _build_container_clauses(
        self,
        org_id: str,
        containers: "AccessibleContainers",
        virtual_record_ids_from_tool: list[str] | None,
        selection: SelectionScope | None = None,
        narrowing: VectorNarrowing | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]] | None:
        """``(must, should)`` for a container-scoped filter, or None if nothing is reachable.

        Two shapes here disclose the whole corpus rather than erroring, so both
        are guarded deliberately:

        ``must`` must never be empty. With an empty ``must`` and a populated
        ``should``, OpenSearch does not set ``minimum_should_match``, the should
        clauses become score-only, and every document in the index matches.
        ``orgId`` is what prevents that.

        ``should`` must never be built from empty lists. ``build_conditions``
        skips them, ``min_should_match`` is then dropped, and the filter
        degenerates to ``orgId`` alone — the same disclosure by another route.
        Hence None, and a 404, rather than an empty ``should``.

        ``min_should_match`` is deliberately not passed: Redis raises
        ``NotImplementedError`` on it even with no should clauses, and all three
        providers already mean "at least one" when ``must`` is non-empty.
        """
        should: dict[str, Any] = {}
        if selection is not None:
            # The selection narrows what the containers admit; each hit is
            # still decided by the access check.
            should = selection.should_clauses(containers.app_ids)
        else:
            if containers.app_ids:
                should[CONNECTOR_IDS_FIELD] = sorted(containers.app_ids)
            group_ids = containers.record_group_ids
            if group_ids:
                should[RECORD_GROUP_IDS_FIELD] = sorted(group_ids)
            if containers.root_group_ids:
                should[ROOT_RECORD_GROUP_IDS_FIELD] = sorted(containers.root_group_ids)
            if containers.direct_records:
                should["virtualRecordId"] = sorted(containers.direct_records)

        if not should:
            return None

        must: dict[str, Any] = {"orgId": org_id}
        if virtual_record_ids_from_tool:
            # Narrowing, not authorising — the containers in `should` still
            # decide what this user may see.
            must["virtualRecordId"] = list(virtual_record_ids_from_tool)
        # An edition's narrowing is one more condition beside the org: ANDed, so each hit is still decided by the containers above
        # and by the access check.
        must = _with_narrowing(must, narrowing)
        if must is None:
            return None
        return must, should

    @staticmethod
    def _overfetch_limit(limit: int, containers: "AccessibleContainers") -> int:
        """How much to fetch so verification drops still leave ``limit`` results.

        Sized from the trusted/verify split, which is known before querying, so
        the retry stays the exception rather than a routine second round trip.
        When nothing needs verifying — an all-app-level tenant — this returns
        exactly ``limit`` and the change costs nothing.

        Counts the same containers the adjudicator actually trusts. ``app_ids``
        is wider than ``app_ids_trusted`` — it admits apps on type alone so
        records carrying no recordGroupIds still have a term to match on — so
        sizing from it would call a tenant fully trusted whose apps have not
        declared a permission model, hand it zero headroom, and then pay for a
        second vector fan-out on every search once a per-record check denied
        anything.
        """
        untrusted_apps = len(containers.app_ids) - len(containers.app_ids_trusted)
        checked = len(containers.record_group_ids_verify) + untrusted_apps
        if checked == 0:
            return limit
        trusted = (
            len(containers.app_ids_trusted) + len(containers.record_group_ids_trusted)
        )
        p_verify = checked / (trusted + checked)
        survival = max(
            1.0 - p_verify * _ASSUMED_DENY_RATE, 1.0 / _OVERFETCH_MAX_MULTIPLIER
        )
        multiplier = min(max(1.0 / survival, 1.0), _OVERFETCH_MAX_MULTIPLIER)
        # The cap bounds the *over*-fetch, never the caller's own request:
        # returning less than `limit` would under-fetch a large search while
        # claiming to have widened it.
        return max(
            limit,
            min(math.ceil(limit * multiplier), _OVERFETCH_ABSOLUTE_CAP),
        )

    @staticmethod
    def _should_requery(
        *,
        attempt: int,
        surviving: int,
        limit: int,
        raw: int,
        fetch_limit: int,
        max_batch: int,
        denied: int,
        allow_requery: bool,
    ) -> bool:
        """Whether a shortfall is worth a second, larger search.

        Every clause here exists to stop a retry that cannot help.
        """
        if not allow_requery or attempt + 1 >= MAX_SEARCH_ATTEMPTS:
            return False
        if surviving >= limit:
            return False
        if max_batch < fetch_limit:
            # Every query came back short of what it was asked for, so the
            # corpus is exhausted and a bigger limit produces nothing. Judged
            # per query on purpose: the merged total is reduced by overlap
            # between expanded queries, which says nothing about the corpus,
            # and comparing against it suppresses the retry almost always.
            return False
        if fetch_limit >= _OVERFETCH_ABSOLUTE_CAP:
            # Per query, so it stays comparable to the cap that produced it —
            # the fan-out total would trip this early on a multi-query search.
            return False
        if denied <= 0:
            # The shortfall is not permission-related: a stale membership array,
            # say, or chunks whose records have since been deleted. Fetching
            # more only amplifies it.
            return False
        # Nothing granted is a denial, not an outage — the verifier raises when
        # the graph cannot answer — so a larger fetch may still find readable
        # records. That is the common shape of a narrow scope.
        return True

    async def _search_by_record_ids(
        self,
        queries: list[str],
        limit: int,
        org_id: str,
        user_id: str,
        user_key: str,
        filters: dict[str, list[str]],
        time_range: dict[str, int] | None,
        virtual_record_ids_from_tool: list[str] | None,
        selection: "SelectionScope | None",
        scopes: Sequence[SelectionScope],
        plan: "_QueryPlan",
        code_vector_scope: str | None = None,
    ) -> "_RecordIdSearch":
        """The record-id path for a search the container filter could not serve.

        The same steps the record-id path takes: enumerate, filter the vector
        query by the ids, keep the hits the access check admits. Raises when any
        step fails; the caller decides what stands instead.
        """
        plan.scope_filter = None      # the enumerated ids are this path's filter
        enumerated = await self._get_accessible_virtual_ids_task(
            user_id, org_id, filters, self.graph_provider, time_range=time_range,
            post_vector=True,
        )
        if not enumerated:
            return _RecordIdSearch(empty_scope=True)
        permission_filter = await self._permission_filter(
            org_id, None, enumerated, virtual_record_ids_from_tool, selection, code_vector_scope=code_vector_scope,
        )
        if permission_filter is None:
            return _RecordIdSearch(empty_scope=True)
        id_filter, scope_virtual_ids = permission_filter
        results = await self._execute_parallel_searches(
            queries, id_filter, _record_id_fetch(limit, plan), org_id, user_id, plan=plan,
            record_cut=_record_cut_for(scope_virtual_ids),
        )
        accessible = await self._keep_permitted_hits(
            results, enumerated, user_key, org_id,
            scope_connector_ids=requested_scope_ids(filters), scopes=scopes,
        )
        denied = enumerated.keys() - accessible.keys()
        results = [
            result for result in results
            if not isinstance(result, dict)
            or (result.get("metadata") or {}).get("virtualRecordId") not in denied
        ]
        if plan.fill_after_check:
            results = results[:limit]
        return _RecordIdSearch(results=results, accessible=accessible)

    @staticmethod
    def _narrow_shortfall(
        *,
        surviving: int,
        raw: int,
        fetch_limit: int,
        max_batch: int,
        denied: int,
        allow_requery: bool,
    ) -> bool:
        """Whether this search should move to the record-id filter.

        True when the access check admitted less than
        ``_NARROW_ACCESS_MIN_SURVIVAL`` of what the container filter returned
        and more was there to fetch. A user who reads a small slice of a large
        connector cannot be served within the over-fetch cap (measured: 6% of
        the record-id results at 1% readable, 17% at 5%), and even a full page
        drifts from the record-id search's order when much was denied (86%
        overlap at 20% readable, against 98% when nearly everything is).

        The admitted share alone decides. A short page with most hits admitted
        is the retry's to fill: one denied chunk, or overlap between expanded
        queries judged against their combined budget, leaves a page short for a
        user who reads nearly everything, and the retry already stops at the
        cap.

        Never True when nothing was denied: then the container filter selected
        what the record-id filter would have. Never True when the corpus is
        exhausted: the record-id filter selects a subset of the same points.
        """
        if not allow_requery or denied <= 0 or raw <= 0:
            return False
        if max_batch < fetch_limit:
            return False
        return surviving / raw < _NARROW_ACCESS_MIN_SURVIVAL

    async def _search_and_adjudicate(
        self,
        queries: list[str],
        filter: Any,
        limit: int,
        org_id: str,
        user_id: str,
        containers: "AccessibleContainers",
        *,
        allow_requery: bool,
        scope_connector_ids: frozenset[str] | None,
        record_cut: RecordCut | None = None,
        plan: "_QueryPlan | None" = None,
        user_key: str | None = None,
        scopes: Sequence[SelectionScope] = (),
        compare: bool = True,
    ) -> tuple[list[dict[str, Any]], dict[str, str], bool]:
        """Search under a container filter, then resolve what the user may read.

        ``compare``: hand the finished search to the shadow comparison (when it is on). The deeper read for source diversity passes False: it
        is the same search read at a greater depth, and one search is compared once.

        Returns ``(results, accessible_map, verification_degraded)``. The third
        element is what stops a graph outage being reported as an empty corpus.

        The accessible map is the *output* here rather than an input. Container
        scoping admits more than the user may see, and this is what narrows it
        back — after which the intersection downstream behaves exactly as it did
        against a precomputed map, so nothing past this point changes.

        ``plan``, when given, is left describing the attempt that was kept.
        """
        plan = plan if plan is not None else _QueryPlan()
        plan.narrow_shortfall = False
        fetch_limit = limit if plan.scope_filter is not None and plan.served_exact else self._overfetch_limit(limit, containers)
        # `limit` is per query — `_run_searches` issues one request per expanded
        # query and concatenates the deduped batches — so every comparison below
        # is against the whole fan-out, not one query's share.
        budget = limit * max(1, len(queries))
        # The incumbent. A retry exists only to *improve* recall, so an attempt
        # that comes back worse — because the vector call flaked, or the graph
        # went down between rounds — must not replace a servable answer.
        best_results: list[dict[str, Any]] = []
        best_accessible: dict[str, str] = {}
        best_surviving = -1
        best_degraded = False
        best_failed: list[str] = []
        # A partial search is the kept attempt's, as its failed collections are: a re-query that stopped short must not mark the page it did not replace.
        entry_partial = (plan.degraded, set(plan.degraded_reasons))
        best_partial = entry_partial
        best_shadow: tuple[int, set[str], dict[str, str]] | None = None      # what the shadow comparison needs from the kept attempt

        for attempt in range(MAX_SEARCH_ATTEMPTS):
            # Per attempt, not per loop: a later attempt that fails verification
            # must not condemn an earlier one that succeeded.
            attempt_degraded = False
            plan.degraded, plan.degraded_reasons = entry_partial[0], set(entry_partial[1])
            # Under the record cut each query is fetched at the fused depth and
            # left uncut: cut before verification, its reserve would go to
            # records this user cannot read and drop readable hits for good.
            # The cut runs once, on what was admitted.
            asked = (
                record_cut.fused_limit(fetch_limit, _OVERFETCH_ABSOLUTE_CAP)
                if record_cut is not None
                else fetch_limit
            )
            try:
                search_results = await self._execute_parallel_searches(
                    queries, filter, asked, org_id, user_id, plan=plan
                )
            except Exception as exc:
                if attempt == 0:
                    raise
                # A wider re-query that cannot run must not cost the answer the
                # first attempt already has.
                self.logger.warning(
                    "container_search: re-query failed, keeping attempt 1: %s", exc,
                )
                break
            returned_vids = {
                result["metadata"]["virtualRecordId"]
                for result in search_results
                if result
                and isinstance(result, dict)
                and result.get("metadata")
                and result["metadata"].get("virtualRecordId") is not None
            }
            if not returned_vids:
                if best_surviving < 0:
                    best_results, best_accessible, best_surviving = search_results, {}, 0
                    best_failed = plan.failed_collections
                    best_partial = (plan.degraded, set(plan.degraded_reasons))
                break

            try:
                with span("access"), _access_timeout_as_unavailable(charge_post_vector=True):
                    provider_kw, watch_kw = _require_post_vector_access(
                        returned_vids, self.graph_provider.check_access,
                    )
                    accessible = (await search_trace.watch_check(
                        self.graph_provider.check_access(
                            user_key or "",
                            org_id,
                            virtual_record_ids=returned_vids,
                            indexed_only=True,
                            connector_ids=scope_connector_ids,
                            scopes=scopes,
                            **provider_kw,
                        ),
                        returned_vids,
                        **watch_kw,
                    )).records_by_vrid
            except PermissionVerificationUnavailableError as exc:
                # The caller turns this into a 503 rather than telling a user
                # with a full workspace that nothing matched.
                attempt_degraded = True
                accessible = {}
                log_failure(
                    self.logger, "container_search.verification_unavailable", exc,
                    include_error_text=False, vrid_count=len(returned_vids),
                )
            else:
                search_trace.note_access_check(returned_vids, accessible)
            surviving = sum(
                1
                for result in search_results
                if result
                and isinstance(result, dict)
                and (result.get("metadata") or {}).get("virtualRecordId") in accessible
            )
            denied = len(returned_vids) - len(accessible)

            self.logger.debug(
                "container_search attempt=%d vids=%d granted=%d surviving=%d",
                attempt + 1, len(returned_vids), len(accessible), surviving,
            )

            if surviving > best_surviving:
                best_results, best_accessible, best_surviving = (
                    search_results, accessible, surviving
                )
                best_degraded = attempt_degraded
                best_failed = plan.failed_collections
                best_partial = (plan.degraded, set(plan.degraded_reasons))
                best_shadow = None if attempt_degraded else (asked, returned_vids, accessible)

            if attempt_degraded:
                # Preserve an earlier attempt only when it already has verified hits; otherwise surface
                # permission-verification unavailability instead of turning a failed retry into an empty answer.
                if best_surviving <= 0:
                    best_degraded = True
                else:
                    best_partial = (True, {*best_partial[1], "permission_check_incomplete"})
                # Retrying would hammer a graph that has just failed to answer.
                break

            # First attempt only. A page that cleared the share there and was
            # short is the retry's to fill; the retry reads deeper, where the
            # share falls, and must not turn that into a move that replaces
            # the page it widened.
            if attempt == 0 and narrow_access_fallback_enabled() and self._narrow_shortfall(
                surviving=surviving,
                raw=len(search_results),
                fetch_limit=asked,
                max_batch=plan.max_batch if plan.max_batch is not None else len(search_results),
                denied=denied,
                allow_requery=allow_requery,
            ):
                # The caller searches again under the record-id filter; the
                # wider container retry would cost more and still fall short.
                plan.narrow_shortfall = True
                break

            if not self._should_requery(
                attempt=attempt,
                surviving=surviving,
                limit=budget,
                raw=len(search_results),
                fetch_limit=asked,
                max_batch=plan.max_batch if plan.max_batch is not None else len(search_results),
                denied=denied,
                allow_requery=allow_requery,
            ):
                break

            fetch_limit = min(
                _OVERFETCH_ABSOLUTE_CAP,
                math.ceil(fetch_limit * _OVERFETCH_MAX_MULTIPLIER),
            )

        plan.failed_collections = best_failed
        plan.degraded, plan.degraded_reasons = best_partial
        if compare and best_shadow is not None and self._shadow is not None and plan.dense is not None and self.vector_db_service.supports_scope_filter:
            self._submit_shadow(queries, filter, best_shadow[0], org_id, user_id, user_key, scope_connector_ids, scopes, plan, best_shadow[1], best_shadow[2])
        # Over-fetching is a means, not a promise: drop the headroom this path
        # added, best-scoring first, or by record under the record cut.
        # `budget` is the record-id path's *ceiling*, not its typical output —
        # expanded queries overlap, so its deduped union usually lands under
        # it. Matching the ceiling can therefore return somewhat more than the
        # flag-off path; trimming to `limit` returned a fraction of it, which
        # is the failure this replaces.
        admitted = [
            result
            for result in best_results
            if result
            and isinstance(result, dict)
            and (result.get("metadata") or {}).get("virtualRecordId") in best_accessible
        ]
        admitted.sort(key=lambda r: r.get("score") or 0, reverse=True)
        if record_cut is not None:
            return record_cut.cut(admitted, budget, hit_record_id), best_accessible, best_degraded
        return admitted[:budget], best_accessible, best_degraded

    async def lexical_search_available(self) -> bool:
        """Whether this store can look terms up in a lexical index of chunk text."""
        if self._capabilities.supports_server_side_text_search:
            return True
        if not self._capabilities.supports_sparse_vectors:
            return False
        try:
            return await self._ensure_sparse_embedder() is not None
        except Exception:
            self.logger.warning("lexical search: sparse embedder unavailable", exc_info=True)
            return False

    async def lexical_store_chunks(self, org_id: str, user_id: str) -> int | None:
        """Chunks held by the collections this org's search reads, or None
        when a collection reports no count. A collection shared with other
        orgs counts all of its chunks, so this never under-counts. A provider
        that cannot be asked raises."""
        collections = await self._resolve_search_collections(org_id, user_id)
        infos = await asyncio.gather(
            *(self.vector_db_service.get_collection_info(name) for name in collections),
        )
        counts = [getattr(info, "points_count", None) for info in infos]
        if not all(isinstance(count, int) for count in counts):
            return None
        return sum(counts)

    @search_trace.traced_call
    async def search_lexical(
        self,
        queries: list[str],
        user_id: str,
        org_id: str,
        filter_groups: dict[str, Any] | None = None,
        limit: int = 100,
        virtual_record_ids: list[str] | None = None,
    ) -> LexicalSearchResult:
        """Chunks holding any of each query's terms, ranked by the store's own
        keyword scoring, among the records this user may read.

        The same scope and permission filter as ``search_with_filters``: the
        graph decides the accessible set or containers, the filter is applied
        inside the vector query, and container hits are adjudicated per record.
        ``virtual_record_ids`` narrows within that scope, never widens it.

        Raises ``LexicalSearchUnavailableError`` when the store has no lexical
        index, and ``PermissionVerificationUnavailableError`` when the graph
        cannot say what the user may read.
        """
        if not queries:
            return LexicalSearchResult.nothing(0)
        requests_legs = await self._lexical_legs(queries)
        with _access_budget_scope():
            filters = _graph_filters(filter_groups)
            # A selection below app level and an allow-list hold this search as
            # they hold search_with_filters.
            scope_request = {
                key: values for key, values in (filter_groups or {}).items() if key in _SELECTION_REQUEST_KEYS
            }
            selection: SelectionScope | None = None
            scopes: list[SelectionScope] = []
            if scope_request:
                resolved = await self._resolve_selection(user_id, org_id, filters, scope_request)
                if isinstance(resolved, dict):
                    if resolved.get("status") == Status.PERMISSION_CHECK_UNAVAILABLE.value:
                        raise PermissionVerificationUnavailableError(resolved.get("message") or "")
                    return LexicalSearchResult.nothing(len(queries))
                selection, scopes = resolved
                if selection is not None:
                    filters = {k: v for k, v in filters.items() if k not in CONTAINER_SCOPE_FILTER_KEYS}
                    filters["apps"] = sorted(selection.connector_ids)
            containers, accessible, user = await self._resolve_search_scope(user_id, org_id, filters, None)
            search_trace.note_path("container" if containers is not None else "record_id")
            if (containers is not None and containers.is_empty) or (containers is None and not accessible):
                return LexicalSearchResult.nothing(len(queries))
            permission_filter = await self._permission_filter(
                org_id, containers, accessible, virtual_record_ids, selection,
            )
            if permission_filter is None:
                return LexicalSearchResult.nothing(len(queries))
            vector_filter, _scope = permission_filter

            # A request with neither leg would be a filter-only query: arbitrary chunks.
            sent = [i for i, (sparse, text) in enumerate(requests_legs) if sparse is not None or text is not None]
            requests = [
                HybridSearchRequest(
                    dense_query=None,
                    sparse_query=requests_legs[i][0],
                    text_query=requests_legs[i][1],
                    filter=vector_filter,
                    limit=limit,
                    fusion_method=FusionMethod.RRF,
                )
                for i in sent
            ]
            batches: list[list] = [[] for _ in queries]
            capped = [False] * len(queries)
            failed_collections = searched_collections = 0
            degraded: list[str] = []
            if requests:
                collections = await self._resolve_search_collections(org_id, user_id)
                search_trace.note_path(collections=collections)
                per_collection, failed_collections = await self._lexical_fan_out(
                    collections, requests, limit, degraded=degraded,
                )
                searched_collections = len(per_collection) + failed_collections
                for j, i in enumerate(sent):
                    # Judged per collection: merging dedupes chunks across them, and
                    # a merged list shorter than the limit can hide one that was full.
                    capped[i] = any(len(results[j]) >= limit for _name, results in per_collection)
                    batches[i] = merge_collection_results(
                        [CollectionResults(collection_name=name, results=results[j]) for name, results in per_collection],
                        limit,
                        self._result_merger,
                    )

            returned = {
                vid
                for batch in batches
                for point in batch
                if (vid := (point.payload.get("metadata") or {}).get("virtualRecordId"))
            }
            user_key = ((user or {}).get("_key") or (user or {}).get("id")) or ""
            if containers is not None and returned and scopes:
                with span("access"), _access_timeout_as_unavailable(charge_post_vector=True):
                    provider_kw, watch_kw = _require_post_vector_access(
                        returned, self.graph_provider.check_access,
                    )
                    check = await search_trace.watch_check(
                        self.graph_provider.check_access(
                            user_key, org_id, virtual_record_ids=returned, indexed_only=True,
                            connector_ids=(
                                frozenset(containers.scope_connector_ids)
                                if containers.scope_connector_ids is not None else None
                            ),
                            scopes=scopes,
                            **provider_kw,
                        ),
                        returned,
                        **watch_kw,
                    )
                accessible = dict(check.records_by_vrid)
                search_trace.note_access_check(returned, accessible)
            elif containers is not None:
                accessible = {}
                if returned:
                    with span("access"), _access_timeout_as_unavailable(charge_post_vector=True):
                        provider_kw, watch_kw = _require_post_vector_access(
                            returned, self.graph_provider.filter_accessible_virtual_record_ids,
                        )
                        accessible = (
                            await search_trace.watch_check(
                                self.graph_provider.filter_accessible_virtual_record_ids(
                                    list(returned),
                                    user_id,
                                    org_id,
                                    trusted_app_ids=containers.app_ids_trusted,
                                    trusted_group_ids=containers.record_group_ids_trusted,
                                    scope_connector_ids=containers.scope_connector_ids,
                                    **provider_kw,
                                ),
                                returned,
                                **watch_kw,
                            )
                        ) or {}
                    search_trace.note_access_check(returned, accessible)
            else:
                # The enumerated map does not apply the access rules: every hit is
                # checked, as search_with_filters checks its hits.
                accessible = await self._keep_permitted_hits(
                    [{"metadata": {"virtualRecordId": vid}} for vid in returned], accessible, user_key, org_id,
                    scope_connector_ids=requested_scope_ids(filters), scopes=scopes,
                )

            hits: list[list[LexicalHit]] = []
            for batch in batches:
                admitted: list[LexicalHit] = []
                for point in batch:
                    vid = (point.payload.get("metadata") or {}).get("virtualRecordId")
                    if vid in accessible:
                        admitted.append(LexicalHit(
                            virtual_record_id=vid,
                            text=point.payload.get("page_content") or "",
                            score=float(point.score or 0.0),
                        ))
                hits.append(admitted)
            return LexicalSearchResult(
                hits=hits,
                capped=capped,
                empty_query=[sparse is None and text is None for sparse, text in requests_legs],
                failed_collections=failed_collections,
                searched_collections=searched_collections,
                degraded=bool(degraded),
            )

    async def _lexical_fan_out(
        self, collections: list[str], requests: list[HybridSearchRequest], limit: int,
        *, degraded: list[str] | None = None,
    ) -> tuple[list[tuple[str, list[list]]], int]:
        """Each collection's own per-request results, and how many collections
        could not be searched. Raises when none could."""
        semaphore = asyncio.Semaphore(SEARCH_FANOUT_CONCURRENCY)

        async def _one(name: str) -> list[list]:
            async with semaphore:
                return await self._fan_out_searches([name], requests, limit, degraded=degraded)

        degraded_notice.track()
        outcomes = await asyncio.gather(*(_one(name) for name in collections), return_exceptions=True)
        answered = [(name, out) for name, out in zip(collections, outcomes) if not isinstance(out, BaseException)]
        failures = [out for out in outcomes if isinstance(out, BaseException)]
        if failures and not answered:
            raise failures[0]
        return answered, len(failures)

    async def _lexical_legs(self, queries: list[str]) -> list[tuple[Any, str | None]]:
        """Per query, the (sparse vector, text query) of a lexical-only request.

        Both None for a query with no term the index keeps (stop words only);
        sending it would match nothing and read as "no match".
        """
        supports_text = self._capabilities.supports_server_side_text_search
        if supports_text:
            return [(None, query if query.strip() else None) for query in queries]
        if not await self.lexical_search_available():
            raise LexicalSearchUnavailableError(
                f"{self.vector_db_service.get_service_name()} has no lexical index to search"
            )
        embedder = await self._ensure_sparse_embedder()
        with span("embed"):
            sparse = await asyncio.gather(*(embedder.embed_query(query) for query in queries))
        return [
            ((vector if getattr(vector, "indices", None) is not None and len(vector.indices) else None), None)
            for vector in sparse
        ]

    @spanned("access")
    async def _keep_permitted_hits(
        self,
        search_results: list[dict[str, Any]],
        accessible: dict[str, str],
        user_key: str | None,
        org_id: str,
        scope_connector_ids: "tuple[str, ...] | None" = None,
        scopes: Sequence[SelectionScope] = (),
    ) -> dict[str, str]:
        """The part of the enumerated ``{vrid: recordId}`` map that the hits use
        and the permission model admits. A substitute copy is cited only from
        the request's scope (``scope_connector_ids``; None is unscoped).

        The enumeration does not apply the access rules (it admits a RESTRICTED
        page to every member of its space), so the record it chose for each hit
        is checked here. A hit whose chosen record is denied keeps another
        accessible, indexed copy if it has one.
        """
        hit_vrids = {
            (result.get("metadata") or {}).get("virtualRecordId")
            for result in search_results
            if isinstance(result, dict)
        }
        hits = {vrid: accessible[vrid] for vrid in hit_vrids if vrid in accessible}
        if not hits:
            return hits
        connector_ids = frozenset(scope_connector_ids) if scope_connector_ids is not None else None
        if scopes:
            # The enumerated record may lie outside the selection, and asking
            # for it by id would keep it: cite only what the scopes admit.
            with _access_timeout_as_unavailable(charge_post_vector=True):
                provider_kw, watch_kw = _require_post_vector_access(
                    hits, self.graph_provider.check_access,
                )
                check = await search_trace.watch_check(
                    self.graph_provider.check_access(
                        user_key or "", org_id, virtual_record_ids=hits.keys(), indexed_only=True,
                        connector_ids=connector_ids, scopes=scopes, **provider_kw,
                    ),
                    hits,
                    **watch_kw,
                )
            permitted = {vrid: check.records_by_vrid[vrid] for vrid in hits if vrid in check.records_by_vrid}
            search_trace.note_access_check(hits, permitted)
            return permitted
        with _access_timeout_as_unavailable(charge_post_vector=True):
            provider_kw, watch_kw = _require_post_vector_access(
                hits, self.graph_provider.check_access, form="node", nodes=hits.values(),
            )
            check = await search_trace.watch_check(
                self.graph_provider.check_access(
                    user_key or "", org_id, node_ids=hits.values(),
                    virtual_record_ids=hits.keys(), indexed_only=True,
                    connector_ids=connector_ids, **provider_kw,
                ),
                hits, form="node", nodes=hits.values(), **watch_kw,
            )
        # A placeholder is in node_ids so navigate can open it. It is not a
        # citation: a stub has no content, and a real copy of the same virtual
        # record id is the one to name.
        citable = check.node_ids - check.placeholder_ids
        permitted = {
            vrid: record_id if record_id in citable else check.records_by_vrid[vrid]
            for vrid, record_id in hits.items()
            if record_id in citable or vrid in check.records_by_vrid
        }
        search_trace.note_access_check(hits, permitted, form="node", nodes=hits.values())
        return permitted

    async def _published_hits(
        self,
        search_results: list[dict[str, Any]],
        enumerated: Mapping[str, str],
        published_via: Mapping[str, Publication],
        scopes: Sequence[SelectionScope],
        org_id: str,
    ) -> dict[str, Publication]:
        """The hits only a publication discloses, each inside every scope of the turn by where its record sits
        (SYNC4 S9/S11, MAINSTUDY B4): a selection, an agent's or a project's sources bound the turn, and a
        publication never widens them. A search with no scope admits every published hit."""
        from app.harness.knowledge.scope_overlay import within_scopes_by_place

        hit_vrids = {(r.get("metadata") or {}).get("virtualRecordId") for r in search_results if isinstance(r, dict)}
        hits = {vrid: pub for vrid, pub in published_via.items() if vrid in hit_vrids and vrid in enumerated}
        if not scopes or not hits:
            if hits:
                search_trace.note_access_check(hits, hits, via="publication")
            return hits
        with _access_timeout_as_unavailable(charge_post_vector=True):
            provider_kw, watch_kw = _require_post_vector_access(
                hits, within_scopes_by_place, via="publication",
            )
            inside = await search_trace.watch_check(
                within_scopes_by_place(
                    self.graph_provider, org_id, scopes, [enumerated[v] for v in hits], **provider_kw,
                ),
                hits, via="publication", **watch_kw,
            )
        admitted = {vrid: pub for vrid, pub in hits.items() if enumerated[vrid] in inside}
        search_trace.note_access_check(hits, admitted, via="publication")
        return admitted

    async def _within_caller_access(
        self, permitted: dict[str, str], caller_user_id: str | None, org_id: str,
    ) -> dict[str, str]:
        """``permitted`` (the creator's own hits, for a service-account agent) narrowed to what the caller may
        access too, by the same one access check: the creator's clearance never opens a record to its caller."""
        if not permitted:
            return permitted
        with span("access"):
            caller = (
                await search_trace.watch_check(
                    self._get_user_cached(caller_user_id, org_id, post_vector=True),
                    permitted, via="caller", form="node", nodes=permitted.values(),
                    issued=False,
                )
                if caller_user_id else None
            )
            caller_key = (caller.get("_key") or caller.get("id")) if caller else None
            if not caller_key:
                # No graph user to ask about: nothing is sent, and the caller is denied everything.
                search_trace.note_access_check(
                    permitted, (), via="caller", form="node", nodes=permitted.values(), issued=False,
                )
                return {}
            with _access_timeout_as_unavailable(charge_post_vector=True):
                provider_kw, watch_kw = _require_post_vector_access(
                    permitted, self.graph_provider.check_access,
                    via="caller", form="node", nodes=permitted.values(),
                )
                check = await search_trace.watch_check(
                    self.graph_provider.check_access(
                        caller_key, org_id, node_ids=permitted.values(), virtual_record_ids=permitted.keys(), indexed_only=True,
                        **provider_kw,
                    ),
                    permitted, via="caller", form="node", nodes=permitted.values(), **watch_kw,
                )
            kept = {
                vrid: rid for vrid, rid in permitted.items()
                if rid in check.node_ids or vrid in check.records_by_vrid
            }
            search_trace.note_access_check(permitted, kept, via="caller", form="node", nodes=permitted.values())
            return kept

    async def _get_accessible_virtual_ids_task(
        self,
        user_id: str,
        org_id: str,
        filters: dict[str, list[str]],
        graph_provider: IGraphDBProvider,
        time_range: dict[str, int] | None = None,
        exclude_app_ids: frozenset[str] = frozenset(),
        *,
        post_vector: bool = False,
        budget_share: float | None = None,
    ) -> dict[str, str]:
        """
        Separate task for getting accessible virtualRecordId -> recordId mapping (optimized version).

        Returns a dict mapping each accessible virtualRecordId to the specific recordId that the
        user has permission to access, preventing cross-connector leakage.

        Raises PermissionVerificationUnavailableError when that could not be read.
        Without the strict read a failure returns {}, which search would report
        as "no documents are available", the wrong thing to tell this user.
        """
        try:
            return await _run_access_call(
                lambda kw: graph_provider.get_accessible_virtual_record_ids(
                    user_id=user_id, org_id=org_id, filters=filters, time_range=time_range,
                    raise_on_error=True, exclude_app_ids=exclude_app_ids, **kw,
                ),
                target=graph_provider.get_accessible_virtual_record_ids,
                post_vector=post_vector,
                budget_share=budget_share,
            )
        except PermissionVerificationUnavailableError:
            raise
        except Exception as exc:
            raise PermissionVerificationUnavailableError() from exc

    async def _notice_app_ids(
        self, containers: "AccessibleContainers | None", user: dict[str, Any] | None, org_id: str, filters: dict[str, Any] | None,
    ) -> frozenset[str]:
        """The connectors a notice may be about: those the containers reach, or, on the record-id path, those this person is gated into
        (the one connector gate), narrowed to the connectors the request is scoped to. Never a connector outside their reach."""
        if filters and filters.get(STRICT_SCOPE_FILTER_KEY) and requested_scope_ids(filters) is None:
            # A project chat with nothing selected searches nothing, so no connector was reached: say nothing about any.
            return frozenset()
        if containers is not None:
            return frozenset(containers.app_ids)
        user_key = (user.get("_key") or user.get("id")) if user else None
        if not user_key:
            return frozenset()
        limit = _notice_timeout()
        if limit is not None and limit <= 0.0:
            return frozenset()
        try:
            if limit is None:
                res = await self.graph_provider.get_knowledge_hub_access_v3(user_key, org_id)
            else:
                kw = {"timeout": limit} if accepts_timeout(self.graph_provider.get_knowledge_hub_access_v3) else {}
                with optional_turn_lookups():
                    res = await await_bounded(
                        self.graph_provider.get_knowledge_hub_access_v3(user_key, org_id, **kw),
                        limit,
                        timeout_message="Notice lookup timed out",
                        task_pool=_BACKGROUND_NOTICE_TASKS,
                    )
            gated = frozenset((res or {}).get("gated_app_ids") or ())
        except Exception as exc:
            log_failure(self.logger, "search.notice_gate_failed", exc, include_error_text=False)
            return frozenset()
        scoped = requested_scope_ids(filters)
        return gated if scoped is None else gated & frozenset(scoped)

    async def _notice_apps(self, app_ids: Iterable[str], user_id: str, org_id: str) -> list[dict[str, Any]]:
        """The documents of the connectors a notice may be about: the ones this person is gated into, minus the demo apps they switched off. A run
        that searches several times reads each connector once (`degraded_notice.app_memo`)."""
        raw_ids = frozenset(app_ids)
        if not raw_ids:
            return []
        limit = _notice_timeout()
        if limit is not None and limit <= 0.0:
            return []

        async def _load() -> list[dict[str, Any]]:
            ids = raw_ids - await self._excluded_demo_apps(user_id, org_id)
            memo = degraded_notice.app_memo()
            need = sorted(i for i in ids if memo is None or i not in memo)
            fetched = await access_status.read_apps(self.graph_provider, need) if need else []
            if memo is None:
                return fetched
            memo.update(dict.fromkeys(need))
            memo.update({str(a.get("id") or a.get("_key")): a for a in fetched})
            return [a for i in sorted(ids) if (a := memo.get(i)) is not None]

        if limit is None:
            return await _load()
        try:
            return await await_bounded(
                _load(),
                limit,
                timeout_message="Notice apps lookup timed out",
                task_pool=_BACKGROUND_NOTICE_TASKS,
            )
        except TimeoutError as exc:
            log_failure(self.logger, "search.notice_apps_timed_out", exc, include_error_text=False)
            return []

    async def _excluded_demo_apps(self, user_id: str, org_id: str) -> frozenset[str]:
        """The Acme Corp demo connectors this person has switched off, if any."""
        try:
            return await excluded_demo_connector_ids(
                self.graph_provider, self.config_service, org_id, user_id
            )
        except TimeoutError:
            raise
        except Exception as exc:
            # Unreadable setting: search as before rather than fail the search.
            log_failure(self.logger, "search.demo_setting_failed", exc, include_error_text=False)
            return frozenset()

    async def _get_user_cached(self, user_id: str, org_id: str, *, post_vector: bool = False) -> dict[str, Any] | None:
        """
        OPTIMIZATION: Get user data with caching to avoid repeated DB calls.
        Cache expires after USER_CACHE_TTL seconds (default 5 minutes).
        The user node of ``org_id``: a person in two orgs has one node in each, so the cache is keyed by both.
        """
        global _user_cache

        cache_key = (user_id, org_id)
        if cache_key in _user_cache:
            user_data, timestamp = _user_cache[cache_key]
            if time.time() - timestamp < USER_CACHE_TTL:
                self.logger.debug(f"User cache hit for user_id: {user_id}")
                return user_data
            else:
                # Cache expired, remove it
                del _user_cache[cache_key]

        # Cache miss - fetch from database
        self.logger.debug(f"User cache miss for user_id: {user_id}")
        try:
            user_data = await _run_access_call(
                lambda kw: get_caller_user(self.graph_provider, user_id, raise_on_error=True, org_id=org_id, **kw),
                target=get_caller_user,
                post_vector=post_vector,
            )
        except PermissionVerificationUnavailableError:
            raise
        except Exception as exc:
            raise PermissionVerificationUnavailableError() from exc
        if user_data is None:
            # Not cached: a user created a moment later must be found.
            return None

        # Store in cache
        _user_cache[cache_key] = (user_data, time.time())

        # Simple cache size management - keep only last MAX_USER_CACHE_SIZE users
        if len(_user_cache) > MAX_USER_CACHE_SIZE:
            # Remove oldest entry
            oldest_key = min(_user_cache.keys(), key=lambda k: _user_cache[k][1])
            del _user_cache[oldest_key]

        return user_data

    async def _accessible_connector_names(
        self, user_id: str | None, org_id: str
    ) -> list[str] | None:
        """Connector types to narrow the fan-out with, or None to not narrow.

        Only gathered when the active strategy says it would help — under
        ``single`` there is one collection and the query would be pure
        overhead. Failures return None rather than an empty list: an empty list
        means "this user reaches no connector type", which would resolve to no
        collections and silently return nothing.
        """
        if ContextAxis.CONNECTOR_NAME not in self.collection_registry.strategy.read_narrowing_axes:
            return None
        if not user_id or not self.graph_provider:
            return None
        limit = _notice_timeout()
        if limit <= 0.0:
            return None
        try:
            with optional_turn_lookups():
                names = await await_bounded(
                    self.graph_provider.get_accessible_connector_types(user_id, org_id),
                    limit,
                    timeout_message="Accessible connector types lookup timed out",
                    task_pool=_BACKGROUND_NOTICE_TASKS,
                )
        except Exception as exc:
            log_failure(self.logger, "search.connector_types_unreadable", exc, include_error_text=False)
            return None
        return names or None

    async def _resolve_search_collections(
        self, org_id: str, user_id: str | None = None, *, embedding_model: str | None = None
    ) -> list[str]:
        """Which collection(s) this org's search should fan out to.

        An empty list is the honest answer on a deployment where nothing has
        been indexed yet: ``resolve_for_query`` already filters to collections
        that exist, so the only names it drops are ones a search would find
        nothing in. Falling back to a fabricated name would, under a strategy
        that resolves per org or per connector, name a collection belonging to
        nobody.

        ``embedding_model`` is the model of the query vectors to search with; without it, the cached instance's.
        """
        connector_names = await self._accessible_connector_names(user_id, org_id)
        return await self.collection_registry.resolve_for_query(
            QueryContext(
                org_id=org_id, accessible_connector_names=connector_names,
                embedding_model=embedding_model or self._query_embedding_model(),
            )
        )

    def _query_embed_bounds(self) -> tuple[float | None, float | None]:
        """(per-attempt timeout, deadline for all attempts) for embedding a search query."""
        if self._cached_embedding_is_local:
            # A local model may be loading, so no attempt is cut short; but one deadline over all of
            # them, so a server that accepts the connection and never answers can't hold the search
            # for the client's own timeout, while a quick transient error is still retried.
            return None, LOCAL_QUERY_EMBEDDING_DEADLINE_SECONDS
        return QUERY_EMBEDDING_ATTEMPT_TIMEOUT_SECONDS, None

    async def _execute_parallel_searches(
        self, queries, filter, limit, org_id: str, user_id: str | None = None,
        *, plan: "_QueryPlan | None" = None, record_cut: RecordCut | None = None,
    ) -> list[dict[str, Any]]:
        """Execute all searches in parallel using hybrid (dense + sparse) retrieval with RRF fusion.

        The search strategy adapts to provider capabilities:
        - Providers with sparse vector support (Qdrant): full dense+sparse hybrid with client-side BM25.
        - Providers without sparse support (OpenSearch, Redis): dense-only search,
          server-side BM25/text handled by the provider internally.

        Fans out to every collection the active strategy resolves for ``org_id``
        (one today; a per-connector/per-org strategy can resolve more) and
        merges the raw results before the caller's global rerank/sort.

        With ``record_cut``, each query fuses deeper and is cut back to
        ``limit`` by record; without it, by point.
        """
        # Embedding is the only genuinely expensive, uncached step here, and a
        # re-query differs from the first attempt in nothing but `limit`.
        if plan is not None and plan.dense is not None:
            dense_query_embeddings = plan.dense
            sparse_query_embeddings = plan.sparse
            return await self._run_searches(
                queries, filter, limit, org_id, user_id,
                dense_query_embeddings, sparse_query_embeddings, plan=plan, record_cut=record_cut,
                embedding_model=plan.embedding_model,
            )

        dense_embeddings = await self.get_embedding_model_instance()
        if not dense_embeddings:
            raise ValueError("No dense embeddings found")
        embedding_model = self._query_embedding_model(dense_embeddings)
        # Read before the next await, while it still describes the instance just returned.
        attempt_timeout, deadline = self._query_embed_bounds()
        # Read with it: the config the vectors below come from, the key they are cached under.
        config_hash = getattr(self, "_cached_embedding_config_hash", None)

        sparse_embedder = await self._ensure_sparse_embedder()

        # The same query is searched with the same vector for a while (see
        # query_embedding_cache): a remote model's vectors vary slightly per call.
        cache: QueryEmbeddingCache | None = getattr(self, "_query_embeddings", None)
        instructed = [instruct_query(dense_embeddings, query) for query in queries]

        async def embed(text: str) -> list[float]:
            if cache is not None and (cached := cache.get(org_id, config_hash, text)) is not None:
                return cached
            vector = await asyncio.wait_for(await_with_retry(
                # A provider 429 pauses the key for the fleet; this search still retries and answers as before.
                lambda: reporting_throttles(
                    dense_embeddings, asyncio.wait_for(dense_embeddings.aembed_query(text), timeout=attempt_timeout)
                ),
                max_retries=_RETRIEVAL_EMBED_MAX_RETRIES,
                operation="aembed_query",
                service_name="retrieval",
            ), timeout=deadline)
            if cache is not None and isinstance(vector, list):
                cache.put(org_id, config_hash, text, vector)
            return vector

        dense_tasks = [embed(text) for text in instructed]
        supports_sparse = self._capabilities.supports_sparse_vectors

        # The tasks gather() starts copy the context when they are created, so the
        # scope has to be open across the awaits, not just where the coroutines are built.
        with narrow_workload(Workload.QUERY_EMBEDDING), span("embed"), _naming_rate_limits():
            if sparse_embedder is not None and supports_sparse:
                # Parallelise dense and sparse embedding generation
                sparse_tasks = [sparse_embedder.embed_query(query) for query in queries]
                (dense_query_embeddings, sparse_query_embeddings) = await asyncio.gather(
                    asyncio.gather(*dense_tasks),
                    asyncio.gather(*sparse_tasks),
                )
            else:
                dense_query_embeddings = await asyncio.gather(*dense_tasks)
                sparse_query_embeddings = [None] * len(queries)

        if plan is not None:
            plan.dense = dense_query_embeddings
            plan.sparse = sparse_query_embeddings
            plan.embedding_model = embedding_model

        return await self._run_searches(
            queries, filter, limit, org_id, user_id,
            dense_query_embeddings, sparse_query_embeddings, plan=plan, record_cut=record_cut,
            embedding_model=embedding_model,
        )

    async def _run_searches(
        self,
        queries: list[str],
        filter: Any,
        limit: int,
        org_id: str,
        user_id: str | None,
        dense_query_embeddings: list,
        sparse_query_embeddings: list,
        *,
        plan: "_QueryPlan | None" = None,
        record_cut: RecordCut | None = None,
        embedding_model: str | None = None,
    ) -> list[dict[str, Any]]:
        """Everything downstream of embedding: build requests, fan out, dedupe.

        Split out so a re-query at a larger limit reuses the embeddings — the
        only field that differs between attempts is ``HybridSearchRequest.limit``.
        """
        all_results: list[tuple] = []
        fused_limit = (
            record_cut.fused_limit(limit, _OVERFETCH_ABSOLUTE_CAP)
            if record_cut is not None
            else limit
        )
        supports_sparse = self._capabilities.supports_sparse_vectors
        supports_text = self._capabilities.supports_server_side_text_search

        requests = [
            HybridSearchRequest(
                dense_query=dense_embedding,
                # Only send sparse vectors to providers that store them (Qdrant)
                sparse_query=sparse_embedding if supports_sparse else None,
                # Send text query to providers that do server-side BM25 (OpenSearch, Redis)
                text_query=query if supports_text else None,
                filter=filter,
                limit=fused_limit,
                fusion_method=FusionMethod.RRF,
                scope_filter=_SHADOW_SCOPE_FILTER.get() or (plan.scope_filter if plan is not None else None),
                with_payload=_SEARCH_PAYLOAD_FIELDS,
            )
            for query, dense_embedding, sparse_embedding in zip(
                queries, dense_query_embeddings, sparse_query_embeddings
            )
        ]

        if plan is not None and plan.collections is not None:
            collections = plan.collections
        else:
            collections = await self._resolve_search_collections(org_id, user_id, embedding_model=embedding_model)
            if plan is not None:
                plan.collections = collections
        search_trace.note_path(collections=collections)
        failed_collections: list[str] = []
        degraded: list[str] = []
        search_results = await self._fan_out_searches(
            collections, requests, fused_limit, failed=failed_collections, degraded=degraded,
        )
        if plan is not None:
            plan.failed_collections = failed_collections
            plan.collections_searched = len(collections)
        if degraded and plan is not None:
            plan.degraded = True
            plan.degraded_reasons.update(degraded)
            SERVING_DEGRADED.inc("scopes" if requests and requests[0].scope_filter is not None and _SHADOW_SCOPE_FILTER.get() is None else "legacy")
        # Before the record cut, so the cut keeps the pinned hit.
        search_results = pin_exact_matches(queries, search_results)
        if record_cut is not None:
            search_results = self._cut_batches(record_cut, search_results, limit)
        # Measured after the cut, so "exhausted" still means a query came back
        # short of `limit`; a retry at a larger limit keeps more of a deep batch.
        if plan is not None:
            plan.max_batch = max((len(batch) for batch in search_results), default=0)

        seen_points: set = set()
        for batch in search_results:
            for point in batch:
                if point.id in seen_points:
                    continue
                seen_points.add(point.id)
                metadata = point.payload.get("metadata") or {}
                metadata["point_id"] = point.id
                doc = Document(
                    page_content=point.payload.get("page_content", ""),
                    metadata=metadata,
                )
                all_results.append((doc, point.score))

        return self._format_results(all_results)

    def _cut_batches(self, record_cut: RecordCut, batches: list[list], limit: int) -> list[list]:
        cut = [record_cut.cut(batch, limit, point_record_id) for batch in batches]
        if self.logger.isEnabledFor(logging.DEBUG):
            # Records a plain cut at `limit` would have shown, against the record cut.
            self.logger.debug(
                "record cut: points fused %s, kept %s; records %s -> %s",
                [len(batch) for batch in batches],
                [len(batch) for batch in cut],
                [len({point_record_id(p) for p in batch[:limit]}) for batch in batches],
                [len({point_record_id(p) for p in batch}) for batch in cut],
            )
        return cut

    async def _fan_out_searches(
        self,
        collections: list[str],
        requests: list[HybridSearchRequest],
        limit: int,
        *,
        failed: list[str] | None = None,
        degraded: list[str] | None = None,
    ) -> list[list]:
        """Query every collection in parallel and reduce each query to one top-K.

        Each collection is asked for the full ``limit`` rather than a share of
        it: nothing knows in advance which collection holds the best matches,
        so splitting the budget would cost recall. That leaves N ranked lists
        per query, which ``result_merging`` reduces according to what the
        provider's scores actually mean.

        A collection that fails degrades the result set instead of failing the
        search — a search over three collections should not error because one
        is briefly unreachable. Each one it could not search is appended to
        ``failed``, so the caller can say the results are incomplete. A store that
        answered from a partial search (``degraded_notice``, by a note or by a marked hit)
        appends its reasons to ``degraded``.
        """
        if not collections:
            return [[] for _ in requests]

        degraded_notice.track()
        # This search's own notes: other searches of the request (a turn's parallel tools, a timeline's periods) note beside it.
        with degraded_notice.collect() as noted:
            semaphore = asyncio.Semaphore(SEARCH_FANOUT_CONCURRENCY)

            async def _search(collection_name: str) -> list[list]:
                async with semaphore:
                    return await query_nearest_points_with_retry(
                        self.vector_db_service, collection_name, requests, logger=self.logger,
                    )

            outcomes = await asyncio.gather(
                *[_search(name) for name in collections],
                return_exceptions=True,
            )

            # Per query index, one CollectionResults per collection that answered.
            per_query: list[list[CollectionResults]] = [[] for _ in requests]
            failures: list[BaseException] = []
            for collection_name, outcome in zip(collections, outcomes):
                if isinstance(outcome, BaseException):
                    failures.append(outcome)
                    if failed is not None:
                        failed.append(collection_name)
                    self.logger.warning(
                        "Search against collection '%s' failed; continuing with the "
                        "remaining %d collection(s): %s",
                        collection_name,
                        len(collections) - 1,
                        outcome,
                    )
                    continue
                for batch in outcome:
                    for hit in batch:
                        if isinstance(reason := getattr(hit, "degraded", None), str):
                            degraded_notice.note(reason)
                            break
                for i, batch in enumerate(outcome):
                    if i < len(per_query):
                        per_query[i].append(
                            CollectionResults(collection_name=collection_name, results=batch)
                        )

        # Read before the merge trims: a store that found nothing, or whose hits fall below the cut, still counts.
        if degraded is not None:
            degraded.extend(noted)

        # Degrading when one collection is unreachable is the point of
        # return_exceptions; degrading when *every* one failed is not — that is
        # an outage, and reporting it as "no documents found" sends the user
        # off to reword a query that was never run.
        if failures and len(failures) == len(collections):
            # A store that timed out everywhere reads differently from a bug;
            # with both, the bug is what gets reported.
            raise next(
                (f for f in failures if not isinstance(f, VectorSearchUnavailableError)),
                failures[0],
            )

        return [
            merge_collection_results(batches, limit, self._result_merger)
            for batches in per_query
        ]

    def _create_empty_response(self, message: str, status: Status) -> dict[str, Any]:
        """Helper to create empty response with appropriate HTTP status codes"""
        # Map status types to appropriate HTTP status codes
        status_code_mapping = {
            Status.SUCCESS: 200,
            Status.ERROR: 500,
            Status.ACCESSIBLE_RECORDS_NOT_FOUND: 404,  # Not Found - no accessible records
            Status.VECTOR_DB_EMPTY: 503,  # Service Unavailable - vector DB is empty
            Status.VECTOR_DB_NOT_READY: 503,  # Service Unavailable - vector DB not ready
            Status.EMPTY_RESPONSE: 200,  # OK but no results found
            Status.PERMISSION_CHECK_UNAVAILABLE: 503,  # graph could not adjudicate
            Status.INVALID_FILTER: 422,  # the gateway passes the message through on a 422
            Status.SEARCH_INDEX_UNAVAILABLE: 503,  # vector store timed out or unreachable
            # 503 so every caller that reads a failed search by its status code keeps doing so, and the gateway
            # passes the message through.
            Status.EMBEDDING_OUT_OF_CREDIT: 503,
            Status.EMBEDDING_RATE_LIMITED: 503,
            Status.SELECTION_TOO_LARGE: 422,
            Status.SELECTION_NOT_READY: 422,
            Status.SELECTION_EMPTY: 404,
        }

        status_code = status_code_mapping.get(status, 500)  # Default to 500 for unknown status
        if status is Status.PERMISSION_CHECK_UNAVAILABLE and not _DEFER_UNAVAILABLE_NOTICE.get():
            # A chat run that hit this says so on its final answer too, like the other notices.
            degraded_notice.note_access([{"code": "check_unavailable"}])

        return {
            "searchResults": [],
            "records": [],
            "status": status.value,
            "status_code": status_code,
            "message": message,
            # The client words it ("we could not check just now"); the code carries no connector or record.
            **({"accessNotices": [{"code": "check_unavailable"}]} if status is Status.PERMISSION_CHECK_UNAVAILABLE else {}),
        }

    def _create_virtual_to_record_mapping(
        self,
        accessible_records: list[dict[str, Any]],
        virtual_record_ids: list[str]
    ) -> dict[str, dict[str, Any]]:
        """
        Create virtual record ID to record mapping from already fetched accessible_records.
        This eliminates the need for an additional database query.
        Args:
            accessible_records: List of accessible record documents (already fetched)
            virtual_record_ids: List of virtual record IDs from search results
        Returns:
            Dict[str, Dict[str, Any]]: Mapping of virtual_record_id -> first accessible record
        """
        # Create a mapping from virtualRecordId to list of records
        virtual_to_records = {}
        for record in accessible_records:
            if record and isinstance(record, dict):
                virtual_id = record.get("virtualRecordId", None)
                record_id = record.get("_key", None)
                if virtual_id and record_id:
                    if virtual_id not in virtual_to_records:
                        virtual_to_records[virtual_id] = []
                    virtual_to_records[virtual_id].append(record)

        # Create the final mapping using only the virtual record IDs from search results
        # Use the first record for each virtual record ID
        mapping = {}
        for virtual_id in virtual_record_ids:
            # Skip None values and ensure virtual_id exists in virtual_to_records
            if virtual_id is not None and virtual_id in virtual_to_records and virtual_to_records[virtual_id]:
                mapping[virtual_id] = virtual_to_records[virtual_id][0]  # Use first record

        return mapping
