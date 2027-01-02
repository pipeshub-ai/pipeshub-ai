"""Exact-text (grep) search and knowledge-graph entities as API routes.

All reuse what the assistant's tools run, so access is decided in the same
places: grep through ``merge_pattern_match_results`` (the permission check
semantic search uses, after a storage grep that sees only readable records),
entities through ``entity_permissions``. No route has a way to see a record
the caller cannot read, and the caller is always the signed-in user: the
bodies carry no organisation or user id.
"""
from __future__ import annotations

import asyncio
import fnmatch
import json
import logging
import re
import shlex
import time
from typing import TYPE_CHECKING, Any, Literal

import regex
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator

from app.agents.actions.knowledge_graph.listing_citations import (
    LISTING_CITATIONS_OFF_KEY,
)
from app.agents.actions.knowledge_graph.ops.entity_discovery import (
    execute_search_entities,
)
from app.agents.actions.knowledge_graph.ops.entity_filters import (
    SOURCES_LEFT_OUT_NOTE,
    load_entity_access_context,
)
from app.agents.actions.knowledge_graph.views import _compact_date
from app.agents.agent_loop.knowledge_graph_policy import (
    decide_knowledge_graph_policy,
    knowledge_graph_policy_in,
)
from app.api.connection_limit import connection_apps
from app.api.middlewares.auth import connection_limit, require_scopes
from app.config.constants.arangodb import CollectionNames
from app.config.constants.service import OAuthScopes
from app.core.org_context import (
    MissingOrgContext,
    SystemContextNotAllowed,
    current,
    spawn_in_request,
)
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.models.entities import learn_app_types, shown_web_url
from app.models.source_dates import RecordDates
from app.modules.artifacts.reader import record_artifact_reader
from app.modules.retrieval.allowed_scope import is_record_level
from app.modules.retrieval.entity_permissions import (
    SEARCHABLE_ENTITY_TYPES,
    EntityAccessError,
    list_accessible_entity_records,
)
from app.modules.retrieval.filter_schema import validate_request_filters
from app.modules.retrieval.listing_cursor import ListingCursor
from app.modules.retrieval.retrieval_service import (
    RetrievalService,  # noqa: TC001 - FastAPI reads the annotation
)
from app.modules.retrieval.selection_scope import (
    SelectionNotReadyError,
    SelectionTooLargeError,
    prepare_turn_scope,
    within_connection,
)
from app.services.graph_db.interface.graph_db_provider import (
    SELECTION_APPS_FILTER_KEY,
    IGraphDBProvider,
)
from app.services.graph_db.taxonomy import (
    TAXONOMY_EDGE_COLLECTIONS,
    TAXONOMY_ENTITY_TYPE_BY_COLLECTION,
)
from app.utils.chat_helpers import resolve_frontend_url
from app.utils.error_class import error_text
from app.utils.grep_lines import (
    COMPRESSED_MARK,
    LINE_MATCH_TIMEOUT_SECS,
    ere_prefilter,
    find_matches_bounded,
    literal_prefilter,
)
from app.utils.pattern_match import (
    PatternMatchCoverage,
    await_pattern_match,
    check_pattern_match_eligible,
    merge_pattern_match_results,
    render_pattern_match_coverage_note,
    run_pattern_match_with_llm_grep,
    validate_pattern_match_command,
)
from app.utils.user_messages import action_failed

if TYPE_CHECKING:
    from app.config.configuration_service import ConfigurationService

router = APIRouter(tags=["Search"])
logger = logging.getLogger(__name__)

SEARCH_SCOPES = (OAuthScopes.SEMANTIC_READ, OAuthScopes.SEMANTIC_WRITE)
MAX_PATTERN_CHARS = 500
# A counted repeat above this, or one nested in another, makes the regex compiler build a state per repetition (a 33-character pattern
# can take 20 seconds and tens of gigabytes), and compiling has no time limit: such a pattern is refused before it is compiled.
MAX_REPEAT_COUNT = 100
# Groups open inside each other (deeper patterns make the compiler recurse until it fails).
MAX_GROUP_DEPTH = 20
# Characters of one response, and of one record's text, searched; past them the answer says it is incomplete.
MAX_RESPONSE_CHARS = 1_000_000
MAX_RECORD_CHARS = 5_000_000
# shortcut: the stored JSON carries structure around the text, so its size is bounded at 4 times the text limit; tighten when the stored size is the text size.
MAX_STORED_BYTES = 4 * MAX_RECORD_CHARS
_QUANTIFIER = re.compile(r"\{(\d*)(?:,(\d*))?\}")
_REFERENCE_ESCAPES = frozenset("123456789gk")
# The only ``(?`` forms a pattern may use: plain, look-around, named and case-insensitive groups. Every other form changes how the
# rest of the pattern is read (verbose mode ignores spaces, which hides a repeat nested in another; version switches; scoped flags;
# comments) or refers back to a group (recursion, \g-style calls), so it is refused instead of modelled.
_GROUP_OPEN = re.compile(r"\(\?(?::|=|!|<=|<!|i:|P<[A-Za-z_]\w*>)")
# Records read for line matches (or labels) at once; each is a blob fetch.
_LOAD_CONCURRENCY = 8
# Readable records one app may give back (the request's ``limit`` cuts after).
MAX_RECORDS_PER_APP = 100
# Share of ``timeBudgetMs`` for finding records; the rest is for reading them.
_FIND_SHARE = 0.6


async def _retrieval_service(request: Request) -> RetrievalService:
    return await request.app.container.retrieval_service()


async def _graph_provider(request: Request) -> IGraphDBProvider:
    return await request.app.container.graph_provider()


def _user(request: Request) -> tuple[str, str]:
    """The caller, from the org context the auth middleware bound (never from the body or the claims read here)."""
    try:
        ctx = current()
    except (MissingOrgContext, SystemContextNotAllowed) as exc:
        raise HTTPException(status_code=401, detail="Sign in again; your session has no organisation or user.") from exc
    user_id = ctx.user_id or request.state.user.get("userId")
    if not ctx.org_id or not user_id:
        raise HTTPException(status_code=401, detail="Sign in again; your session has no organisation or user.")
    return ctx.org_id, user_id



# ---------------------------------------------------------------------------
# grep
# ---------------------------------------------------------------------------
class GrepQuery(BaseModel):
    pattern: str = Field(..., min_length=1, max_length=MAX_PATTERN_CHARS)
    # False: the pattern is literal text. True: an extended regular expression.
    regex: bool = False
    caseSensitive: bool = False
    # Same shape and meaning as search: connector ids in ``apps``, collection ids in ``kb``.
    filters: dict[str, Any] | None = None
    # Shell-style globs on the record name (and a code file's path); a record
    # matching any is kept. Applied after the access check.
    paths: list[str] | None = Field(default=None, max_length=20)
    limit: int = Field(20, ge=1, le=100)
    contextLines: int = Field(2, ge=0, le=10)
    maxMatchesPerRecord: int = Field(5, ge=1, le=50)
    timeBudgetMs: int = Field(8000, ge=500, le=30000)

    _validate_filters = field_validator("filters")(validate_request_filters)

    @field_validator("pattern")
    @classmethod
    def _single_line(cls, value: str) -> str:
        if "\n" in value or "\r" in value or "\x00" in value:
            raise ValueError("pattern must be one line")
        return value


def _unsafe_regex(pattern: str) -> str | None:
    """Why *pattern* will not be run, or None. Scans the pattern without compiling it: a counted repeat above ``MAX_REPEAT_COUNT``, a
    counted repeat inside a counted repeat, and every kind of reference to an earlier group (numbered, named, relative, recursion) are
    refused. Escapes and character classes are skipped, so an escaped backslash followed by 1, or ``[{99}]``, is not mistaken for either."""
    stack: list[bool] = [False]  # per open group: does it hold a counted repeat?
    last_counted = False  # does the atom just read hold one?
    has_atom = False  # is there anything before this point in the group for a repeat to apply to?
    i, n = 0, len(pattern)
    while i < n:
        c = pattern[i]
        if c == "\\":
            nxt = pattern[i + 1] if i + 1 < n else ""
            if nxt in _REFERENCE_ESCAPES:
                return "References to earlier groups (back-references, \\g, \\k) are not supported."
            i += 2
            if nxt and nxt in "pPxNu" and i < n and pattern[i] == "{":  # \p{L}, \x{41}: a name, not a repeat
                i = pattern.find("}", i) + 1 or n
            last_counted = False
        elif c == "[":
            i += 1
            if i < n and pattern[i] == "^":
                i += 1
            if i < n and pattern[i] == "]":
                i += 1
            while i < n and pattern[i] != "]":
                i += 2 if pattern[i] == "\\" else 1
            i += 1
            last_counted = False
        elif c == "(":
            if pattern.startswith("(?i)", i):  # a flag: it opens no group
                i += 4
                continue
            if pattern.startswith("(?", i):
                if not (m := _GROUP_OPEN.match(pattern, i)):
                    return "Only plain, look-around, named and (?i) groups are supported; flags, comments, recursion and group references are not."
                i = m.end()
            else:
                i += 1
            stack.append(False)
            if len(stack) > MAX_GROUP_DEPTH:
                return f"Groups nested deeper than {MAX_GROUP_DEPTH} are not supported."
            last_counted = False
            has_atom = False
            continue
        elif c == ")":
            held = stack.pop() if len(stack) > 1 else False
            stack[-1] = stack[-1] or held
            last_counted = held
            has_atom = True
            i += 1
            continue
        elif c == "{" and has_atom and (q := _QUANTIFIER.match(pattern, i)) and (q.group(1) or q.group(2)):
            if any(g and int(g) > MAX_REPEAT_COUNT for g in q.groups()):
                return f"A repeat count above {MAX_REPEAT_COUNT} is not supported."
            if last_counted:
                return "A counted repeat inside another counted repeat is not supported."
            stack[-1] = True
            last_counted = True
            i = q.end()
            continue
        elif c == "|":
            has_atom = False
            last_counted = False
            i += 1
            continue
        else:
            last_counted = False
            i += 1
        has_atom = True
    return None


def _grep_command(body: GrepQuery) -> tuple[str, regex.Pattern[str]]:
    """The grep command the pattern-match layer runs, and the compiled pattern
    that finds the matching lines. 400 for a pattern it will not run.

    Python's ``regex`` decides which lines match. Records are stored as one
    line of JSON, so grep only picks the records worth reading, by text every
    match must contain, as the storage writer spells it (see
    ``literal_prefilter`` and ``ere_prefilter``); a regular expression with no
    such text picks every record.
    """
    if body.regex and (reason := _unsafe_regex(body.pattern)):
        raise HTTPException(status_code=400, detail=reason)
    ignore_case = not body.caseSensitive
    try:
        compiled = regex.compile(
            body.pattern if body.regex else regex.escape(body.pattern),
            regex.IGNORECASE if ignore_case else 0,
        )
        if body.regex:
            prefilter, ignore_case = ere_prefilter(body.pattern, ignore_case=ignore_case)
        else:
            prefilter = literal_prefilter(body.pattern, ignore_case=ignore_case)
    except regex.error as exc:
        raise HTTPException(status_code=400, detail=f"Invalid regular expression: {exc}") from exc
    # The prefilter is an extended regular expression, so it can be joined
    # with the mark of records stored compressed (always read, as grep cannot
    # see their text).
    def build(prefilter: str) -> str:
        return (
            f"grep -rc{'i' if ignore_case else ''}{'E' if prefilter else 'F'} "
            f"-e {shlex.quote(f'{prefilter}|{COMPRESSED_MARK}' if prefilter else '')} ."
        )

    command = build(prefilter)
    ok, error = validate_pattern_match_command(command)
    if not ok:
        # Characters no command may hold: read every record instead.
        command = build("")
        ok, error = validate_pattern_match_command(command)
    if not ok:
        raise HTTPException(status_code=400, detail=f"This pattern cannot be searched: {error}")
    return command, compiled


async def _turn_scope(
    graph_provider: IGraphDBProvider, user_id: str, org_id: str,
    filters: dict[str, Any] | None, limit: dict[str, list[str]] | None,
    *, too_large: str = "This connection's limit is too large to search.", vector_ready: bool = True,
) -> dict[str, Any]:
    """The request's filters as a chat turn resolves them, bound by the limit of
    the connected app making it, if any (see ``prepare_turn_scope``)."""
    try:
        return await prepare_turn_scope(
            graph_provider, user_id, org_id, filters, connection_sources=limit, require_vector_ready=vector_ready,
        )
    except SelectionTooLargeError as exc:
        raise HTTPException(status_code=400, detail=too_large) from exc
    except (SelectionNotReadyError, PermissionVerificationUnavailableError) as exc:
        raise HTTPException(status_code=503, detail="Access could not be checked right now; try again.") from exc


async def _reachable_scope(
    graph_provider: IGraphDBProvider, org_id: str, user_id: str, filters: dict[str, Any],
    limit_reach: frozenset[str] | None = None,
) -> dict[str, Any] | None:
    """*filters* with ``apps`` and ``kb`` cut to the connectors and collections
    the caller reaches (and, for a connected app, that its limit reaches), or
    None when the request named some and none are left.
    A connector the caller cannot reach is never grepped, so nothing about it
    (that it exists, how long it took) can show in the answer: one outside the
    limit answers exactly as one that does not exist."""
    named = {k: list(filters[k]) for k in ("apps", "kb", SELECTION_APPS_FILTER_KEY) if filters.get(k)}
    if not named:
        return filters
    reach = {a["_key"] for a in await graph_provider.get_org_apps(org_id, active_only=False) if a.get("_key")}
    containers = await graph_provider.get_accessible_containers(user_id=user_id, org_id=org_id)
    # Grants to single records name no connector, and a fallback names no
    # containers at all: there the org's apps are the bound, and the access
    # check on each record is what decides.
    if containers is not None and not containers.fallback_reason and not containers.direct_records:
        groups = containers.record_group_ids | containers.root_group_ids
        rows = await graph_provider.get_nodes_by_field_in(
            CollectionNames.RECORD_GROUPS.value, "id", sorted(groups), ["id", "connectorId"],
        ) if groups else []
        reach &= set(containers.app_ids) | {r["connectorId"] for r in rows or [] if r.get("connectorId")}
    if limit_reach is not None:
        reach &= limit_reach
    kept = {k: [i for i in ids if i in reach] for k, ids in named.items()}
    if not any(kept.values()):
        return None
    return {**filters, **kept}


def _path_matches(globs: list[str] | None, record: dict[str, Any]) -> bool:
    if not globs:
        return True
    names = [record.get("recordName") or "", record.get("filePath") or "", record.get("path") or ""]
    return any(fnmatch.fnmatchcase(n.lower(), g.lower()) for g in globs for n in names if n)


def _matches_any(compiled: regex.Pattern[str], *texts: str | None) -> bool:
    try:
        return any(compiled.search(text, timeout=LINE_MATCH_TIMEOUT_SECS) for text in texts if text)
    except TimeoutError:
        return False


async def _load_blocks(blob_store: Any, vrid: str, org_id: str) -> list[dict[str, Any]] | None:  # noqa: ANN401
    """The record's blocks, or None when its stored size says it is too large to read (so it is never loaded into memory)."""
    reader = record_artifact_reader(blob_store)
    lookup = (await reader.lookup_many([vrid])).get(vrid)
    if lookup and (lookup.get("fileSizeBytes") or 0) > MAX_STORED_BYTES:
        return None
    stored = await reader.read_record(vrid, org_id, lookup=lookup)
    containers = (stored or {}).get("block_containers") or {}
    blocks = containers.get("blocks") if isinstance(containers, dict) else None
    return blocks if isinstance(blocks, list) else []


@router.post("/search/grep", dependencies=[Depends(require_scopes(*SEARCH_SCOPES))])
async def grep(
    request: Request,
    body: GrepQuery,
    retrieval_service: RetrievalService = Depends(_retrieval_service),
    graph_provider: IGraphDBProvider = Depends(_graph_provider),
) -> JSONResponse:
    """Find records whose text contains a literal string or a regular expression."""
    org_id, user_id = _user(request)
    container = request.app.container
    log = container.logger()
    config_service: ConfigurationService = container.config_service()
    command, compiled = _grep_command(body)
    if not await check_pattern_match_eligible(config_service, log):
        raise HTTPException(
            status_code=501,
            detail="Exact-text search needs local file storage. Use search for this deployment.",
        )
    # One deadline for the whole request: finding the records, then reading them.
    started = time.monotonic()
    owner = object()  # this request's share of the line-matching workers
    deadline = started + body.timeBudgetMs / 1000
    try:
        # The connected app's limit first: nothing the request names can widen it.
        limit = connection_limit(request.state.user)
        limit_reach = None
        if limit is None:
            bounded = within_connection(body.filters, None)
        else:
            # The limit first, so that a limit too large to resolve answers as
            # one; what is then too large is the request's own selection.
            whole, partial = await connection_apps(request, graph_provider, org_id, user_id)
            limit_reach = whole | partial
            # As a chat turn resolves it: a selection below app level records
            # the apps it touches, which the scan then runs on. Grep reads no
            # vector index, so the selection needs no vector membership.
            bounded = await _turn_scope(
                graph_provider, user_id, org_id, body.filters, limit,
                too_large="The selection in this request is too large to search.", vector_ready=False,
            )
        found: dict[str, dict[str, Any]] = {}
        coverage = PatternMatchCoverage()
        entries: list[dict[str, Any]] = []
        by_vrid: dict[str, dict[str, Any]] = {}
        # Grep cannot hold its matches to people: under a people filter it lists nothing rather than records outside
        # it, and the answer says it is incomplete.
        if is_record_level(body.filters):
            coverage.stop("people filters are not applied to exact-text search")
            filters = None
        else:
            filters = await _reachable_scope(graph_provider, org_id, user_id, bounded, limit_reach)
        if filters is not None:
            task = spawn_in_request(run_pattern_match_with_llm_grep(
                query=body.pattern, config_service=config_service, org_id=org_id, user_id=user_id,
                graph_provider=graph_provider, filters=filters, logger_instance=log,
                found=found, coverage=coverage, retrieval_service=None, commands=[command],  # no word index: it misses substrings
                max_records_per_connector=MAX_RECORDS_PER_APP, readable_only=True,
            ))
            raw = await await_pattern_match(
                task, log, wait_budget=body.timeBudgetMs * _FIND_SHARE / 1000, found_so_far=found, coverage=coverage,
            )
            entries = await merge_pattern_match_results(
                raw_records=raw, virtual_record_id_to_result=by_vrid, user_id=user_id, org_id=org_id,
                blob_store=retrieval_service.blob_store, graph_provider=graph_provider,
                is_multimodal_llm=False, logger_instance=log, filters=filters or None,
                config_service=config_service, coverage=coverage,
                max_records=MAX_RECORDS_PER_APP,
            )
        kept = [(e["virtual_record_id"], by_vrid[e["virtual_record_id"]]) for e in entries]
        kept = [(v, r) for v, r in kept if _path_matches(body.paths, r)]
        frontend_url = await resolve_frontend_url(config_service)
        gate = asyncio.Semaphore(_LOAD_CONCURRENCY)

        async def one(vrid: str, graph_rec: dict[str, Any]) -> dict[str, Any] | None:
            async with gate:
                try:
                    blocks = await asyncio.wait_for(
                        _load_blocks(retrieval_service.blob_store, vrid, org_id),
                        timeout=max(deadline - time.monotonic(), 0.001),
                    )
                except Exception:
                    log.warning("grep: could not read record %s", graph_rec.get("_key"), exc_info=True)
                    coverage.stop("some records could not be read in time")
                    return None
                if blocks is None or sum(len(str(b.get("data", ""))) for b in blocks if isinstance(b, dict)) > MAX_RECORD_CHARS:
                    coverage.stop("some records were too large to search")
                    return None
                matches, total, language, complete = await find_matches_bounded(
                    blocks, compiled,
                    context_lines=body.contextLines, max_matches=body.maxMatchesPerRecord, deadline=deadline,
                    owner=owner,
                )
            if not complete:
                coverage.stop("some records were not read in full within the time limit")
            preview = graph_rec.get("_match_snippet")
            if not total and not _matches_any(compiled, graph_rec.get("recordName"), preview):
                return None  # grep only picked it as worth reading: nothing in it matches
            record_id = graph_rec.get("_key") or graph_rec.get("id")
            await learn_app_types(graph_provider, [graph_rec.get("connectorId")])
            url = shown_web_url(graph_rec.get("webUrl"), graph_rec.get("hideWeburl"), graph_rec.get("connectorName"),
                                record_id, frontend_url, connector_id=graph_rec.get("connectorId"))
            for m in matches:
                m["citation"] = {"recordId": record_id, "blockIndex": m.pop("blockIndex"), "line": m["line"]}
            item: dict[str, Any] = {
                "recordId": record_id,
                "recordName": graph_rec.get("recordName"),
                "recordType": graph_rec.get("recordType"),
                "app": graph_rec.get("connectorName") or graph_rec.get("appName"),
                "webUrl": url,
                "matchCount": total,
                "matches": matches,
            }
            if language:
                item["language"] = language
            if not total and preview:
                # Matched in the stored file (title or metadata), not in a passage line.
                item["preview"] = preview
            return item

        records: list[dict[str, Any]] = []
        size = read = 0
        full = False
        # ``limit`` counts the records that match, so where reading shows that some do not, the next ones are read.
        while read < len(kept) and len(records) < body.limit and not full:
            if read and time.monotonic() >= deadline:
                coverage.stop("some records could not be read in time")
                break
            wave = kept[read:read + (max(body.limit - len(records), _LOAD_CONCURRENCY) if read else body.limit)]
            read += len(wave)
            for item in await asyncio.gather(*(one(v, r) for v, r in wave)):
                if item is None:
                    continue
                size += len(json.dumps(item))
                if records and size > MAX_RESPONSE_CHARS:
                    coverage.stop("the answer was cut at its size limit")
                    full = True
                if full or len(records) == body.limit:
                    coverage.records_truncated = True
                    break
                records.append(item)
        if read < len(kept):
            coverage.records_truncated = True  # readable records only, so this says nothing about the rest
        note = render_pattern_match_coverage_note(coverage).strip()
        return JSONResponse(content={
            "status": "success",
            "pattern": body.pattern,
            "regex": body.regex,
            "totalRecords": len(records),
            "records": records,
            "coverage": {"complete": coverage.complete, **({"note": note} if note else {})},
        })
    except HTTPException:
        raise
    except Exception as exc:
        log.error("grep failed: %s", error_text(exc), exc_info=True)
        raise HTTPException(status_code=500, detail=action_failed("run this search")) from exc


# ---------------------------------------------------------------------------
# entities
# ---------------------------------------------------------------------------
async def _entity_state(request: Request, graph_provider: IGraphDBProvider) -> dict[str, Any]:
    """The state the knowledge-graph tools read, for one request: no chat, and
    no scope beyond the caller's own access and the limit of the connected app
    making the request, bound as a chat turn binds it.

    The request's ``KnowledgeGraphPolicy`` is decided once here, from the Labs
    flags, as an assistant turn decides it once per request, so a route and
    the capabilities it reports never disagree within a request."""
    from app.api.routes.chatbot import load_entity_vector_store

    org_id, user_id = _user(request)
    container = request.app.container
    config_service = container.config_service()
    user = request.state.user or {}
    filters = await _turn_scope(graph_provider, user_id, org_id, {}, connection_limit(user))
    store = await load_entity_vector_store(container, container.logger(), org_id)
    state: dict[str, Any] = {
        "org_id": org_id,
        "user_id": user_id,
        "user_email": user.get("email"),
        "graph_provider": graph_provider,
        "config_service": config_service,
        "entity_vector_store": store,
        "filters": filters,
        "query": "",
        LISTING_CITATIONS_OFF_KEY: True,
    }
    await decide_knowledge_graph_policy(state)
    return state


class EntitySearchQuery(BaseModel):
    query: str = Field(..., min_length=1, max_length=500)
    entityTypes: list[str] | None = Field(default=None, max_length=10)
    namedEntityKinds: list[str] | None = Field(default=None, max_length=10)
    limit: int = Field(10, ge=1, le=25)


@router.post("/search/entities", dependencies=[Depends(require_scopes(*SEARCH_SCOPES))])
async def search_entities(
    request: Request,
    body: EntitySearchQuery,
    graph_provider: IGraphDBProvider = Depends(_graph_provider),
) -> JSONResponse:
    """Find knowledge-graph entities (departments, categories, topics, languages,
    record groups, record titles, named entities) the caller can reach."""
    state = await _entity_state(request, graph_provider)
    ok, text = await execute_search_entities(
        state, body.query, body.entityTypes, body.limit, body.namedEntityKinds,
    )
    payload = json.loads(text)
    if not ok:
        # the producing module says whether the search could not run (503) or the request was wrong (400)
        raise HTTPException(
            status_code=503 if payload.get("retryable") else 400,
            detail=payload.get("message", "Entity search failed."),
        )
    return JSONResponse(content=payload)


class EntityNeighborsQuery(BaseModel):
    entityId: str = Field(..., min_length=1, max_length=256)
    entityType: Literal[
        "department", "category", "subcategory", "topic", "language", "record_group", "record", "named_entity",
    ]
    recordTypes: list[str] | None = Field(default=None, max_length=20)
    recordLimit: int = Field(20, ge=1, le=50)
    relatedLimit: int = Field(20, ge=1, le=50)
    cursor: str | None = Field(default=None, max_length=64)


async def _related_entities(
    graph_provider: IGraphDBProvider,
    record_keys: list[str],
    own_id: str,
    *,
    named_enabled: bool,
    limit: int,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Entities attached to the given (already access-checked) records, most
    shared first, and the relation types seen. Built from those records only,
    so a count never includes a record the caller cannot read."""
    seen: dict[str, dict[str, Any]] = {}
    relations: set[str] = set()

    def add(
        entity_id: str, entity_type: str, name: str, relation: str, record_id: str, kind: str | None = None,
    ) -> None:
        if not entity_id or entity_id == own_id:
            return
        entry = seen.setdefault(entity_id, {
            "entityId": entity_id, "entityType": entity_type, "name": name,
            "relation": relation, "_records": set(), **({"kind": kind} if kind else {}),
        })
        entry["_records"].add(record_id)
        relations.add(relation)

    try:
        rows = await graph_provider.get_record_taxonomy_links(record_keys, include_departments=True) or []
    except Exception as exc:  # whatever the graph database raises is "try again", never a 500
        logger.warning("entity neighbors: taxonomy lookup failed", exc_info=True)
        raise EntityAccessError("taxonomy lookup failed") from exc
    for row in rows:
        collection = row.get("collection")
        entity_type = TAXONOMY_ENTITY_TYPE_BY_COLLECTION.get(collection or "")
        if entity_type:
            relation = TAXONOMY_EDGE_COLLECTIONS.get(collection, CollectionNames.BELONGS_TO_DEPARTMENT.value)
            add(str(row.get("entityId") or ""), entity_type, str(row.get("name") or ""), relation, str(row.get("recordId")))
    if named_enabled:
        gate = asyncio.Semaphore(_LOAD_CONCURRENCY)

        async def mentions(key: str) -> tuple[str, list[dict]]:
            async with gate:
                return key, await graph_provider.get_named_entities_for_record(key) or []

        try:
            labelled = await asyncio.gather(*(mentions(k) for k in record_keys))
        except Exception as exc:  # as above
            logger.warning("entity neighbors: named-entity lookup failed", exc_info=True)
            raise EntityAccessError("named-entity lookup failed") from exc
        for key, nodes in labelled:
            for node in nodes:
                add(
                    str(node.get("_key") or node.get("id") or ""), "named_entity",
                    str(node.get("name") or ""), CollectionNames.MENTIONS_ENTITY.value, key, node.get("kind"),
                )
    ranked = sorted(seen.values(), key=lambda e: (-len(e["_records"]), e["name"].lower()))[:limit]
    return [
        {**{k: v for k, v in e.items() if k != "_records"}, "sharedRecords": len(e["_records"])} for e in ranked
    ], sorted(relations)


def _listing_date(row: dict[str, Any]) -> dict[str, str]:
    """The one date key the assistant's entity tools show for a record (modified, dated, fileModified or uploaded), as YYYY-MM-DD."""
    dated = RecordDates.from_graph(row).listing_date(row.get("updatedAtTimestamp"))
    day = _compact_date(dated[1]) if dated else None
    return {dated[0]: day} if dated and day else {}


@router.post("/search/entities/neighbors", dependencies=[Depends(require_scopes(*SEARCH_SCOPES))])
async def entity_neighbors(
    request: Request,
    body: EntityNeighborsQuery,
    graph_provider: IGraphDBProvider = Depends(_graph_provider),
) -> JSONResponse:
    """The accessible records connected to one entity, the entities those records
    share with it, and the relation types between them. An entity the caller
    cannot reach and an entity with no readable records answer alike."""
    state = await _entity_state(request, graph_provider)
    policy = knowledge_graph_policy_in(state)
    named_enabled = policy.named_entities
    if body.entityType == "named_entity" and not named_enabled:
        raise HTTPException(status_code=400, detail="Named-entity lookup is not enabled.")
    if body.entityType not in SEARCHABLE_ENTITY_TYPES or not policy.allows(body.entityType):
        allowed = sorted(SEARCHABLE_ENTITY_TYPES & policy.entity_types)
        raise HTTPException(status_code=400, detail=f"Unsupported entityType; use one of {allowed}.")
    frontend_url = await resolve_frontend_url(state["config_service"])
    try:
        context = await load_entity_access_context(state)
        record_types = [t.strip().upper() for t in body.recordTypes or [] if t.strip()] or None
        cursors = ListingCursor.of_entity(
            state["config_service"], context,
            entity_id=body.entityId, entity_type=body.entityType, record_types=record_types,
        )
        page = await list_accessible_entity_records(
            graph_provider, context, entity_id=body.entityId, entity_type=body.entityType,
            record_types=record_types,
            limit=body.recordLimit, offset=await cursors.open(body.cursor), allowed_types=policy.entity_types,
        )
        next_cursor = await cursors.seal(page.next_offset)
        keys = [r["_key"] for r in page.records if r.get("_key")]
        related, relations = (
            await _related_entities(graph_provider, keys, body.entityId, named_enabled=named_enabled, limit=body.relatedLimit)
            if keys else ([], [])
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except EntityAccessError as exc:
        logger.warning("entity neighbors failed", exc_info=True)
        raise HTTPException(status_code=503, detail="Entity lookup failed - try again.") from exc
    await learn_app_types(graph_provider, [r.get("connectorId") for r in page.records])
    records = [{
        "recordId": r["_key"],
        "recordName": r.get("recordName"),
        "recordType": r.get("recordType"),
        "app": context.app_names.get(r.get("connectorId")),
        "webUrl": shown_web_url(r.get("webUrl"), r.get("hideWeburl"), r.get("connectorName"), r["_key"], frontend_url,
                                connector_id=r.get("connectorId")),
        **_listing_date(r),
    } for r in page.records]
    return JSONResponse(content={
        "status": "success",
        "entityId": body.entityId,
        "entityType": body.entityType,
        "records": records,
        "relatedEntities": related,
        "relationTypes": relations,
        **({"nextCursor": next_cursor} if next_cursor else {}),
        **({"note": note} if (note := " ".join(filter(None, (
            "This entity has more records than one listing can scan; these are the newest of a sample." if page.capped else "",
            SOURCES_LEFT_OUT_NOTE if context.leaves_out else "",
        )))) else {}),
        **({"relatedNote": "Related entities are counted over the records listed here, not the whole entity."} if next_cursor else {}),
    })

