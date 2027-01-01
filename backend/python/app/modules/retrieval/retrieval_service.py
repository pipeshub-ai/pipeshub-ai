import asyncio
import contextvars
import copy
import dataclasses
import functools
import logging
import math
import os
import sys
import time
import uuid
from collections.abc import (
    Awaitable,
    Callable,
    Collection,
    Coroutine,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from langchain_core.documents import Document
from langchain_core.embeddings import Embeddings
from langchain_core.language_models.chat_models import BaseChatModel

from app import platform_events
from app.agents.actions.knowledge_graph.location import LOCATION_GROUP_IDS_KEY
from app.config.configuration_service import (
    ConfigStoreUnavailable,
    ConfigurationService,
)
from app.config.constants.ai_models import (
    LOCAL_QUERY_EMBEDDING_DEADLINE_SECONDS,
    QUERY_EMBEDDING_ATTEMPT_TIMEOUT_SECONDS,
    QUERY_EMBEDDING_THROTTLE_WINDOW_SECONDS,
    embedder_in_use,
    fallback_embedding_model,
)

# from langchain_cohere import CohereEmbeddings
from app.config.constants.arangodb import (
    CollectionNames,
    RecordTypes,
)
from app.config.constants.service import config_node_constants
from app.connectors.sources.custom_source import watch
from app.core import org_context
from app.core.org_context import spawn_in_request
from app.edition import EXTRA_REQUEST_FILTER_KEYS
from app.exceptions.fastapi_responses import Status
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.harness.knowledge.service import KnowledgePublications, PublishedMap
from app.models.blocks import GroupType
from app.models.entities import (
    hides_web_url,
    learn_app_types,
    stored_link_fields,
    substitute_user_email,
)
from app.modules.demo_data.access import excluded_demo_connector_ids
from app.modules.pipeline.first_use import classify_on_first_use_later
from app.modules.retrieval import degraded_notice, search_trace
from app.modules.retrieval.allowed_scope import (
    Scope,
    ScopeFlights,
    frozen_scope,
    is_record_level,
    scope_key,
)
from app.modules.retrieval.entity_filters import (
    TOO_BROAD_MESSAGE,
    EntityFilterResolver,
    EntityFilterUnavailableError,
)
from app.modules.retrieval.exact_match import pin_exact_matches
from app.modules.retrieval.filter_schema import PEOPLE_FILTER_KEY
from app.modules.retrieval.lexical_search import (
    LexicalHit,
    LexicalSearchResult,
    LexicalSearchUnavailableError,
)
from app.modules.retrieval.narrowing_chunks import (
    candidate_virtual_ids,
    found_records,
    is_refusal,
    is_storage_outage,
    join_flags,
    join_published,
    merge_chunk_responses,
)
from app.modules.retrieval.people_filter import (
    resolve_people_refs,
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
from app.modules.retrieval.record_filter.engine import (
    Deadline,
    Engine,
    RecordFilterTimedOut,
    RecordFilterTooBroad,
    engine_input,
)
from app.modules.retrieval.record_filter.kinds import PeopleKind
from app.modules.retrieval.result_merging import (
    CollectionResults,
    ResultMerger,
    merge_collection_results,
    merger_for,
)
from app.modules.retrieval.result_provenance import attach_provenance
from app.modules.retrieval.retrieved_review import (
    ReviewUnusedError,
    review_clock,
    search_review_deadline,
    stamped_answer,
)
from app.modules.retrieval.search_admission import SearchAdmission
from app.modules.retrieval.selection_scope import (
    ROW_NARROWING_FIELDS,
    SELECTION_EMPTY_MESSAGE,
    SELECTION_NOT_READY_MESSAGE,
    SELECTION_TOO_LARGE_MESSAGE,
    NarrowingScope,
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
from app.modules.transformers.blob_storage import (
    BlobStorage,
    StorageDocumentNotFoundError,
    StorageLookupUnavailableError,
)
from app.services.graph_db.common.record_filter_spec import PeopleSpec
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
from app.services.spend_guard.retry_policy import RetryKind
from app.services.vector_db.code_scope import summary_only_for_code
from app.services.vector_db.collection_registry import CollectionRegistry
from app.services.vector_db.const.const import (
    CONNECTOR_IDS_FIELD,
    RECORD_GROUP_IDS_FIELD,
    ROOT_RECORD_GROUP_IDS_FIELD,
)
from app.services.vector_db.embedder_fingerprint import (
    REPAIR_COMMAND,
    EmbedderLabelMissingError,
    EmbedderMismatchError,
)
from app.services.vector_db.errors import ExactSearchRefused, SparseLegUnavailable
from app.services.vector_db.filters import FilterTooLarge
from app.services.vector_db.interface.vector_db import IVectorDBService
from app.services.vector_db.models import (
    FusionMethod,
    HybridSearchRequest,
    SearchFailureKind,
)
from app.services.vector_db.redis.errors import FilterFieldNotIndexed, IndexBackfilling
from app.services.vector_db.search_retry import (
    VectorSearchUnavailableError,
    query_nearest_points_with_retry,
)
from app.services.vector_db.sparse_embeddings import SparseEmbedder
from app.services.vector_db.strategy import ContextAxis, QueryContext
from app.services.vector_db.symbol_unit_kind import (
    NOT_READY_MESSAGE as CODE_SCOPE_NOT_READY_MESSAGE,
)
from app.services.vector_db.symbol_unit_kind import is_backfilled as symbol_units_marked
from app.sources.client.http.exception.exception import VectorDBEmptyError
from app.utils.aimodels import (
    embedding_client_key,
    is_local_cpu_embedding_provider,
    rate_limit_of,
    served_on_gpu,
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
from app.utils.encryption.encryption_service import SecretUnavailable
from app.utils.error_class import classify_error, error_text, log_failure
from app.utils.image_utils import get_extension_from_mimetype
from app.utils.llm import (
    LLMUnavailableError,
    ModelNotAllowedError,
    build_embeddings,
    get_llm,
    require_embeddings_placement,
)
from app.utils.logging_fields import log_event
from app.utils.query_instruction import instruct_query
from app.utils.stage_timer import nested_spans, span, spanned
from app.utils.user_lookup import get_caller_user
from harness_core.deadline import DependencyTimeout, extra_s
from harness_core.knowledge.publications import (
    Publication,
    ScopeInputs,
    effective_scope,
)

# A settings store that cannot be reached or read is a 503 for the caller, never "no results".
_STORE_FAILURES = (SecretUnavailable, ConfigStoreUnavailable)

# OPTIMIZATION: User data cache with TTL
_user_cache: dict[tuple[str, str], tuple] = {}  # {(user_id, org_id): (user_data, timestamp)}
USER_CACHE_TTL = 300  # 5 minutes
MAX_USER_CACHE_SIZE = 1000  # Max number of users to keep in cache
_STORE_CHUNKS_TTL_SECONDS = 60
_EMBEDDING_CONFIG_MAX_AGE_SECONDS = 60      # how stale a cached model config may be when its change notification was lost
_STORE_CHUNKS_MAX_ORGS = 1000


if TYPE_CHECKING:
    from app.modules.retrieval.context.evidence import EvidencePlan


@dataclass(frozen=True)
class _PublicationScope:
    """What a principal's publications add (P2.13); ``caller_own`` is set when the search runs as an agent's
    creator on a caller's behalf, and then bounds the creator's scope."""

    published: PublishedMap
    caller_own: dict[str, str] | None


@dataclass(frozen=True)
class _BesideOwn:
    """The scope of the search that adds what is published to a reader's own answer: the records of that answer
    (vrid -> recordId), checked again as their own, and the published ones, in one ranking."""

    own: dict[str, str]
    published: PublishedMap


# Applied when a caller passes no limit at all. Matches `search_with_filters`'s
# own default so the None path and the omitted path retrieve the same amount.
DEFAULT_SEARCH_LIMIT = 20
#: Seconds one search may spend running chunked narrowing (the chunks after the first are skipped past it, and the answer says it may be incomplete).
_NARROWING_REQUEST_SECONDS = 30.0
#: Seconds a chunk's review ends before that deadline: the chunk waits for its review, then still has to hand back its hits.
_REVIEW_SETTLE_MARGIN_SECONDS = 1.0
NOTICE_GATE_SECONDS = 1.0      # the most a search waits to learn which connectors a notice may name


class _ChunkSink(dict):
    """Receives the edition's chunked narrowing from the first run (``sink["narrowing"] = plan``) and says so, so the caller can put that run under the deadline."""

    def __init__(self) -> None:
        super().__init__()
        self.chunked = asyncio.Event()

    def __setitem__(self, key: Any, value: Any) -> None:  # noqa: ANN401
        super().__setitem__(key, value)
        if key == "narrowing" and value is not None:
            self.chunked.set()


#: Most records the one search that fuses the chunks' answers may name (the best of what the chunks found; a chunk's own list is as long).
_NARROWING_FUSE_CANDIDATES = 5_000

# Virtual record ids per access check when a search under people checks its whole allow-list.
_READER_CHECK_BATCH = 1_000


class _RecordCopies(dict):
    """The enumerated map under people: vrid -> its smallest enumerated record, with every enumerated
    record of each vrid in ``copies`` (``get_accessible_virtual_record_copies``). The reader check decides from
    ``copies``; the one value per vrid decides nothing."""

    def __init__(self, copies: Mapping[str, tuple[str, ...]]) -> None:
        kept = {v: tuple(ids) for v, ids in copies.items() if ids}
        super().__init__({v: ids[0] for v, ids in kept.items()})
        self.copies: Mapping[str, tuple[str, ...]] = kept


def _batches_of_records(vrids: Sequence[str], copies: Mapping[str, tuple[str, ...]]) -> Iterable[list[str]]:
    """``vrids`` in runs whose records number at most ``_READER_CHECK_BATCH`` (a vrid with more is a run alone)."""
    run: list[str] = []
    size = 0
    for v in vrids:
        n = len(copies[v])
        if run and size + n > _READER_CHECK_BATCH:
            yield run
            run, size = [], 0
        run.append(v)
        size += n
    if run:
        yield run


def _caller_copies(caller_own: Mapping[str, Any] | None) -> frozenset[str] | None:
    """The record ids of the copies a caller's enumeration passed (``_publication_scope``'s ``caller_own``, read with
    copies): what bounds a search under people on that caller's behalf. ``None``: no caller bounds it. An empty map
    admits nothing. A map without copies cannot bound by record: raises ``PermissionVerificationUnavailableError``."""
    if caller_own is None:
        return None
    if not caller_own:
        return frozenset()
    theirs = getattr(caller_own, "copies", None)
    if theirs is None:
        raise PermissionVerificationUnavailableError()
    return frozenset(i for ids in theirs.values() for i in ids)


def _shared_copies(
    reader: Mapping[str, tuple[str, ...]], caller_own: Mapping[str, str] | None,
) -> dict[str, tuple[str, ...]]:
    """The reader's copies, each vrid narrowed to the records the caller's enumeration passed too (by record, not by
    vrid). ``caller_own`` None: no caller bounds the search. An empty caller map admits nothing. A caller map without
    copies (a one-record map) cannot be intersected by record: raises ``PermissionVerificationUnavailableError``."""
    if caller_own is None:
        return {v: tuple(ids) for v, ids in reader.items()}
    if not caller_own:
        return {}
    theirs = getattr(caller_own, "copies", None)
    if theirs is None:
        raise PermissionVerificationUnavailableError()
    shared: dict[str, tuple[str, ...]] = {}
    for v, ids in reader.items():
        passed = frozenset(theirs.get(v, ()))
        shared[v] = tuple(r for r in ids if r in passed)
    return shared


def _deciders(vrids: Iterable[str], copies: Mapping[str, tuple[str, ...]], passed: Collection[str]) -> dict[str, str]:
    """vrid -> the smallest of its records in ``passed``, for each vrid with one."""
    out: dict[str, str] = {}
    for v in vrids:
        found = [r for r in copies[v] if r in passed]
        if found:
            out[v] = min(found)
    return out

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


def _container_filter_enabled() -> bool:
    """``SEARCH_CONTAINER_FILTER``: the container filter is used only when this is ``on``.

    Read once at import, from the deployment's environment. Unset, any other value or a failed read keeps
    the record-scoped path: it ranks only records the user can open, so results do not depend on records
    they cannot. The container filter is faster at very large scale, but ranks candidates that the access
    check then drops.
    """
    return _container_filter_value() == "on"


def _container_filter_value() -> str:
    try:
        return os.getenv("SEARCH_CONTAINER_FILTER", "").strip().lower()
    except Exception:  # a failed read counts as unset: the record-scoped path
        return ""


def _container_filter_ignored() -> bool:
    """Set to something other than ``on``: start-up warns that the value was ignored."""
    return _container_filter_value() not in ("", "on")


SEARCH_CONTAINER_FILTER = _container_filter_enabled()
_SEARCH_CONTAINER_FILTER_IGNORED = _container_filter_ignored()


def _log_scope_path(logger: logging.Logger) -> None:
    """Once per process, at start-up: which search path is in force. Never the variable's value."""
    from app.utils.logging_fields import log_event, log_once

    if not log_once("search.scope_path"):
        return
    path = "container" if SEARCH_CONTAINER_FILTER else "record_scoped"
    log_event(logger, "search.scope_path", path=path)
    if _SEARCH_CONTAINER_FILTER_IGNORED and not SEARCH_CONTAINER_FILTER:
        log_event(logger, "search.scope_path.value_ignored", level=logging.WARNING, path=path)


# One retry. A shortfall the first over-fetch did not cover is rare by design;
# a user who can see a sliver of a huge record-level group would never converge,
# and an uncapped loop turns a recall problem into a latency one as well.
MAX_SEARCH_ATTEMPTS = 2
# Further searches, each deeper and without the files still being indexed that the ones before it returned.
_MAX_SEARCHES_WITHOUT_UNINDEXED = 3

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
    #: The enumerated scope its hits were admitted from.
    enumerated: dict[str, str] = field(default_factory=dict)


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
    # Hands the kept attempt to the shadow comparison: the outermost `_search_and_adjudicate` calls it, once, for the page it returns.
    compare_kept: Callable[[], None] | None = None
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
    # Every vector request of this search is exact (``HybridSearchRequest.exact``).
    exact: bool = False
    # Seconds the query's dense embed may take before this search runs its sparse leg alone (None: it waits for the dense vector).
    dense_wait: float | None = None
    # The moment (``time.monotonic``) the wait ends at the latest, however late this search's embed began.
    dense_by: float | None = None
    # The dense vector did not come within ``dense_wait``: every request ran its sparse leg only, a ranking by the question's words.
    sparse_only: bool = False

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
        if _STORAGE_UNAVAILABLE in reasons:
            return SEARCH_STORAGE_UNAVAILABLE_MESSAGE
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
# Said when a search is stopped at its deadline (the route's SEARCH_DEADLINE_SECONDS, or the record-filter engine's own
# when the caller set none). One fixed sentence: Node passes a 503's message on only when it is listed word for word in
# READER_WRITTEN_MESSAGES (backend/nodejs/apps/src/libs/errors/reader-friendly.ts).
SEARCH_TIMED_OUT_MESSAGE = (
    "This search took too long, so it was stopped and no results are shown. "
    "Try again, or narrow it with filters or a shorter date range."
)
SEARCH_INDEX_UNREACHABLE_MESSAGE = (
    "We couldn't reach the search index just now, so no results are shown. "
    "Please try again in a minute."
)
# The store refused a filter listing more records than one search sends (``FilterTooLarge``); nothing was searched.
FILTER_TOO_LARGE_MESSAGE = (
    "This search covers too many records to filter at once. Narrow it: choose fewer sources or add a filter."
)
# The same refusal on the record-scoped path, whose filter lists every record in the search's scope (SEARCH_CONTAINER_FILTER).
RECORD_SCOPE_TOO_LARGE_MESSAGE = (
    "This search covers more records than the search index takes in one record-scoped search, so no results are shown. "
    "Narrow it (choose fewer sources or add a filter), or ask an admin to set SEARCH_CONTAINER_FILTER=on."
)
EMBEDDER_MISMATCH_MESSAGE = (
    "Search can't run because the knowledge base was indexed with a different embedding model than the one now "
    "configured. An admin can switch back to that model, or reindex."
)
# The index's entry names no model on an install held to a Private mode (EmbedderLabelMissingError): its vectors are usually
# the configured model's (the label was lost), but an index adopted from before models were recorded can be another model's.
# Allowlisted by the Node gateway like the messages above; the repair command is named in the admin log line only.
EMBEDDER_LABEL_MISSING_MESSAGE = (
    "Search is paused because the search index is missing its embedding-model label. An admin can restore it; "
    "if the index was built with another embedding model, switch back to that model or reindex."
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
# Nothing is sent to the embedding provider for now: it is down, or paused for this install.
EMBEDDING_UNAVAILABLE_MESSAGE = (
    "Search can't run because the embedding model's provider is not available right now, so no results are shown. "
    "Please try again later."
)
# The embedding provider refused the query: a rejected key, an unknown model, or input it does not take (a query over
# the model's length limit is one). Allowlisted by the Node gateway like the messages above.
EMBEDDING_REFUSED_MESSAGE = (
    "Search can't run because the embedding model's provider refused the request. "
    "If your search is very long, try a shorter one; otherwise, an admin can check the embedding model in "
    "Workspace > AI Models."
)
# The embedding model did not answer the query in time. Allowlisted by the Node gateway like the messages above.
EMBEDDING_TIMED_OUT_MESSAGE = (
    "The embedding model took too long to respond, so no results are shown. "
    "Please try again in a minute."
)
# The embedding model could not serve the query: a 5xx (a local model that is not installed is one) or no connection. Some of these pass and some need an admin, so it says both. Allowlisted by the Node gateway like the
# messages above.
EMBEDDING_DOWN_MESSAGE = (
    "Search can't run because the embedding model isn't available right now. "
    "Try again in a minute; if it keeps failing, an admin can check the embedding model in Workspace > AI Models."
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
SEARCH_EXACT_REFUSED_MESSAGE = "These records hold more passages than one exact search scans; narrow the filter."
SEARCH_PARTIAL_MESSAGE = (
    "Part of this search could not run in full, so this search may have missed documents."
)
# ... or storage could not say whether a matching document's stored text exists (its mapping could not be read), so that document is left out.
SEARCH_STORAGE_UNAVAILABLE_MESSAGE = degraded_notice.STORAGE_INCOMPLETE_MESSAGE
# Every matching document was left out for that reason: nothing could be read, which is an outage, not "nothing matched". Like the
# other 503 messages, the Node gateway allowlists it (READER_WRITTEN_MESSAGES in backend/nodejs/apps/src/libs/errors/reader-friendly.ts).
SEARCH_STORAGE_OUTAGE_MESSAGE = degraded_notice.STORAGE_OUTAGE_MESSAGE
_STORAGE_UNAVAILABLE = degraded_notice.STORAGE_UNAVAILABLE
_OUT_OF_TIME_REASONS = frozenset({"timeout", "admission", "overload"})
# Flagged but complete: with the bit index off pgvector reads exactly (or the index with a deeper rerank), and misses nothing a full search finds.
_COMPLETE_DEGRADED_REASONS = frozenset({"quantization"})

# Every empty outcome of an entity-filtered search reads the same, whether nothing
# matched or the matches are in records this user cannot read.
ENTITY_FILTER_NO_MATCH_MESSAGE = "No documents match this search and its entity filter."
ENTITY_FILTER_UNAVAILABLE_MESSAGE = (
    "We couldn't apply the entity filter just now. Please try again in a minute."
)
NO_RELEVANT_DOCUMENTS_MESSAGE = (
    "No relevant documents found for your search query. Try using different keywords or broader search terms."
)
# Fixed text: the clause that failed is never repeated back.
PEOPLE_FILTER_INVALID_MESSAGE = "The people filter is not valid. Check its roles and the people it names."


def _is_symbol_scope_not_ready(error: BaseException) -> bool:
    """Whether a collection refused a search because its Redis index cannot yet filter by the symbol marker (still filling it, or made without it)."""
    return isinstance(error, IndexBackfilling) or (isinstance(error, FilterFieldNotIndexed) and "metadata_unitKind" in error.fields)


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


def _links_admission(
    filter_groups: dict[str, Any] | None, scope: Scope, graph_provider: Any, org_id: str,  # noqa: ANN401
) -> Callable[[set[str]], Awaitable[set[str] | None]] | None:
    """The request's people as a check over the ids a record's links name: the scope the search itself computed,
    folders, record groups and apps kept. That is ``Scope.accessible`` (the people the request names, read by the
    user, before any entity or id narrowing) and, when the request carries no people predicate, ``Scope.checked``. None for a request without people; a request with
    people whose scope holds no check answers none of them (the caller names no link).

    A linked record of the org the scope misses (not indexed when it was read) is asked about directly with the
    engine's own person refs (``Scope.people_refs``), as the knowledge tools ask about one; never for a search on a
    caller's behalf (its scope was checked for the caller, a direct answer is not), where the scope alone decides.
    The caller still shows only links its reader can open."""
    if not (filter_groups or {}).get(PEOPLE_FILTER_KEY):
        return None

    async def admit(ids: set[str]) -> set[str] | None:
        from app.agents.actions.knowledge_graph.ops.turn_people import (
            ids_by_people_scope,
            people_scope_of_checked,
        )

        held = scope.accessible if scope.people_filtered else scope.checked
        if held is None:
            raise PermissionVerificationUnavailableError()
        refs = scope.people_refs if scope.people_filtered and not scope.caller_checked else None
        return await ids_by_people_scope(people_scope_of_checked(held), None, graph_provider, org_id, ids, refs=refs)

    return admit


def _graph_filters(filter_groups: dict[str, Any] | None) -> dict[str, Any]:
    """``filter_groups`` in the shape ``get_accessible_virtual_record_ids`` expects."""
    filters: dict[str, Any] = {}
    for key, values in (filter_groups or {}).items():
        # Lowercased it would become a metadata term the graph does not understand.
        if key == "entityFilters":
            continue
        # Not metadata terms: as one they would skip the accessible-records cache and put a
        # person's email into the graph's filter log line.
        if key == PEOPLE_FILTER_KEY:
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


def _narrowed_vrids(narrowing: VectorNarrowing | None) -> frozenset[str] | None:
    """What the vector narrowing leaves the admission, read as ``_with_narrowing`` applies it to the query: None when
    it does not narrow by record id, the empty set when the query can match nothing, else every record id it holds the
    query to across its chunks. Another field's ids are held to each cited copy by ``_narrowing_scopes``."""
    if narrowing is None or (narrowing.incomplete and not (narrowing.key and narrowing.values)):
        return None
    if not narrowing.key or narrowing.key in _ORG_KEYS or not narrowing.values:
        return frozenset()
    if narrowing.key != "virtualRecordId":
        return None
    return frozenset(v for chunk in (narrowing.chunks or [narrowing.values]) for v in chunk)


def _narrowing_scopes(narrowing: VectorNarrowing | None) -> tuple[NarrowingScope, ...]:
    """The admission's share of a narrowing on a field an access-check row holds (``ROW_NARROWING_FIELDS``): its ids cannot
    be read as record ids, so each cited copy is held to them by the access check. Empty when ``_narrowed_vrids`` already
    bounds the admission, nothing narrows, or the field is one no row holds (``_narrowing_unchecked``)."""
    if _narrowed_vrids(narrowing) is not None or narrowing is None or not (narrowing.key and narrowing.values):
        return ()
    if narrowing.key not in ROW_NARROWING_FIELDS:
        return ()
    return (NarrowingScope(narrowing.key, frozenset(narrowing.values)),)


def _narrowing_unchecked(narrowing: VectorNarrowing | None) -> bool:
    """A narrowing on a field no access-check row holds (a root group, a block type): the vector query holds the search's
    own hits to it, so they stand, but no other record can be shown to satisfy it (``SearchAdmission.handed_over``)."""
    if _narrowed_vrids(narrowing) is not None or narrowing is None or not (narrowing.key and narrowing.values):
        return False
    return narrowing.key not in ROW_NARROWING_FIELDS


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
    # None names no narrowing; an empty list names no record at all and stays empty.
    if current is None:
        return allowed
    keep = set(allowed)
    return [vid for vid in dict.fromkeys(current) if vid in keep]


# Filter keys that carry a selection below app level or an allow-list. They
# keep their case and never reach the permission queries as metadata filters.
_SELECTION_REQUEST_KEYS = frozenset(
    (*SELECTION_FILTER_KEYS, *ALLOWED_FILTER_KEYS, SELECTION_APPS_FILTER_KEY, *EXTRA_REQUEST_FILTER_KEYS)
)

@dataclass
class _ReviewRun:
    """The review a search started beside its own work: its task, the admission it reviews, the deadline it
    answers by (on ``review_clock``) and ``watch``, started with it, which ends it at that deadline whatever the
    search is doing then and gives what it answered in time (``stamped_answer``)."""

    task: "asyncio.Future[Any]"
    admission: SearchAdmission
    deadline: float
    watch: "asyncio.Future[Any]"


def _hit_vrids(search_results: list[Any]) -> list[str]:
    """The virtual record ids of these hits, in order, once each."""
    return list(dict.fromkeys(
        vrid for hit in search_results if isinstance(hit, dict) and (vrid := hit_record_id(hit))
    ))


class QueryEmbeddingRateLimitedError(Exception):
    """The embedding provider refused the query with a rate limit (429), after any retries."""

    def __init__(self) -> None:
        super().__init__("the embedding provider is rate limiting queries")


class QueryEmbeddingRefusedError(Exception):
    """The embedding provider refused the query (a 4xx that is neither a rate limit nor an empty balance)."""

    def __init__(self) -> None:
        super().__init__("the embedding provider refused the query")


class QueryEmbeddingUnavailableError(Exception):
    """The embedding model could not serve the query (a 5xx or no connection), after any retries."""

    def __init__(self) -> None:
        super().__init__("the embedding model is unavailable")


class QueryEmbeddingTimedOutError(TimeoutError):
    """The embedding model did not answer the query within its time limit, after any retries."""

    def __init__(self) -> None:
        super().__init__("the embedding model did not answer the query in time")


class DenseEmbedLate(Exception):
    """The query's dense vector did not come within the caller's wait (``dense_wait_seconds``), and this search cannot run its sparse leg
    alone: the store keeps no sparse vectors, or the question has no word the sparse index keeps."""

    def __init__(self) -> None:
        super().__init__("the query's dense vector did not come in time")


# What a caller's dense wait sleeps on: a test puts a fake clock here.
_sleep = asyncio.sleep


async def _embed_within(
    queries: list[str], dense: list[Coroutine[Any, Any, list[float]]], sparse_embedder: SparseEmbedder | None, wait: float,
) -> tuple[list[Any], list[Any], bool]:
    """``(dense, sparse, sparse_only)`` vectors of ``queries``, the dense embed given ``wait`` seconds. The sparse vectors are computed in
    this process, beside it. Past the wait the dense embed is cancelled and every request carries its sparse vector alone (the same
    search, ranked by its sparse leg); ``DenseEmbedLate`` when a request would carry none, as a request with neither leg would rank
    arbitrary passages."""

    async def all_dense() -> list[Any]:
        return list(await asyncio.gather(*dense))

    async def all_sparse() -> list[Any]:
        return list(await asyncio.gather(*(sparse_embedder.embed_query(q) for q in queries)))  # type: ignore[union-attr]

    dense_task = spawn_in_request(all_dense(), name="query-dense-embed")
    sparse_task = spawn_in_request(all_sparse(), name="query-sparse-embed") if sparse_embedder is not None else None
    timer = spawn_in_request(_sleep(max(wait, 0.0)), name="query-dense-wait")
    pending = {t for t in (dense_task, sparse_task, timer) if t is not None}
    try:
        await asyncio.wait({dense_task, timer}, return_when=asyncio.FIRST_COMPLETED)
        if dense_task.done():
            timer.cancel()
            # Read first: a failed dense embed fails the search now, not once the sparse vectors are done.
            vectors = dense_task.result()
            sparse = await sparse_task if sparse_task is not None else [None] * len(queries)
            return vectors, sparse, False
        dense_task.cancel()
        if sparse_task is None:
            raise DenseEmbedLate
        sparse = await sparse_task
        if any(not getattr(vector, "indices", None) for vector in sparse):
            raise DenseEmbedLate
        return [None] * len(queries), sparse, True
    finally:
        # Also when the caller is cancelled: nothing started here runs on after the search.
        for task in pending:
            if not task.done():
                task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)


@contextmanager
def _naming_provider_failures() -> Iterator[None]:
    """Raise a provider's rate limit inside the block as ``QueryEmbeddingRateLimitedError``, its refusal as
    ``QueryEmbeddingRefusedError``, a call that ran out of time as ``QueryEmbeddingTimedOutError`` and the model's outage as
    ``QueryEmbeddingUnavailableError``, anything else as it is."""
    try:
        yield
    except _STORE_FAILURES:
        # A 503 of the settings store, not of the model.
        raise
    except Exception as exc:
        kind = EmbeddingGateway.retry_kind(exc)
        if kind is RetryKind.THROTTLE:
            raise QueryEmbeddingRateLimitedError from exc
        if EmbeddingGateway.is_refusal(exc):
            raise QueryEmbeddingRefusedError from exc
        # DependencyTimeout: the local client's own bound on a run's tool call, which carries no status.
        if classify_error(exc) == "timeout" or isinstance(exc, DependencyTimeout):
            raise QueryEmbeddingTimedOutError from exc
        if kind is RetryKind.TRANSIENT:
            raise QueryEmbeddingUnavailableError from exc
        raise


def _result_count(result: object) -> int:
    """How many results a search returned: the list of a semantic search, the hits of every query of a lexical one."""
    if isinstance(result, dict):
        found = result.get("searchResults")
        return len(found) if isinstance(found, list) else 0
    hits = getattr(result, "hits", None)
    return sum(len(query_hits) for query_hits in hits) if isinstance(hits, list) else 0


def _announced(search_type: str) -> Callable[[Callable[..., Awaitable[Any]]], Callable[..., Awaitable[Any]]]:
    """Announce each call of a ``RetrievalService`` search as ``retrieval.completed``: which kind of search, how many
    queries and results, how long it took and how it ended (a semantic search answers a failure with a status
    instead of raising). Never a query or a result."""

    def decorate(search: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        @functools.wraps(search)
        async def announced(self: "RetrievalService", queries: list[str], user_id: str, org_id: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 - the search's own signature
            started = time.perf_counter()
            result: Any = None
            ok = False
            try:
                result = await search(self, queries, user_id, org_id, *args, **kwargs)
                answer = result if isinstance(result, dict) else {}
                code = answer.get("status_code")
                ok = not isinstance(code, int) or code < _FAILURE_STATUS or answer.get("status") in _NOTHING_TO_SEARCH
                return result
            finally:
                if platform_events.has_listeners("retrieval.completed"):
                    platform_events.emit(
                        "retrieval.completed",
                        org_id=org_id,
                        search_type=search_type,
                        query_count=len(queries),
                        count=_result_count(result),
                        duration_seconds=time.perf_counter() - started,
                        outcome="success" if ok else "failure",
                    )

        return announced

    return decorate


_FAILURE_STATUS = 400
# Answered with a 404, but the search did not fail: the person reads nothing in its scope, so it found 0 results
# (a lexical search returns no hits for the same).
_NOTHING_TO_SEARCH: Final = frozenset({Status.ACCESSIBLE_RECORDS_NOT_FOUND.value, Status.SELECTION_EMPTY.value})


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
        self._store_chunks: dict[tuple[str, ...], tuple[float, int]] = {}      # (org, collections) -> (when counted, chunks)

        self.logger.info(
            f"Retrieval service initialised: strategy='{collection_registry.strategy_name}', "
            f"provider='{vector_db_service.get_service_name()}', "
            f"supports_sparse={self._capabilities.supports_sparse_vectors}, "
            f"supports_text_search={self._capabilities.supports_server_side_text_search}"
        )
        _log_scope_path(self.logger)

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

    async def evidence_plan(self, org_id: str, query: str, limit: int | None = None) -> "EvidencePlan | None":
        """How the chat path should rerank and cut this query's results; None (today's behaviour) outside a Private
        mode, unless the deployment names a rerank service and the org's admin turned ``ENABLE_SEARCH_RERANK`` on
        (then the ``limit`` results the caller asked for are reordered). Raises what chat raises when the org's mode
        cannot be read: nothing is sent while it is unknown."""
        from app.ai_mode.probe import CapsBudgetProbe
        from app.modules.reranker.factory import reranker_for_class
        from app.modules.retrieval.evidence_plan import (
            evidence_plan_for,
            hosted_reranker,
        )

        if self._ai_mode_resolver is None:
            from app.ai_mode.runtime import shared_resolver

            # The process's one resolver: it holds each org's last mode and listens for changes.
            self._ai_mode_resolver = shared_resolver(self.config_service)
        resolved = await self._ai_mode_resolver.resolve_for_chat(org_id)
        return await evidence_plan_for(
            resolved, query, reranker_for=lambda cls: reranker_for_class(cls, self.config_service),
            probe=CapsBudgetProbe(self.config_service), limit=limit,
            standard_reranker=lambda: hosted_reranker(self.config_service),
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
                use_cache=use_cache,
                raise_on_error=True,
            )
            llm_configs = (ai_models or {}).get("llm") or []
            if not llm_configs:
                # The normal state until an admin configures a model, not an error.
                self.logger.info("No LLM configured")
                return self.llm
            self.llm, _ = await get_llm(self.config_service, llm_configs)
            self.logger.info("LLM created successfully")
            return self.llm
        except _STORE_FAILURES:
            raise
        except Exception as e:
            self.logger.error(f"Error getting LLM: {error_text(e)}")
            return None

    async def get_embedding_model_instance(self, use_cache: bool = True) -> Embeddings | None:
        """Return the dense embedding model, cached across calls while config is stable.

        The config is read through the config cache, which a change invalidates in
        every process; a caller acting on a change it was just told of passes
        ``use_cache=False``. When the config hash hasn't changed the
        previously-built model instance is reused, avoiding the heavy
        construction cost on every query.
        """
        try:
            ai_models = await self.config_service.get_config(
                config_node_constants.AI_MODELS.value, use_cache=use_cache, raise_on_error=True,
                max_age_seconds=_EMBEDDING_CONFIG_MAX_AGE_SECONDS,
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
                        on_gpu=served_on_gpu(selected_config.get("configuration")),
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
        except _STORE_FAILURES:
            raise
        except (ModelNotAllowedError, LLMUnavailableError):
            # Says why nothing was embedded; folded into ``None`` it would read as "no embedding model".
            raise
        except Exception as e:
            self.logger.error(f"Error getting embedding model: {error_text(e)}")
            return None

    async def get_current_embedding_model_name(self, use_cache: bool = False) -> str | None:
        """Get the current embedding model name from configuration or instance."""
        try:
            # First try to get from AI_MODELS config
            ai_models = await self.config_service.get_config(
                config_node_constants.AI_MODELS.value,
                use_cache=use_cache,
                raise_on_error=True,
            )
            # The default entry, else the first, as get_embedding_model_instance picks it; none saved: the default model.
            return embedder_in_use(ai_models)[1]
        except _STORE_FAILURES:
            raise
        except Exception as e:
            self.logger.error(f"Error getting current embedding model name: {error_text(e)}")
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

    async def scope_for(
        self,
        user_id: str,
        org_id: str,
        filter_groups: dict[str, Any],
        flights: ScopeFlights | None,
        *,
        virtual_record_ids_from_tool: list[str] | None,
        time_range: dict[str, int] | None,
        caller_user_id: str | None,
        people_self_user_id: str | None,
        published_apart: PublishedMap | None = None,
        beside_own: _BesideOwn | None = None,
    ) -> Scope:
        """``allowed_scope``, shared through ``flights`` only under people: an unfiltered or container
        search computes its own, inline."""
        kwargs: dict[str, Any] = {
            "virtual_record_ids_from_tool": virtual_record_ids_from_tool, "time_range": time_range,
            "caller_user_id": caller_user_id, "people_self_user_id": people_self_user_id,
        }
        if flights is None or not is_record_level(filter_groups):
            return await self.allowed_scope(
                user_id, org_id, filter_groups, **kwargs, published_apart=published_apart, beside_own=beside_own,
            )
        key = scope_key(
            org_id=org_id, user_id=user_id, caller_user_id=caller_user_id, people_self_user_id=people_self_user_id,
            filter_groups=filter_groups, time_range=time_range, virtual_record_ids=virtual_record_ids_from_tool,
        )
        groups = dict(filter_groups)
        return await flights.get(key, lambda: self.allowed_scope(user_id, org_id, groups, **kwargs))

    @search_trace.isolated_call
    async def allowed_scope(
        self,
        user_id: str,
        org_id: str,
        filter_groups: dict[str, Any] | None,
        *,
        virtual_record_ids_from_tool: list[str] | None = None,
        time_range: dict[str, int] | None = None,
        caller_user_id: str | None = None,
        people_self_user_id: str | None = None,
        published_apart: PublishedMap | None = None,
        beside_own: _BesideOwn | None = None,
    ) -> Scope:
        """The scope ``search_with_filters`` searches in, for these inputs (see ``allowed_scope.Scope``).

        ``published_apart`` receives what is published to a reader searching as themselves, and the scope is then their
        own access alone, by its containers as without publications. ``beside_own``: the scope is exactly the records
        it names (``_BesideOwn``). Without either, the scope is both together, which lists every record the reader can read.

        Computed without the notes a search makes: the search notes ``trace_path`` and ``early_notices`` itself, so a
        scope shared by several searches is never noted by its computation.
        """
        filter_groups = filter_groups or {}
        entity_filters = filter_groups.get("entityFilters")
        trace_path: tuple[str, bool] | None = None

        def early(response: dict[str, Any], notices: list[dict[str, str]] | None = None) -> Scope:
            return frozen_scope(early=response, early_notices=notices or (), trace_path=trace_path)

        filters = _graph_filters(filter_groups)
        scope_request: dict[str, Any] = {
            key: values for key, values in (filter_groups or {}).items() if key in _SELECTION_REQUEST_KEYS
        }
        # People are a record predicate that narrows the accessible map, never a metadata term (``_graph_filters``).
        people_clauses = filter_groups.get(PEOPLE_FILTER_KEY)
        record_level = people_clauses is not None

        # A selection below app level. The permission queries below keep
        # seeing app ids only: the apps the selection touches.
        selection: SelectionScope | None = None
        scopes: list[SelectionScope] = []
        if scope_request:
            resolved = await self._resolve_selection(user_id, org_id, filters, scope_request)
            if isinstance(resolved, dict):
                return early(resolved)
            selection, scopes = resolved
            if selection is not None:
                filters = {k: v for k, v in filters.items() if k not in CONTAINER_SCOPE_FILTER_KEYS}
                filters["apps"] = sorted(selection.connector_ids)

        if people_clauses is not None and (people_clauses or not isinstance(people_clauses, list)):
            # The record-filter engine is the only way a search under people is answered (a malformed value too: its
            # people lookup refuses it as an invalid filter). On a caller's behalf the caller's own access check on
            # each copy bounds it, whether or not publications are on, and with publications on the caller's own
            # enumerated copies too (people admit nothing published: ``_publication_scope``).
            caller_key: str | None = None
            delegated = bool(caller_user_id) and caller_user_id != user_id
            try:
                publication_scope = await self._publication_scope(
                    user_id, org_id, caller_user_id, filters, time_range, record_level=True,
                )
                caller_copies = _caller_copies(publication_scope.caller_own) if publication_scope is not None else None
                if delegated:
                    caller = await self._get_user_cached(caller_user_id, org_id)
                    caller_key = str((caller or {}).get("_key") or (caller or {}).get("id") or "")
            except Exception as exc:  # an unreadable bound is an outage, never "no bound"
                log_failure(self.logger, "search.access_unreadable", exc, include_error_text=False)
                return early(self._create_empty_response(
                    PERMISSION_CHECK_UNAVAILABLE_MESSAGE, Status.PERMISSION_CHECK_UNAVAILABLE
                ))
            return await self._engine_scope(
                user_id, org_id, filters, selection, scopes, time_range, people_clauses,
                token_user_id=people_self_user_id or caller_user_id or user_id, entity_filters=entity_filters,
                virtual_record_ids_from_tool=virtual_record_ids_from_tool, caller_copies=caller_copies,
                caller_key=caller_key, caller_checked=delegated,
            )

        published_via: dict[str, Publication] = {}
        # An entity filter reads the map beyond the pinned ids (its "too broad" count), so it keeps the whole map.
        pinned = virtual_record_ids_from_tool if entity_filters is None else None
        fallback_on = narrow_access_fallback_enabled()
        memo_key = narrow_access_memo.key(org_id, user_id, filters)
        # A search with people always takes the record-id path, so the route memo is neither read nor
        # written for it: a filtered search never shares an entry with an unfiltered one.
        remembered = fallback_on and not record_level and narrow_access_memo.is_narrow(memo_key)
        try:
            publication_scope = _PublicationScope(beside_own.published, None) if beside_own is not None else (
                await self._publication_scope(
                    user_id, org_id, caller_user_id, filters, time_range,
                    record_level=record_level,
                )
            )
            if published_apart is not None and publication_scope is not None and publication_scope.caller_own is None:
                published_apart.update(publication_scope.published)
                publication_scope = None
            if beside_own is not None:
                remembered = False
                containers = None
                accessible_virtual_id_to_record_id = {
                    **{key: disclosed[0] for key, disclosed in beside_own.published.items()}, **beside_own.own,
                }
                published_via = {
                    key: disclosed[1] for key, disclosed in beside_own.published.items() if key not in beside_own.own
                }
                user = await self._get_user_cached(user_id, org_id)
            elif publication_scope is not None:
                # The exact record-id path: the publication union (or the caller's bound) is built up
                # front, so the narrow-access memo, which only picks a route for own access, has no say.
                remembered = False
                containers = None
                accessible_virtual_id_to_record_id, user, published_via = (
                    await self._resolve_published_scope(
                        user_id, org_id, filters, time_range, publication_scope,
                        record_level=record_level,
                    )
                )
            else:
                try:
                    containers, accessible_virtual_id_to_record_id, user = (
                        await self._resolve_search_scope(
                            user_id, org_id, filters, time_range, prefer_record_ids=remembered,
                            record_level=record_level, pinned_virtual_record_ids=pinned,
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
                    log_failure(self.logger, "search.remembered_scope_unreadable", exc, include_error_text=False)
                    containers, accessible_virtual_id_to_record_id, user = (
                        await self._resolve_search_scope(
                            user_id, org_id, filters, time_range,
                            record_level=record_level, pinned_virtual_record_ids=pinned,
                        )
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
                        await self._resolve_search_scope(
                            user_id, org_id, filters, time_range,
                            record_level=record_level, pinned_virtual_record_ids=pinned,
                        )
                    )
        except PermissionVerificationUnavailableError as exc:
            log_failure(self.logger, "search.access_unreadable", exc, include_error_text=False)
            return early(self._create_empty_response(
                PERMISSION_CHECK_UNAVAILABLE_MESSAGE, Status.PERMISSION_CHECK_UNAVAILABLE
            ))
        use_containers = containers is not None
        if use_containers and record_level:
            # No container carries a person or a type: a container search here would answer unfiltered.
            self.logger.error("search.record_predicate_on_container_path org_id=%s", org_id)
            return early(self._create_empty_response(
                PERMISSION_CHECK_UNAVAILABLE_MESSAGE, Status.PERMISSION_CHECK_UNAVAILABLE
            ))
        trace_path = ("container" if use_containers else "record_id", remembered)
        # The connectors this search reached, on either path: what a notice may be about.
        notice_apps = await self._notice_apps(
            await self._notice_app_ids(containers, user, org_id, filters), user_id, org_id
        )
        if use_containers and access_status.notices(notice_apps, empty=True):
            # The containers can be a few searches old (kept for the turn): name only what this person reaches now.
            reached = await self._notice_app_ids(None, user, org_id, filters)
            notice_apps = [a for a in notice_apps if str(a.get("id") or a.get("_key")) in reached]

        def nothing_found(message: str, status: Status = Status.ACCESSIBLE_RECORDS_NOT_FOUND) -> Scope:
            response = self._create_empty_response(message, status)
            notices = access_status.notices(notice_apps, empty=True)
            if notices:
                response["accessNotices"] = notices
            return early(response, notices)

        # Under container scoping the accessible map is not built up front —
        # it is the *output* of adjudicating what the search returned. So
        # "reaches nothing" is a property of the containers instead.
        #
        # warning, not error, on both legs: #3254 downgraded this for the
        # record-id path because a user who reaches nothing is not a system
        # fault. The container leg states the same condition, so it matches.
        if use_containers and containers.is_empty:
            self.logger.warning(f"No accessible containers for user {user_id} and org {org_id}")
            return nothing_found(ACCESSIBLE_RECORDS_NOT_FOUND_MESSAGE)

        def no_records() -> Scope:
            self.logger.warning(f"No accessible documents found for user {user_id} and org {org_id}")
            return nothing_found(ACCESSIBLE_RECORDS_NOT_FOUND_MESSAGE)

        if not use_containers and not accessible_virtual_id_to_record_id:
            return no_records()

        # Under people every later decision reads only what the reader may read (``checked``): the
        # enumerated map admits a RESTRICTED page to every member of its space, and a page counted in a match, a
        # "too broad" count, an empty-map answer or the vector top-k would tell whether such a page exists.
        reader_checked: dict[str, str] | None = None
        scope_map = accessible_virtual_id_to_record_id
        if record_level:
            try:
                reader_checked = await self._reader_checked(
                    accessible_virtual_id_to_record_id, user, org_id, filters, scopes, published_via,
                    caller_user_id=caller_user_id if publication_scope is not None
                    and publication_scope.caller_own is not None else None,
                )
            except Exception as exc:
                log_failure(self.logger, "search.reader_check_failed", exc, include_error_text=False)
                return early(self._create_empty_response(
                    PERMISSION_CHECK_UNAVAILABLE_MESSAGE, Status.PERMISSION_CHECK_UNAVAILABLE
                ))
            if not reader_checked:
                return no_records()
            scope_map = dict(reader_checked)

        # The entity filter runs inside the permission scope. Under people it reads ``checked``, so
        # neither its match nor "too broad" depends on a record this user cannot read; otherwise it reads the
        # enumerated map, whose hits are checked after the search.
        entity_filtered = False

        def nothing_matched(message: str) -> Scope:
            # As the search's own empty answer says it once the entity filter has narrowed the scope.
            return nothing_found(ENTITY_FILTER_NO_MATCH_MESSAGE if entity_filtered else message, Status.EMPTY_RESPONSE)

        if entity_filters is not None:
            entity_vids, early_response = await self._entity_filter_virtual_ids(
                org_id, user_id, entity_filters, filters, time_range,
                None if use_containers else scope_map,
                record_exact=record_level,
            )
            if early_response is not None:
                return early(early_response)
            if entity_vids is not None:
                entity_filtered = True
                virtual_record_ids_from_tool = _narrow_virtual_ids(virtual_record_ids_from_tool, entity_vids)
                if not virtual_record_ids_from_tool:
                    return nothing_matched(ENTITY_FILTER_NO_MATCH_MESSAGE)

        # A people filter never reaches here: the engine answers it above. An empty people list names no one and narrows
        # nothing, but keeps the record-level scope.
        people_filtered = False

        if reader_checked is not None:
            if virtual_record_ids_from_tool is not None:
                reader_checked = {v: reader_checked[v] for v in virtual_record_ids_from_tool if v in reader_checked}
            if not reader_checked:
                return nothing_matched(NO_RELEVANT_DOCUMENTS_MESSAGE)

        return frozen_scope(
            filters=filters, selection=selection, scopes=scopes, containers=containers,
            # Under people the deciders, never the smallest enumerated copy (which may be unreadable).
            use_containers=use_containers, accessible=scope_map if record_level else accessible_virtual_id_to_record_id,
            user=user, published_via=published_via, publication_scope=publication_scope, notice_apps=notice_apps,
            record_level=record_level, entity_filtered=entity_filtered,
            people_filtered=people_filtered, narrowed_tool_vrids=virtual_record_ids_from_tool,
            memo_key=memo_key, trace_path=trace_path, checked=reader_checked,
        )

    async def _engine_scope(
        self,
        user_id: str,
        org_id: str,
        filters: dict[str, Any],
        selection: SelectionScope | None,
        scopes: Sequence[SelectionScope],
        time_range: dict[str, int] | None,
        people_clauses: list[dict],
        *,
        token_user_id: str,
        entity_filters: Any,  # noqa: ANN401
        virtual_record_ids_from_tool: list[str] | None,
        caller_copies: frozenset[str] | None = None,
        caller_key: str | None = None,
        caller_checked: bool = False,
    ) -> Scope:
        """``allowed_scope`` under people, through the record-filter engine (``record_filter.engine``): the matches
        are found from the people's own records, never by enumerating what the reader can read. Each vrid is decided by
        the smallest copy that passes the enumeration's conditions (connectors, metadata filters, dates) and every
        people clause, and that the reader may read. Past ``RECORD_FILTER_K`` readable matches: too broad. Run out of
        time: the generic timed-out error, never a part."""
        trace_path: tuple[str, bool] = ("record_id", False)

        def early(response: dict[str, Any], notices: Sequence[dict[str, str]] = ()) -> Scope:
            return frozen_scope(early=response, early_notices=notices, trace_path=trace_path)

        def unavailable() -> Scope:
            return early(self._create_empty_response(PERMISSION_CHECK_UNAVAILABLE_MESSAGE, Status.PERMISSION_CHECK_UNAVAILABLE))

        if not org_id or not token_user_id:
            self.logger.error("search.people_filter_identity_missing")
            return unavailable()
        bound = org_context.bound_org_id()
        if bound is not None and bound != org_id:
            self.logger.error("search.people_filter_org_mismatch org_id=%s", org_id)
            return unavailable()
        try:
            with nullcontext() if bound is not None else org_context.for_org(org_id, job="search.people_filter"):
                # Every read that builds the engine's input runs under the engine's own deadline.
                deadline = Deadline()
                excluded = await deadline.within(self._excluded_demo_apps(user_id, org_id))
                user = await deadline.within(self._get_user_cached(user_id, org_id))
                user_key = str((user or {}).get("_key") or (user or {}).get("id") or "")
                if not user_key:
                    return unavailable()
                notice_apps = await deadline.within(self._notice_apps(
                    await deadline.within(self._notice_app_ids(None, user, org_id, filters)), user_id, org_id,
                ))
                try:
                    refs = await deadline.within(resolve_people_refs(
                        self.graph_provider, org_id=org_id, user_id=token_user_id, clauses=people_clauses,
                    ))
                except ValueError:
                    return early(self._create_empty_response(PEOPLE_FILTER_INVALID_MESSAGE, Status.INVALID_FILTER))
                matched: dict[str, str] = {}
                if refs is not None:
                    ready = bool(await deadline.within(self.graph_provider.record_filter_indexes_ready()))
                    engine = Engine(self.graph_provider, await deadline.within(engine_input(
                        self.graph_provider, org_id=org_id, user_key=user_key,
                        kinds=[PeopleKind(PeopleSpec.from_ref(ref)) for ref in refs],
                        filters=filters, time_range=time_range, scopes=scopes, excluded=excluded, user_id=user_id,
                        indexes_ready=ready, caller_copies=caller_copies, caller_key=caller_key,
                    )), deadline=deadline)
                    matched = await engine.run()
                entity_answer: tuple[list[str] | None, dict[str, Any] | None] = (None, None)
                if matched and entity_filters is not None:
                    # Inside the org binding and the engine's deadline, over the readable matches only: no org-wide
                    # lookup whose cost or failure could depend on records the reader cannot read.
                    entity_answer = await deadline.within(self._entity_filter_virtual_ids(
                        org_id, user_id, entity_filters, filters, time_range, matched, record_exact=True, within_only=True,
                    ))
        except RecordFilterTooBroad:
            return early(self._create_empty_response(TOO_BROAD_MESSAGE, Status.INVALID_FILTER))
        except RecordFilterTimedOut:
            self.logger.warning("search.record_filter_timed_out org_id=%s", org_id)
            return early(self._create_empty_response(SEARCH_TIMED_OUT_MESSAGE, Status.SEARCH_TIMED_OUT))
        except PermissionVerificationUnavailableError as exc:
            log_failure(self.logger, "search.people_filter_unavailable", exc, include_error_text=False)
            return unavailable()
        except Exception as exc:  # a failed graph read is an outage, never "no match"
            log_failure(self.logger, "search.people_filter_unavailable", exc, include_error_text=False)
            return unavailable()

        entity_filtered = False

        def nothing_matched() -> Scope:
            response = self._create_empty_response(
                ENTITY_FILTER_NO_MATCH_MESSAGE if entity_filtered else NO_RELEVANT_DOCUMENTS_MESSAGE, Status.EMPTY_RESPONSE,
            )
            notices = access_status.notices(notice_apps, empty=True)
            if notices:
                response["accessNotices"] = notices
            return early(response, notices)

        if not matched:
            return nothing_matched()
        if entity_filters is not None:
            entity_vids, early_response = entity_answer
            if early_response is not None:
                return early(early_response)
            if entity_vids is not None:
                entity_filtered = True
                virtual_record_ids_from_tool = _narrow_virtual_ids(virtual_record_ids_from_tool, entity_vids)
                if not virtual_record_ids_from_tool:
                    return nothing_matched()
        virtual_record_ids_from_tool = _narrow_virtual_ids(virtual_record_ids_from_tool, sorted(matched))
        checked = {v: matched[v] for v in virtual_record_ids_from_tool if v in matched}
        if not checked:
            return nothing_matched()
        return frozen_scope(
            filters=filters, selection=selection, scopes=scopes, containers=None, use_containers=False,
            accessible=matched, user=user, published_via={}, publication_scope=None, notice_apps=notice_apps,
            record_level=True, entity_filtered=entity_filtered, people_filtered=True,
            narrowed_tool_vrids=virtual_record_ids_from_tool, memo_key=narrow_access_memo.key(org_id, user_id, filters),
            trace_path=trace_path, checked=checked, caller_checked=caller_checked, people_refs=tuple(refs or ()),
        )

    async def _reader_checked(
        self,
        allowed: dict[str, str],
        user: dict[str, Any] | None,
        org_id: str,
        filters: dict[str, Any],
        scopes: Sequence[SelectionScope],
        published_via: Mapping[str, Publication],
        *,
        caller_user_id: str | None,
    ) -> dict[str, str]:
        """vrid -> the record that decides it, for the vrids of ``allowed`` (a ``_RecordCopies``) with a readable copy.
        Every later decision (people, entity, the vector query, the citation, the order) reads that record. A record
        only a publication admits is kept as enumerated: it is decided apart. Raises
        ``PermissionVerificationUnavailableError`` when the reader has no graph key, the copies are missing or a check
        cannot answer.

        Several records can share a virtual record id. The decider must not depend on a record the reader cannot
        read, so it is chosen from the copies alone, never from the one the enumeration happened to name:
          - the candidates are every record of the vrid that passed the whole enumeration (selection, scope,
            metadata filters, the demo exclusion, dates, not internal);
          - each is checked for the reader, by record, in this search's scopes and requested connectors (indexed,
            not a placeholder); delegated, for the caller too;
          - the smallest record id that passed decides; with none, the vrid is dropped."""
        user_key = ((user or {}).get("_key") or (user or {}).get("id")) or ""
        copies = getattr(allowed, "copies", None)
        if not user_key or copies is None:
            raise PermissionVerificationUnavailableError()
        connector_ids = requested_scope_ids(filters)
        own = sorted(v for v in allowed if v not in published_via)
        if any(not copies.get(v) for v in own):
            raise PermissionVerificationUnavailableError()
        readable: set[str] = set()
        for batch in _batches_of_records(own, copies):
            records = sorted({r for v in batch for r in copies[v]})
            check = await search_trace.watch_check(self.graph_provider.check_access(
                user_key, org_id, node_ids=records, indexed_only=True,
                connector_ids=frozenset(connector_ids) if connector_ids is not None else None,
                scopes=scopes,
            ), batch, form="node", nodes=records)
            passed = (check.node_ids_in_scope - check.placeholder_ids) & frozenset(records)
            search_trace.note_access_check(
                batch, _deciders(batch, copies, passed), form="node", nodes=records,
            )
            readable |= passed
        if caller_user_id is not None:
            readable = await self._caller_reads_records(
                {v: tuple(r for r in copies[v] if r in readable) for v in own}, caller_user_id, org_id,
            )
        permitted = _deciders(own, copies, readable)
        permitted.update({v: allowed[v] for v in allowed if v in published_via})
        return permitted

    async def _caller_reads_records(
        self, candidates: Mapping[str, tuple[str, ...]], caller_user_id: str, org_id: str,
    ) -> set[str]:
        """The records of ``candidates`` (vrid -> the reader's readable copies) the caller may read too, by record: a
        copy only the reader may read never decides a delegated search (see ``_reader_checked``)."""
        candidates = {v: ids for v, ids in candidates.items() if ids}
        if not candidates:
            return set()
        nodes = sorted({r for ids in candidates.values() for r in ids})
        caller = await search_trace.watch_check(
            self._get_user_cached(caller_user_id, org_id), candidates, via="caller", form="node", nodes=nodes, issued=False,
        )
        caller_key = (caller.get("_key") or caller.get("id")) if caller else None
        if not caller_key:
            search_trace.note_access_check(candidates, (), via="caller", form="node", nodes=nodes, issued=False)
            return set()
        kept: set[str] = set()
        for batch in _batches_of_records(sorted(candidates), candidates):
            records = sorted({r for v in batch for r in candidates[v]})
            check = await search_trace.watch_check(self.graph_provider.check_access(
                caller_key, org_id, node_ids=records, indexed_only=True,
            ), batch, via="caller", form="node", nodes=records)
            passed = (check.node_ids - check.placeholder_ids) & frozenset(records)
            search_trace.note_access_check(
                batch, _deciders(batch, candidates, passed), via="caller", form="node", nodes=records,
            )
            kept |= passed
        return kept

    @_announced("semantic")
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
        people_self_user_id: str | None = None,
        scope_flights: ScopeFlights | None = None,
        code_vector_scope: str | None = None,
        cache_pin: list[str] | None = None,
        call_id: str | None = None,
        admission_sink: list[SearchAdmission] | None = None,
        evidence_for: str | None = None,
        *,
        exact: bool = False,
        hosted_rerank: bool = True,
        dense_wait_seconds: float | None = None,
        dense_by: float | None = None,
    ) -> dict[str, Any]:
        """Perform semantic search on records the given user may access (graph permission checks).

        ``caller_user_id``: whom the search answers when ``user_id`` is not them (a service-account agent
        retrieving as its creator). With knowledge publications on it bounds the creator's scope (D21).
        ``people_self_user_id``: the token user, the only person ``self`` in ``filters.people`` names. A
        service-account agent searches as its own identity (``user_id``), yet ``self`` is still the person asking.
        ``scope_flights``: the tool call's shared scope computations; a search with people takes its scope
        from there, so other searches of the call under the same filters read the same map (``allowed_scope``).

        ``cache_pin``: a cache's pin on the hits, carried on the search's ``SearchAdmission`` apart from the
        caller's own narrowing. ``call_id``: names this call to ``edition_services.review_search``.
        ``admission_sink``: a caller that reviews what its calls found gets this search's ``SearchAdmission``
        appended to it once the search has admitted its hits (one per chunk of a chunked narrowing).

        ``code_vector_scope``: ``"summary"`` leaves a code file's unit, class and residue points out of this
        search, so only its record-summary point can match (every other record is searched as before).
        ``"units"`` or None changes nothing. It only narrows: access is decided as it always was.

        ``exact``: every vector request scans the points its filter admits exactly (``HybridSearchRequest.exact``), so the dense order
        depends only on those points and the query. For a search narrowed to a set of virtual records small enough for the store's exact
        scan (``IVectorDBService.exact_search_max_points``); a store that cannot scan them exactly answers with an error, never
        approximately.

        ``evidence_for``: the question the results will be evidence for (the chat path). In a Private mode the
        search then returns the first stage's readable passages and, under ``evidencePlan``, how the context
        builder is to rerank and cut them; elsewhere it changes nothing.
        ``hosted_rerank``: False from a caller that will not use the standard mode's rerank plan (a search over
        several sources, one call each), so no such plan is made and the search fetches only what was asked for.

        ``dense_wait_seconds``: how long the query's dense embed may take. Past it the same search runs its sparse leg only (same
        filter and access check, the sparse vector computed in this process) and the answer carries ``sparseOnly``: a ranking by the
        question's words, never by its meaning. A store that keeps no sparse vectors, or a question with no word its sparse index keeps,
        answers ``search_timed_out`` with ``denseLate`` instead. None: the search waits for the dense vector as it always did.
        ``dense_by``: with it, the moment (``time.monotonic``) that wait ends at the latest, so a caller with a deadline keeps time to search.

        An edition's narrowing whose ids do not fit one query (``VectorNarrowing.chunks``) makes this run the search once per chunk, inside one deadline
        (``NARROWING_REQUEST_SECONDS``), and merge the answers; each chunk is a full search under the same permission filter.

        For a reader searching as themselves, their own access keeps its container filter, whatever its size. What is
        published to them is found by a second search over the records of that answer and the published ones together
        (``_BesideOwn``). It says at which places the published passages belong; the own answer keeps its order, and
        ``limit`` counts matches. No second search when nothing is published to them, or the first one was refused.
        shortcut: one search after the other, as the second needs the first one's records."""
        args = (queries, user_id, org_id, filter_groups, limit, virtual_record_ids_from_tool)
        opts = {"knowledge_search": knowledge_search, "time_range": time_range, "caller_user_id": caller_user_id,
                "people_self_user_id": people_self_user_id, "scope_flights": scope_flights,
                "code_vector_scope": code_vector_scope, "cache_pin": cache_pin, "call_id": call_id,
                "admission_sink": admission_sink,
                # Only when set, so a search without them makes the calls it always made.
                **({"evidence_for": evidence_for} if evidence_for else {}), **({"exact": True} if exact else {}),
                **({} if hosted_rerank else {"hosted_rerank": False}),
                **({} if dense_wait_seconds is None else {"dense_wait_seconds": dense_wait_seconds}),
                **({} if dense_by is None else {"dense_by": dense_by})}
        started = time.monotonic()
        published: PublishedMap = {}
        own = await self._search_in_chunks(args, {**opts, "_published_apart": published})
        if not published or is_refusal(own):
            return own
        beside = _BesideOwn(found_records(own), published)
        if dense_wait_seconds is not None:
            # One wait for both searches: a vector that did come is cached, and needs none.
            waited_until = started + dense_wait_seconds
            opts["dense_by"] = waited_until if dense_by is None else min(waited_until, dense_by)
        try:
            joint = await self._search_in_chunks(args, {**opts, "_beside_own": beside})
        except _STORE_FAILURES as exc:
            if own.get("status") != Status.SUCCESS.value:
                raise
            log_failure(self.logger, "search.published_failed", exc, include_error_text=False)
            joint = None
        size = DEFAULT_SEARCH_LIMIT if limit is None else limit
        if (evidence := own.get("evidencePlan")) is not None:
            size = max(size, evidence.search_limit)
        return join_published(own, joint, size)

    async def _search_in_chunks(self, args: tuple[Any, ...], opts: dict[str, Any]) -> dict[str, Any]:
        """One search, run once per chunk of an edition's narrowing (``search_with_filters``)."""
        started = time.monotonic()
        sink = _ChunkSink()
        limit = args[4]
        dense_wait_seconds, dense_by = opts.get("dense_wait_seconds"), opts.get("dense_by")
        deadline = started + _NARROWING_REQUEST_SECONDS
        # The first chunk runs inside the same deadline as the others, but only once the narrowing is known to be chunked (the sink says so):
        # a search without chunks keeps its own timing.
        first_run = spawn_in_request(
            self._search_with_filters_once(*args, **opts, _chunk_sink=sink, _deadline=deadline), name="narrowing-first-chunk",
        )
        chunked = spawn_in_request(sink.chunked.wait(), name="narrowing-chunked")
        try:
            await asyncio.wait({first_run, chunked}, return_when=asyncio.FIRST_COMPLETED)
            if not first_run.done():
                await asyncio.wait({first_run}, timeout=max(deadline - time.monotonic(), 0.0))
        finally:
            chunked.cancel()
            if not first_run.done():
                first_run.cancel()
                await asyncio.gather(first_run, return_exceptions=True)
        if first_run.cancelled():
            # The first chunk did not finish inside the deadline: the search was cut, not empty, and the answer says so.
            return {**self._create_empty_response(
                "The search did not finish in time. Please try again.", Status.EMPTY_RESPONSE,
            ), "narrowingIncomplete": True}
        first = first_run.result()
        plan = sink.get("narrowing")
        if plan is None:
            return first
        size = DEFAULT_SEARCH_LIMIT if limit is None else limit
        if dense_wait_seconds is not None:
            # One wait for the whole search: once the first chunk waited it out, the others rank by words at once. A vector that
            # did come is cached, and needs no wait.
            waited_until = started + dense_wait_seconds
            opts["dense_by"] = waited_until if dense_by is None else min(waited_until, dense_by)
        answers = [first]
        cut = False
        rest = plan.alternatives[1:] if plan.alternatives else [dataclasses.replace(plan, values=chunk, chunks=[]) for chunk in plan.chunks[1:]]
        for narrowing in rest:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                cut = True
                break
            try:
                answers.append(await asyncio.wait_for(
                    self._search_with_filters_once(*args, **opts, _narrowing=narrowing, _deadline=deadline), timeout=remaining,
                ))
            except asyncio.TimeoutError:
                cut = True                              # one slow chunk is bounded by what is left of the deadline
                break
        # The first stage's depth, as each run widened its own limit to it: the reranker is to see every readable passage found.
        evidence = next((a["evidencePlan"] for a in answers if a.get("evidencePlan") is not None), None)
        if evidence is not None:
            size = max(size, evidence.search_limit)
        merged = merge_chunk_responses(answers, size, incomplete=cut)
        candidates = candidate_virtual_ids(answers, _NARROWING_FUSE_CANDIDATES)
        # Only a record-level narrowing can be fused by the records the chunks found; any other key would lose its own condition. Alternatives are fused too:
        # each of their keys is a field every point of a virtual record carries alike (see VectorNarrowing.alternatives), so the points of the records they
        # found all meet the alternative that found them.
        if candidates is None or (plan.key != "virtualRecordId" and not plan.alternatives) or merged.get("status") != Status.SUCCESS.value:
            return merged
        # The chunks' scores do not compare when the fusion is rank based: the records they found are searched ONCE together, so the dense and the sparse ranks are
        # fused over all of them in one query (the one-query answer).
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {**merged, "narrowingIncomplete": True}
        try:
            final = await asyncio.wait_for(
                self._search_with_filters_once(
                    *args, **opts, _narrowing=dataclasses.replace(plan, key="virtualRecordId", values=candidates, chunks=[], alternatives=[]),
                    _deadline=deadline,
                ), timeout=remaining,
            )
        except asyncio.TimeoutError:
            return {**merged, "narrowingIncomplete": True}
        if is_storage_outage(final):
            # The fusing search could read none of its matches: the chunks' answer stands, said to be incomplete.
            return join_flags(merged, final)
        if final.get("status") != Status.SUCCESS.value:
            return join_flags(merged, final) if final.get("status") in (Status.EMPTY_RESPONSE.value, Status.ACCESSIBLE_RECORDS_NOT_FOUND.value) else final
        return join_flags(final, merged)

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
        people_self_user_id: str | None = None,
        scope_flights: ScopeFlights | None = None,
        code_vector_scope: str | None = None,
        cache_pin: list[str] | None = None,
        call_id: str | None = None,
        admission_sink: list[SearchAdmission] | None = None,
        evidence_for: str | None = None,
        exact: bool = False,
        hosted_rerank: bool = True,
        dense_wait_seconds: float | None = None,
        dense_by: float | None = None,
        _narrowing: VectorNarrowing | None = None,
        _chunk_sink: dict[str, Any] | None = None,
        _deadline: float | None = None,
        _published_apart: PublishedMap | None = None,
        _beside_own: _BesideOwn | None = None,
    ) -> dict[str, Any]:
        """One search; ``_narrowing`` stands in for the one ``edition_services`` gives, and ``_chunk_sink`` receives a chunked narrowing (this run takes its first chunk).
        ``_deadline``: the chunked narrowing's, on ``review_clock``; a run under it ends its review before it."""
        call_id = call_id or uuid.uuid4().hex
        review: _ReviewRun | None = None

        try:
            # Get accessible records
            if not self.graph_provider:
                raise ValueError("GraphProvider is required for permission checking")

            # Never a mixed answer: until every symbol point of the indexed code files is marked, a code file would be cut to its summary in
            # some answers and not in others. Nothing is searched.
            if code_vector_scope == "summary" and not await symbol_units_marked(self.config_service):
                return self._create_empty_response(CODE_SCOPE_NOT_READY_MESSAGE, Status.CODE_VECTOR_SCOPE_NOT_READY)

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
            # Without a limit no hosted plan is made (``evidence_plan_for``); a Private mode's plan does not read it.
            plan_limit = limit if hosted_rerank else None
            evidence_plan = await self.evidence_plan(org_id, evidence_for, plan_limit) if evidence_for else None
            if evidence_plan is not None:
                # The first stage is a count of readable passages: the permission filter below fills it.
                limit = max(limit, evidence_plan.search_limit)

            filter_groups = filter_groups or {}

            # Extract KB IDs for response metadata
            kb_ids = filter_groups.get('kb', None) if filter_groups else None

            scope = await self.scope_for(
                user_id, org_id, filter_groups, scope_flights,
                virtual_record_ids_from_tool=virtual_record_ids_from_tool, time_range=time_range,
                caller_user_id=caller_user_id, people_self_user_id=people_self_user_id,
                published_apart=_published_apart, beside_own=_beside_own,
            )
            if scope.trace_path is not None:
                search_trace.note_path(scope.trace_path[0], memo=scope.trace_path[1])
            if scope.early is not None:
                if scope.early_notices:
                    degraded_notice.note_access(list(scope.early_notices))
                return dict(scope.early)
            # Copied: a scope may be shared with another search, and this search changes its maps as hits are checked.
            filters = dict(scope.filters)
            selection, scopes = scope.selection, list(scope.scopes)
            containers, use_containers = scope.containers, scope.use_containers
            accessible_virtual_id_to_record_id = dict(scope.accessible)
            if scope.checked is not None:
                # Under people the vector query runs over what the reader may read, not the enumeration.
                accessible_virtual_id_to_record_id = dict(scope.checked)
            user = scope.user
            published_via = dict(scope.published_via)
            publication_scope = scope.publication_scope
            caller_checked = scope.caller_checked
            notice_apps = list(scope.notice_apps)
            entity_filtered, people_filtered = scope.entity_filtered, scope.people_filtered
            virtual_record_ids_from_tool = (
                list(scope.narrowed_tool_vrids) if scope.narrowed_tool_vrids is not None else None
            )
            memo_key = scope.memo_key
            plan = _QueryPlan(exact=exact, dense_wait=dense_wait_seconds, dense_by=dense_by)
            plan.fill_after_check = evidence_plan is not None
            plan.access_apps = notice_apps
            plan.access_notices = access_status.notices(notice_apps)
            degraded_notice.note_access(plan.access_notices)

            def empty(message: str, status: Status) -> dict[str, Any]:
                if entity_filtered and status in (Status.EMPTY_RESPONSE, Status.ACCESSIBLE_RECORDS_NOT_FOUND):
                    message, status = ENTITY_FILTER_NO_MATCH_MESSAGE, Status.EMPTY_RESPONSE
                elif people_filtered and status == Status.ACCESSIBLE_RECORDS_NOT_FOUND:
                    # Narrowed by people, nothing left is a search that matched nothing.
                    message, status = NO_RELEVANT_DOCUMENTS_MESSAGE, Status.EMPTY_RESPONSE
                response = self._create_empty_response(message, status)
                incomplete = plan.incomplete_notice()
                if incomplete:
                    # Nothing matched where the search ran; that is not the same
                    # as nothing matching.
                    response["message"] = f"{incomplete} {message}"
                    response["searchIncomplete"] = incomplete
                if _STORAGE_UNAVAILABLE in plan.degraded_reasons:
                    response[degraded_notice.STORAGE_INCOMPLETE_FLAG] = True
                if plan.degraded:
                    response["searchDegraded"] = True
                if plan.narrowing_incomplete:
                    response["narrowingIncomplete"] = True
                if plan.sparse_only:
                    response["sparseOnly"] = True
                # Nothing found: a syncing connector is now worth saying, whatever its history.
                notices = access_status.notices(plan.access_apps, empty=True)
                if notices:
                    degraded_notice.note_access(notices)
                    response["accessNotices"] = notices
                return response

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
            # The scope's own selection request (as ``allowed_scope`` reads it), where an edition's keys ride.
            scope_request = {group: ids for group, ids in filter_groups.items() if group in _SELECTION_REQUEST_KEYS}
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
                        # The whole narrowing's flag marks the first answer (every answer's flag reaches the merged one); it is not folded into the first
                        # alternative, whose own condition must stay as it is: an incomplete condition that names nothing is not applied at all.
                        whole_incomplete = narrowing.incomplete
                        narrowing = narrowing.alternatives[0] if narrowing.alternatives else dataclasses.replace(narrowing, values=narrowing.chunks[0], chunks=[])
                plan.narrowing_incomplete = bool(narrowing is not None and (narrowing.incomplete or whole_incomplete))
                if narrowing is not None and not narrowing.incomplete and not narrowing.values:
                    # What the edition narrows to names nothing: no vector query, and the answer of a search that matched nothing.
                    return empty(
                        "No relevant documents found for your search query. Try using different keywords or broader search terms.",
                        Status.EMPTY_RESPONSE,
                    )
            admission = SearchAdmission(
                org_id=org_id, user_id=user_id, user_key=user_key, filters=dict(filters),
                time_range=dict(time_range) if time_range else None, scopes=(*scopes, *_narrowing_scopes(narrowing)),
                connector_ids=requested_scope_ids(filters),
                caller_vrids=frozenset(virtual_record_ids_from_tool) if virtual_record_ids_from_tool is not None else None,
                narrowed_vrids=_narrowed_vrids(narrowing), unchecked_narrowing=_narrowing_unchecked(narrowing),
                cache_pin=frozenset(cache_pin) if cache_pin is not None else None,
                entity_filters=filter_groups.get("entityFilters"), strict_scope=bool(filters.get(STRICT_SCOPE_FILTER_KEY)),
                caller_user_id=caller_user_id,
                caller_bound=caller_checked or (publication_scope is not None and publication_scope.caller_own is not None),
                record_exact=scope.checked is not None,
                _service=self,
            )
            admission = (
                admission.on_containers(containers.scope_connector_ids)
                if use_containers
                else admission.on_record_ids(accessible_virtual_id_to_record_id, published_via)
            )

            permission_filter = await self._permission_filter(
                org_id, containers, accessible_virtual_id_to_record_id, virtual_record_ids_from_tool, selection, narrowing,
                code_vector_scope=code_vector_scope,
            )
            if permission_filter is None:
                if containers is None and narrowing is not None and accessible_virtual_id_to_record_id:
                    # The user reads records and the narrowing shares none of them: on the container route this is a search
                    # that matched nothing, so it answers the same here, not "no documents are available to you".
                    return empty(NO_RELEVANT_DOCUMENTS_MESSAGE, Status.EMPTY_RESPONSE)
                return empty(ACCESSIBLE_RECORDS_NOT_FOUND_MESSAGE, Status.ACCESSIBLE_RECORDS_NOT_FOUND)
            filter, scope_virtual_ids = permission_filter
            if use_containers and self._planner is not None and self.vector_db_service.supports_scope_filter:
                plan.scope_filter, plan.served_exact = await self._planner.plan_exact(org_id, user_key)

            record_cut = _record_cut_for(scope_virtual_ids)
            # The search API's first page, varied across sources: the plain
            # search runs as always, and a deeper read supplies candidates for
            # the places a capped source gives up (SEARCH_SOURCE_DIVERSITY).
            # Not under a publication scope: the deeper read checks own access only, and would neither
            # admit what a publication discloses nor hold a delegated search to its caller's access.
            # Beside a reader's own answer it is right: it keeps that answer's variety, and the published hits come from the plain read.
            diversity = (
                active_source_diversity(
                    scope_ids=requested_scope_ids(filters),
                    scope_virtual_ids=scope_virtual_ids,
                )
                if knowledge_search and (publication_scope is None or _beside_own is not None) and not caller_checked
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
                    admission=admission,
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
                            narrowing=narrowing,
                        )
                    except Exception as exc:
                        if _is_symbol_scope_not_ready(exc):
                            raise      # the scope cannot be answered: not a failure the admitted page may stand in for
                        if not search_results:
                            # Nothing was admitted to keep: report the failure as
                            # the record-id path would, never as "no match".
                            if isinstance(exc, PermissionVerificationUnavailableError):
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
                        if isinstance(exc, FilterTooLarge):
                            # The admitted hits stand (a 422 would throw them away), but this fill pass can never run for this
                            # scope: the page may miss what the user reads, and says so.
                            plan.degraded = True
                            plan.degraded_reasons.add("filter_too_large")
                            watch.search_filter_refused()
                            degraded_notice.note("filter_too_large")
                    if replacement is None:
                        search_results, accessible_virtual_id_to_record_id = adjudicated
                    elif replacement.empty_scope:
                        # The record list is empty. No vector query: an empty id
                        # list is dropped by every backend, which would leave an
                        # org-wide search. What the access check admitted stands.
                        plan.degraded, plan.degraded_reasons = kept_partial
                        if not search_results:
                            return empty(ACCESSIBLE_RECORDS_NOT_FOUND_MESSAGE, Status.ACCESSIBLE_RECORDS_NOT_FOUND)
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
                        admission = admission.on_record_ids(replacement.enumerated)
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
                    admitted = await admission.admit(_hit_vrids(search_results))
                    accessible_virtual_id_to_record_id = admitted.records
                    published_via = admitted.published
                    if _beside_own is not None and published_via:
                        # Read before the reader's own search: one withdrawn since then discloses nothing.
                        still = await self._still_published(published_via, user_id, org_id)
                        for vrid in published_via.keys() - still.keys():
                            accessible_virtual_id_to_record_id.pop(vrid, None)
                        published_via = still
                    denied = enumerated.keys() - accessible_virtual_id_to_record_id.keys()
                    if scope.checked is not None:
                        backstop_denied = len(denied & {
                            (result.get("metadata") or {}).get("virtualRecordId")
                            for result in search_results if isinstance(result, dict)
                        })
                        if backstop_denied:
                            # The reader check already ran on every id the query could return: a denial here
                            # means access changed in between, or the two checks disagree.
                            self.logger.warning(
                                "search.checked_hit_denied org_id=%s denied_count=%d", org_id, backstop_denied,
                            )
                    # A denied hit is gone, so all of them denied reads as no match.
                    search_results = [
                        result for result in search_results
                        if not isinstance(result, dict)
                        or (result.get("metadata") or {}).get("virtualRecordId") not in denied
                    ]
                    if plan.fill_after_check:
                        search_results = search_results[:limit]
                except Exception as exc:
                    log_failure(self.logger, "search.hit_check_failed", exc, include_error_text=False)
                    return self._create_empty_response(
                        "Could not verify document permissions right now. "
                        "Please retry shortly.",
                        Status.PERMISSION_CHECK_UNAVAILABLE,
                    )

            # A search that found nothing still admitted its scope: a review may name a record it would admit.
            # What a review is handed is held to the hits the search admitted, when a narrowing no access-check row can
            # show bounds what else it may admit. The search's own later checks (a deeper read) keep the admission itself.
            handed = admission.handed_over(_hit_vrids(search_results))
            if admission_sink is not None:
                admission_sink.append(handed)
            if not search_results:
                self.logger.debug("No search results found")
                return empty(NO_RELEVANT_DOCUMENTS_MESSAGE, Status.EMPTY_RESPONSE)

            under_chunks = _narrowing is not None or (_chunk_sink is not None and _chunk_sink.get("narrowing") is not None)
            # Only the hits this search admitted: a point the store returned outside its own filter is not one.
            review = self._start_review(
                handed,
                [h for h in search_results if isinstance(h, dict) and hit_record_id(h) in accessible_virtual_id_to_record_id],
                call_id, review_clock(),
                not_after=_deadline if under_chunks else None,
            )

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
                        narrowing=narrowing,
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
                    admission=admission,
                    record_exact=scope.checked is not None,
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
            # In ranking order (a set would follow the hash seed), as the map built from these ids is the response's.
            returned_virtual_record_ids = list(dict.fromkeys(
                result["metadata"]["virtualRecordId"]
                for result in search_results
                if result
                and isinstance(result, dict)
                and result.get("metadata")
                and result["metadata"].get("virtualRecordId") is not None
            ))

            self.logger.debug(f"Vector DB returned {len(returned_virtual_record_ids)} unique virtualRecordIds")

            if not returned_virtual_record_ids:
                return empty(ACCESSIBLE_RECORDS_NOT_FOUND_MESSAGE, Status.ACCESSIBLE_RECORDS_NOT_FOUND)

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
                    record_ids_to_fetch, org_id, raise_on_error=True,
                )

            if not fetched_records:
                # Their records were deleted after the vector store matched them: nothing failed.
                log_event(self.logger, "search.records_gone", level=logging.WARNING, records=len(record_ids_to_fetch))
                return empty(ACCESSIBLE_RECORDS_NOT_FOUND_MESSAGE, Status.ACCESSIBLE_RECORDS_NOT_FOUND)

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
                # The link rule reads each record's app; every link of this answer is decided after this.
                await learn_app_types(self.graph_provider, [r.get("connectorId") for r in fetched_records if r])

            record_id_to_record_map = {}
            for r in fetched_records:
                if r:
                    record_id_to_record_map[r["_key"]] = r

            virtual_to_record_map = self._create_virtual_to_record_mapping(fetched_records, returned_virtual_record_ids)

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

            # Id order: it fixes the order the records are fetched in, which must not depend on the process's hash seed (replicas differ).
            unique_record_ids = sorted({r.get("_key") for r in virtual_to_record_map.values() if r}, key=str)

            if not unique_record_ids:
                return empty(ACCESSIBLE_RECORDS_NOT_FOUND_MESSAGE, Status.ACCESSIBLE_RECORDS_NOT_FOUND)
            self.logger.info(f"Unique record IDs count: {len(unique_record_ids)}")

            file_record_ids_to_fetch = []
            mail_record_ids_to_fetch = []
            result_to_record_map = {}  # Map result index to record_id for later URL assignment
            virtual_record_id_to_record = {}
            # Records whose stored content could not be read: they are left out of the page, so they are not listed as found either.
            unreadable_record_ids: set[str] = set()
            new_type_results = []
            final_search_results = []
            # Of those, the records storage could not say about (unknown, not gone): a page with none readable is an outage.
            storage_unknown_record_ids: set[str] = set()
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
                        # A link the record hides, or one that may name folders, is the record's page, for every reader.
                        link = stored_link_fields(record, record_id)
                        weburl = link["webUrl"]
                        if link["hideWeburl"]:
                            # The shared record keeps its own hide flag: later readers apply the same rule to it.
                            record["webUrl"] = weburl
                        result["metadata"]["webUrl"] = weburl
                        result["metadata"]["recordName"] = record.get("recordName")
                        result["metadata"]["previewRenderable"] = record.get("previewRenderable", True)
                        result["metadata"]["hideWeburl"] = link["hideWeburl"]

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
                                    try:
                                        with span("content"):
                                            await get_record(virtual_id, virtual_record_id_to_record, self.blob_store, org_id, virtual_to_record_map)
                                    except StorageDocumentNotFoundError:
                                        # Its stored text is gone (a restored database, a lost file): the other hits still answer.
                                        self.logger.warning("Search left out record %s: its stored content is missing", record_id)
                                        virtual_record_id_to_record[virtual_id] = None
                                        unreadable_record_ids.add(record_id)
                                    except StorageLookupUnavailableError as exc:
                                        # Unknown, not gone: one record's storage outage leaves it out of the page, which says so.
                                        log_failure(self.logger, "search.record_storage_unavailable", exc, level=logging.ERROR,
                                                    include_error_text=False, record_id=record_id)
                                        virtual_record_id_to_record[virtual_id] = None
                                        unreadable_record_ids.add(record_id)
                                        storage_unknown_record_ids.add(record_id)
                                        plan.degraded = True
                                        plan.degraded_reasons.add(_STORAGE_UNAVAILABLE)
                                        degraded_notice.note(_STORAGE_UNAVAILABLE)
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

            location_groups: dict[str, list[str]] = {}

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

                    # A connected app's limit trims the trail to what it shares;
                    # past it, the trail names nothing rather than everything.
                    try:
                        limit_scope = await connection_bound_scope(
                            self.graph_provider, user_key or "", org_id, filter_groups,
                        )
                    except Exception as limit_exc:
                        self.logger.warning("fetch_locations: limit unresolved — %s", error_text(limit_exc))
                        return {}

                    result = await resolve_ancestor_locations(
                        rids,
                        graph_provider=self.graph_provider,
                        org_id=org_id,
                        user_key=user_key or "",
                        record_docs=record_id_to_record_map,
                        connection_limit=limit_scope,
                        trails_out=display_trails,
                        failed_out=display_failed,
                        shown_groups=location_groups,
                    )
                    self.logger.debug(
                        "fetch_locations: %d/%d trails resolved",
                        len(result),
                        len(rids),
                    )
                    return result
                except Exception as loc_exc:
                    self.logger.warning("fetch_locations: skipped — %s", error_text(loc_exc), exc_info=True)
                    return {}

            locations_map: dict[str, str] = {}
            display_trails: dict[str, list] = {}
            display_failed: set[str] = set()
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

                if weburl and not hides_web_url(record.get("hideWeburl"), record.get("connectorName"),
                                                record.get("connectorId")):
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
                        if location_groups.get(rid):
                            vr_entry[LOCATION_GROUP_IDS_KEY] = location_groups[rid]

            # OPTIMIZATION: Get full record documents from Arango using list comprehension
            records = [
                record_id_to_record_map[record_id]
                for record_id in unique_record_ids
                if record_id in record_id_to_record_map and record_id not in unreadable_record_ids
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

            # Equal scores keep the search's order. A hit whose file or mail was fetched is appended after the others,
            # and a section's passages are new objects, so each is placed by its own position in the search, or by
            # the first hit on its record.
            hit_rank = {id(hit): i for i, hit in enumerate(search_results)}
            record_first_hit: dict[Any, int] = {}
            for i, hit in enumerate(search_results):
                if isinstance(hit, dict):
                    record_first_hit.setdefault((hit.get("metadata") or {}).get("virtualRecordId"), i)
            unranked = len(search_results)
            final_search_results = sorted(
                final_search_results,
                key=lambda x: (
                    -(x.get("score") or 0),
                    hit_rank.get(id(x), record_first_hit.get((x.get("metadata") or {}).get("virtualRecordId"), unranked)),
                ),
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
                    admit_ids=_links_admission(filter_groups, scope, self.graph_provider, org_id),
                )
                await attach_provenance(
                    {"searchResults": search_results, "records": records}, graph_provider=self.graph_provider,
                    org_id=org_id, viewer_user_key=user_key, logger=self.logger, trails=display_trails,
                    failed=display_failed,
                )
            # Records in the order of their best passage, then the rest by id: the same list on every replica for the same ranking.
            first_seen: dict[Any, int] = {}
            for result in search_results:
                first_seen.setdefault((result.get("metadata") or {}).get("recordId"), len(first_seen))
            records.sort(key=lambda rec: (first_seen.get(rec.get("_key"), len(first_seen)), str(rec.get("_key"))))
            if storage_unknown_record_ids and not search_results and not records:
                # Nothing readable is left and storage could not say about some of it: an outage, never "nothing matched".
                # The flags let a merge of chunked answers keep the other chunks' results (narrowing_chunks).
                outage = self._create_empty_response(SEARCH_STORAGE_OUTAGE_MESSAGE, Status.STORAGE_UNAVAILABLE)
                outage.update(searchIncomplete=SEARCH_STORAGE_UNAVAILABLE_MESSAGE, searchDegraded=True, storageIncomplete=True)
                return outage
            if search_results or records:
                response_data = {
                    "searchResults": search_results,
                    "records": records,
                    "status": Status.SUCCESS.value,
                    "status_code": 200,
                    "message": (
                        SEARCH_STORAGE_UNAVAILABLE_MESSAGE if storage_unknown_record_ids
                        else "Query processed successfully. Relevant records retrieved."
                    ),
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
                if _STORAGE_UNAVAILABLE in plan.degraded_reasons:
                    response_data[degraded_notice.STORAGE_INCOMPLETE_FLAG] = True
                if plan.degraded:
                    response_data["searchDegraded"] = True
                if plan.narrowing_incomplete:
                    response_data["narrowingIncomplete"] = True
                if plan.sparse_only:
                    response_data["sparseOnly"] = True
                if plan.access_notices:
                    response_data["accessNotices"] = plan.access_notices

                # Add KB filtering info to response if KB filtering was applied
                if kb_ids:
                    response_data["appliedFilters"] = {
                        "kb": kb_ids,
                        "kb_count": len(kb_ids)
                    }

                classify_on_first_use_later(response_data, org_id, self.config_service, self.logger)
                return response_data
            else:
                return empty("No relevant documents found for your search query. Try using different keywords or broader search terms.", Status.EMPTY_RESPONSE)
        except _STORE_FAILURES:
            raise
        except VectorSearchUnavailableError as exc:
            # search_started=false, or a small budget, is a request deadline used up before the store was asked (a slow
            # query embedding), not a store outage.
            self.logger.error(
                "Filtered search could not reach the vector store: %s", error_text(exc),
                extra={
                    "search_started": exc.started,
                    "search_budget_seconds": None if exc.budget_seconds is None else round(exc.budget_seconds, 1),
                },
            )
            return self._create_empty_response(
                _SEARCH_INDEX_FAILURE_MESSAGES[exc.kind], Status.SEARCH_INDEX_UNAVAILABLE,
            )
        except FilterTooLarge as exc:
            log_event(self.logger, "search.filter_too_large", level=logging.WARNING, store=exc.store, values=exc.count, cap=exc.cap)
            watch.search_filter_refused()
            if not SEARCH_CONTAINER_FILTER:
                return self._create_empty_response(RECORD_SCOPE_TOO_LARGE_MESSAGE, Status.RECORD_SCOPE_TOO_LARGE)
            return self._create_empty_response(FILTER_TOO_LARGE_MESSAGE, Status.INVALID_FILTER)
        except FilterFieldNotIndexed as exc:
            if "metadata_unitKind" not in exc.fields:      # any other missing field is the failure it always was
                log_failure(self.logger, "search.failed", exc, include_error_text=False)
                return self._create_empty_response("Unexpected server error during search.", Status.ERROR)
            # A Redis index made before the field existed has not been given it yet (the registry adds it at start): the scope cannot be
            # answered, and is refused as while the marker is unset, not a server error.
            return self._create_empty_response(CODE_SCOPE_NOT_READY_MESSAGE, Status.CODE_VECTOR_SCOPE_NOT_READY)
        except IndexBackfilling:
            # The Redis index is still reading the documents already in it (after a restart or an upgrade): a search that leaves points out
            # by a field it is still filling would drop matches silently, so it is refused, with the answer the not-ready scope gives.
            return self._create_empty_response(CODE_SCOPE_NOT_READY_MESSAGE, Status.CODE_VECTOR_SCOPE_NOT_READY)
        except EmbedderLabelMissingError as exc:
            log_event(self.logger, "search.embedder_label_missing", level=logging.ERROR, collection=exc.collection,
                      repair_command=REPAIR_COMMAND)
            return self._create_empty_response(EMBEDDER_LABEL_MISSING_MESSAGE, Status.SEARCH_INDEX_UNAVAILABLE)
        except EmbedderMismatchError:
            self.logger.error("search.embedder_mismatch", extra={"org_id": org_id})
            return self._create_empty_response(EMBEDDER_MISMATCH_MESSAGE, Status.SEARCH_INDEX_UNAVAILABLE)
        except VectorDBEmptyError:
            # A new org with nothing indexed yet; the answer tells the user.
            self.logger.info("search.vector_db_empty")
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
        except LLMUnavailableError as e:
            log_failure(self.logger, "search.failed", e, include_error_text=False)
            return self._create_empty_response(EMBEDDING_UNAVAILABLE_MESSAGE, Status.EMBEDDING_REFUSED)
        except (DenseEmbedLate, SparseLegUnavailable):
            # Either way there is no vector this store can rank by: the dense one is late, or its words alone rank nothing here.
            self.logger.info("search.dense_embed_late", extra={"org_id": org_id})
            return {**self._create_empty_response(SEARCH_TIMED_OUT_MESSAGE, Status.SEARCH_TIMED_OUT), "denseLate": True}
        except ExactSearchRefused as e:
            # A caller that asked for an exact search falls back to its own answer: a refusal, not a server fault.
            self.logger.info("search.exact_refused", extra={"org_id": org_id, "reason": e.reason})
            return {**self._create_empty_response(SEARCH_EXACT_REFUSED_MESSAGE, Status.ERROR), "exactRefused": e.reason}
        except QueryEmbeddingRefusedError as e:
            # The provider's own error is logged, so the line keeps its type; its text is the provider's body.
            log_failure(self.logger, "search.failed", e.__cause__ or e, include_error_text=False)
            return self._create_empty_response(EMBEDDING_REFUSED_MESSAGE, Status.EMBEDDING_REFUSED)
        except QueryEmbeddingTimedOutError as e:
            log_failure(self.logger, "search.failed", e, include_error_text=False)
            return self._create_empty_response(EMBEDDING_TIMED_OUT_MESSAGE, Status.EMBEDDING_TIMED_OUT)
        except QueryEmbeddingUnavailableError as e:
            log_failure(self.logger, "search.failed", e.__cause__ or e, include_error_text=False)
            return self._create_empty_response(EMBEDDING_DOWN_MESSAGE, Status.EMBEDDING_UNAVAILABLE)
        except Exception as e:
            # A query embedding that failed another way lands here too, its text the provider's body.
            log_failure(self.logger, "search.failed", e, include_error_text=False)
            if is_quota_exhausted(e):
                return self._create_empty_response(EMBEDDING_OUT_OF_CREDIT_MESSAGE, Status.EMBEDDING_OUT_OF_CREDIT)
            return self._create_empty_response("Unexpected server error during search.", Status.ERROR)
        finally:
            await self._settle_review(review)

    async def _publication_scope(
        self,
        user_id: str,
        org_id: str,
        caller_user_id: str | None,
        filters: dict[str, list[str]],
        time_range: dict[str, int] | None,
        *,
        record_level: bool = False,
    ) -> _PublicationScope | None:
        """``None``: today's search (publications off, or none disclose anything here to a principal reading
        as itself). For a search on a caller's behalf the caller always bounds it, even with nothing published.
        A search with people (``record_level``) admits nothing published: a publication admits a container,
        and no container carries a person or a type (narrower, never wider)."""
        if not await self.publications.enabled():
            return None
        delegated = bool(caller_user_id) and caller_user_id != user_id
        audience_user = caller_user_id if delegated else user_id
        try:
            principal = await self.publications.principal(audience_user, org_id)
            published = (
                await self.publications.published_map(principal, filters, time_range)
                if principal is not None and not record_level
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
        caller_own = await self._get_accessible_virtual_ids_task(
            audience_user, org_id, filters, self.graph_provider, time_range=time_range,
            exclude_app_ids=await self._excluded_demo_apps(audience_user, org_id),
            copies=record_level,
        )
        return _PublicationScope(published, caller_own)

    async def _resolve_published_scope(
        self,
        user_id: str,
        org_id: str,
        filters: dict[str, list[str]],
        time_range: dict[str, int] | None,
        scope: _PublicationScope,
        *,
        record_level: bool = False,
    ) -> tuple[dict[str, str], dict[str, Any] | None, dict[str, Publication]]:
        """The record-id path with the union (or the caller's bound) applied: exact, so the vector filter is
        built from exactly what the principal may see."""
        excluded = await self._excluded_demo_apps(user_id, org_id)
        own, user = await asyncio.gather(
            self._get_accessible_virtual_ids_task(
                user_id, org_id, filters, self.graph_provider, time_range=time_range,
                exclude_app_ids=excluded, copies=record_level,
            ),
            self._get_user_cached(user_id, org_id),
        )
        admitted = effective_scope(
            ScopeInputs(principal_own=own, published=scope.published, caller_own=scope.caller_own)
        )
        accessible = {vid: entry.value for vid, entry in admitted.items()}
        via = {vid: entry.publication for vid, entry in admitted.items() if entry.publication is not None}
        if isinstance(own, _RecordCopies):
            # People admit nothing published (``_publication_scope``): every entry is the reader's own, and
            # each keeps all its copies for the reader check. Delegated, a copy is a candidate only when both
            # enumerations passed it, each under its own demo exclusion: a vrid the caller reaches only through a
            # copy the caller cannot read must not admit another copy (``_shared_copies``).
            accessible = _RecordCopies(_shared_copies(
                {v: own.copies[v] for v in accessible if v in own.copies and v not in via}, scope.caller_own,
            ))
            via = {}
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
        admission: SearchAdmission | None = None,
        record_exact: bool = False,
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
                deeper = (admission or SearchAdmission(
                    org_id=org_id, user_id=user_id, user_key=user_key or "", scopes=tuple(scopes),
                    connector_ids=scope_connector_ids, record_exact=record_exact, _service=self,
                )).on_record_ids(enumerated)
                accessible = (await deeper.admit(_hit_vrids(hits))).records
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
                        admission=admission.on_containers(containers.scope_connector_ids) if admission else None,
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
            if _is_symbol_scope_not_ready(exc):
                raise      # the plain result must not stand in for a scope that cannot be answered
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
        *,
        record_exact: bool = False,
        within_only: bool = False,
    ) -> tuple[list[str] | None, dict[str, Any] | None]:
        """Virtual record ids the entity filter matches among records this user may
        read (None when it constrains nothing), or a response to return instead.

        ``within_only`` (under people, where ``accessible`` is the engine's readable
        matches): the match reads only those records, never the org-wide lookup first,
        and a failed read raises to the caller instead of answering here, so it takes
        the people filter's one unavailable or timed-out answer.

        ``accessible`` is the map the search scopes to: the reader-checked map under
        people (then ``record_exact``: a hit counts only through the very
        record the map names), else the enumerated map (which can hold a RESTRICTED page
        the user cannot open; its hits are checked after the search). Under container
        scoping it is None and this reads the enumerated map. A match too broad across
        the org is counted again over ``accessible``, so under people "too
        broad" never reflects what the user cannot read.
        """
        resolver = EntityFilterResolver(self.graph_provider)
        if within_only:
            match = await resolver.match(org_id, raw, within=list(dict.fromkeys((accessible or {}).values())))
            if match.error:
                return None, self._create_empty_response(match.error, Status.INVALID_FILTER)
            if not match.constrained:
                return None, None
            return list(dict.fromkeys(
                hit.virtual_record_id for hit in match.hits
                if hit.virtual_record_id and (accessible or {}).get(hit.virtual_record_id) == hit.record_id
            )), None
        try:
            match = await resolver.match(org_id, raw)
            if match.error == TOO_BROAD_MESSAGE:
                if accessible is None:
                    accessible = await self._get_accessible_virtual_ids_task(
                        user_id, org_id, filters, self.graph_provider, time_range=time_range,
                        exclude_app_ids=await self._excluded_demo_apps(user_id, org_id),
                    )
                match = await resolver.match(org_id, raw, within=list(dict.fromkeys(accessible.values())))
        except EntityFilterUnavailableError as exc:
            log_failure(self.logger, "search.entity_filter_unavailable", exc, include_error_text=False)
            return None, self._create_empty_response(ENTITY_FILTER_UNAVAILABLE_MESSAGE, Status.ERROR)
        except PermissionVerificationUnavailableError as exc:
            log_failure(self.logger, "search.access_unreadable", exc, include_error_text=False)
            return None, self._create_empty_response(PERMISSION_CHECK_UNAVAILABLE_MESSAGE, Status.PERMISSION_CHECK_UNAVAILABLE)
        if match.error:
            return None, self._create_empty_response(match.error, Status.INVALID_FILTER)
        if not match.constrained:
            return None, None
        if record_exact and accessible is not None:
            # Matched through the record ``accessible`` names, never through another copy of its content: a copy the
            # user cannot read must not decide (see ``_reader_checked``).
            return list(dict.fromkeys(
                hit.virtual_record_id for hit in match.hits
                if hit.virtual_record_id and accessible.get(hit.virtual_record_id) == hit.record_id
            )), None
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
        user = await self._get_user_cached(user_id, org_id)
        user_key = (user.get("_key") or user.get("id")) if user else None
        if not user_key:
            return self._create_empty_response(
                PERMISSION_CHECK_UNAVAILABLE_MESSAGE, Status.PERMISSION_CHECK_UNAVAILABLE
            )
        requested = {key: filters.get(key) for key in CONTAINER_SCOPE_FILTER_KEYS}
        requested.update(scope_request)
        try:
            selection, scopes = await resolve_request_scopes(
                self.graph_provider, user_key, org_id, requested,
            )
            if selection is not None:
                if selection.is_empty:
                    return self._create_empty_response(SELECTION_EMPTY_MESSAGE, Status.SELECTION_EMPTY)
                await require_membership_ready(self.graph_provider, selection)
        except SelectionTooLargeError:
            return self._create_empty_response(SELECTION_TOO_LARGE_MESSAGE, Status.SELECTION_TOO_LARGE)
        except SelectionNotReadyError:
            return self._create_empty_response(SELECTION_NOT_READY_MESSAGE, Status.SELECTION_NOT_READY)
        except PermissionVerificationUnavailableError as exc:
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
        record_level: bool = False,
        pinned_virtual_record_ids: list[str] | None = None,
    ) -> tuple["AccessibleContainers | None", dict[str, str], dict[str, Any] | None]:
        """Decide how this search's permission filter is built.

        Returns ``(containers, accessible_map, user)``. ``containers`` is None
        whenever the record-id path is in force — the request carries a
        record-level predicate no container can express, or the graph declined
        (an unbacklogged connector, a filter too large). The two are never both
        authoritative.

        ``pinned_virtual_record_ids``: the search reads only these, so the record-id path reads the map of these ids alone
        (every later use of the map looks up only them). When none of them is accessible the whole map is read, so
        "reaches nothing" and the route memo decide on what they always read.
        """
        excluded = await self._excluded_demo_apps(user_id, org_id)

        # Built on demand, never eagerly: an un-awaited coroutine is a
        # RuntimeWarning on every search, and the ON path does not want one.
        async def _legacy() -> dict[str, str]:
            if pinned_virtual_record_ids and not record_level:
                found = await self._get_accessible_virtual_ids_task(
                    user_id, org_id, filters, self.graph_provider, time_range=time_range,
                    exclude_app_ids=excluded, virtual_record_ids=pinned_virtual_record_ids,
                )
                if found:
                    return found
            return await self._get_accessible_virtual_ids_task(
                user_id, org_id, filters, self.graph_provider, time_range=time_range,
                exclude_app_ids=excluded, copies=record_level,
            )

        # Before the access reads, not beside them: for a brand-new caller this lookup is what writes their graph
        # user, and a read that ran first would answer for a user who is not there yet.
        user = await self._get_user_cached(user_id, org_id)

        # A container scope cannot leave one app out, so an exclusion keeps the
        # record-id path. So does a scope the container filter recently could
        # not serve (``narrow_access_memo``): the record-id path is the exact
        # one, so preferring it never widens what a search may return. Unless
        # the deployment turned the container filter on, every search takes it.
        if excluded or prefer_record_ids or not SEARCH_CONTAINER_FILTER:
            return None, await _legacy(), user

        # Recognised locally, without asking the graph: no container expresses a
        # date range or a per-record metadata term, so those keep the record-id
        # path. This is a capability gap, not a preference. `apps` and `kb` are
        # containers and do not land here. Nor does a person (``record_level``): it never reaches ``filters``.
        if record_level or _unsupported_container_filters(filters, time_range):
            return None, await _legacy(), user

        containers = await self.graph_provider.get_accessible_containers(user_id, org_id, filters, time_range)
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
        *,
        narrowing: VectorNarrowing | None = None,
    ) -> "_RecordIdSearch":
        """The record-id path for a search the container filter could not serve.

        The same steps the record-id path takes: enumerate, filter the vector
        query by the ids, keep the hits the access check admits. ``narrowing``:
        the search's own, held here as there. Raises when any step fails; the
        caller decides what stands instead.
        """
        plan.scope_filter = None      # the enumerated ids are this path's filter
        enumerated = await self._get_accessible_virtual_ids_task(
            user_id, org_id, filters, self.graph_provider, time_range=time_range,
        )
        if not enumerated:
            return _RecordIdSearch(empty_scope=True)
        permission_filter = await self._permission_filter(
            org_id, None, enumerated, virtual_record_ids_from_tool, selection, narrowing,
            code_vector_scope=code_vector_scope,
        )
        if permission_filter is None:
            return _RecordIdSearch(empty_scope=True)
        id_filter, scope_virtual_ids = permission_filter
        results = await self._execute_parallel_searches(
            queries, id_filter, _record_id_fetch(limit, plan), org_id, user_id, plan=plan,
            record_cut=_record_cut_for(scope_virtual_ids),
        )
        admission = SearchAdmission(
            org_id=org_id, user_id=user_id, user_key=user_key, filters=dict(filters),
            time_range=dict(time_range) if time_range else None, scopes=(*scopes, *_narrowing_scopes(narrowing)),
            connector_ids=requested_scope_ids(filters),
            caller_vrids=frozenset(virtual_record_ids_from_tool) if virtual_record_ids_from_tool is not None else None,
            narrowed_vrids=_narrowed_vrids(narrowing), unchecked_narrowing=_narrowing_unchecked(narrowing),
            _service=self,
        ).on_record_ids(enumerated)
        accessible = (await admission.admit(_hit_vrids(results))).records
        denied = enumerated.keys() - accessible.keys()
        results = [
            result for result in results
            if not isinstance(result, dict)
            or (result.get("metadata") or {}).get("virtualRecordId") not in denied
        ]
        if plan.fill_after_check:
            results = results[:limit]
        return _RecordIdSearch(results=results, accessible=accessible, enumerated=enumerated)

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

    async def _readable_unindexed(
        self, user_key: str | None, org_id: str, vids: set[str], connector_ids: frozenset[str] | None, scopes: Sequence[SelectionScope],
    ) -> set[str]:
        """Those of ``vids``, dropped from a search, that the user may read once they are indexed. Empty when the check cannot answer."""
        try:
            readable = (await search_trace.watch_check(self.graph_provider.check_access(
                user_key or "", org_id, virtual_record_ids=vids, connector_ids=connector_ids, scopes=scopes,
            ), vids)).records_by_vrid
        except PermissionVerificationUnavailableError:
            return set()
        search_trace.note_access_check(vids, ())  # it admits none to the page
        return set(readable)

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
        admission: SearchAdmission | None = None,
        searches_without_unindexed: int = 0,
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
        plan.compare_kept = None
        if admission is None:
            admission = SearchAdmission(
                org_id=org_id, user_id=user_id, user_key=user_key or "", scopes=tuple(scopes), _service=self,
            ).on_containers(scope_connector_ids)
        fetch_limit = limit if plan.scope_filter is not None and plan.served_exact else self._overfetch_limit(limit, containers)
        if searches_without_unindexed:
            fetch_limit = max(fetch_limit, min(_OVERFETCH_ABSOLUTE_CAP, fetch_limit * _OVERFETCH_MAX_MULTIPLIER_INT ** searches_without_unindexed))
        # `limit` is per query — `_run_searches` issues one request per expanded
        # query and concatenates the deduped batches — so every comparison below
        # is against the whole fan-out, not one query's share.
        budget = limit * max(1, len(queries))

        def page_of(hits: list[dict[str, Any]], accessible: dict[str, str]) -> list[dict[str, Any]]:
            admitted = [
                hit for hit in hits
                if hit and isinstance(hit, dict) and (hit.get("metadata") or {}).get("virtualRecordId") in accessible
            ]
            admitted.sort(key=lambda r: r.get("score") or 0, reverse=True)
            return record_cut.cut(admitted, budget, hit_record_id) if record_cut is not None else admitted[:budget]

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
                if attempt == 0 or _is_symbol_scope_not_ready(exc):
                    raise
                # A wider re-query that cannot run must not cost the answer the
                # first attempt already has.
                self.logger.warning(
                    "container_search: re-query failed, keeping attempt 1: %s", error_text(exc),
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
                accessible = (await search_trace.watch_check(admission.admit(returned_vids), returned_vids)).records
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

            def hits_of(vids: Collection[str], hits: list[dict[str, Any]] = search_results) -> int:
                return sum(
                    1 for hit in hits
                    if hit and isinstance(hit, dict) and (hit.get("metadata") or {}).get("virtualRecordId") in vids
                )

            surviving = hits_of(accessible)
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
                # Retrying would hammer a graph that has just failed to answer.
                break

            # First attempt only. A page that cleared the share there and was
            # short is the retry's to fill; the retry reads deeper, where the
            # share falls, and must not turn that into a move that replaces
            # the page it widened.
            narrow = functools.partial(
                self._narrow_shortfall,
                raw=len(search_results),
                fetch_limit=asked,
                max_batch=plan.max_batch if plan.max_batch is not None else len(search_results),
                allow_requery=allow_requery,
            )
            if attempt == 0 and narrow_access_fallback_enabled() and narrow(surviving=surviving, denied=denied):
                # A file that is still being indexed is dropped as well, though the user may read it. It says nothing about
                # their share, and the record-id list of someone who reads nearly everything can be too long to search.
                waiting = await self._readable_unindexed(
                    user_key, org_id, returned_vids - accessible.keys(), scope_connector_ids, scopes,
                )
                if narrow(surviving=surviving + hits_of(waiting), denied=denied - len(waiting)):
                    # The caller searches again under the record-id filter; the
                    # wider container retry would cost more and still fall short.
                    plan.narrow_shortfall = True
                    break
                if waiting and searches_without_unindexed < _MAX_SEARCHES_WITHOUT_UNINDEXED:
                    # They hold the places of files that can be shown: search again without them.
                    plan.degraded, plan.degraded_reasons = entry_partial[0], set(entry_partial[1])
                    try:
                        left_out = await self.vector_db_service.filter_collection(must_not={"virtualRecordId": sorted(waiting)})
                        without = await self._search_and_adjudicate(
                            queries, dataclasses.replace(filter, must_not=[*filter.must_not, *left_out.must_not]),
                            limit, org_id, user_id, containers, allow_requery=allow_requery, scope_connector_ids=scope_connector_ids,
                            record_cut=record_cut, plan=plan, user_key=user_key, scopes=scopes, compare=compare,
                            admission=admission, searches_without_unindexed=searches_without_unindexed + 1,
                        )
                    except Exception as exc:
                        if not surviving or _is_symbol_scope_not_ready(exc):
                            raise      # nothing was admitted to keep: an outage must not read as "no match"
                        log_failure(self.logger, "container_search.retry_without_unindexed_failed", exc, include_error_text=False)
                        break
                    if not surviving or len(without[0]) >= len(page_of(search_results, accessible)):
                        if plan.compare_kept is not None and not searches_without_unindexed:
                            plan.compare_kept()
                        return without
                    # It leaves out nothing the first search admitted, so finding less means it failed in part: that says nothing
                    # about the user's share either. What the first search admitted stands.
                    plan.narrow_shortfall = False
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
        plan.compare_kept = None
        if compare and best_shadow is not None and self._shadow is not None and plan.dense is not None and self.vector_db_service.supports_scope_filter:
            plan.compare_kept = functools.partial(
                self._submit_shadow, queries, filter, best_shadow[0], org_id, user_id, user_key, scope_connector_ids, scopes, plan, *best_shadow[1:],
            )
            if not searches_without_unindexed:
                plan.compare_kept()
        # Over-fetching is a means, not a promise: drop the headroom this path
        # added, best-scoring first, or by record under the record cut.
        # `budget` is the record-id path's *ceiling*, not its typical output —
        # expanded queries overlap, so its deduped union usually lands under
        # it. Matching the ceiling can therefore return somewhat more than the
        # flag-off path; trimming to `limit` returned a fraction of it, which
        # is the failure this replaces.
        return page_of(best_results, best_accessible), best_accessible, best_degraded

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
        """This org's chunks in the collections its search reads, or None when a
        store cannot count them. Only this org's points are counted: a collection
        shared with other orgs must not let their volume decide how this org's
        search runs (and so what it says). The count reads every chunk of the org
        and only tells a small store from a large one, so it is kept
        for a minute. A provider that cannot be asked raises."""
        collections = await self._resolve_search_collections(org_id, user_id)
        key = (org_id, *sorted(collections))
        kept = self._store_chunks.get(key)
        if kept is not None and time.monotonic() - kept[0] < _STORE_CHUNKS_TTL_SECONDS:
            return kept[1]
        org_filter = await self.vector_db_service.filter_collection(must={"orgId": org_id})
        try:
            counts = await asyncio.gather(
                *(self.vector_db_service.count_points(name, org_filter) for name in collections),
            )
        except NotImplementedError:
            return None
        if not all(isinstance(count, int) for count in counts):
            return None
        if len(self._store_chunks) >= _STORE_CHUNKS_MAX_ORGS:
            self._store_chunks.clear()
        self._store_chunks[key] = (time.monotonic(), sum(counts))
        return self._store_chunks[key][1]

    async def count_record_points(self, org_id: str, user_id: str, virtual_record_ids: Sequence[str]) -> int:
        """The points of ``virtual_record_ids`` in every collection this org's search reads: what an exact search narrowed to them would
        scan. The ids are ones the caller already admitted; a store that cannot count raises."""
        if not virtual_record_ids:
            return 0
        collections = await self._resolve_search_collections(org_id, user_id)
        flt = await self.vector_db_service.filter_collection(
            must={"orgId": org_id, "virtualRecordId": list(dict.fromkeys(virtual_record_ids))},
        )
        counts = await asyncio.gather(*(self.vector_db_service.count_points(name, flt) for name in collections))
        return sum(counts)

    @_announced("lexical")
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
                batches[i] = merge_collection_results(
                    [CollectionResults(collection_name=name, results=results[j]) for name, results in per_collection],
                    limit,
                    self._result_merger,
                )
                # Judged per collection (merging dedupes chunks across them, and a merged list shorter than the limit
                # can hide one that was full) and on the merge, which trims collections none of them full to the limit.
                capped[i] = (any(len(results[j]) >= limit for _name, results in per_collection)
                             or len(batches[i]) >= limit)

        returned = {
            vid
            for batch in batches
            for point in batch
            if (vid := (point.payload.get("metadata") or {}).get("virtualRecordId"))
        }
        user_key = ((user or {}).get("_key") or (user or {}).get("id")) or ""
        if containers is not None and returned and scopes:
            check = await search_trace.watch_check(self.graph_provider.check_access(
                user_key, org_id, virtual_record_ids=returned, indexed_only=True,
                connector_ids=(
                    frozenset(containers.scope_connector_ids)
                    if containers.scope_connector_ids is not None else None
                ),
                scopes=scopes,
            ), returned)
            accessible = dict(check.records_by_vrid)
            search_trace.note_access_check(returned, accessible)
        elif containers is not None:
            accessible = {}
            if returned:
                accessible = (
                    await search_trace.watch_check(self.graph_provider.filter_accessible_virtual_record_ids(
                        list(returned),
                        user_id,
                        org_id,
                        trusted_app_ids=containers.app_ids_trusted,
                        trusted_group_ids=containers.record_group_ids_trusted,
                        scope_connector_ids=containers.scope_connector_ids,
                    ), returned)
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
            failure = next((f for f in failures if not isinstance(f, SparseLegUnavailable)), None)
            if failure is None:
                # No collection here keeps the vectors a keyword is looked up by: the same answer as a store with no lexical index.
                raise LexicalSearchUnavailableError("no collection searched keeps a lexical index") from failures[0]
            raise failure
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
        *,
        record_exact: bool = False,
    ) -> dict[str, str]:
        """The part of the enumerated ``{vrid: recordId}`` map that the hits use
        and the permission model admits. A substitute copy is cited only from
        the request's scope (``scope_connector_ids``; None is unscoped).

        With ``record_exact`` (people: ``accessible`` is ``Scope.checked``)
        no copy is substituted: a hit keeps the record that decided it when that
        record is still readable in every scope, and is denied otherwise, so the
        citation is always the record the filters accepted.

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
        if record_exact:
            check = await search_trace.watch_check(self.graph_provider.check_access(
                user_key or "", org_id, node_ids=hits.values(), indexed_only=True,
                connector_ids=connector_ids, scopes=scopes,
            ), hits, form="node", nodes=hits.values())
            citable = check.node_ids_in_scope - check.placeholder_ids
            permitted = {vrid: record_id for vrid, record_id in hits.items() if record_id in citable}
            search_trace.note_access_check(hits, permitted, form="node", nodes=hits.values())
            return permitted
        if scopes:
            # The enumerated record may lie outside the selection, and asking
            # for it by id would keep it: cite only what the scopes admit.
            check = await search_trace.watch_check(self.graph_provider.check_access(
                user_key or "", org_id, virtual_record_ids=hits.keys(), indexed_only=True,
                connector_ids=connector_ids, scopes=scopes,
            ), hits)
            permitted = {vrid: check.records_by_vrid[vrid] for vrid in hits if vrid in check.records_by_vrid}
            search_trace.note_access_check(hits, permitted)
            return permitted
        check = await search_trace.watch_check(self.graph_provider.check_access(
            user_key or "", org_id, node_ids=hits.values(),
            virtual_record_ids=hits.keys(), indexed_only=True,
            connector_ids=connector_ids,
        ), hits, form="node", nodes=hits.values())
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
        inside = await search_trace.watch_check(
            within_scopes_by_place(self.graph_provider, org_id, scopes, [enumerated[v] for v in hits]),
            hits, via="publication",
        )
        admitted = {vrid: pub for vrid, pub in hits.items() if enumerated[vrid] in inside}
        search_trace.note_access_check(hits, admitted, via="publication")
        return admitted

    async def _still_published(
        self, published_via: dict[str, Publication], user_id: str, org_id: str,
    ) -> dict[str, Publication]:
        """The hits whose publication is live and meant for the reader now. Raises when that cannot be read."""
        principal = await self.publications.principal(user_id, org_id) if await self.publications.enabled() else None
        live = {p.id for p in await self.publications.admitting(principal)} if principal is not None else set()
        return {vrid: publication for vrid, publication in published_via.items() if publication.id in live}

    async def _within_caller_access(
        self, permitted: dict[str, str], caller_user_id: str | None, org_id: str, *, record_exact: bool = False,
    ) -> dict[str, str]:
        """``permitted`` (the creator's own hits, for a service-account agent) narrowed to what the caller may
        access too, by the same one access check: the creator's clearance never opens a record to its caller. With
        ``record_exact`` (people) the cited record itself must be the caller's: another copy of its vrid
        does not keep it."""
        if not permitted:
            return permitted
        caller = (
            await search_trace.watch_check(
                self._get_user_cached(caller_user_id, org_id), permitted, via="caller", form="node", nodes=permitted.values(),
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
        check = await search_trace.watch_check(self.graph_provider.check_access(
            caller_key, org_id, node_ids=permitted.values(),
            virtual_record_ids=() if record_exact else permitted.keys(), indexed_only=True,
        ), permitted, via="caller", form="node", nodes=permitted.values())
        if record_exact:
            nodes = check.node_ids - check.placeholder_ids
            kept = {vrid: rid for vrid, rid in permitted.items() if rid in nodes}
        else:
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
        copies: bool = False,
        virtual_record_ids: list[str] | None = None,
    ) -> dict[str, str]:
        """
        Separate task for getting accessible virtualRecordId -> recordId mapping (optimized version).
        With ``copies`` (people), a ``_RecordCopies`` that keeps every enumerated record of each vrid.
        With ``virtual_record_ids``, the map of those ids only (``get_accessible_virtual_record_ids``).

        Returns a dict mapping each accessible virtualRecordId to the specific recordId that the
        user has permission to access, preventing cross-connector leakage.

        Raises PermissionVerificationUnavailableError when that could not be read.
        Without the strict read a failure returns {}, which search would report
        as "no documents are available", the wrong thing to tell this user.
        """
        try:
            if copies:
                return _RecordCopies(await graph_provider.get_accessible_virtual_record_copies(
                    user_id=user_id, org_id=org_id, filters=filters, time_range=time_range,
                    exclude_app_ids=exclude_app_ids,
                ))
            return await graph_provider.get_accessible_virtual_record_ids(
                user_id=user_id, org_id=org_id, filters=filters, time_range=time_range,
                raise_on_error=True, exclude_app_ids=exclude_app_ids,
                **({} if virtual_record_ids is None else {"virtual_record_ids": virtual_record_ids}),
            )
        except PermissionVerificationUnavailableError:
            raise
        except Exception as exc:
            raise PermissionVerificationUnavailableError() from exc

    async def _notice_app_ids(
        self, containers: "AccessibleContainers | None", user: dict[str, Any] | None, org_id: str, filters: dict[str, Any] | None,
    ) -> frozenset[str]:
        """The connectors a notice may be about: those the containers reach, or, on the record-id path, those this person is gated into
        (the one connector gate), narrowed to the connectors the request is scoped to. Never a connector outside their reach. A gate
        that is not read in ``NOTICE_GATE_SECONDS`` names none: a notice is an extra, and the search does not wait for it."""
        if filters and filters.get(STRICT_SCOPE_FILTER_KEY) and requested_scope_ids(filters) is None:
            # A project chat with nothing selected searches nothing, so no connector was reached: say nothing about any.
            return frozenset()
        if containers is not None:
            return frozenset(containers.app_ids)
        user_key = (user.get("_key") or user.get("id")) if user else None
        if not user_key:
            return frozenset()
        try:
            async with asyncio.timeout(extra_s(NOTICE_GATE_SECONDS)):
                gated = frozenset((await self.graph_provider.get_knowledge_hub_access_v3(user_key, org_id)).get("gated_app_ids") or ())
        except Exception as exc:
            log_failure(self.logger, "search.notice_gate_failed", exc, include_error_text=False)
            return frozenset()
        scoped = requested_scope_ids(filters)
        return gated if scoped is None else gated & frozenset(scoped)

    async def _notice_apps(self, app_ids: Iterable[str], user_id: str, org_id: str) -> list[dict[str, Any]]:
        """The documents of the connectors a notice may be about: the ones this person is gated into, minus the demo apps they switched off. A run
        that searches several times reads each connector once (`degraded_notice.app_memo`)."""
        ids = frozenset(app_ids) - await self._excluded_demo_apps(user_id, org_id)
        memo = degraded_notice.app_memo()
        need = sorted(i for i in ids if memo is None or i not in memo)
        fetched = await access_status.read_apps(self.graph_provider, need) if need else []
        if memo is None:
            return fetched
        memo.update(dict.fromkeys(need))
        memo.update({str(a.get("id") or a.get("_key")): a for a in fetched})
        return [a for i in sorted(ids) if (a := memo.get(i)) is not None]

    def _start_review(
        self, admission: SearchAdmission, hits: list[dict[str, Any]], call_id: str, known_at: float,
        *, not_after: float | None = None,
    ) -> _ReviewRun | None:
        """Start ``edition_services.review_search`` on the admitted hits as soon as they are known (``known_at``),
        beside the rest of the search, when ``edition_services.review_search_budget`` gives it time; none: no review
        and no wait. What it does is its own: the search's result never depends on it, and a failure there leaves
        the result as it is. The hits are copied, so the search's own work on them is not seen by the review."""
        deadline = search_review_deadline(admission, known_at)
        if deadline.failure is not None:
            self.logger.warning("search.review_unavailable reason=%s", deadline.failure)
        if deadline.at is None:
            return None
        at = deadline.at
        if not_after is not None:
            # A chunk waits for its review: a review past the chunks' deadline would get the chunk, hits and all, cut.
            at = min(at, not_after - _REVIEW_SETTLE_MARGIN_SECONDS)
            if at <= known_at:
                self.logger.warning("search.review_unavailable reason=%s", "deadline")
                return None
        task = spawn_in_request(
            self._offer_review(admission, copy.deepcopy(hits), call_id, at), name="search.review",
        )
        return _ReviewRun(
            task, admission, at,
            spawn_in_request(stamped_answer(task, at), name="search.review.deadline"),
        )

    async def _offer_review(
        self, admission: SearchAdmission, hits: list[dict[str, Any]], call_id: str, deadline: float,
    ) -> Any:  # noqa: ANN401 - the review's stamped answer
        from app import edition_services

        return await edition_services.review_search(admission, hits, call_id, deadline)

    async def _settle_review(self, review: _ReviewRun | None) -> None:
        """Leave the search exactly at its review's deadline (the search returns at the later of its own end and
        that), and keep the review's answer on the admission when it was given by then (``stamped_answer``). A review
        still running at the deadline is cancelled, never waited for. A search that is itself being cancelled
        cancels the review at once."""
        if review is None:
            return
        if isinstance(sys.exc_info()[1], asyncio.CancelledError):
            # Both: a watch cancelled before it first ran never reaches its own cancellation of the review.
            review.watch.cancel()
            review.task.cancel()
            # A watch or a review that already ended, or raises as it is cancelled, keeps what it raised: read it, so it
            # is not reported as never retrieved.
            for ended in (review.watch, review.task):
                ended.add_done_callback(lambda done: done.cancelled() or done.exception())
            return
        try:
            answer = await review.watch
        except ReviewUnusedError as unused:
            self.logger.warning("search.review_unused reason=%s", unused.reason)
            return
        if answer is not None:
            review.admission.review.answer = answer

    async def _excluded_demo_apps(self, user_id: str, org_id: str) -> frozenset[str]:
        """The Acme Corp demo connectors this person has switched off, if any."""
        try:
            return await excluded_demo_connector_ids(
                self.graph_provider, self.config_service, org_id, user_id
            )
        except ConfigStoreUnavailable:
            raise  # the store is down: every later read would wait out its timeout too
        except Exception as exc:
            # Unreadable setting: search as before rather than fail the search.
            log_failure(self.logger, "search.demo_setting_failed", exc, include_error_text=False)
            return frozenset()

    async def _get_user_cached(self, user_id: str, org_id: str) -> dict[str, Any] | None:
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
            user_data = await get_caller_user(self.graph_provider, user_id, raise_on_error=True, org_id=org_id)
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
        try:
            names = await self.graph_provider.get_accessible_connector_types(
                user_id, org_id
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
        cache: QueryEmbeddingCache[float] | None = getattr(self, "_query_embeddings", None)
        instructed = [instruct_query(dense_embeddings, query) for query in queries]

        # Read once: whether to wait and what to search with are answered by the same read, or a vector that expired in between
        # would be fetched after the wait for it was dropped.
        held = {text: cache.get(org_id, config_hash, text) for text in instructed} if cache is not None else {}

        async def embed(text: str) -> list[float]:
            if (cached := held.get(text)) is not None:
                return cached
            # Around the dense call only: a sparse embedder that fails beside it is not the configured model's failure.
            with _naming_provider_failures():
                vector = await asyncio.wait_for(await_with_retry(
                    # A provider 429 pauses the key for the fleet; this search keeps retrying it for a bounded window.
                    lambda: reporting_throttles(
                        dense_embeddings, asyncio.wait_for(dense_embeddings.aembed_query(text), timeout=attempt_timeout)
                    ),
                    max_retries=_RETRIEVAL_EMBED_MAX_RETRIES,
                    operation="aembed_query",
                    service_name="retrieval",
                    throttle_window_s=QUERY_EMBEDDING_THROTTLE_WINDOW_SECONDS,
                ), timeout=deadline)
            if cache is not None and isinstance(vector, list):
                cache.put(org_id, config_hash, text, vector)
            return vector

        dense_tasks = [embed(text) for text in instructed]
        supports_sparse = self._capabilities.supports_sparse_vectors
        wait = plan.dense_wait if plan is not None else None
        if wait is not None and all(held.get(text) is not None for text in instructed):
            wait = None                     # nothing to wait for
        if wait is not None and plan is not None and plan.dense_by is not None:
            wait = min(wait, plan.dense_by - time.monotonic())
        sparse_only = False

        # The tasks gather() starts copy the context when they are created, so the
        # scope has to be open across the awaits, not just where the coroutines are built.
        with narrow_workload(Workload.QUERY_EMBEDDING), span("embed"):
            if wait is not None:
                dense_query_embeddings, sparse_query_embeddings, sparse_only = await _embed_within(
                    queries, dense_tasks, sparse_embedder if supports_sparse else None, wait,
                )
            elif sparse_embedder is not None and supports_sparse:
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
            plan.sparse_only = sparse_only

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
                exact=plan is not None and plan.exact,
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
            platform_events.emit(
                "permission.serving.degraded",
                plan="scopes" if requests and requests[0].scope_filter is not None and _SHADOW_SCOPE_FILTER.get() is None else "legacy",
            )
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
        # A store that cannot answer the symbol scope yet (an index still filling the field, or made without it) is not an outage to degrade around:
        # the other collections' answer would leave its code units out silently, so the refusal reaches the caller. When every collection fails, the all-failed rule below decides which error is reported.
        if failures and len(failures) < len(collections):
            for failure in failures:
                # A refused filter is not an outage either: the other collections' answer would leave its records out. An exact search
                # answered by the other collections alone would rank part of the admitted points as if it were all.
                if _is_symbol_scope_not_ready(failure) or isinstance(failure, (FilterTooLarge, ExactSearchRefused)):
                    raise failure
        if failures and len(failures) == len(collections):
            # A store that timed out everywhere reads differently from a bug;
            # with both, the bug is what gets reported.
            # A bug outranks both: a not-ready index is a condition that clears, a bug is not.
            raise next(
                (f for f in failures if not isinstance(f, VectorSearchUnavailableError) and not _is_symbol_scope_not_ready(f)),
                next((f for f in failures if not isinstance(f, VectorSearchUnavailableError)), failures[0]),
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
            Status.RECORD_SCOPE_TOO_LARGE: 422,
            Status.SEARCH_INDEX_UNAVAILABLE: 503,  # vector store timed out or unreachable
            # 503 so every caller that reads a failed search by its status code keeps doing so, and the gateway
            # passes the message through.
            Status.EMBEDDING_OUT_OF_CREDIT: 503,
            Status.EMBEDDING_RATE_LIMITED: 503,
            Status.EMBEDDING_REFUSED: 503,
            Status.EMBEDDING_TIMED_OUT: 503,
            Status.EMBEDDING_UNAVAILABLE: 503,
            Status.SELECTION_TOO_LARGE: 422,
            Status.SELECTION_NOT_READY: 422,
            Status.SELECTION_EMPTY: 404,
            Status.CODE_VECTOR_SCOPE_NOT_READY: 422,  # the message says what to do; the gateway passes it through
            Status.SEARCH_TIMED_OUT: 503,
            Status.STORAGE_UNAVAILABLE: 503,
        }

        status_code = status_code_mapping.get(status, 500)  # Default to 500 for unknown status
        if status is Status.PERMISSION_CHECK_UNAVAILABLE:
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
