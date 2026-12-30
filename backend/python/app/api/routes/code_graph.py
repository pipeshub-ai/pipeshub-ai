"""Code-graph reads over HTTP, for coding agents outside PipesHub (the MCP server).

The same four reads the in-product agent has (``app/agents/actions/code_graph``)
plus a repo listing. Callers name a repo (``acme/shop``) instead of a
connector id, and every result is checked against the caller's access to the
owning record, exactly as in-product.
"""
from __future__ import annotations

import json
import logging
import re
from collections.abc import Awaitable, Callable
from functools import partial
from typing import TYPE_CHECKING, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.agents.actions.code_graph.code_graph import CodeGraph
from app.agents.actions.code_graph.neighbours import (
    DEFAULT_IMPACT_DEPTH,
    DEFAULT_NEIGHBOR_LIMIT,
    MAX_IMPACT_DEPTH,
    page_note,
)
from app.agents.actions.code_graph.path import DEFAULT_MAX_DEPTH
from app.agents.actions.code_graph.query import DEFAULT_QUERY_LIMIT
from app.agents.actions.code_graph.repos import (
    CodeRepo,
    RepoNotFoundError,
    ambiguous_repo_message,
    list_code_repos,
    matching_code_repos,
    repo_for_record,
    repo_not_found_message,
    suggest_code_repos,
)
from app.agents.actions.code_graph.results import UNAVAILABLE_KEY, with_repo_commit
from app.agents.actions.knowledge_graph.listing_citations import (
    LISTING_CITATIONS_OFF_KEY,
)
from app.agents.agent_loop.public_error import PUBLIC_ERROR_KEY
from app.api.connection_limit import groups_outside_limit
from app.api.middlewares.auth import connection_limit, require_scopes
from app.config.constants.service import OAuthScopes
from app.modules.code_graph.build_state import (
    BuildStateStore,
    GraphStatus,
    reported_graph_status,
)
from app.modules.transformers.blob_storage import BlobStorage
from app.services.graph_db.interface.graph_db_provider import (
    CONNECTION_BOUND_FILTER_KEYS,
)
from app.utils.error_class import log_failure
from app.utils.request_deadline import code_graph_deadline_seconds
from app.utils.store_deadline import bounded

if TYPE_CHECKING:
    from app.containers.query import QueryAppContainer
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

ToolCall = Callable[[CodeGraph, CodeRepo], Awaitable[tuple[bool, str]]]

router = APIRouter(
    prefix="/code-graph",
    dependencies=[Depends(require_scopes(OAuthScopes.CODE_READ))],
)

# Claude Code warns on a tool result past 10k tokens and cuts it at 25k; at
# ~4 characters a token this keeps a result near 8k.
MAX_RESULT_CHARS = 32_000
MAX_PATCH_CHARS = 2_000_000


class RepoRef(BaseModel):
    repo: str | None = Field(default=None, description="owner/name, name, or <connector>:owner/name")
    include_tests: bool = False


class QueryBody(RepoRef):
    select: str
    kinds: list[str] | None = None
    # Above MAX_QUERY_LIMIT the query clamps and says `truncated` (interim: REST clamps, it does not refuse).
    limit: int = Field(default=DEFAULT_QUERY_LIMIT, ge=1, le=500)


class NeighboursBody(RepoRef):
    file_path: str | None = None
    record_id: str | None = None
    qualified_name: str | None = None
    direction: Literal["inbound", "outbound", "any"] = "any"
    edge_types: list[str] | None = None
    depth: int = Field(default=1, ge=1, le=3)
    limit: int = Field(default=DEFAULT_NEIGHBOR_LIMIT, ge=1, le=200)
    offset: int = Field(default=0, ge=0)


class ReadBody(RepoRef):
    file_path: str | None = None
    record_id: str | None = None
    qualified_name: str | None = None
    lines: str | None = None
    max_lines: int | None = Field(default=None, ge=1, le=2000)


class PathBody(RepoRef):
    file_path_a: str
    qualified_name_a: str
    file_path_b: str
    qualified_name_b: str
    max_depth: int = Field(default=DEFAULT_MAX_DEPTH, ge=1, le=8)
    edge_types: list[str] | None = None
    undirected: bool = False


class SearchBody(RepoRef):
    pattern: str = Field(min_length=1, max_length=200)
    mode: Literal["identifier", "text", "regex", "external"] = "identifier"
    path: str | None = None
    limit: int = Field(default=50, ge=1, le=200)
    offset: int = Field(default=0, ge=0)
    # mode "external": one name of the library module `pattern` names.
    name: str | None = Field(default=None, max_length=200)


class SemanticSearchBody(RepoRef):
    query: str = Field(min_length=1, max_length=500)
    limit: int = Field(default=15, ge=1, le=50)


class OutlineBody(RepoRef):
    file_path: str | None = None
    record_id: str | None = None


class ImpactBody(RepoRef):
    file_path: str | None = None
    record_id: str | None = None
    qualified_name: str | None = None
    depth: int = Field(default=DEFAULT_IMPACT_DEPTH, ge=1, le=MAX_IMPACT_DEPTH)
    edge_types: list[str] | None = None
    offset: int = Field(default=0, ge=0)


class ImpactOfDiffBody(RepoRef):
    # A large PR's diff is a few hundred KB; past this a client is sending something else.
    patch: str = Field(min_length=1, max_length=MAX_PATCH_CHARS)
    depth: int = Field(default=DEFAULT_IMPACT_DEPTH, ge=1, le=MAX_IMPACT_DEPTH)


class HistoryBody(RepoRef):
    file_path: str | None = None
    record_id: str | None = None
    qualified_name: str | None = None
    limit: int = Field(default=20, ge=1, le=100)


class EntryPointsBody(RepoRef):
    limit: int = Field(default=30, ge=1, le=200)


def _caller(request: Request) -> tuple[str, str]:
    user = request.state.user
    return user.get("orgId") or "", user.get("userId") or ""


_NEXT_LINES = re.compile(r"lines='\d+-(\d+)'")  # the range each read.py `next` ends with


def _size(value: dict[str, Any]) -> int:
    return len(json.dumps(value, default=str))


def _largest(build: Callable[[int], dict[str, Any]], lo: int, hi: int, max_chars: int) -> int:
    """The largest n in lo..hi whose build(n) fits, or lo - 1 when none does."""
    if _size(build(lo)) > max_chars:
        return lo - 1
    while lo < hi:
        mid = (lo + hi + 1) // 2
        lo, hi = (mid, hi) if _size(build(mid)) <= max_chars else (lo, mid - 1)
    return lo


def _resume(out: dict[str, Any], last: int, end: int, how: str = "") -> dict[str, Any]:
    """*out* marked cut, its `next` continuing at line last + 1; no `next` when *last* is the end."""
    cut = {k: v for k, v in out.items() if k != "next"}
    cut["truncated"] = True
    if last < end:
        cut["next"] = (f"Stopped at line {last} of {end} to fit the result size. "
                       f"Continue with lines='{last + 1}-{end}'{how}.")
    return cut


def _whole_lines(holder: dict[str, Any], build: Callable[[dict[str, Any]], dict[str, Any]], end: int,
                 max_chars: int, how: str = "") -> dict[str, Any] | None:
    """*holder*'s code cut to the whole lines that fit, or its first line cut by characters."""
    lines, start = holder["code"].split("\n"), holder["start_line"]

    def clip(k: int) -> dict[str, Any]:
        return _resume(build({**holder, "code": "\n".join(lines[:k]), "end_line": start + k - 1}),
                       start + k - 1, end, how)

    if k := _largest(clip, 1, len(lines), max_chars):
        # A span's code may end with its last line's newline, which a renderer drops: never stop on a blank.
        while 1 < k < len(lines) and not lines[k - 1]:
            k -= 1
        return clip(k)
    first = lines[0]

    def chars(c: int) -> dict[str, Any]:
        shown = _resume(build({**holder, "code": first[:c], "end_line": start}), start, end, how)
        note = (f"Line {start} is longer than the result size; its first {c} of {len(first)} characters "
                "are shown and the rest cannot be read here.")
        return {**shown, "note": f"{shown.get('note') or ''} {note}".strip()}

    c = _largest(chars, 1, len(first), max_chars)
    return chars(c) if c else None


def _fit_blocks(out: dict[str, Any], rows: list[Any], max_chars: int) -> dict[str, Any] | None:
    """A read cut to whole blocks, then to whole lines of the first, continuing where it stops."""
    if not all(isinstance(r, dict) and isinstance(r.get("code"), str) and isinstance(r.get("start_line"), int)
               and isinstance(r.get("end_line"), int) for r in rows):
        return None
    found = _NEXT_LINES.search(out.get("next") or "")
    end = int(found.group(1)) if found else rows[-1]["end_line"]  # the tool's own next reaches past its budget

    def take(n: int) -> dict[str, Any]:
        kept = {**out, "blocks": rows[:n], "omitted_for_size": {"blocks": len(rows) - n}}
        return _resume(kept, rows[n - 1]["end_line"], end)

    if n := _largest(take, 1, len(rows), max_chars):
        return take(n)
    return _whole_lines(rows[0], lambda block: {**out, "blocks": [block], "omitted_for_size": {"blocks": len(rows) - 1}},
                        end, max_chars)


def _fit_page(out: dict[str, Any], rows: list[Any], max_chars: int, *, key: str = "neighbors",
              what: str = "neighbours", one: str = "Neighbour") -> dict[str, Any] | None:
    """A page of *key* rows (one per offset) cut to whole rows, its `next` continuing at the first row left out."""
    offset, total = out.get("offset") or 0, out.get("total")
    if not isinstance(total, int):
        return None
    # The cap notes the tool appends after its page note stay.
    rest = (out.get("next") or "").removeprefix(page_note(offset, offset + len(rows), total, what)).strip()

    def entry(row: object) -> tuple[Any, ...]:
        return tuple(row.get(k) for k in ("file_path", "qualified_name", "relation")) if isinstance(row, dict) else ()

    def take(n: int) -> dict[str, Any]:
        page = {**out, key: rows[:n], "truncated": True, "omitted_for_size": {key: len(rows) - n},
                "next": f"{page_note(offset, offset + n, total, what)} {rest}".strip()}
        if isinstance(out.get("chain"), list):
            # `chain` lists this page's rows to walk next: the rows cut here bring theirs on the next page.
            shown = {entry(r) for r in rows[:n]}
            page["chain"] = [c for c in out["chain"] if entry(c) in shown]
        return page

    if n := _largest(take, 1, len(rows), max_chars):
        return take(n)
    # Not even one row fits: skip it, said so, rather than a `next` that returns this same page.
    skip = f"{one} {offset + 1} of {total} is too large to return."
    empty = {k: v for k, v in take(0).items() if k != "next"}
    if offset + 1 < total:
        return {**empty, "next": f"{skip} Continue with offset={offset + 1} (same arguments) for the rest. {rest}".strip()}
    # The last row: nothing to continue with (a `next` would read as more), but the answer says why it is empty.
    return {**empty, "note": f"{empty.get('note') or ''} {skip}".strip(), **({"next": rest} if rest else {})}


_FILES_CUT = ("Affected files were cut to fit the result size, and no offset resumes them (impact pages by symbol, "
              "not by file). Ask again with a smaller `depth`, narrower `edge_types`, or impact on one symbol.")
_DIFF_FILES_CUT = ("Affected files were cut to fit the result size. Ask again with a smaller `depth`, a smaller "
                   "patch, or impact on one changed symbol.")


def _files_cut(out: dict[str, Any]) -> str:
    """The `next` for an impact result whose files were cut."""
    # impact_of_diff (it has `changed`) takes no `edge_types`; its `next` names the cut walks, so it stays.
    return " ".join(filter(None, (_DIFF_FILES_CUT, out.get("next")))) if "changed" in out else _FILES_CUT


def _fit_files(out: dict[str, Any], rows: list[Any], max_chars: int) -> dict[str, Any] | None:
    """impact's files cut to whole files; its `next` offset counts symbols, so it is replaced, not rewritten."""
    def take(n: int) -> dict[str, Any]:
        return {**out, "impacted_files": rows[:n], "truncated": True,
                "omitted_for_size": {"impacted_files": len(rows) - n}, "next": cut}

    cut = _files_cut(out)
    n = _largest(take, 0, len(rows), max_chars)
    return take(n) if n >= 0 else None


_PAGED = {"blocks": _fit_blocks, "neighbors": _fit_page, "impacted_files": _fit_files,
          "matches": partial(_fit_page, key="matches", what="matches", one="Match")}


def fit_to_budget(result: dict[str, Any], max_chars: int = MAX_RESULT_CHARS) -> dict[str, Any]:
    """Cut a result to whole rows, then clip the longest string, until it fits.

    The tools already page and cap; this is the last guard that keeps one
    answer inside an MCP client's tool-result limit. What was cut is stated,
    and a read or a page says where to continue: a `next` written before the
    cut would skip the rows it dropped. A tool result (one that says
    `complete`) cut here is no longer complete.
    """
    if _size(result) <= max_chars:
        return result
    flagged = "complete" in result and "error" not in result
    prior = list(result.get("incomplete_because") or []) if flagged else []
    # Cut with the widest flags this adds already in place, so the final (no longer) flags still fit.
    seed = {**result, "complete": False, "incomplete_because": list(dict.fromkeys(
        [*prior, "omitted_for_size", "truncated"]))} if flagged else dict(result)
    out = _fit(seed, max_chars)
    if flagged:
        because = [*prior, *(k for k in ("omitted_for_size", "truncated") if out.get(k))]
        out.update(complete=False, incomplete_because=list(dict.fromkeys(because)))
    return out


def _fit(out: dict[str, Any], max_chars: int) -> dict[str, Any]:
    if isinstance(out.get("code"), str) and isinstance(out.get("start_line"), int):
        # A symbol read: read_code answers a qualified_name before it looks at `lines`.
        end = out["end_line"] if isinstance(out.get("end_line"), int) else out["start_line"]
        if (fitted := _whole_lines(out, lambda symbol: symbol, end, max_chars, " and no qualified_name")) is not None:
            return fitted
    lists = sorted((k for k, v in out.items() if isinstance(v, list) and v),
                   key=lambda k: _size({k: out[k]}), reverse=True)
    if lists:
        key = lists[0]
        # Only search_code (it names its `mode`) pages matches by offset; search_semantic takes none.
        paged = _PAGED.get(key) if key != "matches" or "mode" in out else None
        fitted = paged(out, list(out[key]), max_chars) if paged else None
        if fitted is not None and _size(fitted) <= max_chars:
            return fitted
        files_cut = _files_cut(out) if out.get("next") else None  # only a `next` can point past the cut rows
        if paged:
            out.pop("next", None)  # written before the cut, it would skip the rows dropped
        omitted: dict[str, int] = {}
        # Largest list first; the next one is cut only when emptying this one is not enough.
        for key in lists:
            rows = list(out[key])

            def take(n: int, key: str = key, rows: list[Any] = rows, base: dict[str, Any] = out,
                     done: dict[str, int] = omitted) -> dict[str, Any]:
                return {**base, key: rows[:n], "truncated": True, "omitted_for_size": {**done, key: len(rows) - n}}

            out = take(max(0, _largest(take, 0, len(rows), max_chars)))
            omitted = out["omitted_for_size"]
            if files_cut and (omitted.get("impacted_files") or omitted.get("impacted_tests")):
                out["next"] = files_cut  # impact's offset counts symbols: following it would skip the cut files
            if _size(out) <= max_chars:
                return out
    strings = [k for k, v in out.items() if isinstance(v, str)]
    if strings:
        key = max(strings, key=lambda k: len(out[k]))
        over = _size(out) - max_chars
        keep = max(0, len(out[key]) - over - 200)
        out[key] = out[key][:keep] + "\n… [cut to fit the result size; read a narrower `lines` range]"
        out["truncated"] = True
    return out


RETRY_AFTER_S = 5


def _response(payload: dict[str, Any], status_code: int = 200) -> JSONResponse:
    headers = {"Retry-After": str(RETRY_AFTER_S)} if status_code == 503 else None
    return JSONResponse(fit_to_budget(payload), status_code=status_code, headers=headers)


async def _within_deadline(request: Request, event: str, work: Awaitable[JSONResponse]) -> JSONResponse:
    """``work``'s answer, or 503 + Retry-After once it has run ``code_graph_deadline_seconds``: a hung store never
    raises, so without this the caller waits on the drivers' own minutes-long bounds."""
    seconds = code_graph_deadline_seconds()
    try:
        async with bounded(seconds) as guard:
            return await work
    except TimeoutError as exc:
        if not guard.expired():
            raise  # a step's own timeout, not the deadline
        log_failure(request.app.container.logger(), event, exc, include_error_text=False, deadline_s=seconds)
        return _response({"error": "graph unavailable"}, 503)


async def _deps(request: Request) -> tuple["QueryAppContainer", "IGraphDBProvider", str, str]:
    container: QueryAppContainer = request.app.container
    graph_provider = await container.graph_provider()
    org_id, user_id = _caller(request)
    return container, graph_provider, org_id, user_id


async def _inside_limit(
    request: Request, graph_provider: "IGraphDBProvider", org_id: str, user_id: str, repos: list[CodeRepo],
) -> list[CodeRepo]:
    """Of ``repos``, those a connected app's knowledge limit reaches; all of them without a limit."""
    # A repo is readable through its files; the user need not hold a grant on the group itself.
    outside = await groups_outside_limit(
        request, graph_provider, org_id, user_id, {r.group_id: r.connector_id for r in repos},
    )
    return [r for r in repos if r.group_id not in outside]


async def _target(
    request: Request, graph_provider: "IGraphDBProvider", org_id: str, user_id: str,
    repo: str | None, record_id: str | None = None,
) -> CodeRepo | JSONResponse:
    """The repo a request names, or the 404/409 that says why there is none.

    The messages are built from the request, not from an exception. A repo
    outside the caller's knowledge limit reads as absent, like one it cannot read.
    """
    # A tool reads a record_id's own repo even when ``repo`` names another, so
    # under a limit the record's repo is checked too.
    if record_id and (not repo or connection_limit(request.state.user) is not None):
        try:
            found = await repo_for_record(graph_provider, org_id, user_id, record_id)
        except RepoNotFoundError:
            found = None
        if not found or not await _inside_limit(request, graph_provider, org_id, user_id, [found]):
            return _response({"error": repo_not_found_message(None, record_id)}, 404)
        if not repo:
            return found
    matches = await matching_code_repos(
        graph_provider, org_id, user_id, repo or "",
        keep=lambda repos: _inside_limit(request, graph_provider, org_id, user_id, repos),
    )
    if not matches:
        # Only in the not-found path, and only readable repos inside the caller's limit.
        near = await suggest_code_repos(graph_provider, org_id, user_id, repo or "")
        near = await _inside_limit(request, graph_provider, org_id, user_id, near)
        return _response({"error": repo_not_found_message(repo, record_id, [r.name for r in near])}, 404)
    if len(matches) > 1:
        names = sorted(r.qualified for r in matches)
        return _response({"error": ambiguous_repo_message(repo or "", names), "repos": names}, 409)
    return matches[0]


def _toolset(
    container: "QueryAppContainer", graph_provider: "IGraphDBProvider",
    org_id: str, user_id: str, repo: CodeRepo, retrieval_service: object = None,
    limit: dict[str, list[str]] | None = None,
) -> CodeGraph:
    logger = container.logger()
    # A connected app's limit also holds every read of the toolset (``ops.held_to``), not only the ``repo`` pin.
    filters = {} if limit is None else {
        key: list(limit.get(target) or []) for key, target in CONNECTION_BOUND_FILTER_KEYS.items()}
    return CodeGraph({  # type: ignore[arg-type]
        "graph_provider": graph_provider,
        "org_id": org_id,
        "user_id": user_id,
        "logger": logger,
        "apps": [repo.connector_id],
        "filters": filters,
        "blob_store": BlobStorage(
            logger=logger, config_service=container.config_service(), graph_provider=graph_provider,
        ),
        "retrieval_service": retrieval_service,
        # An API caller gets no answer to cite into.
        LISTING_CITATIONS_OFF_KEY: True,
    })


async def _run(request: Request, body: RepoRef, record_id: str | None, call: ToolCall,
               *, semantic: bool = False) -> JSONResponse:
    return await _within_deadline(request, "code_graph.tool_deadline_exceeded",
                                  _run_unbounded(request, body, record_id, call, semantic=semantic))


async def _run_unbounded(request: Request, body: RepoRef, record_id: str | None, call: ToolCall,
                         *, semantic: bool = False) -> JSONResponse:
    container, graph_provider, org_id, user_id = await _deps(request)
    try:
        repo = await _target(request, graph_provider, org_id, user_id, body.repo, record_id)
    except HTTPException:
        raise
    except Exception as exc:
        log_failure(container.logger(), "code_graph.repo_lookup_failed", exc, include_error_text=False)
        return _response({"error": "graph unavailable"}, 503)
    if isinstance(repo, JSONResponse):
        return repo
    try:
        # Only searches through the vector store need it (semantic, text without a path): building it costs
        # an embedding-model lookup.
        retrieval_service = await container.retrieval_service() if semantic else None
        toolset = _toolset(container, graph_provider, org_id, user_id, repo, retrieval_service,
                           connection_limit(request.state.user))
        _ok, raw = await call(toolset, repo)
        result = json.loads(raw)
    except Exception as exc:
        log_failure(container.logger(), "code_graph.tool_call_failed", exc, include_error_text=False)
        return _response({"error": "graph unavailable"}, 503)
    if isinstance(result, dict):
        result.pop(PUBLIC_ERROR_KEY, None)  # the agent's marker for a card-safe error; not part of this API
        if result.pop(UNAVAILABLE_KEY, None):
            return JSONResponse(result, status_code=503, headers={"Retry-After": "5"})
    if isinstance(result, dict) and "error" not in result:
        result.setdefault("repo", repo.name)
        with_repo_commit(result, repo.synced_commit)
    return _response(result if isinstance(result, dict) else {"result": result})


@router.get("/repos")
async def code_repos(request: Request) -> JSONResponse:
    return await _within_deadline(request, "code_graph.repo_listing_deadline_exceeded", _code_repos(request))


async def _code_repos(request: Request) -> JSONResponse:
    container, graph_provider, org_id, user_id = await _deps(request)
    try:
        repos = await list_code_repos(graph_provider, org_id, user_id)
        repos = await _inside_limit(request, graph_provider, org_id, user_id, repos)
    except HTTPException:
        raise
    except Exception as exc:
        log_failure(container.logger(), "code_graph.repo_listing_failed", exc, include_error_text=False)
        return _response({"error": "graph unavailable"}, 503)
    names = [r.name for r in repos]
    try:
        states: dict[str, Any] | None = await BuildStateStore(graph_provider).read_many(
            org_id, [r.group_id for r in repos])
    except Exception as exc:
        log_failure(container.logger(), "code_graph.build_states_unreadable", exc, include_error_text=False,
                    level=logging.WARNING)
        states = None
    out = []
    for r in repos:
        entry: dict[str, Any] = {
            "repo": r.qualified if names.count(r.name) > 1 else r.name,
            "source": r.connector_name,
            # Lets a connector's page show only its own repos.
            "connector_id": r.connector_id,
            **({"indexed_commit": r.synced_commit} if r.synced_commit else {}),
        }
        state = None if states is None else states.get(r.group_id)
        if states is None:
            entry["graph_status"] = "unknown"
        else:
            try:
                status = await reported_graph_status(graph_provider, org_id, r.group_id, state)
                entry["graph_status"] = status.value
            except Exception as exc:
                log_failure(container.logger(), "code_graph.status_unreadable", exc, include_error_text=False,
                            level=logging.WARNING, record_group_id=r.group_id)
                entry["graph_status"] = "unknown"
            else:
                # Gaps an earlier build left are not this status's: shown only while the repo is partial.
                if state is not None and status is GraphStatus.PARTIAL and (state.failed_files or state.stuck_files):
                    entry["missing_files"] = {"failed": state.failed_files, "stuck": state.stuck_files,
                                              "sample": [str(g.get("path", "")) for g in state.gap_sample]}
        # A state that was read is still reported when only the indexing check failed.
        if state is not None and state.graph_commit:
            entry["graph_commit"] = state.graph_commit
        if state is not None and state.last_build is not None:
            entry["last_built_at"] = state.last_build
        if state is not None and state.last_error:
            entry["last_error"] = state.last_error
        out.append(entry)
    return _response({"repos": out})


@router.post("/query")
async def code_query(request: Request, body: QueryBody) -> JSONResponse:
    return await _run(request, body, None, lambda t, repo: t.query_code_graph(
        connector_id=repo.connector_id, select=body.select, kinds=body.kinds,
        limit=body.limit, include_tests=body.include_tests, repo=repo.group_id,
    ))


@router.post("/neighbours")
async def code_neighbours(request: Request, body: NeighboursBody) -> JSONResponse:
    return await _run(request, body, body.record_id, lambda t, repo: t.get_neighbour(
        connector_id=repo.connector_id, file_path=body.file_path, record_id=body.record_id,
        qualified_name=body.qualified_name, direction=body.direction,
        edge_types=body.edge_types, depth=body.depth, limit=body.limit, offset=body.offset,
        include_tests=body.include_tests, repo=repo.group_id,
    ))


@router.post("/read")
async def code_read(request: Request, body: ReadBody) -> JSONResponse:
    return await _run(request, body, body.record_id, lambda t, repo: t.read_code(
        connector_id=repo.connector_id, file_path=body.file_path, record_id=body.record_id,
        qualified_name=body.qualified_name, lines=body.lines, max_lines=body.max_lines,
        include_tests=body.include_tests, repo=repo.group_id,
    ))


@router.post("/path")
async def code_path(request: Request, body: PathBody) -> JSONResponse:
    return await _run(request, body, None, lambda t, repo: t.find_symbol_path(
        connector_id=repo.connector_id, file_path_a=body.file_path_a,
        qualified_name_a=body.qualified_name_a, file_path_b=body.file_path_b,
        qualified_name_b=body.qualified_name_b, max_depth=body.max_depth,
        edge_types=body.edge_types, include_tests=body.include_tests,
        undirected=body.undirected, repo=repo.group_id,
    ))


@router.post("/search")
async def code_search(request: Request, body: SearchBody) -> JSONResponse:
    return await _run(request, body, None, lambda t, repo: t.search_code(
        connector_id=repo.connector_id, pattern=body.pattern, mode=body.mode, path=body.path,
        limit=body.limit, include_tests=body.include_tests, repo=repo.group_id, name=body.name, offset=body.offset,
    ), semantic=body.mode in ("text", "regex") and not body.path)  # path-free text search uses the keyword index


@router.post("/semantic-search")
async def code_semantic_search(request: Request, body: SemanticSearchBody) -> JSONResponse:
    return await _run(request, body, None, lambda t, repo: t.search_semantic(
        connector_id=repo.connector_id, query=body.query, limit=body.limit,
        include_tests=body.include_tests, repo=repo.group_id,
    ), semantic=True)


@router.post("/outline")
async def code_outline(request: Request, body: OutlineBody) -> JSONResponse:
    return await _run(request, body, body.record_id, lambda t, repo: t.outline(
        connector_id=repo.connector_id, file_path=body.file_path, record_id=body.record_id,
        include_tests=body.include_tests, repo=repo.group_id,
    ))


@router.post("/impact")
async def code_impact(request: Request, body: ImpactBody) -> JSONResponse:
    return await _run(request, body, body.record_id, lambda t, repo: t.impact(
        connector_id=repo.connector_id, file_path=body.file_path, record_id=body.record_id,
        qualified_name=body.qualified_name, depth=body.depth,
        include_tests=body.include_tests, repo=repo.group_id, edge_types=body.edge_types, offset=body.offset,
    ))


@router.post("/impact-of-diff")
async def code_impact_of_diff(request: Request, body: ImpactOfDiffBody) -> JSONResponse:
    return await _run(request, body, None, lambda t, repo: t.impact_of_diff(
        connector_id=repo.connector_id, patch=body.patch, depth=body.depth,
        include_tests=body.include_tests, repo=repo.group_id,
    ))


@router.post("/history")
async def code_history(request: Request, body: HistoryBody) -> JSONResponse:
    return await _run(request, body, body.record_id, lambda t, repo: t.history(
        connector_id=repo.connector_id, file_path=body.file_path, record_id=body.record_id,
        qualified_name=body.qualified_name, limit=body.limit, repo=repo.group_id,
    ))


@router.post("/entry-points")
async def code_entry_points(request: Request, body: EntryPointsBody) -> JSONResponse:
    return await _run(request, body, None, lambda t, repo: t.entry_points(
        connector_id=repo.connector_id, limit=body.limit,
        include_tests=body.include_tests, repo=repo.group_id,
    ))
