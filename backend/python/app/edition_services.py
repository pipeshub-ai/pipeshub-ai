import contextlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from logging import Logger

    from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
    from app.connectors.core.base.token_service.mcp_token_refresh_service import (  # noqa: F401
        MCPTokenRefreshService,
    )
    from app.connectors.core.base.token_service.token_refresh_service import (  # noqa: F401
        TokenRefreshService,
    )
    from app.connectors.core.base.token_service.toolset_token_refresh_service import (  # noqa: F401
        ToolsetTokenRefreshService,
    )
    from app.connectors.core.registry.oauth_config_registry import (  # noqa: F401
        get_oauth_config_registry,
    )
    from app.connectors.sources.custom_source.model import CustomSourceEdition
    from app.edition_containers import ConnectorAppContainer
    from app.modules.record_rows.ext import RecordRowsExt
    from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider  # noqa: F401
    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider  # noqa: F401
    from app.services.graph_db.postgres.provider import PostgresGraphProvider  # noqa: F401
    from app.services.janitor.settings import RetentionSettings

# Which indexing lane a connector is given on Redis Streams, whether an
# administrator may move it, and which pool of lanes an org belongs in. An
# edition can replace any of them: pin a connector to a lane of its own, weight
# lanes, allow admin moves, or keep a group of orgs on lanes of their own.
# Which callers an agent route admits (see app.modules.agents.caller_policy).
from app.modules.agents.caller_policy import default_agent_caller_policy

# Chat and agent-loop hooks (see app.modules.agents.chat_extension).
from app.modules.agents.chat_extension import default_chat_extension

# SQL table and query-result hooks (see app.modules.agents.sql_extension).
from app.modules.agents.sql_extension import default_sql_extension
from app.services.messaging.lanes.assignment_policy import (
    admin_lane_move_allowed as admin_lane_move_allowed,
)
from app.services.messaging.lanes.assignment_policy import (
    choose_connector_lane as choose_connector_lane,
)
from app.services.messaging.lanes.assignment_policy import (
    lane_pool_for_org as lane_pool_for_org,
)

chat_extension = default_chat_extension
sql_extension = default_sql_extension
agent_caller_policy = default_agent_caller_policy


async def extra_request_scopes(
    graph_provider: "IGraphDBProvider",
    user_key: str,
    org_id: str,
    filters: "Mapping[str, Any] | None",
) -> "list[RowScope]":
    """Further scopes a cited record must lie in, each deciding by a test of the row (``RowScope.admits``)
    rather than by an expanded set of ids. They are ANDed with the selection and the bounds. None here."""
    return []


async def extra_vector_narrowing(
    graph_provider: "IGraphDBProvider",
    org_id: str,
    user_key: str,
    filters: "Mapping[str, Any] | None",
) -> "VectorNarrowing | None":
    """One more condition for the vector filter (``VectorNarrowing``: a field and its values), ANDed in so it only narrows: the access
    check still decides every hit. None here: the filter is what the containers and the selection make it."""
    return None


async def row_ancestors(
    graph_provider: "IGraphDBProvider",
    org_id: str,
    rows: "Sequence[Mapping[str, Any]]",
) -> "dict[str, list[str]]":
    """The ids above each row, by row id: its parents, the folders and groups on the way up, and its app. Asked once
    for a whole batch of rows, and only when a scope sets ``needs_ancestors`` (see ``RowScope``). None here."""
    return {}


async def record_indexed(
    graph_provider: "IGraphDBProvider",
    org_id: str,
    record_id: str,
    virtual_record_id: str | None,
) -> None:
    """Called once a record is searchable: its indexing wrote COMPLETED, or it became a copy of an indexed twin. A
    build that derives data from a record can bring it up to date here. Must not raise: the record is already
    indexed. Best effort: a failure, a timeout (a few seconds) or a shutdown can skip a call, so a build that must
    see every record also needs its own repair. Nothing here."""


async def knowledge_hub_listing(
    params: "Mapping[str, str]",
    user_id: str,
    org_id: str,
    graph_provider: "IGraphDBProvider",
    config_service: Any,  # noqa: ANN401 - an untyped dependency-injection object
    *,
    cursor_ext: str | None = None,
) -> "KnowledgeHubListing":
    """The extension of this request's Knowledge Hub listing (see ``kh_listing_ext``): extra request parameters that
    narrow it. ``cursor_ext`` is the ``ext`` a presented cursor carries. OSS: ``NO_LISTING``, which does nothing, does no
    I/O and reads no parameter."""
    from app.connectors.sources.localKB.handlers.kh_listing_ext import NO_LISTING

    return NO_LISTING


def record_rows_ext() -> "RecordRowsExt":
    """The extra filter keys and columns record rows take (see ``app.modules.record_rows.ext``). OSS: none, so the
    rows route refuses any key or column it does not know, adds no column and keeps every row."""
    from app.modules.record_rows.ext import NO_ROWS_EXT

    return NO_ROWS_EXT


def sa_forces_org_sharing() -> bool:
    """Service-account agents are always shared with the whole org."""
    return True


def skill_internet_import_default() -> bool:
    """Whether skills may be fetched from npm, GitHub, the skill catalog or a URL when SKILL_IMPORT_FROM_INTERNET is
    unset. OSS: yes."""
    return True


def permission_sync_included() -> bool:
    """Whether this build includes permission sync whatever the stored licence answer says (``permission_sync_gate``).
    OSS: no, the answer the backend's licence check stores decides."""
    return False

# The edition's services, each imported when first read: a process that asks this module only for its harness hooks
# (the sandbox broker's image check) loaded the Neo4j driver, pandas and the connectors' token services with them,
# about 110 MiB of the idle broker (R25OPS-FU-1).
_LAZY_SERVICES = {
    "TokenRefreshService": "app.connectors.core.base.token_service.token_refresh_service",
    "ToolsetTokenRefreshService": "app.connectors.core.base.token_service.toolset_token_refresh_service",
    "MCPTokenRefreshService": "app.connectors.core.base.token_service.mcp_token_refresh_service",
    "get_oauth_config_registry": "app.connectors.core.registry.oauth_config_registry",
    "ArangoHTTPProvider": "app.services.graph_db.arango.arango_http_provider",
    "Neo4jProvider": "app.services.graph_db.neo4j.neo4j_provider",
    "PostgresGraphProvider": "app.services.graph_db.postgres.provider",
}


def __getattr__(name: str) -> Any:
    """Lazy OSS service class exports (avoid circular imports via connector_builder)."""
    if name in _LAZY_SERVICES:
        import importlib

        value = getattr(importlib.import_module(_LAZY_SERVICES[name]), name)
        globals()[name] = value
        return value
    if name == "EventService":
        from app.connectors.services.event_service import EventService

        return EventService
    if name == "EntityEventService":
        from app.services.messaging.kafka.handlers.entity import EntityEventService

        return EntityEventService
    if name == "RecordEventHandler":
        from app.services.messaging.kafka.handlers.record import RecordEventHandler

        return RecordEventHandler
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def kv_cipher(platform: "Callable[[], object]") -> object:
    """The cipher of the encrypted key-value store's values, given a function that returns the platform cipher.

    OSS: every value under the platform cipher (``InstallKeyCipher``). An edition may return an object with the same
    ``encrypt(key, text)`` and ``decrypt(key, stored)`` that chooses a key per key; it must read what the default wrote.
    """
    from app.config.providers.kv_cipher import InstallKeyCipher

    return InstallKeyCipher(platform)


def admission_backlog() -> "AdmissionBacklog":
    """The recorder of records waiting at each admission stage, one per indexing consumer.

    OSS: counts per tier, stage and lease pool. An edition may return an ``AdmissionBacklog`` built with an
    observer (``entered``/``left`` called with the tier, stage and message) to keep a breakdown of its own.
    """
    from app.services.messaging.consumer_concurrency import AdmissionBacklog

    return AdmissionBacklog()


def indexing_fairness(slot_limit: "Callable[[str], int]") -> "IndexingFairness | None":
    """Optional parts for the record consumer: a key extractor, weights, a slot planner, a buffer room rule, a read
    budget for extra topics, an observer, extra topics and PostgreSQL claim steps.

    ``slot_limit(pool)`` is the slot limit the consumer's own planner is given for a pool; call it only once the
    consumer is built. OSS: none, so the consumer keeps its defaults.
    """
    return None


def extra_pipeline_stages() -> "Sequence[StageSpec]":
    """Stages the indexing pipeline runs after its built-in ones, each with its IO, concurrency limit and a
    per-org on/off predicate (``app.modules.pipeline.stage_spec``). OSS: none."""
    return ()


def get_connector_registry_cls():
    """Return the ConnectorRegistry class (lazy to avoid circular imports)."""
    from app.connectors.core.registry.connector_registry import ConnectorRegistry

    return ConnectorRegistry


async def scope_org_resources(app_container, data_store, org_id):
    """Return (config_service, data_store) for connector init in an org.

    OSS: global config + shared data store (org_id passed separately to factory).
    """
    return app_container.config_service(), data_store


def custom_source_edition() -> "CustomSourceEdition":
    """What this edition adds to a custom source. OSS: users only, so no capability and no group writer; every member of
    the org may use a new source (what each may read is decided per item); one credential."""
    from app.connectors.sources.custom_source.model import CustomSourceEdition

    async def capabilities(org_id: str) -> frozenset[str]:
        return frozenset()

    async def on_create(graph_provider: "IGraphDBProvider", org_id: str, connector_id: str) -> None:
        await graph_provider.ensure_team_app_edge(connector_id, org_id)

    return CustomSourceEdition(capabilities=capabilities, on_create=on_create)


def register_extra_connectors() -> None:
    """Register edition-specific connector class overrides. OSS: no-op."""
    pass


def get_startup_extra_kwargs(app_container) -> dict:
    """Extra kwargs for startup_service.initialize(). OSS: none."""
    return {}


async def pre_sync_hook(app_container, logger) -> None:
    """Run before resume_sync_services in post-startup. OSS: no-op."""
    pass


def skill_store(graph_provider: "IGraphDBProvider", org_id: str, user_id: str, **options: object) -> "GraphSkillStore":
    """The agent skill store a request or the builtin seeder opens. OSS: the graph store, whose builtins
    are the skills the seeder wrote and whose other skills are their creator's."""
    from app.agents.agent_loop.skills.graph_store import GraphSkillStore

    return GraphSkillStore(graph_provider, org_id, user_id, **options)


def skill_visible_to(
    doc: "Mapping[str, Any]", viewer: str | None, account_id: str | None = None, teams: "Iterable[str]" = (),
) -> bool:
    """Who may see a skill, the rule of the store `skill_store` opens (`teams`: the viewer's, for team shares)."""
    from app.agents.agent_loop.skills.graph_store import skill_visible_to as rule

    return rule(doc, viewer, account_id, teams)


async def skills_shown_with_an_agent(
    skills: list[dict[str, Any]], org_id: str, user_key: str, graph_provider: "IGraphDBProvider",
) -> list[dict[str, Any]]:
    """The skill entries an agent shows the caller. OSS: every entry as stored."""
    return skills


def connector_app_container() -> "type[ConnectorAppContainer]":
    """The connector service's container class."""
    from app.edition_containers import ConnectorAppContainer

    return ConnectorAppContainer


def build_graph_data_store(logger: "Logger", graph_provider: "IGraphDBProvider", org_id: str) -> "GraphDataStore":
    """The graph data store of one organization."""
    from app.edition_config import build_graph_data_store as build

    return build(logger, graph_provider, org_id)


def get_data_entities_processor_cls():
    """Return the DataSourceEntitiesProcessor class for this edition."""
    from app.connectors.core.base.data_processor.data_source_entities_processor import (
        DataSourceEntitiesProcessor,
    )
    return DataSourceEntitiesProcessor


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence

    from fastapi import FastAPI, Request
    from langchain_core.embeddings import Embeddings
    from langchain_core.language_models.chat_models import BaseChatModel

    from app.agent_loop_lib.hooks.registry import HookRegistry
    from app.agents.agent_loop.answer_choices import (
        AnswerChoiceContext,
        AnswerChoices,
        AnsweredTurn,
    )
    from app.agents.agent_loop.context import AgentContext
    from app.agents.agent_loop.pre_run_questions import PreRunContext
    from app.agents.agent_loop.skills.graph_store import GraphSkillStore
    from app.agents.chat_modes.prefetch import PrefetchResult
    from app.agents.registry.toolset_registry import ToolsetRegistry
    from app.config.configuration_service import ConfigurationService
    from app.connectors.sources.localKB.handlers.kh_listing_ext import (
        KnowledgeHubListing,
    )
    from app.modules.pipeline.stage_spec import StageSpec
    from app.modules.retrieval.chosen_records import ChosenRecords, ChosenRecordsContext
    from app.modules.retrieval.retrieved_review import RetrievalReview, RetrievedResults
    from app.modules.retrieval.search_admission import SearchAdmission
    from app.modules.retrieval.selection_scope import VectorNarrowing
    from app.services.graph_db.interface.graph_db_provider import (
        IGraphDBProvider,
        RowScope,
    )
    from app.services.janitor.org_redis_keys import OrgRedisKeyPurger
    from app.services.janitor.task import JanitorTask
    from app.services.messaging.consumer_concurrency import AdmissionBacklog
    from app.services.messaging.scheduling.interface import IndexingFairness
    from app.services.model_identity.forwarders.registry import ForwarderRegistry
    from app.services.model_identity.groups import GroupMembershipResolver
    from app.services.principal_lifecycle.org_purge import OrgPurgeExtension
    from app.services.skills.binary_resources import SkillBinaryResourcePolicy
    from app.utils.sql_table_guard import SqlTableGuard
    from app.web.ports import WebAccessGate
    from harness_core.edition import HarnessEdition
    from harness_core.tools.registry import ToolRegistry


def register_extra_toolsets(registry: "ToolsetRegistry") -> None:
    """Register edition-specific agent toolsets. OSS: no-op."""
    pass


def review_search_budget(admission: "SearchAdmission") -> float | None:
    """Seconds a knowledge search gives ``review_search``, counted from the moment its admitted hits are known, or
    None when the search is not reviewed (it starts nothing and waits for nothing). OSS: None."""
    return None


async def review_search(
    admission: "SearchAdmission", hits: "list[dict[str, Any]]", call_id: str, deadline: float,
) -> "tuple[Any, float] | None":
    """Called by a knowledge search once its admitted hits are known, when ``review_search_budget`` gives it time:
    ``admission`` answers what else this request would admit (``SearchAdmission.admit``), ``call_id`` names the call
    and ``deadline`` (on ``retrieved_review.review_clock``) is when the search goes on. Answers ``(answer,
    completed_at)``, stamped with ``review_clock`` once the answer is built; the search keeps an answer stamped by the
    deadline on the admission (``SearchAdmission.review``) and cancels a review still running then. It must not
    change ``hits``; the search's result never depends on it, and an error here is logged and ignored. OSS: nothing
    to review."""
    return None


def review_budget(context: "Mapping[str, Any]") -> float | None:
    """Seconds one review of a knowledge call's results (``review_retrieved``) may take for this request, counted
    from the moment everything the call found is known, or None when the request has none (nothing is reviewed and
    nothing is paid). Every reviewed call goes on at that moment plus the budget, whatever the review did, so how
    quickly it answered or failed shows nothing. ``context`` is the request's chat state. OSS: None."""
    return None


async def review_retrieved(
    context: "Mapping[str, Any]", call_id: str, results: "RetrievedResults", deadline: float,
) -> "tuple[RetrievalReview, float] | None":
    """Called by the knowledge search, the timeline search and the first-turn prefetch once everything a call found
    is known and before any of it is shown: which of the records to keep, which to search again, which to
    disclose and which copy of a record to cite (``app.modules.retrieval.retrieved_review``). Answers
    ``(review, completed_at)``, stamped with ``retrieved_review.review_clock`` once the answer is built; the call uses
    it only when stamped by ``deadline`` and cancels a review still running then. A copy to cite is read through
    ``results.admission.read_cited`` before answering: the call reads nothing itself. It asks the person nothing. An
    error, a late answer or one that does not hold up leaves the call's results as they are, or, in a request whose
    state sets ``review_strict``, drops them. OSS: None, which keeps everything."""
    return None


def search_prompt_sections(context: "Mapping[str, Any]") -> "Mapping[str, str]":
    """Paragraphs of the knowledge-search mode text to replace for this request, by section name
    (``internal_search_prompt.REPLACEABLE_SECTIONS``; an empty text drops the paragraph). ``context``
    is the request's chat state. OSS: none, so the mode text is unchanged."""
    return {}


def pre_run_questions_budget(context: "AgentContext") -> float:
    """Seconds one pre-run question check may take for this request, counted from the moment its inputs are known,
    and so the time it always takes: an answer, no question, a failure and a late answer all return at that moment
    plus the budget. ``0`` (OSS): nothing is asked before a turn runs, ``pre_run_questions`` is not called and the
    check costs nothing."""
    return 0.0


async def pre_run_questions(
    context: "PreRunContext", prefetch_result: "PrefetchResult | None", deadline: float,
) -> "tuple[list[dict[str, Any]] | None, float] | None":
    """Before a turn runs, the one question to put to the person first, or ``None`` to run it. Called only when
    ``pre_run_questions_budget`` is above zero, for a turn that may show a card, and never for a turn that
    answers one. ``context.request`` is the request's state, ``context.query`` the person's message,
    ``context.search`` runs the one knowledge search a check may make (with the message, or a query of its own)
    under the same admission the knowledge-search tool would use and returns its response, and
    ``prefetch_result`` is the search already run for the turn, if any. Answers ``(questions, completed_at)``,
    stamped with ``retrieved_review.review_clock`` once the answer is built; the turn uses it only when stamped by
    ``deadline`` and cancels a check still running then. A question is
    ``{"question": str, "options": [{"id": str, "label": str, "kind": str}, ...]}``: at most one, and each
    option id a record that search or the prefetch admitted. Anything else, an error or a late answer asks nothing
    and the turn runs as it would have. OSS: nothing to ask."""
    return None


async def answer_choices(
    context: "AnswerChoiceContext", result: "AnsweredTurn",
) -> "AnswerChoices | None":
    """Called once a turn has answered, after a turn that ran only read-only tools (and never for the answer a
    pick started): a block of choices to show under the answer, ``{id, label, options: [{id, recordId?}]}``, or
    ``None`` for none. Ids only: ``label`` is the text shown, an option names a record by id and its title is
    decided when a reader opens the message. ``context.chosen`` is the pick that started this turn, if any
    (``app.agents.agent_loop.answer_choices``). Anything that does not hold up, an error or ``None`` offers no
    block. OSS: no block."""
    return None


async def chosen_records(context: "ChosenRecordsContext") -> "ChosenRecords | None":
    """Called once while a chat request is set up, before any tool runs: the records chosen earlier in this
    conversation (``ChosenRecords(record_ids=...)``), or ``ChosenRecords(unavailable=True)`` when they could not
    be derived for this request, or ``None`` for no choice. ``context`` holds the verified org, user and
    conversation and the request's state. A failure is never silent: an error, a timeout, an answer that does not
    hold up or ``unavailable`` leaves the request unfiltered and its answer carries a notice
    (``app.modules.retrieval.chosen_records``). OSS: ``None``, so a request and its answer are unchanged."""
    return None


def register_extra_agent_hooks(hooks: "HookRegistry", context: "AgentContext") -> None:
    """Hooks an edition adds to an agent turn. Both loops build their hooks through
    ``PipesHubAgentFactory._build_hooks``, which calls this after the completion gate and before the last
    POST_MODEL check and the per-tool approval gate. OSS: none."""
    pass


def extend_tool_grant(tool_names: list[str], context: "AgentContext", registry: "ToolRegistry") -> list[str]:
    """The tools an agent turn is granted, after the session's own grant. OSS: unchanged."""
    return tool_names


def split_record_continuation(
    record_ids: list[str], start_block: int, tool_state: dict[str, Any]
) -> list[tuple[list[str], int]] | None:
    """How one fetch that continues several records at one ``start_block`` is read: groups of ids, each with the
    block its read starts at, or ``None`` to refuse the call and ask for one record at a time. OSS: refuse, since
    one offset applied to every id re-reads whichever stopped later and skips the start of the others."""
    return None


async def shared_connector_instances(graph_provider: "IGraphDBProvider", user_id: str, org_id: str) -> list[dict]:
    """Personal connector instances other users shared with ``user_id``, which a chat may query read-only on their
    owner's credentials (``app.utils.connector_instances.fetch_shared_connector_instances``). OSS: none; a personal
    connector is its owner's alone."""
    return []


async def skill_offer_store(
    graph: "IGraphDBProvider", org_id: str, viewers: tuple[str | None, ...], assigned: frozenset[str],
    agent_key: str | None, *, teams: "Iterable[str]" = (),
) -> "GraphSkillStore":
    """The store a run's skill offer reads (``skills.offer.offered_skills``): what a run of the agent ``agent_key``,
    which assigns ``assigned``, by the person stamped under ``viewers``, in ``teams``, may be offered. OSS: the
    person's own skills, those shared with them and every skill the agent assigns while the agent's owner can
    still see it."""
    from app.agents.agent_loop.skills.graph_store import (
        GraphSkillStore,
        SkillVisibility,
    )
    from app.agents.agent_loop.skills.manager_factory import agent_grant
    from app.agents.agent_loop.skills.offer import OFFER_READER_IDENTITY

    return GraphSkillStore(
        graph, org_id, OFFER_READER_IDENTITY, visibility=SkillVisibility.of(viewers, shared=assigned, teams=teams),
        **(await agent_grant(graph, org_id, agent_key) if assigned else {}),
    )


def configure_app(app: "FastAPI", service: str) -> None:
    """Edition setup on a freshly built FastAPI app. `service` names the process. OSS: no-op."""
    pass


def paid_call_scope(claims: "Mapping[str, Any]") -> "contextlib.AbstractAsyncContextManager[None]":
    """Around one paid call at the paid-call endpoint, given the parse grant's verified claims: an edition may bind per-call
    context before the call and settle after it, whether it succeeds or fails. OSS: nothing."""
    return contextlib.nullcontext()


def extra_retained_streams() -> tuple[str, ...]:
    """Streams an edition produces beyond ``Topic`` and the Node topics, for the Redis Streams trimmer. OSS: none."""
    return ()


def external_stream_max_age_ms(settings: "RetentionSettings | None" = None) -> dict[str, int]:
    """Retained streams a reader outside PipesHub consumes, with the longest an entry stays (ms) while no group reads
    the stream, from ``settings`` (the stored ``dataRetention``) when given. The janitor never removes their groups. OSS: none."""
    return {}


def decorate_chat_model(model: "BaseChatModel", provider: str, model_name: str, config: dict) -> "BaseChatModel":
    """Wrap a chat model with edition extras. OSS: none."""
    return model


def ambient_cloud_credentials_allowed(model_config: "Mapping[str, Any]") -> bool:
    """Whether a model with no saved credentials may use this server's own. OSS: yes."""
    return True


async def bind_request_org_root(config_service: Any) -> None:  # noqa: ANN401
    """Record the caller's place for a model probe. OSS: nothing to record."""


def decorate_embeddings(embeddings: "Embeddings", provider: str, model_name: str, config: dict) -> "Embeddings":
    """Wrap an embeddings client with edition extras. OSS: none."""
    return embeddings


async def startup_embedding_configs(config_service: "ConfigurationService") -> list[dict]:
    """The embedding models the deployment indexes with, read while a service starts and no org is bound. Settings that
    cannot be read raise: an outage is not "none saved"."""
    from app.config.constants.service import config_node_constants

    ai_models = await config_service.get_config(config_node_constants.AI_MODELS.value, use_cache=False, raise_on_error=True)
    return (ai_models or {}).get("embedding") or []


async def read_effective_ai_models(
    config_service: "ConfigurationService", org_id: str, *, max_age_seconds: float
) -> dict | None:
    """The AI models document that applies to ``org_id``, as the AI-mode resolver reads it: through the config
    cache, no older than ``max_age_seconds``, and raising when the store cannot be read (an outage is never read as
    "nothing saved"). ``None`` when nothing is saved; a stored value that is not an object raises too.

    OSS: the deployment's one document. An edition may answer another document for the org; it must be the one
    Node's ``readStoredAiModelsConfig`` answers for that org, so both sides see the same mode.
    """
    from app.config.constants.service import config_node_constants

    document = await config_service.get_config(
        config_node_constants.AI_MODELS.value, use_cache=True, max_age_seconds=max_age_seconds, raise_on_error=True
    )
    if document is None or isinstance(document, dict):
        return document
    # A document that is not an object holds no readable mode: a failed read, never "nothing saved" (cloud).
    raise ValueError("the stored AI model settings are not a JSON object")


async def effective_ai_models_cached_at(config_service: "ConfigurationService", org_id: str) -> float | None:
    """When the copy of the document ``read_effective_ai_models`` just read for ``org_id`` was read from the store
    (monotonic seconds); ``None`` when that is not known, which the AI-mode resolver takes as the oldest a copy may be.

    OSS: the deployment's one document, whatever the org.
    """
    from app.config.constants.service import config_node_constants

    cached_at = getattr(config_service, "cached_at", None)
    return cached_at(config_node_constants.AI_MODELS.value) if callable(cached_at) else None


def get_group_membership_resolver(container: Any) -> "GroupMembershipResolver":  # noqa: ANN401 - an untyped dependency-injection object
    """Resolves a person's IdP group ids for identity forwarding to a model gateway.

    OSS knows no groups: the gateway receives the user id only.
    """
    from app.services.model_identity.groups import NoopGroupResolver

    return NoopGroupResolver()


def register_identity_forwarders(registry: "ForwarderRegistry") -> None:
    """Add edition-specific wire formats (for example signed JWT) to the forwarder registry. OSS: none."""
    pass


def get_web_access_gate() -> "WebAccessGate":
    """Decides which web searches and fetches may happen. OSS: any search, and any http(s) URL
    whose address is public (checked again for every redirect when it is fetched)."""
    from app.web.gate import DefaultWebAccessGate

    return DefaultWebAccessGate()


def sql_statement_run(query: str, source_type: str) -> str:
    """The text a live SQL query runs, which is what the table check reads. OSS: the PostgreSQL path runs only the
    final statement of the text."""
    from app.utils.execute_query import _last_sql_statement

    return _last_sql_statement(query) if source_type == "postgres" else query


def sql_table_guard() -> "SqlTableGuard":
    """The check a live SQL query passes before it runs, and which tables a person is shown. OSS: every table."""
    from app.utils.sql_table_guard import default_sql_table_guard

    return default_sql_table_guard()



def entity_sweep_collections() -> dict[str, str]:
    """Entity types of this edition whose points the entity index sweep also checks, mapped to the node
    collection that holds them. OSS: none beyond the shared ones."""
    return {}


def harness_edition() -> "HarnessEdition":
    """The ports an edition supplies to the agent harness (``harness_core.edition``). OSS: none, so every
    harness port is its default."""
    from harness_core.edition import NO_HARNESS_EDITION

    return NO_HARNESS_EDITION


# Multi-worker sync needs exclusion across processes, which this build does not
# have. It therefore pins the service to one worker: raising
# CONNECTOR_UVICORN_WORKERS here has never been safe, because exclusion would be
# a per-process dict plus a fail-open database read.


def max_connector_workers() -> int:
    """Always one. Multi-worker sync needs exclusion this build lacks."""
    return 1


async def create_coordinator(logger, config_service):
    """One worker, so an in-process registry is already an exact answer."""
    from app.connectors.core.sync.sync_coordinator import LocalSyncCoordinator

    return LocalSyncCoordinator(logger)


def bootstrap_guard(logger, config_service, **kwargs):
    """One process, so it is always the one that should bootstrap."""
    @contextlib.asynccontextmanager
    async def _single_process():
        yield True

    return _single_process()


async def bootstrap_leased_ids(connector_ids: list[str]) -> set[str]:
    """One process, so a restart has no live peer whose flag must stay."""
    return set()


def build_sync_dispatcher(logger, producer):
    """Syncs always run in this process."""
    from app.connectors.core.sync.sync_dispatcher import SyncEventDispatcher

    logger.info("Sync dispatch mode: inprocess")
    return SyncEventDispatcher(logger, producer)


def start_sync_reaper(graph_provider, coordinator, logger):
    """Nothing to reap: a single process owns all of its own sync state."""
    return None


async def stop_sync_reaper(task) -> None:
    return None


def sync_executor_enabled() -> bool:
    return False


def extra_builtin_pack_roots() -> list[str]:
    """Directories of built-in skill packs the edition adds to `builtin_packs/`. OSS: none."""
    return []


def skill_binary_resource_policy() -> "SkillBinaryResourcePolicy | None":
    """Which binary files a skill may bundle (`app/services/skills/binary_resources.py`). OSS: none, so a skill's
    files are text and an import skips binary ones."""
    return None


def connector_deleted_hook(app_container: Any) -> "Callable[[str, str], Awaitable[None]] | None":  # noqa: ANN401 - an untyped dependency-injection object
    """Called as ``hook(org_id, connector_id)`` once a connector's graph delete is done. OSS: nothing more to clean."""
    return None


async def janitor_settings_config(app_container: Any) -> "ConfigurationService":  # noqa: ANN401 - an untyped dependency-injection object
    """The config service the janitor reads ``dataRetention`` through. OSS: the service's own."""
    return app_container.config_service()


async def janitor_extra_tasks(app_container: Any, graph_provider: "IGraphDBProvider | None") -> list["JanitorTask"]:  # noqa: ANN401 - an untyped dependency-injection object
    """Janitor tasks an edition runs after the shared ones (``app.services.janitor.registry``). OSS: none."""
    return []


def org_redis_key_purgers() -> list["OrgRedisKeyPurger"]:
    """The edition's own per-organisation Redis keys, which the janitor's ``orgRedisKeys`` task removes once their
    organisation is gone. OSS: none."""
    return []


def org_purge_extension(app_container: Any) -> "OrgPurgeExtension":  # noqa: ANN401 - an untyped dependency-injection object
    """What an org purge erases beyond the shared steps (``app.services.principal_lifecycle.org_purge``). OSS: nothing:
    the settings outside the per-connector and per-toolset keys are the install's, and a new org reuses them."""
    from app.services.principal_lifecycle.org_purge import OrgPurgeExtension

    return OrgPurgeExtension()


async def admit_reindex(
    request: "Request", *, connector_id: str | None = None, record_id: str | None = None, depth: int = 0,
) -> None:
    """Called once a reindex has passed the caller's access checks, before it is queued. Raises
    ``HTTPException`` to refuse it. OSS: admits every one."""
