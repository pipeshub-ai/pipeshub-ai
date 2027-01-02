"""The assistant's knowledge-graph entity tools as API routes, for MCP clients.

Each route runs the same operation the in-product agent's tool runs
(``app.agents.actions.knowledge_graph.ops``), on a state built for the signed-in
caller (``knowledge_search._entity_state``): their access, and the limit of the
connected app making the request. Listings come back as the agent reads them,
in ``text``, without the Citation IDs only a chat answer can resolve.

What a deployment serves differs, and is decided here as the agent decides it,
from the request's ``KnowledgeGraphPolicy`` (the Labs knowledge-graph flags):

- entity search and an entity's records need the org's entity store and the
  entity tools;
- the named-entity type, co-mentions and typed values need named-entity
  extraction (``HIGH_ACCURACY_MODE`` or the org's Labs flag);
- searching inside the records that mention names needs, besides both, the
  ``ENTITY_SEARCH_TOOL`` switch;
- a person's records need people and companies on (the default), and no store.

``GET /search/entities/capabilities`` reports which hold for the caller, so a
client lists only what it can call; every route still checks its own gate,
since a client may call with what an earlier listing showed.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.agents.actions.knowledge_graph.ops.co_mentions import (
    TOO_SLOW_MSG as CO_MENTIONS_TOO_SLOW_MSG,
)
from app.agents.actions.knowledge_graph.ops.co_mentions import (
    execute_find_co_mentioned_entities,
)
from app.agents.actions.knowledge_graph.ops.entity_discovery import (
    NAMED_ENTITIES_DISABLED_MSG,
)
from app.agents.actions.knowledge_graph.ops.entity_filters import (
    SOURCES_LEFT_OUT_NOTE,
    limited_scope_note,
    load_entity_access_context,
)
from app.agents.actions.knowledge_graph.ops.entity_records import (
    LOOKUP_FAILED_MSG,
    NAMED_ENTITY_TYPE,
    execute_find_records_by_entity,
)
from app.agents.actions.knowledge_graph.ops.entity_search import (
    DEADLINE_SECONDS,
    NO_NAMES_MSG,
    TOO_SLOW_MSG,
    _nothing_to_search,
    build_linker,
    render_preamble,
)
from app.agents.actions.knowledge_graph.ops.people import execute_find_records_by_person
from app.agents.actions.knowledge_graph.ops.values import (
    NAME_TOO_SLOW_MSG,
    execute_find_records_by_value,
)
from app.agents.agent_loop.knowledge_graph_policy import knowledge_graph_policy_in
from app.api.connection_limit import (
    hide_record_parents_outside_connection,
    hide_record_source_paths,
)
from app.api.middlewares.auth import connection_limit, require_scopes
from app.api.middlewares.identified_caller import require_live_person
from app.api.record_parents import hide_record_parents_from_reader
from app.api.routes.knowledge_search import (
    SEARCH_SCOPES,
    _entity_state,
    _graph_provider,
    _retrieval_service,
    _user,
)
from app.api.routes.search import (
    _EMPTY_RETRIEVAL_STATUSES,
    _queries_for_search,
    _retrieve_chunks,
    _retrieve_fetch_limit,
)
from app.config.constants.arangodb import CollectionNames
from app.config.constants.service import OAuthScopes
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.modules.named_entities.domain.config import load_named_entity_config
from app.modules.named_entities.linking.mentions import MAX_MENTIONS, parse_mentions
from app.modules.named_entities.linking.records import readable_records
from app.modules.retrieval.entity_permissions import (
    SEARCHABLE_ENTITY_TYPES,
    EntityAccessError,
)
from app.modules.retrieval.people_lookup import (
    MAX_LIMIT as PEOPLE_MAX_LIMIT,
)
from app.modules.retrieval.people_lookup import (
    MIN_QUERY_CHARS as PEOPLE_MIN_QUERY_CHARS,
)
from app.modules.retrieval.people_lookup import (
    add_org_members,
    lookup_readable_people,
    lookup_recent_people,
    narrowed,
)
from app.modules.retrieval.person_roles import (
    AUTHOR_FACET_ROLES,
    LAST_MODIFIED_FACET_ROLES,
)
from app.modules.retrieval.retrieval_service import (
    RetrievalService,  # noqa: TC001 - FastAPI reads the annotation
)
from app.modules.retrieval.selection_scope import (
    SelectionNotReadyError,
    SelectionTooLargeError,
    within_connection,
)
from app.services.graph_db.interface.graph_db_provider import (
    STRICT_SCOPE_FILTER_KEY,
    IGraphDBProvider,
)
from app.services.model_identity.boundary import principal_from_request_user
from app.services.model_identity.runtime import call_scope
from app.services.model_identity.workload import Workload
from app.utils.error_class import error_text
from app.utils.user_messages import action_failed

router = APIRouter(tags=["Search"])

NOT_OFFERED_MSG = "Searching inside the records that mention names is not enabled in this deployment."
PEOPLE_OFF_MSG = "Finding a person's records is not enabled for this organization."
ENTITY_STORE_MISSING_MSG = "Entity lookup is not available: nothing has been indexed into the entity store yet."
# What the operations answer when they could not run, as opposed to a request
# they refuse: a retry may succeed, so these are 503s, never 400s.
_RETRYABLE = frozenset({
    LOOKUP_FAILED_MSG,
    TOO_SLOW_MSG,
    CO_MENTIONS_TOO_SLOW_MSG,
    NAME_TOO_SLOW_MSG,
    "Knowledge graph tool state not initialized.",
    "Graph provider not available.",
})
DEFAULT_PASSAGES = 10
MAX_PASSAGES = 50


def capabilities_of(state: dict[str, Any]) -> dict[str, bool]:
    """What this caller can be served, from one state: see the module docstring."""
    policy = knowledge_graph_policy_in(state)
    store = bool(state.get("entity_vector_store")) and policy.entity_tools
    named = policy.named_entities
    return {
        "entitySearch": store,
        "entityRecords": store,
        "namedEntities": named,
        "coMentions": named,
        "recordsByValue": named,
        "recordsByEntities": policy.search_by_entities,
        "recordsByPerson": policy.people_and_companies,
    }


def _text(result: tuple[bool, str]) -> JSONResponse:
    ok, text = result
    if ok:
        return JSONResponse(content={"text": text})
    raise HTTPException(status_code=503 if text in _RETRYABLE else 400, detail=text)


def _require(offered: bool, detail: str) -> None:  # noqa: FBT001 - a gate and why it is shut
    if not offered:
        raise HTTPException(status_code=404, detail=detail)


# ---------------------------------------------------------------------------
# capabilities
# ---------------------------------------------------------------------------
class EntityCapabilities(BaseModel):
    entitySearch: bool
    entityRecords: bool
    namedEntities: bool
    coMentions: bool
    recordsByValue: bool
    recordsByEntities: bool
    recordsByPerson: bool


@router.get("/search/entities/capabilities", dependencies=[Depends(require_scopes(*SEARCH_SCOPES))])
async def entity_capabilities(
    request: Request,
    graph_provider: IGraphDBProvider = Depends(_graph_provider),
) -> EntityCapabilities:
    """Which entity operations this deployment, org and caller are served."""
    return EntityCapabilities(**capabilities_of(await _entity_state(request, graph_provider)))


# ---------------------------------------------------------------------------
# an entity's records
# ---------------------------------------------------------------------------
class EntityRecordsQuery(BaseModel):
    entityId: str = Field(..., min_length=1, max_length=256)
    entityType: str = Field(..., min_length=1, max_length=64)
    recordTypes: list[str] | None = Field(default=None, max_length=20)
    limit: int = Field(20, ge=1, le=50)
    cursor: str | None = Field(default=None, min_length=1, max_length=4096)


@router.post("/search/entities/records", dependencies=[Depends(require_scopes(*SEARCH_SCOPES))])
async def entity_records(
    request: Request,
    body: EntityRecordsQuery,
    graph_provider: IGraphDBProvider = Depends(_graph_provider),
) -> JSONResponse:
    """The readable records connected to one entity, newest first, in pages.
    An entity the caller cannot reach and one with no readable records answer alike."""
    state = await _entity_state(request, graph_provider)
    caps = capabilities_of(state)
    _require(caps["entityRecords"], ENTITY_STORE_MISSING_MSG)
    entity_type = body.entityType.strip().lower()
    allowed = SEARCHABLE_ENTITY_TYPES & (knowledge_graph_policy_in(state).entity_types | {NAMED_ENTITY_TYPE})
    if entity_type not in allowed:
        raise HTTPException(status_code=400, detail=f"Unsupported entityType; use one of {sorted(allowed)}.")
    if entity_type == NAMED_ENTITY_TYPE and not caps["namedEntities"]:
        raise HTTPException(status_code=400, detail=NAMED_ENTITIES_DISABLED_MSG)
    return _text(await execute_find_records_by_entity(
        state, entity_id=body.entityId, entity_type=entity_type,
        record_types=body.recordTypes, limit=body.limit, cursor=body.cursor,
    ))


# ---------------------------------------------------------------------------
# co-mentioned entities
# ---------------------------------------------------------------------------
class CoMentionedQuery(BaseModel):
    entityIds: list[str] = Field(..., min_length=1, max_length=20)
    kinds: list[str] | None = Field(default=None, max_length=20)
    limit: int = Field(20, ge=1, le=50)


@router.post("/search/entities/co-mentioned", dependencies=[Depends(require_scopes(*SEARCH_SCOPES))])
async def co_mentioned_entities(
    request: Request,
    body: CoMentionedQuery,
    graph_provider: IGraphDBProvider = Depends(_graph_provider),
) -> JSONResponse:
    """The named entities mentioned in the readable records that mention one entity, most first."""
    state = await _entity_state(request, graph_provider)
    _require(capabilities_of(state)["coMentions"], NAMED_ENTITIES_DISABLED_MSG)
    return _text(await execute_find_co_mentioned_entities(
        state, entity_ids=body.entityIds, kinds=body.kinds, limit=body.limit,
    ))


# ---------------------------------------------------------------------------
# a person's records
# ---------------------------------------------------------------------------
class PersonRecordsQuery(BaseModel):
    person: str = Field(..., min_length=1, max_length=320)
    roles: list[str] | None = Field(default=None, max_length=20)
    recordTypes: list[str] | None = Field(default=None, max_length=20)
    limit: int = Field(20, ge=1, le=50)
    cursor: str | None = Field(default=None, min_length=1, max_length=4096)


@router.post("/search/records/by-person", dependencies=[Depends(require_scopes(*SEARCH_SCOPES))])
async def records_by_person(
    request: Request,
    body: PersonRecordsQuery,
    graph_provider: IGraphDBProvider = Depends(_graph_provider),
) -> JSONResponse:
    """The readable records the connectors link to a person by role, newest first.
    ``person`` is a full name, an email, or "me"."""
    state = await _entity_state(request, graph_provider)
    _require(capabilities_of(state)["recordsByPerson"], PEOPLE_OFF_MSG)
    return _text(await execute_find_records_by_person(
        state, person=body.person, roles=body.roles, record_types=body.recordTypes,
        limit=body.limit, cursor=body.cursor,
    ))


# ---------------------------------------------------------------------------
# people to pick in a people filter
# ---------------------------------------------------------------------------
PEOPLE_QUERY_TOO_SHORT_MSG = f"Type at least {PEOPLE_MIN_QUERY_CHARS} characters of a name or a whole email."
PEOPLE_LOOKUP_FAILED_MSG = "People could not be looked up right now; try again."
PEOPLE_AGENT_TOO_LARGE_MSG = "This agent's knowledge is too large to search."
PEOPLE_MAX_CONNECTOR_IDS = 100
PEOPLE_CONNECTOR_IDS_MAX_LENGTH = 8000
PEOPLE_TOO_MANY_CONNECTORS_MSG = f"Name at most {PEOPLE_MAX_CONNECTOR_IDS} sources."
_CONNECTOR_IDS_PATTERN = r"^[A-Za-z0-9_\-:.,]*$"
_PEOPLE_ROLES = {"author": AUTHOR_FACET_ROLES, "editor": LAST_MODIFIED_FACET_ROLES}
# The agent keys that mean "no saved agent": the default assistant reads whatever the caller reads.
_NO_AGENT_KEYS = frozenset({"agentIdPlaceholder"})


# The answer is a bare list, so what it leaves out is said beside it. Node passes it on (``SOURCES_LEFT_OUT_HEADER`` in
# ``ai.service.command.ts``).
SOURCES_LEFT_OUT_HEADER = "X-Pipeshub-Sources-Left-Out"


class PersonOption(BaseModel):
    id: str
    name: str
    isCurrentUser: bool
    # False for an org member listed without a readable record by them in this scope: picking them matches nothing.
    linked: bool = True


def _may_list_members(request: Request) -> bool:
    """Whether the org's member list may be added: always for a sign-in, and for an OAuth app or token only with the
    scope ``GET /users`` asks for, so a search-only token lists no one it could not list before."""
    user = getattr(request.state, "user", None) or {}
    return not user.get("isOAuth", False) or OAuthScopes.USER_READ.value in (user.get("oauthScopes") or [])


async def _agent_filters(
    request: Request, graph_provider: IGraphDBProvider, org_id: str, user_id: str, agent_key: str,
) -> dict[str, Any]:
    """The turn filters a chat with ``agent_key`` would search, for the caller, as the agent chat route resolves
    them; a 404 for an agent the caller cannot use, whatever the reason."""
    from app.agents.run_definition import ASSISTANT_AGENT_KEY
    from app.api.middlewares.identified_caller import refuse_unidentified_caller
    from app.api.routes.agent import (
        AgentNotFoundError,
        _assert_agent_belongs_to_caller_org,
        _get_user_document,
        _require_live_person,
        _resolve_turn_filters,
        agent_for_chat,
    )

    container = request.app.container
    logger = container.logger()
    user = request.state.user or {}
    refuse_unidentified_caller(user)
    if agent_key == ASSISTANT_AGENT_KEY:
        raise AgentNotFoundError(agent_key)
    agent = await graph_provider.get_agent(agent_key, org_id)
    if not agent:
        raise AgentNotFoundError(agent_key)
    await _assert_agent_belongs_to_caller_org(agent, graph_provider, org_id, agent_key)
    user_doc = await _get_user_document(user_id, graph_provider, logger)
    _require_live_person(user_doc)
    if not await graph_provider.check_agent_permission(agent_key, user_doc["_key"], org_id):
        raise AgentNotFoundError(agent_key)
    agent = await agent_for_chat(
        agent, graph_provider, org_id, agent_key, container.config_service(), skills=False,
    )
    # Read as the caller, never as an agent's service account: the list names only people the caller can read.
    filters = await _resolve_turn_filters(
        agent_id=agent_key,
        agent_knowledge=agent.get("knowledge") or [],
        requested_filters=None,
        graph_provider=graph_provider,
        caller_user_id=user_id,
        org_id=org_id,
        logger=logger,
        connection_sources=connection_limit(user),
        retrieval_user_id=user_id,
        admit_project_collections=False,
    )
    # An agent left with no source reads nothing, never everything the caller reads.
    return {**filters, STRICT_SCOPE_FILTER_KEY: True}


async def _caller_nodes(
    graph_provider: IGraphDBProvider, org_id: str, user_id: str,
) -> tuple[str, list[tuple[str, str]], dict[str, Any]]:
    """The caller's graph key in the org, their user nodes (their own and any other of their email) and their user
    document. The user is read by id; a document of another org, or none, is unknown state."""
    users = CollectionNames.USERS.value
    try:
        doc = await graph_provider.get_user_by_user_id(user_id, raise_on_error=True, org_id=org_id) or {}
        key = str(doc.get("_key") or doc.get("id") or "")
        if not key or doc.get("orgId") != org_id:
            raise PermissionVerificationUnavailableError()
        email = (doc.get("email") or "").strip()
        same = await graph_provider.find_users(org_id, email, limit=PEOPLE_MAX_LIMIT) if email else []
    except PermissionVerificationUnavailableError:
        raise
    except Exception as exc:
        raise PermissionVerificationUnavailableError() from exc
    nodes = [(users, key), *((users, u["id"]) for u in same if (u.get("email") or "").casefold() == email.casefold() and u.get("id"))]
    return key, list(dict.fromkeys(nodes)), doc


@router.get(
    "/search/people", dependencies=[Depends(require_scopes(*SEARCH_SCOPES))], response_model=list[PersonOption],
)
async def search_people(
    request: Request,
    response: Response,
    q: str = Query("", max_length=200),
    agentKey: str | None = Query(None, min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_\-:.]+$"),
    role: Literal["author", "editor"] = "author",
    limit: int = Query(PEOPLE_MAX_LIMIT, ge=1, le=PEOPLE_MAX_LIMIT),
    connectorIds: str | None = Query(None, max_length=PEOPLE_CONNECTOR_IDS_MAX_LENGTH, pattern=_CONNECTOR_IDS_PATTERN),
    members: bool = Query(False),  # noqa: FBT001 - a query parameter
    graph_provider: IGraphDBProvider = Depends(_graph_provider),
) -> list[PersonOption]:
    """People to pick in an Author (or, with ``role=editor``, a Last modified by) filter: those whose name starts with
    ``q`` (or whose email is ``q``) and who are linked by that role to a record the caller can read, inside the
    agent's knowledge when ``agentKey`` is given and inside ``connectorIds`` (apps or collections) when given. An empty
    ``q`` lists the caller first, then the people linked by that role to the caller's most recent searchable (indexed)
    readable records (up to ``RECENT_RECORD_SCAN`` of them), newest first by the record's source last-modified time,
    else its update time. A listed person is named by their name; an exact-email search may not find them.
    ``members`` also lists the org's other members after them (``add_org_members``), marked ``linked`` false.
    ``SOURCES_LEFT_OUT_HEADER`` is set when not every source the caller may open records in was read: someone may then be
    missing, and ``linked`` false is not known to be so."""
    org_id, user_id = _user(request)
    asked = " ".join(q.split())
    if asked and len(asked) < PEOPLE_MIN_QUERY_CHARS:
        raise HTTPException(status_code=400, detail=PEOPLE_QUERY_TOO_SHORT_MSG)
    within = None if connectorIds is None else [c for c in connectorIds.split(",") if c]
    if within is not None and len(within) > PEOPLE_MAX_CONNECTOR_IDS:
        raise HTTPException(status_code=400, detail=PEOPLE_TOO_MANY_CONNECTORS_MSG)
    logger = request.app.container.logger()
    state = await _entity_state(request, graph_provider)
    if agentKey and agentKey not in _NO_AGENT_KEYS:
        try:
            state["filters"] = await _agent_filters(request, graph_provider, org_id, user_id, agentKey)
        except SelectionTooLargeError as exc:
            raise HTTPException(status_code=400, detail=PEOPLE_AGENT_TOO_LARGE_MSG) from exc
        except (SelectionNotReadyError, PermissionVerificationUnavailableError) as exc:
            raise HTTPException(status_code=503, detail=PEOPLE_LOOKUP_FAILED_MSG) from exc
    try:
        me_key, mine, me = await _caller_nodes(graph_provider, org_id, user_id)
        # A removed or switched-off account lists no one, even on a session that has not expired yet.
        require_live_person(me)
        try:
            context = narrowed(await load_entity_access_context(state), within)
        except (EntityAccessError, SelectionNotReadyError) as exc:
            raise PermissionVerificationUnavailableError() from exc
        if not asked:
            name = (me.get("fullName") or "").strip() or (me.get("email") or "").strip()
            people = await lookup_recent_people(
                graph_provider, context, roles=_PEOPLE_ROLES[role], limit=limit, caller_nodes=mine,
                caller={"id": me_key, "name": name, "isCurrentUser": True} if name else None,
            )
        else:
            people = await lookup_readable_people(
                graph_provider, context, q=asked, roles=_PEOPLE_ROLES[role], limit=limit, caller_nodes=mine,
            )
        if members and _may_list_members(request):
            people = await add_org_members(graph_provider, org_id, people, q=asked, limit=limit, caller_nodes=mine)
    except PermissionVerificationUnavailableError as exc:
        logger.warning("search_people.lookup_failed", extra={"error_class": type(exc).__name__})
        raise HTTPException(status_code=503, detail=PEOPLE_LOOKUP_FAILED_MSG) from exc
    if context.leaves_out:
        response.headers[SOURCES_LEFT_OUT_HEADER] = "true"
    return [PersonOption(**p) for p in people]


# ---------------------------------------------------------------------------
# typed values
# ---------------------------------------------------------------------------
class ValueRecordsQuery(BaseModel):
    kinds: list[str] | None = Field(default=None, max_length=20)
    name: str | None = Field(default=None, min_length=1, max_length=200)
    entityIds: list[str] | None = Field(default=None, max_length=20)
    dateFrom: str | None = Field(default=None, max_length=64)
    dateTo: str | None = Field(default=None, max_length=64)
    amountMin: float | None = None
    amountMax: float | None = None
    currency: str | None = Field(default=None, max_length=16)
    quantityMin: float | None = None
    quantityMax: float | None = None
    dimension: str | None = Field(default=None, max_length=64)
    percentMin: float | None = None
    percentMax: float | None = None
    recordTypes: list[str] | None = Field(default=None, max_length=20)
    sourceIds: list[str] | None = Field(default=None, max_length=50)
    limit: int = Field(20, ge=1, le=50)
    cursor: str | None = Field(default=None, min_length=1, max_length=4096)


@router.post("/search/records/by-value", dependencies=[Depends(require_scopes(*SEARCH_SCOPES))])
async def records_by_value(
    request: Request,
    body: ValueRecordsQuery,
    graph_provider: IGraphDBProvider = Depends(_graph_provider),
) -> JSONResponse:
    """The readable records that mention a typed value: a date range, an amount,
    a quantity or a percentage, however the record writes it."""
    state = await _entity_state(request, graph_provider)
    _require(capabilities_of(state)["recordsByValue"], NAMED_ENTITIES_DISABLED_MSG)
    # A name that is not an exact match goes through one model check: bound to the caller, as a chat turn is.
    async with call_scope(
        principal_from_request_user(request.state.user), Workload.SEARCH,
        config_service=state["config_service"], container=request.app.container,
    ):
        result = await execute_find_records_by_value(
            state,
            kinds=body.kinds, name=body.name, entity_ids=body.entityIds,
            date_from=body.dateFrom, date_to=body.dateTo,
            amount_min=body.amountMin, amount_max=body.amountMax, currency=body.currency,
            quantity_min=body.quantityMin, quantity_max=body.quantityMax, dimension=body.dimension,
            percent_min=body.percentMin, percent_max=body.percentMax,
            record_types=body.recordTypes, source_ids=body.sourceIds,
            limit=body.limit, cursor=body.cursor,
        )
    return _text(result)


# ---------------------------------------------------------------------------
# passages inside the records that mention names
# ---------------------------------------------------------------------------
class Mention(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    kind: str | None = Field(default=None, max_length=64)


class EntityRecordsSearchQuery(BaseModel):
    mentions: list[Mention] = Field(..., min_length=1, max_length=MAX_MENTIONS)
    match: Literal["any", "all"] = "any"
    query: str | None = Field(default=None, max_length=1000)
    limit: int = Field(DEFAULT_PASSAGES, ge=1, le=MAX_PASSAGES)
    maxChunksPerRecord: int | None = Field(None, ge=1, le=MAX_PASSAGES)


@router.post("/search/records/by-entities", dependencies=[Depends(require_scopes(*SEARCH_SCOPES))])
async def records_by_entities(
    request: Request,
    body: EntityRecordsSearchQuery,
    graph_provider: IGraphDBProvider = Depends(_graph_provider),
    retrieval_service: RetrievalService = Depends(_retrieval_service),
) -> JSONResponse:
    """Each name linked to the entities extracted from the documents (an exact
    name settles it; look-alikes go through one model check), then the best
    passages for ``query`` (the names when none is given) inside the readable
    records that mention them: any of them, or all of them for ``match="all"``.
    ``entities`` says how each name was resolved."""
    state = await _entity_state(request, graph_provider)
    _require(capabilities_of(state)["recordsByEntities"], NOT_OFFERED_MSG)
    parsed = parse_mentions([m.model_dump(exclude_none=True) for m in body.mentions])
    notes = list(parsed.notes)
    if not parsed.mentions:
        raise HTTPException(status_code=400, detail=" ".join([*notes, NO_NAMES_MSG]))
    match_all = body.match == "all" and len(parsed.mentions) > 1
    question = (body.query or "").strip()
    state["query"] = question
    user = request.state.user
    org_id, user_id = _user(request)
    container = request.app.container
    logger = container.logger()
    async with call_scope(
        principal_from_request_user(user), Workload.SEARCH,
        config_service=state["config_service"], container=container,
    ):
        started = time.monotonic()
        try:
            context, config = await asyncio.gather(
                load_entity_access_context(state), load_named_entity_config(state["config_service"]),
            )
            linker = build_linker(state, graph_provider, context, aliases=config.link_aliases)
            linking = await asyncio.wait_for(linker.link(parsed.mentions, question=question), timeout=DEADLINE_SECONDS)
            scope = await asyncio.wait_for(
                readable_records(graph_provider, context, linking.results, match_all=match_all),
                timeout=max(1.0, DEADLINE_SECONDS - (time.monotonic() - started)),
            )
        except TimeoutError as exc:
            raise HTTPException(status_code=503, detail=TOO_SLOW_MSG) from exc
        except EntityAccessError as exc:
            logger.warning("records by entities: access check failed: %s", type(exc).__name__)
            raise HTTPException(status_code=503, detail=LOOKUP_FAILED_MSG) from exc
        except Exception as exc:
            # A failed lookup must read as a failure, never as "no records".
            logger.exception("records by entities: lookup failed")
            raise HTTPException(status_code=503, detail=LOOKUP_FAILED_MSG) from exc

        if context.leaves_out:
            notes.append(SOURCES_LEFT_OUT_NOTE)
        preamble = render_preamble(linking, scope, match_all=match_all, notes=notes).strip()
        if not scope.virtual_record_ids:
            nothing = " ".join(filter(None, (_nothing_to_search(linking, match_all=match_all), limited_scope_note(context))))
            return JSONResponse(content={"entities": f"{preamble}\n\n{nothing}", "chunks": [], "incomplete": context.leaves_out})

        searched = question or " ".join(result.mention.name for result in linking.results)
        try:
            # No ``code_vector_scope``: this route is a tool call with its own body, not a chat turn, and it searches the records the
            # named entities already select, so it reads every point of them whatever the chat's ``codeVectorScope`` is.
            results = await retrieval_service.search_with_filters(
                queries=_queries_for_search(searched, None, None),
                org_id=org_id,
                user_id=user_id,
                limit=_retrieve_fetch_limit(body.limit, body.maxChunksPerRecord),
                filter_groups=within_connection({}, connection_limit(user)),
                virtual_record_ids_from_tool=list(scope.virtual_record_ids),
                knowledge_search=True,
            )
            await hide_record_parents_from_reader(graph_provider, org_id, user_id, results)
            await hide_record_parents_outside_connection(request, graph_provider, org_id, user_id, results)
            hide_record_source_paths(request, results)
        except Exception as exc:
            logger.error("records by entities: search failed: %s", error_text(exc), exc_info=True)
            raise HTTPException(status_code=500, detail=action_failed("search these records")) from exc

    status_code = results.get("status_code", 500)
    if not results.get("searchResults"):
        if status_code == 200 or results.get("status") in _EMPTY_RETRIEVAL_STATUSES:
            return JSONResponse(content={
                "entities": preamble, "chunks": [],
                "incomplete": bool(results.get("searchIncomplete")) or context.leaves_out, "message": results.get("message"),
            })
        return JSONResponse(status_code=status_code, content={"message": results.get("message")})
    return JSONResponse(content={
        "entities": preamble,
        "chunks": _retrieve_chunks(results, body.maxChunksPerRecord)[: body.limit],
        "incomplete": bool(results.get("searchIncomplete")) or context.leaves_out,
    })
