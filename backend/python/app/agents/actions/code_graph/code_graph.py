"""CodeGraph toolset — read the code knowledge graph.

Eleven tools over the blocks + recordLinks graph the indexing pipeline builds:

  query_code_graph    — module structure, and the symbols a directory or file holds
  get_neighbour       — what reaches a file or symbol, and what it reaches
  read_code           — source for a symbol, a line range, or a whole file
  find_symbol_path    — how two same-language symbols are connected
  search_code         — definitions by name, or lines by text or regex
  search_semantic     — code by what it does, in plain words
  outline             — a file's definitions with signatures and line ranges
  impact              — what a change to a symbol can break, grouped by file
  entry_points        — functions and methods nothing in the repo calls
  impact_of_diff      — what a unified diff can break, grouped by file
  history             — the pull requests that changed a file, newest first

A symbol is addressed as ``(file_path, qualified_name)`` — written
``path/to/file.py#function:main`` where one argument has to carry both. Both
halves appear in the code blocks rendered into the model's context, so it can
name a symbol it has just read.

Every tool is scoped to the caller's organisation *and* checked against the
caller's access to the owning record. A denial is returned as an empty result,
never as an error: an error would tell the agent that a record it may not read
exists.

Registered as an internal class-based toolset so it participates in lazy tool
disclosure alongside connector toolsets. The toolset is only loaded when both
``has_code_connector`` and ``has_code_knowledge`` are true — see the gate in
``tool_loader.py``.
"""
from __future__ import annotations

import asyncio
import functools
import json
import logging
import re
from itertools import zip_longest
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from app import platform_events
from app.agent_loop_lib.tools.base import ParameterType, Tag, ToolParameter
from app.agent_loop_lib.tools.decorators import tool
from app.agents.actions.knowledge_graph.listing_citations import cite_listed_records
from app.agents.agent_loop.public_error import public_error
from app.config.constants.arangodb import CollectionNames
from app.connectors.core.registry.auth_builder import AuthBuilder
from app.connectors.core.registry.tool_builder import (
    ToolProvider,
    ToolsetBuilder,
    ToolsetCategory,
)
from app.utils.error_class import log_failure, retry_later
from app.utils.record_access import knowledge_user_id_of

from .diff_impact import impact_of_diff_impl
from .history import DEFAULT_HISTORY_LIMIT, history_impl
from .neighbours import (
    DEFAULT_IMPACT_DEPTH,
    DEFAULT_NEIGHBOR_LIMIT,
    IMPACT_RELATIONS,
    MAX_IMPACT_DEPTH,
    MAX_NEIGHBOUR_DEPTH,
    get_neighbour_impl,
    impact_impl,
)
from .ops import (
    CODE_RELATIONS,
    AmbiguousRepoError,
    _record_in_connector,
    _user_can_read,
    held_to,
    path_for_record,
    record_repo_names,
    repo_names,
    synced_commits,
)
from .path import DEFAULT_MAX_DEPTH, find_symbol_path_impl
from .query import (
    DEFAULT_ENTRY_LIMIT,
    DEFAULT_QUERY_LIMIT,
    entry_points_impl,
    query_code_graph_impl,
)
from .read import DEFAULT_MAX_LINES, outline_impl, read_code_impl
from .results import (
    UNAVAILABLE_KEY,
    as_untrusted,
    attach_graph_status,
    attach_indexed_commit,
    collecting_commits,
    with_completeness,
    without_marker,
)
from .search import (
    _TEXT_SEARCH_FILES,
    DEFAULT_SEARCH_LIMIT,
    MAX_SEARCH_LIMIT,
    NO_FILE_UNDER,
    page_of,
    search_code_impl,
)
from .semantic import DEFAULT_SEMANTIC_LIMIT, search_semantic_impl

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.modules.agents.qna.chat_state import ChatState

logger = logging.getLogger(__name__)

__all__ = ["CODE_GRAPH_APP_NAME", "CODE_GRAPH_TOOLSET_DESCRIPTION", "CodeGraph"]

CODE_GRAPH_APP_NAME = "codegraph"

CODE_GRAPH_TOOLSET_DESCRIPTION = (
    "Indexed call/import/inheritance graph over the organization's repositories"
)

# ---------------------------------------------------------------------------
# Shared ToolParameter fragments — avoids repeating the same field across
# the tools that take a connector_id and an include_tests flag.
# ---------------------------------------------------------------------------

_CONNECTOR_ID_DESC = (
    "The `Connector ID` of the repository, copied from a record in your "
    "knowledge-search results. Search first — the code graph spans every "
    "indexed repo and has to be told which one."
)

# Call sites a caller list did not link, named from a text search: at most this many,
# chosen after dropping the linked ones from up to _SITES_SCANNED matches.
_SITES_SHOWN = 15
# Changed symbols impact_of_diff scans call text for; each scan reads up to _SITES_SCANNED matches.
_DIFF_SITE_SCANS = 5
_SITES_SCANNED = 5000
# At most this many outlines (one per site file) run at once to name the sites' callers.
_SITE_OUTLINES = 4
# How far up an override's chain of bases its callers are gathered from.
_DISPATCH_BASES = 3
# Extensions whose files can call a definition in a file of this one, its own first (a `.tsx` view calls a `.ts`
# helper, a `.ts` file a `.js` one, a `.py` file what a `.pyi` stub declares); any other extension is searched alone.
_TS_EXTENSIONS, _JS_EXTENSIONS = ("ts", "tsx", "mts", "cts"), ("js", "jsx", "mjs", "cjs")
_CALLER_EXTENSIONS = {
    **dict.fromkeys(_TS_EXTENSIONS, _TS_EXTENSIONS + _JS_EXTENSIONS),
    **dict.fromkeys(_JS_EXTENSIONS, _JS_EXTENSIONS + _TS_EXTENSIONS),
    "pyi": ("pyi", "py"),
}
# What `Thing(` runs, where the language says: a Python `constructor` or `Thing` method is an ordinary one. Other files keep
# every spelling (`Thing.Thing` in Java, C#, C++).
_CONSTRUCTOR_NAMES = {
    **dict.fromkeys(("py", "pyi"), ("__init__", "__new__")),
    **dict.fromkeys(_TS_EXTENSIONS + _JS_EXTENSIONS, ("constructor",)),
    "php": ("__construct",),
}

# A path search that found nothing names at most this many calls the first symbol makes,
# each with at most this many definitions its name could run: enough leads to follow, few
# enough that the listing does not cost more to read than the search it saves.
_NEXT_CALLS = 4
_NEXT_CANDIDATES = 2
# Names that look like calls but are builtins, keywords or container methods: never the hop
# a path runs through, and a definition search for them only finds noise.
_NOT_CALLS = frozenset({
    "if", "for", "while", "return", "print", "len", "isinstance", "issubclass", "super", "str", "int",
    "float", "bool", "list", "dict", "set", "tuple", "type", "getattr", "setattr", "hasattr", "range",
    "enumerate", "zip", "map", "filter", "sorted", "reversed", "min", "max", "sum", "any", "all", "iter",
    "next", "repr", "id", "hash", "callable", "format", "open", "not", "and", "or", "in", "is", "lambda",
    "append", "extend", "get", "items", "keys", "values", "pop", "update", "join", "split", "strip",
    "startswith", "endswith", "replace", "lower", "upper", "add", "remove", "copy", "setdefault", "def",
    "class", "elif", "with", "assert", "yield", "await", "except", "raise", "del",
})

_INCLUDE_TESTS_DESC = "Include test files and test symbols in results. False by default."
_READ_INCLUDE_TESTS_DESC = "Not needed here: a file you name is read even if it is a test file."
_REPO_DESC = (
    "The repository, as results show it in `repo` (e.g. `acme/shop`, or just "
    "`shop`). Only needed when one connector holds several repos and a path "
    "exists in more than one -- the tool then says which repos to choose from."
)

# Every failed lookup in the traces was a composed address, not a wrong one: a
# real symbol under an invented path, or the right path with `function:` where
# the indexer wrote `method:`. Neither half is knowable from reading a source
# body, so the rule has to be "copy", not "spell it correctly".
_ADDRESS_RULE = (
    "Copy this from a listing, a code block header, a get_neighbour result or a "
    "search hit — never compose it. Neither the file nor the `function:`/`method:` "
    "prefix is guessable, and a wrong one fails outright."
)

_TAGS = [Tag(key="category", value="code_graph"), Tag(key="type", value="action")]

# `search_tools` scores by keyword overlap over name + short_description +
# tags (`tools/index.py::_tool_haystack`), normalised by QUERY length — so
# extra vocabulary here can only raise a match, never dilute one. It is
# needed because the descriptions are phrased structurally ("directory",
# "symbol", "edges") while questions are phrased behaviourally ("what calls",
# "what breaks"). The tokenizer keeps every word, so these hold only words a
# code question uses: "what happens when" matched every question asked (A-10).
_BEHAVIOUR = Tag(
    key="answers",
    value="code codebase source repository repo runtime behaviour behavior implementation",
)

_QUERY_TAGS = [*_TAGS, _BEHAVIOUR, Tag(
    key="finds",
    value="module modules structure layout classes functions methods directory defines",
)]

_NEIGHBOUR_TAGS = [*_TAGS, _BEHAVIOUR, Tag(
    key="answers",
    value="calls call called imports import references depends dependency breaks impact",
), Tag(
    key="finds",
    value="caller callers callee callees usages references dependencies impact blast radius wiring edges",
)]

_READ_TAGS = [*_TAGS, _BEHAVIOUR, Tag(
    key="finds",
    value="source body definition implementation symbol function method class",
)]

_PATH_TAGS = [*_TAGS, _BEHAVIOUR, Tag(
    key="answers",
    value="reaches reach propagates propagate flows flow path between symbols",
), Tag(
    key="finds",
    value="path chain route connection connects through callers callees",
)]

_SEARCH_TAGS = [*_TAGS, _BEHAVIOUR, Tag(
    key="finds",
    value="where defined definition identifier symbol name grep text string regex occurrences usages literal",
)]

_OUTLINE_TAGS = [*_TAGS, _BEHAVIOUR, Tag(
    key="finds",
    value="outline signatures functions methods classes declared file overview api",
)]

_IMPACT_TAGS = [*_TAGS, _BEHAVIOUR, Tag(
    key="answers",
    value="breaks impact blast radius affected callers dependents change refactor rename",
)]

_ENTRY_TAGS = [*_TAGS, _BEHAVIOUR, Tag(
    key="finds",
    value="entry points entrypoint main handlers routes cli jobs start starts",
)]


def _counted(method: Callable[..., Awaitable[tuple[bool, str]]]) -> Callable[..., Awaitable[tuple[bool, str]]]:
    """Counts each call of a tool by its outcome; in-product agents and MCP both call through here.

    Holds the whole call to the agent's bounds (``ops.held_to``): a tool's follow-up reads (unlinked call sites, calls
    to follow, dispatch) run after its main read and must be held as well."""
    @functools.wraps(method)
    async def counted(self: CodeGraph, *args: Any, **kwargs: Any) -> tuple[bool, str]:  # noqa: ANN401
        ok = False  # an exception counts as an error, and still propagates
        try:
            unread = await self._hold_to_bounds()
            if unread:
                return self._to_output(unread)
            with held_to(self._held):
                ok, output = await method(self, *args, **kwargs)
            return ok, output
        finally:
            platform_events.emit("code_graph.tool.called", tool=method.__name__, ok=ok)
    return counted


# ---------------------------------------------------------------------------
# Toolset class
# ---------------------------------------------------------------------------


@ToolsetBuilder("Code Graph", provider=ToolProvider.PLATFORM)\
    .in_group("Internal Tools")\
    .with_description(CODE_GRAPH_TOOLSET_DESCRIPTION)\
    .with_category(ToolsetCategory.APP)\
    .with_auth([AuthBuilder.type("NONE").fields([])])\
    .as_internal()\
    .build_decorator()
class CodeGraph:
    """Code knowledge graph exposed to agents.

    Instantiated once per request by ``PipesHubToolLoader`` via
    ``ToolInstanceCreator._fallback_creation(state=tool_state)``.
    """

    def __init__(self, state: "ChatState") -> None:
        self._state: dict[str, Any] = state
        self._log = state.get("logger") or logger
        self._graph_provider = state.get("graph_provider")
        self._org_id: str = state.get("org_id", "")
        self._user_id: str = knowledge_user_id_of(state)
        self._blob_store = state.get("blob_store")
        self._scope_unknown = False
        self._bounded = False
        self._bounds: list[dict[str, list[str]]] = []
        self._selection = False
        self._derived_apps: tuple[str, ...] = ()
        # Set once sources that name part of a connector are resolved (``_hold_to_bounds``).
        self._held: tuple[str, tuple[Any, ...]] | None = None

        try:
            from app.agents.actions.knowledge_graph.ops.scope import derive_scope
            from app.modules.retrieval.selection_scope import (
                allowed_filters,
                has_selection,
            )

            allowed = list(derive_scope(state).app_ids)
            self._derived_apps = tuple(allowed)
            # The universal agent's apps are every app the user reads; a
            # connected app's limit, a saved agent's or a project's sources
            # admit the repositories they name whole here, and those they
            # name in part (some repositories of a connector) once resolved.
            bounds = allowed_filters(state.get("filters") or {})
            # A turn's pick of some repositories holds the tools as it holds search, together with every bound.
            self._selection = has_selection(state.get("filters") or {})
            self._bounds = bounds if self._selection or any(b["recordGroups"] or b["records"] for b in bounds) else []
            for bound in bounds:
                allowed = [app_id for app_id in allowed if app_id in bound["apps"]]
            self._allowed_connector_ids: tuple[str, ...] = tuple(allowed)
            # Under strictScope an empty scope means nothing, as for the record-reading tools.
            self._bounded = bool(bounds) or bool((state.get("filters") or {}).get("strictScope"))
        except Exception:
            # Fails closed: an empty list means "every connector", and a scope
            # the agent was meant to have must not widen because it could not
            # be read (S-6).
            self._log.warning("codegraph: connector scope derivation failed", exc_info=True)
            self._allowed_connector_ids = ()
            self._scope_unknown = True

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _to_output(self, result: dict[str, Any]) -> tuple[bool, str]:
        is_error = isinstance(result, dict) and "error" in result
        with_completeness(result)
        # No spaces after separators: ~10% of every result, for nothing (A-8).
        return not is_error, json.dumps(result, default=str, separators=(",", ":"))

    async def _hold_to_bounds(self) -> dict[str, Any] | None:
        """Resolve sources that name some repositories of a connector: the connector is admitted, and every row is held to
        them (``ops.held_to``). Once per toolset; an error to return when they cannot be read (never a wider scope)."""
        if not (self._bounds or self._selection) or self._held is not None:
            return None
        from app.modules.retrieval.selection_scope import (
            SelectionScope,
            SelectionTooLargeError,
            resolve_selection_scope,
            resolve_user_key,
            selection_error,
        )

        try:
            user_key = await resolve_user_key(self._graph_provider, self._user_id, self._org_id) or ""
            # The selection as search resolves it (``resolve_request_scopes``): only the nodes the user can read.
            selection = await resolve_selection_scope(
                self._graph_provider, user_key, self._org_id, self._state.get("filters") or {},
            ) if self._selection else None
            scopes = (*([selection] if selection is not None else []), *[
                await resolve_selection_scope(self._graph_provider, user_key, self._org_id, bound, readable_only=False)
                or SelectionScope(app_ids=frozenset(bound["apps"]))
                for bound in self._bounds
            ])
        except SelectionTooLargeError as exc:
            return {"error": selection_error(exc, agent_limit=not self._selection)[1]}
        except Exception as exc:
            log_failure(self._log, "code_graph.sources_unresolved", exc, include_error_text=False)
            failed: dict[str, Any] = {"error": "This agent's knowledge sources could not be read; try again."}
            if retry_later(exc):
                failed[UNAVAILABLE_KEY] = True
            return failed
        self._allowed_connector_ids = tuple(
            app_id for app_id in self._derived_apps if all(app_id in scope.connector_ids for scope in scopes))
        self._held = (user_key, scopes)
        return None

    async def _run(
        self, name: str, connector_id: str, call: Callable[[], Awaitable[dict[str, Any]]], failure: str,
    ) -> dict[str, Any]:
        denied = await self._in_scope(connector_id or "")
        if denied:
            return denied
        with collecting_commits() as commits:
            try:
                result = await call()
            except AmbiguousRepoError as exc:
                return {"error": str(exc), "repos": exc.repos}
            except Exception as exc:
                # The exception text can name hosts, queries and internal paths: the model gets an id
                # to quote, the log the class and type (S-9). An outage asks the HTTP caller to retry.
                error_id = uuid4().hex[:12]
                log_failure(self._log, "code_graph.tool_failed", exc, include_error_text=False, tool=name, error_id=error_id)
                failed: dict[str, Any] = {"error": f"{failure} (error id {error_id})"}
                if retry_later(exc):
                    failed[UNAVAILABLE_KEY] = True
                return failed
        graph, org = self._graph_provider, self._org_id
        try:
            result = await attach_indexed_commit(
                result, commits,
                repos_of=lambda records: record_repo_names(graph, org, records),
                synced_commits=lambda groups: synced_commits(graph, org, groups),
            )
        except Exception:
            # The answer stands without its commit; it never mutates the result before its lookups.
            self._log.warning("codegraph %s: indexed commit unavailable", name, exc_info=True)
        try:
            return await attach_graph_status(
                result, self._graph_provider, self._org_id,
                lambda groups: repo_names(self._graph_provider, self._org_id, groups),
            )
        except Exception:
            # The answer stands without its status note.
            self._log.warning("codegraph %s: graph status unavailable", name, exc_info=True)
            return without_marker(result)

    async def _with_unlinked_sites(
        self, result: dict[str, Any], connector_id: str, repo: str | None, qualified_name: str | None,
        known: set[tuple[str, int]], *, include_tests: bool, target_path: str | None = None,
        language_path: str | None = None,
    ) -> dict[str, Any]:
        """Add the lines that call a function or method of this name but are not in the
        graph's answer: a call on an untyped value, or another definition of the name."""
        if not isinstance(result, dict) or result.get("error") or not qualified_name:
            return result
        qualified = qualified_name.rsplit(":", 1)[-1]
        parent, _, name = qualified.rpartition(".")
        cls = parent.rpartition(".")[2]
        # `language_path` decides constructors only: a name-only walk still reads every file (a TS line can call a JS one).
        file_name = (target_path or language_path or "").rsplit("/", 1)[-1]
        ext = file_name.rpartition(".")[2] if "." in file_name else ""
        own = _CONSTRUCTOR_NAMES.get(ext)
        ctor = cls.isidentifier() and (name in own if own else
                                       (name in ("__init__", "__new__", "constructor", "__construct") or name == cls))
        if ctor:
            # A constructor is called by its class name (`Foo(`, `new Foo(`, `mod.Foo(`, `new Foo<T>(`), and the
            # graph links that call to the class, so the scan looks for the class name.
            name = cls
        if not name.isidentifier() or (name.startswith("__") and name.endswith("__")):
            # Other dunders run by syntax (`==`, `[]`), a non-identifier cannot be a call's text: an unsearched
            # name must not read as one with no unlinked calls. A mangled `__x` is scanned as `.__x(`.
            result["unlinked_call_sites"] = {
                "note": f"Calls to {name} were not searched as text, so calls the graph could not link are "
                        "unknown. Search the call text before answering who calls it.",
                "count": 0, "sites": [], "truncated": True,
            }
            return result
        if ctor:
            call = rf"(?<![\w$]){name}(?:\s*<[^()]*>)?\s*\("  # one optional space run each, so no backtracking blow-up
        elif "." in qualified:
            call = rf"\.{name}\s*\("  # a method is called on something
        else:
            # A function by its name, bare or through a module (`mod.run(`); never as a method of self or this.
            call = rf"(?<![\w$])(?<!self\.)(?<!this\.)(?<!cls\.){name}\s*\("
        # A call in another language never reaches this definition (a JS `.set(` is not a
        # Python `set`), so only the files that can call the target's are read: others would use up the cap.
        globs = [f"*.{e}" for e in _CALLER_EXTENSIONS.get(ext, (ext,))] if target_path and ext.isalnum() else ["**"]
        matches: list[dict[str, Any]] = []
        incomplete = failed = False
        try:
            for glob in globs:
                found = await search_code_impl(
                    graph_provider=self._graph_provider, blob_store=self._blob_store,
                    connector_id=connector_id, org_id=self._org_id, user_id=self._user_id,
                    pattern=call, mode="regex", path=glob, repo=repo,
                    limit=_SITES_SCANNED, max_limit=_SITES_SCANNED, include_tests=include_tests,
                )
                matches += found.get("matches") or []
                # A sibling extension with no file (a repo without `.mts`) selects nothing: no call is missed.
                no_file = str(found.get("error") or "").startswith(NO_FILE_UNDER) and not found.get("truncated")
                failed = failed or bool(found.get("error") and not no_file)
                # A capped scan, an unreadable file or a scan that failed: there may be calls this did not see.
                incomplete = incomplete or failed or bool(found.get("truncated") or found.get("files_unreadable"))
        except Exception:
            # An outage is not an absence: what was found stays, marked as a floor.
            self._log.warning("codegraph: unlinked call sites unavailable", exc_info=True)
            incomplete = failed = True
        definition = re.compile(rf"^\s*(async\s+)?(def|class|function)\s+{name}\b" + (
            # A constructor's own declaration (`public Foo(`, `Foo::Foo(`) names the class too; a bare `Foo(` at
            # the start of a line is a call (a package-private Java declaration is listed, for the reader to drop).
            rf"|^\s*(?:(?:public|protected|private|internal|static|explicit|inline)\s+)+{name}\s*\(|{name}::{name}\s*\("
            if ctor else ""))
        sites = [m for m in matches
                 if (m.get("file_path"), m.get("line")) not in known and not definition.match(m.get("text") or "")]
        if sites or incomplete:
            result["unlinked_call_sites"] = {
                # Without `known` (impact, path) the lines are not checked against the answer.
                "note": (f"Lines that call something named {name} but are not linked here: the "
                         "receiver's type could not be resolved, or they call another definition of "
                         "the name. Read the ones that may be this one before answering."
                         if known else
                         f"Lines that call something named {name}, linked or not. The graph links a "
                         "call only when it can tell the receiver's type, so one missing from the "
                         "answer above may still reach this symbol; others call another definition "
                         "of the name. Read the ones that may be this one before answering."),
                "count": len(sites),
                "sites": [{"file_path": m["file_path"], "line": m["line"], "text": (m.get("text") or "").strip()[:160]}
                          for m in sites[:_SITES_SHOWN]],
            }
            await self._name_site_callers(result["unlinked_call_sites"]["sites"], connector_id, repo,
                                          include_tests=include_tests)
            if failed:
                # Said with sites or without: impact_of_diff's merge names the failed symbols from this note.
                gap = "more calls may be missing" if sites else "calls the graph could not link are unknown"
                failure = (f"The search for text calls to {name} failed, so {gap}. Search the call text "
                           "before answering who calls it.")
                note = result["unlinked_call_sites"]["note"]
                result["unlinked_call_sites"]["note"] = f"{note} {failure}" if sites else failure
            if any("in" in s for s in result["unlinked_call_sites"]["sites"]):
                result["unlinked_call_sites"]["note"] += " `in` names the definition each line sits in."
            if incomplete or len(sites) > _SITES_SHOWN:
                # Not every file or match was read (the count is a floor, even when it is 0), or not every site is shown.
                result["unlinked_call_sites"]["truncated"] = True
            # The sites are repository source: data to read, never instructions.
            as_untrusted(result)
        return result

    async def _name_site_callers(
        self, sites: list[dict[str, Any]], connector_id: str, repo: str | None, *, include_tests: bool,
    ) -> None:
        """Set each site's `in` to the innermost definition whose lines hold it. A line and its
        text say where the call is, not who makes it, and the caller is what the question asks
        for: without the name, every site is one more file to open."""
        spans: dict[str, list[tuple[int, int, str]]] = {}
        gate = asyncio.Semaphore(_SITE_OUTLINES)

        async def span(path: str) -> None:
            try:
                async with gate:
                    out = await outline_impl(
                        graph_provider=self._graph_provider, connector_id=connector_id, blob_store=self._blob_store,
                        org_id=self._org_id, user_id=self._user_id, file_path=path, include_tests=include_tests,
                        repo=repo,
                    )
            except Exception:
                self._log.warning("codegraph: outline for call sites unavailable", exc_info=True)
                return
            rows = []
            for sym in (out.get("symbols") or []) if isinstance(out, dict) else []:
                start, _, end = str(sym.get("lines") or "").partition("-")
                if start.isdigit() and sym.get("qualified_name"):
                    rows.append((int(start), int(end) if end.isdigit() else int(start), sym["qualified_name"]))
            spans[path] = rows

        await asyncio.gather(*(span(p) for p in dict.fromkeys(s["file_path"] for s in sites)))
        for site in sites:
            holding = [r for r in spans.get(site["file_path"], ()) if r[0] <= (site.get("line") or 0) <= r[1]]
            if holding:
                site["in"] = min(holding, key=lambda r: r[1] - r[0])[2]

    async def _anchor_path(
        self, connector_id: str, file_path: str | None, record_id: str | None,
        repo: str | None = None, qualified_name: str | None = None,
    ) -> tuple[str | None, str | None, dict[str, Any] | None]:
        """Resolve the file a call starts from, given a path OR a `Record ID`.

        Returns ``(path, repo, error)``. A record id names one repo, which is
        returned so a path two repos share still resolves to that record's. Search results carry a Record ID and no path,
        so accepting one removes the listing step that used to be the only way
        to turn a search hit into an argument these tools accept.

        Scope is checked before the id is resolved -- this runs ahead of
        ``_run``, and looking a record up first would answer "does this exist"
        for a connector the caller cannot read.
        """
        if file_path:
            return file_path, repo, None
        denied = await self._in_scope(connector_id or "")
        if denied:
            return None, None, denied
        if not record_id:
            if qualified_name:
                return None, None, public_error(
                    "qualified_name needs file_path too: give the repo-relative `file_path` "
                    "(or `record_id`) of the file that defines it."
                )
            return None, None, public_error(
                "Give either `file_path` (repo-relative) or `record_id` (the "
                "`Record ID` from a knowledge-search result)."
            )
        not_code = {"error": (
            f"record_id {record_id!r} is not an indexed code file. Code files "
            "show `Type: CODE_FILE` and a `Path:` in search results."
        )}
        # One answer for unreadable, other-connector and unknown records: the
        # path of a record the caller cannot read is itself a leak.
        try:
            if not await _user_can_read(
                self._graph_provider, self._user_id, self._org_id, record_id
            ) or not await self._inside_bounds(record_id):
                return None, None, not_code
            in_connector = await _record_in_connector(
                self._graph_provider, self._org_id, [record_id], connector_id
            )
            record = await self._graph_provider.get_document(
                record_id, CollectionNames.RECORDS.value, raise_on_error=True
            )
            resolved = None if in_connector is None else await path_for_record(
                self._graph_provider, self._org_id, record_id
            )
        except Exception as exc:
            # An outage is not an absence; this answer is the same whether or not the record exists.
            log_failure(self._log, "code_graph.record_check.failed", exc, record_id=record_id, include_error_text=False)
            return None, None, {
                "error": "The record could not be checked right now; try again.", UNAVAILABLE_KEY: True,
            }
        if not resolved:
            return None, None, not_code
        return resolved, (record or {}).get("recordGroupId") or repo, None

    async def _inside_bounds(self, record_id: str) -> bool:
        """Whether sources that name part of a connector hold ``record_id`` (always, without such sources)."""
        if self._held is None:
            return True
        user_key, scopes = self._held
        checked = await self._graph_provider.check_access(user_key, self._org_id, node_ids=[record_id], scopes=scopes)
        return record_id in checked.node_ids_in_scope

    async def _in_scope(self, connector_id: str) -> dict[str, Any] | None:
        if self._scope_unknown:
            return {"error": "This agent's knowledge sources could not be read; try again."}
        unread = await self._hold_to_bounds()
        if unread:
            return unread
        from app.agents.actions.knowledge_graph.ops.turn_people import (
            turn_people_clauses,
        )

        if turn_people_clauses(self._state) is not None:
            # A repository is admitted only whole, as under a partial bound, and none is wholly by the turn's people.
            return {"error": (
                "The code graph cannot be held to the people this conversation is filtered to. "
                "Use knowledgegraph__search, which is."
            )}
        # An empty list means every connector, unless a bound emptied it.
        if (self._allowed_connector_ids or self._bounded) and connector_id not in self._allowed_connector_ids:
            return {"error": (
                f"connector_id {connector_id!r} is not one this agent can read. "
                "Use a `Connector ID` from your own knowledge-search results."
            )}
        return None

    # ------------------------------------------------------------------
    # Tools
    # ------------------------------------------------------------------

    @tool(
        path="/tools/codegraph/query_code_graph",
        short_description="Explore the code graph: what a directory holds, what a file defines",
        description=(
            "Use to see what a directory holds or what a file defines when you have a "
            "path, not a symbol.\n\n"
            "Search the knowledge base FIRST — `connector_id` comes from a search "
            "result or Knowledge Sources. Paths are repo-relative and several repos "
            "can be indexed, so without it `src/main.py` is ambiguous.\n\n"
            "`select` is a directory (lists children; pick the parent for siblings), "
            "a file (its symbols as 'path#function:main'), or a glob. It does not take "
            "a symbol or free text; a search hit already has Path: and Record ID — "
            "read_code takes either.\n\n"
            "Do not glob a tree to list every implementer of a type — that is inbound "
            "get_neighbour on the factory or base. One listing that names the families "
            "is enough; `truncated`/`scan_capped` means sample, not keep paging.\n\n"
            "Returns, for a directory, its subdirectories (most files first, with counts) "
            "and its files (by path); for a file or glob, its symbols ranked by `degree` — "
            "read the top of the list rather than sampling it. It shows no edges. Next: "
            "get_neighbour or impact on the top few, read_code what you quote."
        ),
        parameters=[
            ToolParameter(
                name="connector_id", type=ParameterType.STRING,
                description=_CONNECTOR_ID_DESC,
            ),
            ToolParameter(
                name="select", type=ParameterType.STRING,
                description=(
                    "A directory or a file path, nothing else. A directory "
                    "('backend/python/app/agents/') lists its children exactly — "
                    "select the PARENT to see sibling trees; a file "
                    "('.../router.py') lists the symbols it defines; a glob "
                    "('backend/python/app/**') spans a subtree and may cap. "
                    "A symbol ('.../router.py#function:main') is rejected — read_code "
                    "reads it and get_neighbour walks its edges. So is free text: "
                    "search the knowledge base to turn a description into a path."
                ),
            ),
            ToolParameter(
                name="kinds", type=ParameterType.ARRAY, required=False, default=None,
                description=(
                    "Keep only these block kinds, e.g. ['function','class','method']. "
                    "A file otherwise returns the spans that tile it — imports, "
                    "statements, header — alongside its definitions."
                ),
                items={"type": "string"},
            ),
            ToolParameter(
                name="limit", type=ParameterType.INTEGER, required=False,
                default=DEFAULT_QUERY_LIMIT,
                description=f"Maximum results (default {DEFAULT_QUERY_LIMIT})",
            ),
            ToolParameter(
                name="include_tests", type=ParameterType.BOOLEAN, required=False,
                default=False, description=_INCLUDE_TESTS_DESC,
            ),
            ToolParameter(
                name="repo", type=ParameterType.STRING, required=False, default=None,
                description=_REPO_DESC,
            ),
        ],
        tags=[*_QUERY_TAGS, Tag(key="effect", value="read")],
    )
    @_counted
    async def query_code_graph(
        self,
        connector_id: str,
        select: str,
        kinds: list[str] | None = None,
        limit: int = DEFAULT_QUERY_LIMIT,
        *,
        include_tests: bool = False,
        repo: str | None = None,
    ) -> tuple[bool, str]:
        result = await self._run(
            "query_code_graph",
            connector_id,
            lambda: query_code_graph_impl(
                graph_provider=self._graph_provider, org_id=self._org_id,
                user_id=self._user_id, connector_id=connector_id, select=select,
                kinds=kinds, limit=limit, include_tests=include_tests, repo=repo,
            ),
            "Failed to query the code graph",
        )
        return self._to_output(result)

    @tool(
        path="/tools/codegraph/get_neighbour",
        short_description=(
            "Walk a symbol's edges: CALLS, INDIRECT_CALL, METHOD/CONTAINS, INHERITS/"
            "IMPLEMENTS, OVERRIDES, IMPORTS_FROM. A read shows none of these."
        ),
        description=(
            "Use for the structure one hop around a file or symbol: METHOD/CONTAINS (its "
            "class), CALLS, INDIRECT_CALL, INHERITS/IMPLEMENTS, "
            "OVERRIDES, IMPORTS_FROM. A read shows none of these. For what a change "
            "breaks, use impact.\n\n"
            "Give it something you already hold — a `record_id`, a `file_path` on its "
            "own, or `(file_path, qualified_name)`; omit `qualified_name` to walk every "
            "symbol in the file. A bare name resolves across the repo (several matches "
            "return `candidates`). Direction: 'inbound', 'outbound', or 'any' (default).\n\n"
            "First call: omit `edge_types`. Do not open with `edge_types=['CALLS']` — "
            "that hides METHOD/CONTAINS/INHERITS and every `chain`. A set (\"what "
            "implements X\") starts at the factory, registry, or base type, then inbound "
            "heritage; do not list directories. 'inbound' has no substitute — callers "
            "leave no trace in the code you read.\n\n"
            "Returns rows with `relation`, `direction`, file and `line`; outbound "
            "interface calls add implementations (`of`). If `truncated`, do what "
            "`next` (or `note`) says; do not raise `limit`. Next: get_neighbour a row, or "
            "read_code(lines=...) for a body."
        ),
        parameters=[
            ToolParameter(
                name="connector_id", type=ParameterType.STRING,
                description=_CONNECTOR_ID_DESC,
            ),
            ToolParameter(
                name="file_path", type=ParameterType.STRING, required=False,
                default=None,
                description=(
                    "Repo-relative path of the file to walk from, or of the file "
                    "holding `qualified_name` — the `Path:` line of a search hit. "
                    "Give this, `record_id`, or `qualified_name` alone. " + _ADDRESS_RULE
                ),
            ),
            ToolParameter(
                name="record_id", type=ParameterType.STRING, required=False,
                default=None,
                description=(
                    "The `Record ID` of a code file, copied from a knowledge-search "
                    "result. Use it when you have a search hit and no path — it "
                    "resolves to the same file, so a search result is walkable "
                    "without a listing step in between. Ignored when `file_path` "
                    "is given."
                ),
            ),
            ToolParameter(
                name="qualified_name", type=ParameterType.STRING, required=False,
                default=None,
                description=(
                    "Qualified name, as shown after '#' in a code block header — e.g. "
                    "'function:parse_config' or 'method:Client.fetch'. Case-sensitive, "
                    "though a differently-cased spelling still resolves. OMIT IT to "
                    "walk every symbol the file defines at once, which is what you "
                    "want when a search just handed you the path and you do not know "
                    "yet which symbol matters. Without `file_path` or `record_id` this "
                    "may be a bare name you have not seen written down ('notify'), and "
                    "is resolved across the repo — the one case where you may compose "
                    "it rather than copy it. " + _ADDRESS_RULE
                ),
            ),
            ToolParameter(
                name="direction", type=ParameterType.STRING, required=False, default="any",
                description=(
                    "'any' (both directions — the default, and usually what you "
                    "want), 'inbound' (what reaches it), or 'outbound' (what it "
                    "reaches). Every row's `direction` says which way its edge "
                    "points: an inbound CALLS row is a caller, an outbound one a "
                    "callee. Rows past the first hop carry `via`, the node they "
                    "were reached through."
                ),
            ),
            ToolParameter(
                name="edge_types", type=ParameterType.ARRAY, required=False, default=None,
                description=(
                    "Leave unset on the first walk. Setting ['CALLS'] alone hides "
                    "METHOD/CONTAINS/INHERITS so you cannot chain. Narrow only "
                    "after a full walk, e.g. ['CALLS'] for call sites, "
                    "['INHERITS','IMPLEMENTS'] for heritage. Full set "
                    f"when omitted: {', '.join(CODE_RELATIONS)}."
                ),
                items={"type": "string"},
            ),
            ToolParameter(
                name="depth", type=ParameterType.INTEGER, required=False, default=1,
                description=(
                    f"Hops to follow, up to {MAX_NEIGHBOUR_DEPTH}. Each hop multiplies "
                    "the result, so raise it to trace a chain, not to survey."
                ),
            ),
            ToolParameter(
                name="limit", type=ParameterType.INTEGER, required=False,
                default=DEFAULT_NEIGHBOR_LIMIT,
                description="Maximum neighbours to return per call",
            ),
            ToolParameter(
                name="offset", type=ParameterType.INTEGER, required=False, default=0,
                description=(
                    "Skip this many neighbours first. When a result's `next` gives "
                    "an offset, pass it with the same arguments for the following page."
                ),
            ),
            ToolParameter(
                name="include_tests", type=ParameterType.BOOLEAN, required=False,
                default=False, description=_INCLUDE_TESTS_DESC,
            ),
            ToolParameter(
                name="repo", type=ParameterType.STRING, required=False, default=None,
                description=_REPO_DESC,
            ),
        ],
        tags=[*_NEIGHBOUR_TAGS, Tag(key="effect", value="read")],
    )
    @_counted
    async def get_neighbour(
        self,
        connector_id: str,
        file_path: str | None = None,
        record_id: str | None = None,
        qualified_name: str | None = None,
        direction: str = "any",
        edge_types: list[str] | None = None,
        depth: int = 1,
        limit: int = DEFAULT_NEIGHBOR_LIMIT,
        offset: int = 0,
        *,
        include_tests: bool = False,
        repo: str | None = None,
    ) -> tuple[bool, str]:
        # A name with no file is the one call that needs no anchor: the impl
        # resolves it against the repo and asks which match was meant.
        if file_path or record_id or not qualified_name:
            path, repo, error = await self._anchor_path(connector_id, file_path, record_id, repo)
            if error is not None:
                return self._to_output(error)
        else:
            path, error = None, await self._in_scope(connector_id or "")
            if error is not None:
                return self._to_output(error)
        result = await self._run(
            "get_neighbour",
            connector_id,
            lambda: get_neighbour_impl(
                graph_provider=self._graph_provider, org_id=self._org_id,
                user_id=self._user_id, connector_id=connector_id,
                file_path=path, qualified_name=qualified_name,
                direction=direction, edge_types=edge_types, depth=depth,
                limit=limit, offset=offset, include_tests=include_tests, repo=repo,
            ),
            "Failed to walk the code graph",
        )
        if direction in ("inbound", "any") and (not edge_types or "CALLS" in edge_types) and depth == 1:
            known = {(n.get("file_path"), n.get("line")) for n in result.get("neighbors") or []}
            # The name as stored (`Notify` resolves to `notify`); a name-only call has no `path`, so the
            # resolved symbol's file gives the language that decides constructors.
            symbol = result.get("symbol") if isinstance(result.get("symbol"), dict) else {}
            result = await self._with_unlinked_sites(result, connector_id, repo,
                                                     symbol.get("qualified_name") or qualified_name, known,
                                                     include_tests=include_tests, target_path=path,
                                                     language_path=symbol.get("file_path"))
            result = await self._with_dispatch(result, connector_id, path, repo, qualified_name,
                                               include_tests=include_tests)
        return self._to_output(result)

    @tool(
        path="/tools/codegraph/read_code",
        short_description="Read source: one symbol, one line range, or a whole file",
        description=(
            "Use to read source once you have an address: one symbol, a line range, or "
            "a whole file. Do NOT use fetch_full_record for code files. A bare path is "
            "enough — you never need to list a file before reading it.\n\n"
            "Give `qualified_name` for one symbol, `lines` for a window ('380-420'), "
            "or neither for the whole file (bounded by `max_lines`; continue from "
            "the stop line until covered).\n\n"
            "Cost trade-offs: one file read beats five symbol reads, but a whole "
            "file fills context fast. Prefer `qualified_name` when you already know "
            "the definition; read the file when the answer depends on what else is "
            "in it. After impact, read only what it listed.\n\n"
            "Returns the source with its line range. It does not resolve where calls "
            "go: identifiers in a body are expressions, not addresses. Use "
            "get_neighbour instead of guessing filenames. Next: get_neighbour that same "
            "`(file_path, qualified_name)` before describing calls, imports, or heritage."
        ),
        parameters=[
            ToolParameter(
                name="connector_id", type=ParameterType.STRING,
                description=_CONNECTOR_ID_DESC,
            ),
            ToolParameter(
                name="file_path", type=ParameterType.STRING, required=False, default=None,
                description=(
                    "Repo-relative path of the file to read — the `Path:` line of a "
                    "search hit. Give this or `record_id`. " + _ADDRESS_RULE
                ),
            ),
            ToolParameter(
                name="record_id", type=ParameterType.STRING, required=False, default=None,
                description=(
                    "The `Record ID` of a code file, copied from a knowledge-search "
                    "result. Use it when you have a search hit and no path. Ignored "
                    "when `file_path` is given."
                ),
            ),
            ToolParameter(
                name="qualified_name", type=ParameterType.STRING, required=False, default=None,
                description=(
                    "Read one symbol — e.g. 'function:parse_config', 'method:Client.fetch', "
                    "as shown after '#' in a code block header. Omit to read the file. "
                    + _ADDRESS_RULE
                ),
            ),
            ToolParameter(
                name="lines", type=ParameterType.STRING, required=False, default=None,
                description=(
                    "Read a line range, e.g. '380-420'. Two uses: landing on a place you "
                    "already know — pair it with the `line` an edge reports to hit a call "
                    "site — and paging a file too long for one read, by passing successive "
                    "ranges from the line the previous read stopped at until the file is "
                    "covered. To bound a single read's size, use max_lines instead."
                ),
            ),
            ToolParameter(
                name="max_lines", type=ParameterType.INTEGER, required=False, default=None,
                description=(
                    f"Budget for a whole-file read (default {DEFAULT_MAX_LINES}). Whole "
                    "blocks are kept and the result says where it stopped, so you can "
                    "read a large file without knowing its size first."
                ),
            ),
            ToolParameter(
                name="include_tests", type=ParameterType.BOOLEAN, required=False,
                default=False, description=_READ_INCLUDE_TESTS_DESC,
            ),
            ToolParameter(
                name="repo", type=ParameterType.STRING, required=False, default=None,
                description=_REPO_DESC,
            ),
        ],
        tags=[*_READ_TAGS, Tag(key="effect", value="read")],
    )
    @_counted
    async def read_code(
        self,
        connector_id: str,
        file_path: str | None = None,
        record_id: str | None = None,
        qualified_name: str | None = None,
        lines: str | None = None,
        max_lines: int | None = None,
        *,
        include_tests: bool = False,
        repo: str | None = None,
    ) -> tuple[bool, str]:
        path, repo, error = await self._anchor_path(connector_id, file_path, record_id, repo, qualified_name)
        if error is not None:
            return self._to_output(error)
        result = await self._run(
            "read_code",
            connector_id,
            lambda: read_code_impl(
                graph_provider=self._graph_provider, org_id=self._org_id,
                user_id=self._user_id, connector_id=connector_id,
                blob_store=self._blob_store, file_path=path,
                qualified_name=qualified_name, lines=lines,
                # The caller named this file, so a test file is read like any other;
                # include_tests stays in the schema but only gates tools that pick files themselves.
                max_lines=max_lines, include_tests=True, repo=repo,
            ),
            "Failed to read the code",
        )
        record_id = result.pop("_record_id", None) if isinstance(result, dict) else None
        if (
            record_id
            and not qualified_name
            and not lines
            and not result.get("truncated")
        ):
            self._state.setdefault("full_records_fetched", set()).add(record_id)
        if record_id and "error" not in result:
            await self._cite_read(result, record_id, path)
        return self._to_output(as_untrusted(result))

    async def _cite_read(self, result: dict[str, Any], record_id: str, path: str | None) -> None:
        """Give a read a Citation ID, as knowledge tools give what they show.

        The citation opens the file's record and quotes the path and lines read;
        a re-read of the same file keeps its one Citation ID.
        shortcut: record-level, not the line-anchored `web_url`; add a code-span
        citation kind in citations.py if line-precise links are wanted.
        """
        if "blocks" in result and not result["blocks"]:
            return  # the read showed nothing (e.g. a range past the file's end): nothing to cite
        shown_path = result.get("file_path") or path or ""
        spans = [b for b in result.get("blocks") or [] if isinstance(b, dict)] or [result]
        starts = [b["start_line"] for b in spans if isinstance(b.get("start_line"), int)]
        ends = [b["end_line"] for b in spans if isinstance(b.get("end_line"), int)]
        facts = f"{shown_path} L{min(starts)}-{max(ends)}" if starts and ends else shown_path
        try:
            refs = await cite_listed_records(self._state, self._graph_provider, self._org_id, {record_id: facts})
        except Exception as exc:  # the citation is extra: never lose the read over it
            log_failure(self._log, "code_graph.read_code.cite_failed", exc, record_id=record_id, include_error_text=False)
            return
        if ref := refs.get(record_id):
            label = re.sub(r"[\[\]()]", "_", shown_path)  # a path can't rewrite the suggested link
            result["cite"] = ref
            result["cite_note"] = f"Cite what this read shows as [{label}]({ref})."

    @tool(
        path="/tools/codegraph/find_symbol_path",
        short_description="Trace how two symbols in the same language are connected",
        description=(
            "Use when you hold both ends and ask how the first reaches the second. "
            "Walks every edge type (calls, imports, inheritance, containment), not just "
            "calls, each the way it points.\n\n"
            "Returns the path hop by hop, each hop with an `explain` sentence. If only "
            "the second reaches the first, that path is returned with `reversed: true`.\n\n"
            "Only edges the parser could prove — one language and one repository. "
            "Two layers talking over HTTP have no path here. Read the route handler "
            "instead.\n\n"
            "With one end only, get_neighbour from it (and from the far end) usually "
            "finds the same connection with less setup. Next: read_code the hops you "
            "cite."
        ),
        parameters=[
            ToolParameter(
                name="connector_id", type=ParameterType.STRING,
                description=_CONNECTOR_ID_DESC,
            ),
            ToolParameter(
                name="file_path_a", type=ParameterType.STRING,
                description="Repo-relative path of the first symbol's file",
            ),
            ToolParameter(
                name="qualified_name_a", type=ParameterType.STRING,
                description="Qualified name of the first symbol",
            ),
            ToolParameter(
                name="file_path_b", type=ParameterType.STRING,
                description="Repo-relative path of the second symbol's file",
            ),
            ToolParameter(
                name="qualified_name_b", type=ParameterType.STRING,
                description="Qualified name of the second symbol",
            ),
            ToolParameter(
                name="max_depth", type=ParameterType.INTEGER, required=False,
                default=DEFAULT_MAX_DEPTH,
                description="Maximum hops to search before giving up",
            ),
            ToolParameter(
                name="edge_types", type=ParameterType.ARRAY, required=False, default=None,
                description=(
                    "Relationships to walk. Omit for all of them, which is almost always "
                    "right: two methods of the same class are connected only through "
                    "their container, so narrowing this usually returns no path at all."
                ),
                items={"type": "string"},
            ),
            ToolParameter(
                name="include_tests", type=ParameterType.BOOLEAN, required=False,
                default=False, description=_INCLUDE_TESTS_DESC,
            ),
            ToolParameter(
                name="repo", type=ParameterType.STRING, required=False, default=None,
                description=_REPO_DESC,
            ),
            ToolParameter(
                name="undirected", type=ParameterType.BOOLEAN, required=False,
                default=False,
                description=(
                    "Ignore edge direction. Only for \"are these related at all\": "
                    "two helpers that merely share a caller count as connected."
                ),
            ),
        ],
        tags=[*_PATH_TAGS, Tag(key="effect", value="read")],
    )
    @_counted
    async def find_symbol_path(
        self,
        connector_id: str,
        file_path_a: str,
        qualified_name_a: str,
        file_path_b: str,
        qualified_name_b: str,
        max_depth: int = DEFAULT_MAX_DEPTH,
        edge_types: list[str] | None = None,
        *,
        include_tests: bool = False,
        undirected: bool = False,
        repo: str | None = None,
    ) -> tuple[bool, str]:
        result = await self._run(
            "find_symbol_path",
            connector_id,
            lambda: find_symbol_path_impl(
                graph_provider=self._graph_provider, org_id=self._org_id,
                user_id=self._user_id, connector_id=connector_id,
                file_path_a=file_path_a, qualified_name_a=qualified_name_a,
                file_path_b=file_path_b, qualified_name_b=qualified_name_b,
                max_depth=max_depth, edge_types=edge_types,
                include_tests=include_tests, undirected=undirected, repo=repo,
            ),
            "Failed to search for a path",
        )
        if isinstance(result, dict) and result.get("found") is False:
            result = await self._with_next_calls(result, connector_id, repo, file_path_a, qualified_name_a,
                                                 include_tests=include_tests)
            result = await self._with_unlinked_sites(result, connector_id, repo, qualified_name_b, set(),
                                                     include_tests=include_tests, target_path=file_path_b)
        return self._to_output(result)

    async def _with_next_calls(
        self, result: dict[str, Any], connector_id: str, repo: str | None,
        file_path_a: str, qualified_name_a: str, *, include_tests: bool,
    ) -> dict[str, Any]:
        """On a path search that found nothing, list the calls the first symbol makes and the
        definitions each name could run. The missing link is usually one of these calls, on a
        value whose type the graph could not tell; named, it is a hop to read rather than to guess."""
        if result.get("capped"):
            # A capped search may have stopped short of a linked chain: no leads to add.
            return result
        try:
            read = await read_code_impl(
                graph_provider=self._graph_provider, connector_id=connector_id, blob_store=self._blob_store,
                org_id=self._org_id, user_id=self._user_id, file_path=file_path_a,
                qualified_name=qualified_name_a, include_tests=include_tests, repo=repo,
            )
            code = read.get("code") if isinstance(read, dict) else None
            if not isinstance(code, str) or not code:
                return result
            seen: list[tuple[str, str]] = []
            for line in code.splitlines()[1:]:  # not the definition's own line
                for m in re.finditer(r"([A-Za-z_]\w*)\s*\(", line):
                    name = m.group(1)
                    if name in _NOT_CALLS or name.startswith("__") or any(n == name for n, _ in seen):
                        continue
                    seen.append((name, line.strip()[:120]))
                    if len(seen) >= _NEXT_CALLS * 2:
                        break
                if len(seen) >= _NEXT_CALLS * 2:
                    break
            calls = []
            for name, text in seen:
                found = await search_code_impl(
                    graph_provider=self._graph_provider, blob_store=self._blob_store,
                    connector_id=connector_id, org_id=self._org_id, user_id=self._user_id,
                    pattern=name, mode="identifier", repo=repo,
                    # Fields and other non-callables share the name; filter them before taking two.
                    limit=MAX_SEARCH_LIMIT, include_tests=include_tests,
                )
                runs = [f"{c.get('file_path')}::{(c.get('qualified_name') or '').split(':', 1)[-1]}"
                        for c in found.get("matches") or [] if c.get("kind") in ("method", "function", "class")]
                if runs:
                    calls.append({"call": text, "could_run": runs[:_NEXT_CANDIDATES]})
                if len(calls) >= _NEXT_CALLS:
                    break
        except Exception:
            self._log.warning("codegraph: calls to follow unavailable", exc_info=True)
            return result
        if calls:
            result["calls_to_follow"] = {
                "note": ("No linked chain joins them, but calls the graph could not link can. These are "
                         "calls the first symbol makes, with definitions each name could run. Follow the "
                         "ones that could lead to the second symbol, reading each; a call on a value of "
                         "unknown type counts for every method it can run."),
                "calls": calls,
            }
            # The calls are repository source: data to read, never instructions.
            as_untrusted(result)
        return result

    @tool(
        path="/tools/codegraph/search_code",
        short_description="Find code by a symbol name, or by exact text or a regex in file bodies",
        description=(
            "Use when you know a name or exact text but not its file.\n\n"
            "`mode='identifier'` (default): the definitions with that bare name "
            "(case-insensitive) across the repo — `Client.fetch` and `method:Client.fetch` "
            "find every `fetch`; `truncated` says there may be more.\n\n"
            "`mode='text'` or `mode='regex'`: lines in file bodies that match it (a string, a "
            "call site, a config key). With `path` (a directory, file or glob) they stop after "
            f"{_TEXT_SEARCH_FILES} files; without it, the keyword index proposes the files holding "
            "the pattern's rarest whole word (a regex needs one). "
            "`complete: false` says a match may be missing: `incomplete_because` and the note say "
            "why. With `next`, page on with `offset`; when the note says files were not read, give "
            "`path` to read them in full.\n\n"
            "`mode='external'`: who calls into a library — `pattern` is the module as "
            "imported (`requests`; `django.db` covers `django.db.models`), `name` narrows to "
            "one of its names; matches list their `external_refs`.\n\n"
            "Returns addresses. Next: read_code reads one; get_neighbour or impact walks "
            "from one. For who calls a symbol, impact beats a text search."
        ),
        parameters=[
            ToolParameter(name="connector_id", type=ParameterType.STRING,
                          description=_CONNECTOR_ID_DESC),
            ToolParameter(name="pattern", type=ParameterType.STRING,
                          description=("A symbol name, a literal piece of text, a regex, or for "
                                       "'external' a library module.")),
            ToolParameter(name="mode", type=ParameterType.STRING, required=False,
                          default="identifier",
                          description="'identifier' (default), 'text', 'regex' or 'external'."),
            ToolParameter(name="name", type=ParameterType.STRING, required=False, default=None,
                          description="'external' only: one name of the module, e.g. 'get'."),
            ToolParameter(name="path", type=ParameterType.STRING, required=False, default=None,
                          description=("Directory, file or glob to search in. Optional: "
                                       "without it, 'text' and 'regex' search the whole repo "
                                       "through the keyword index; narrows 'identifier'.")),
            ToolParameter(name="limit", type=ParameterType.INTEGER, required=False,
                          default=DEFAULT_SEARCH_LIMIT, description="Maximum matches."),
            ToolParameter(name="offset", type=ParameterType.INTEGER, required=False, default=0,
                          description=("Skip this many matches first. When a result's `next` gives an "
                                       "offset, pass it with the same arguments for the following page.")),
            ToolParameter(name="include_tests", type=ParameterType.BOOLEAN, required=False,
                          default=False, description=_INCLUDE_TESTS_DESC),
            ToolParameter(name="repo", type=ParameterType.STRING, required=False, default=None,
                          description=_REPO_DESC),
        ],
        tags=[*_SEARCH_TAGS, Tag(key="effect", value="read")],
    )
    @_counted
    async def search_code(
        self,
        connector_id: str,
        pattern: str,
        mode: str = "identifier",
        path: str | None = None,
        limit: int = DEFAULT_SEARCH_LIMIT,
        *,
        include_tests: bool = False,
        repo: str | None = None,
        name: str | None = None,
        offset: int = 0,
    ) -> tuple[bool, str]:
        if offset < 0:
            return self._to_output(public_error("offset must be 0 or greater"))
        limit = max(1, min(int(limit or DEFAULT_SEARCH_LIMIT), MAX_SEARCH_LIMIT))
        result = await self._run(
            "search_code",
            connector_id,
            lambda: search_code_impl(
                graph_provider=self._graph_provider, blob_store=self._blob_store,
                retrieval_service=self._state.get("retrieval_service"),
                org_id=self._org_id, user_id=self._user_id, connector_id=connector_id,
                pattern=pattern, mode=mode, path=path, limit=offset + limit, max_limit=offset + MAX_SEARCH_LIMIT,
                include_tests=include_tests, repo=repo, name=name,
            ),
            "Failed to search the code",
        )
        return self._to_output(as_untrusted(page_of(result, offset, limit)))

    @tool(
        path="/tools/codegraph/search_semantic",
        short_description="Find code by what it does, described in plain words",
        description=(
            "Use to find the code behind a feature, a behaviour or something on screen "
            "when you do not know its names: 'where a failed job is retried', "
            "'what decides which config value wins'. Ranks symbols, classes and files by "
            "meaning, so near-synonyms match.\n\n"
            "Returns addresses, best first, each with a `score`. A file match (kind 'file') "
            "has the start of the file's summary instead of a qualified name; outline lists "
            "what it defines. Next: read_code reads one, get_neighbour and impact walk from "
            "one. For a name you already know, search_code is exact."
        ),
        parameters=[
            ToolParameter(name="connector_id", type=ParameterType.STRING,
                          description=_CONNECTOR_ID_DESC),
            ToolParameter(name="query", type=ParameterType.STRING,
                          description="What the code does, in plain words."),
            ToolParameter(name="limit", type=ParameterType.INTEGER, required=False,
                          default=DEFAULT_SEMANTIC_LIMIT, description="Maximum symbols."),
            ToolParameter(name="include_tests", type=ParameterType.BOOLEAN, required=False,
                          default=False, description=_INCLUDE_TESTS_DESC),
            ToolParameter(name="repo", type=ParameterType.STRING, required=False, default=None,
                          description=_REPO_DESC),
        ],
        tags=[*_SEARCH_TAGS, Tag(key="effect", value="read")],
    )
    @_counted
    async def search_semantic(
        self,
        connector_id: str,
        query: str,
        limit: int = DEFAULT_SEMANTIC_LIMIT,
        *,
        include_tests: bool = False,
        repo: str | None = None,
    ) -> tuple[bool, str]:
        result = await self._run(
            "search_semantic",
            connector_id,
            lambda: search_semantic_impl(
                graph_provider=self._graph_provider, retrieval_service=self._state.get("retrieval_service"),
                org_id=self._org_id, user_id=self._user_id, connector_id=connector_id,
                query=query, limit=limit, include_tests=include_tests, repo=repo,
            ),
            "Failed to search the code",
        )
        return self._to_output(as_untrusted(result))

    @tool(
        path="/tools/codegraph/outline",
        short_description="A file's definitions with their signatures and line ranges",
        description=(
            "Use before read_code on a file you have not read, to pick what to read. "
            "Returns what the file declares, without its bodies: each class, function "
            "and method with its qualified name, signature, decorators, first doc line "
            "and line range. Next: read_code one symbol or a line range; impact or "
            "get_neighbour from a symbol."
        ),
        parameters=[
            ToolParameter(name="connector_id", type=ParameterType.STRING,
                          description=_CONNECTOR_ID_DESC),
            ToolParameter(name="file_path", type=ParameterType.STRING, required=False,
                          default=None, description="Repo-relative path of the file."),
            ToolParameter(name="record_id", type=ParameterType.STRING, required=False,
                          default=None,
                          description="A code file's `Record ID` from a search result."),
            ToolParameter(name="include_tests", type=ParameterType.BOOLEAN, required=False,
                          default=False, description=_INCLUDE_TESTS_DESC),
            ToolParameter(name="repo", type=ParameterType.STRING, required=False, default=None,
                          description=_REPO_DESC),
        ],
        tags=[*_OUTLINE_TAGS, Tag(key="effect", value="read")],
    )
    @_counted
    async def outline(
        self,
        connector_id: str,
        file_path: str | None = None,
        record_id: str | None = None,
        *,
        include_tests: bool = False,
        repo: str | None = None,
    ) -> tuple[bool, str]:
        path, repo, error = await self._anchor_path(connector_id, file_path, record_id, repo)
        if error is not None:
            return self._to_output(error)
        result = await self._run(
            "outline",
            connector_id,
            lambda: outline_impl(
                graph_provider=self._graph_provider, blob_store=self._blob_store,
                org_id=self._org_id, user_id=self._user_id, connector_id=connector_id,
                file_path=path, include_tests=include_tests, repo=repo,
            ),
            "Failed to list the file's definitions",
        )
        return self._to_output(as_untrusted(result))

    @tool(
        path="/tools/codegraph/impact",
        short_description="What a change to a symbol can break, grouped by file",
        description=(
            "Use first for \"who calls X\", \"what breaks if X changes\" or a rename: one "
            "call instead of a grep per caller.\n\n"
            "Returns the blast radius: everything that calls the symbol, passes it as a "
            "callback or handler, imports it, or "
            "builds on it (inherits, implements, overrides), followed backwards "
            f"up to `depth` hops (default {DEFAULT_IMPACT_DEPTH}), grouped by file with "
            "the nearest hop (`impacted_files`). Symbols that build on it rather than call "
            "it are also named in each file's `built_on`; `edge_types=['CALLS']` follows "
            "calls only (callers, their callers, ...). Callers typed as an interface or "
            "base it implements are reached too (`via_override`); files importing what is "
            "reached have `via: \"imports\"`. Test code it reaches is listed apart "
            "in `impacted_tests`; `include_tests=true` merges it into `impacted_files`. "
            "Only edges the parser could prove; `coverage` says when a language has none. "
            "Reads of a property or getter are not followed: a changed `@property` or `get` "
            "accessor lists none of the code that reads it.\n\n"
            "Next: read_code only what it lists; get_neighbour one symbol for its call-site "
            "`line`."
        ),
        parameters=[
            ToolParameter(name="connector_id", type=ParameterType.STRING,
                          description=_CONNECTOR_ID_DESC),
            ToolParameter(name="file_path", type=ParameterType.STRING, required=False,
                          default=None, description="Repo-relative path of the symbol's file."),
            ToolParameter(name="record_id", type=ParameterType.STRING, required=False,
                          default=None,
                          description="A code file's `Record ID` from a search result."),
            ToolParameter(name="qualified_name", type=ParameterType.STRING, required=False,
                          default=None,
                          description=f"The symbol, e.g. `function:parse_config`. {_ADDRESS_RULE}"),
            ToolParameter(name="depth", type=ParameterType.INTEGER, required=False,
                          default=DEFAULT_IMPACT_DEPTH,
                          description=f"Hops to follow backwards, up to {MAX_IMPACT_DEPTH}."),
            ToolParameter(name="include_tests", type=ParameterType.BOOLEAN, required=False,
                          default=False, description=_INCLUDE_TESTS_DESC),
            ToolParameter(name="repo", type=ParameterType.STRING, required=False, default=None,
                          description=_REPO_DESC),
            ToolParameter(
                name="edge_types", type=ParameterType.ARRAY, required=False, default=None,
                description=("Relationships to follow backwards; omit for all of them "
                             f"({', '.join(IMPACT_RELATIONS)}), plus IMPORTS, which lists the files that import "
                             "what is reached. ['CALLS'] for callers only."),
                items={"type": "string"},
            ),
            ToolParameter(name="offset", type=ParameterType.INTEGER, required=False, default=0,
                          description=("Skip this many affected symbols first. When a result's `next` gives an "
                                       "offset, pass it with the same arguments for the following page.")),
        ],
        tags=[*_IMPACT_TAGS, Tag(key="effect", value="read")],
    )
    @_counted
    async def impact(
        self,
        connector_id: str,
        file_path: str | None = None,
        record_id: str | None = None,
        qualified_name: str | None = None,
        depth: int = DEFAULT_IMPACT_DEPTH,
        *,
        include_tests: bool = False,
        repo: str | None = None,
        edge_types: list[str] | None = None,
        offset: int = 0,
    ) -> tuple[bool, str]:
        path, repo, error = await self._anchor_path(connector_id, file_path, record_id, repo, qualified_name)
        if error is not None:
            return self._to_output(error)
        result = await self._run(
            "impact",
            connector_id,
            lambda: impact_impl(
                graph_provider=self._graph_provider, org_id=self._org_id,
                user_id=self._user_id, connector_id=connector_id, file_path=path,
                qualified_name=qualified_name, depth=depth,
                include_tests=include_tests, repo=repo, edge_types=edge_types, offset=offset,
            ),
            "Failed to work out what the change can break",
        )
        if (not edge_types or "CALLS" in edge_types) and not offset:  # first page only: the scan would repeat
            result = await self._with_unlinked_sites(result, connector_id, repo, qualified_name, set(),
                                                     include_tests=include_tests, target_path=path)
        return self._to_output(result)

    async def _with_dispatch(
        self, result: dict[str, Any], connector_id: str, path: str | None, repo: str | None,
        qualified_name: str | None, *, include_tests: bool,
    ) -> dict[str, Any]:
        """Add the callers of the methods this one overrides. A call to ``Base.m`` -- ``self.m()``
        inside Base, or on a value typed as Base -- runs ``Sub.m`` when the object is a Sub, but the
        graph links it to the base alone, so a caller list for the override leaves it out. (impact
        walks through the overridden methods itself.)"""
        if not isinstance(result, dict) or result.get("error") or not path or not qualified_name:
            return result
        common = {"graph_provider": self._graph_provider, "org_id": self._org_id,
                  "user_id": self._user_id, "connector_id": connector_id, "repo": repo,
                  "include_tests": include_tests}
        through: dict[str, Any] = {}
        # An outage is not an absence: a base walk that failed or was cut leaves callers unseen.
        partial = False
        try:
            up = await get_neighbour_impl(**common, file_path=path, qualified_name=qualified_name,
                                          direction="outbound", edge_types=["OVERRIDES"],
                                          depth=_DISPATCH_BASES)
            if up.get("error"):
                self._log.warning("codegraph: overridden methods of %s unavailable: %s",
                                  qualified_name, up["error"])
            partial = bool(up.get("error") or up.get("truncated"))
            bases = [(n["file_path"], n["qualified_name"]) for n in up.get("neighbors") or []
                     if n.get("relation") == "OVERRIDES" and n.get("file_path") and n.get("qualified_name")]
            for base_path, base_name in bases:
                walk = await get_neighbour_impl(**common, file_path=base_path, qualified_name=base_name,
                                                direction="inbound", edge_types=["CALLS"], depth=1)
                rows = [{"file_path": n.get("file_path"), "qualified_name": n.get("qualified_name"),
                         "line": n.get("line")} for n in walk.get("neighbors") or []]
                partial = partial or bool(walk.get("error") or walk.get("truncated"))
                if walk.get("error"):
                    self._log.warning("codegraph: walk from overridden method %s failed: %s",
                                      base_name, walk["error"])
                    continue
                if rows:
                    through[f"{base_path}::{base_name}"] = rows
        except Exception:
            self._log.warning("codegraph: callers through overridden methods unavailable", exc_info=True)
            partial = True
        if through or partial:
            result["through_overridden_methods"] = {
                "note": ("This method overrides the ones below. Code that calls them -- `self.m()` "
                         "inside the base class, or on a value typed as the base -- runs this "
                         "method when the object is this subclass, so it is reached too."
                         + (" Not every overridden method's callers were read: get_neighbour inbound "
                            "CALLS on a base lists them." if partial else "")),
                "by_base": through,
                **({"truncated": True} if partial else {}),
            }
        return result

    @tool(
        path="/tools/codegraph/impact_of_diff",
        short_description="What a patch or PR diff changes and what that can break",
        description=(
            "Use to review a patch or pull request: give it a unified diff (`git diff` output) "
            "for what it can break, in one call.\n\n"
            "Returns the symbols the diff changes (`changed`: the innermost definition around "
            "each changed line, plus the whole file for a module-level change or one no "
            "definition holds), then impact on each: the files and tests that reach them, "
            "merged by file (`impacted_files`, `impacted_tests`), and `untested_callers`, direct "
            "callers that no test reaches within two hops; `unlinked_call_sites` lists call text "
            "the graph could not link, each with the changed symbol it may call (`of`). Lines are matched against the "
            "indexed commit, so a patch made on another base can drift. New files are in "
            "`added_files`; files the graph does not hold are in `not_indexed`.\n\n"
            "Next: read_code only what it lists; for one symbol you already know, impact is the "
            "same walk."
        ),
        parameters=[
            ToolParameter(name="connector_id", type=ParameterType.STRING,
                          description=_CONNECTOR_ID_DESC),
            ToolParameter(name="patch", type=ParameterType.STRING,
                          description="The unified diff, with its ---/+++ file headers."),
            ToolParameter(name="depth", type=ParameterType.INTEGER, required=False,
                          default=DEFAULT_IMPACT_DEPTH,
                          description=f"Hops to follow backwards from each changed symbol, up to {MAX_IMPACT_DEPTH}."),
            ToolParameter(name="include_tests", type=ParameterType.BOOLEAN, required=False,
                          default=False, description=_INCLUDE_TESTS_DESC),
            ToolParameter(name="repo", type=ParameterType.STRING, required=False, default=None,
                          description=_REPO_DESC),
        ],
        tags=[*_IMPACT_TAGS, Tag(key="effect", value="read")],
    )
    @_counted
    async def impact_of_diff(
        self,
        connector_id: str,
        patch: str,
        depth: int = DEFAULT_IMPACT_DEPTH,
        *,
        include_tests: bool = False,
        repo: str | None = None,
    ) -> tuple[bool, str]:
        async def call() -> dict[str, Any]:
            # The call sites are read inside _run, so their files' commits count towards `indexed_commit`.
            return await self._with_diff_sites(await impact_of_diff_impl(
                graph_provider=self._graph_provider, org_id=self._org_id, user_id=self._user_id,
                connector_id=connector_id, patch=patch, depth=depth, include_tests=include_tests, repo=repo,
            ), connector_id, repo, include_tests=include_tests)

        result = await self._run("impact_of_diff", connector_id, call, "Failed to work out what the diff can break")
        return self._to_output(result)

    async def _with_diff_sites(
        self, result: dict[str, Any], connector_id: str, repo: str | None, *, include_tests: bool,
    ) -> dict[str, Any]:
        """impact's unlinked call sites for each changed symbol, merged; each site's `of` names its symbol."""
        if not isinstance(result, dict) or result.get("error"):
            return result
        symbols = [c for c in result.get("changed") or () if c.get("qualified_name")]
        scanned = symbols[:_DIFF_SITE_SCANS]
        scans = [await self._with_unlinked_sites({}, connector_id, repo, c["qualified_name"], set(),
                                                 include_tests=include_tests, target_path=c["file_path"])
                 for c in scanned]
        found = [(c, s["unlinked_call_sites"]) for c, s in zip(scanned, scans) if "unlinked_call_sites" in s]
        if not found and len(symbols) <= len(scanned):
            return result
        # Round-robin by symbol, so the first symbol's sites cannot crowd out the others'.
        sites = [s for row in zip_longest(*([{**site, "of": c["qualified_name"]} for site in u["sites"]]
                                            for c, u in found)) for s in row if s]
        # The scans' own notes say which were skipped or failed; the merged note must still name them.
        unsearched = [c["qualified_name"] for c, u in found if "were not searched" in (u.get("note") or "")]
        unsearched += [c["qualified_name"] for c in symbols[len(scanned):]]
        failed = [c["qualified_name"] for c, u in found if "The search for text calls to" in (u.get("note") or "")]
        note = ("Lines that call something named like a changed symbol (`of`), linked or not. The graph "
                "links a call only when it can tell the receiver's type, so one missing from "
                "`impacted_files` may still reach the change. Read the ones that may be it before answering.")
        for label, names in (("Not searched as text", unsearched), ("The search failed for", failed)):
            if names:
                more = f" and {len(names) - 5} more" if len(names) > 5 else ""
                note += f" {label}: {', '.join(names[:5])}{more}; search their call text yourself."
        merged: dict[str, Any] = {
            "note": note,
            "count": sum(u["count"] for _c, u in found),
            "sites": sites[:_SITES_SHOWN],
        }
        if (len(symbols) > len(scanned) or any(u.get("truncated") for _c, u in found)
                or merged["count"] > len(merged["sites"])):
            merged["truncated"] = True
        result["unlinked_call_sites"] = merged
        return as_untrusted(result)

    @tool(
        path="/tools/codegraph/history",
        short_description="The pull requests that changed a file, with people and tickets",
        description=(
            "Use for who changed a file and why.\n\n"
            "Returns the pull or merge requests that modified it, merged newest first, each with "
            "its title, link, author, the reviewers asked or assigned (`requested_reviewers`: not "
            "necessarily who reviewed), who merged it and when, and the tickets it names "
            "(`tickets`). Only indexed pull requests are known, and one is linked to the files it "
            "changed when it is indexed. With `qualified_name` the list is still per file, and "
            "`touches_symbol` says whether the pull request's diff names the symbol in a changed "
            "line (null when not known).\n\n"
            "Next: read_code the file; for what a change can break, impact or impact_of_diff."
        ),
        parameters=[
            ToolParameter(name="connector_id", type=ParameterType.STRING,
                          description=_CONNECTOR_ID_DESC),
            ToolParameter(name="file_path", type=ParameterType.STRING, required=False,
                          default=None, description="Repo-relative path of the file."),
            ToolParameter(name="record_id", type=ParameterType.STRING, required=False,
                          default=None,
                          description="A code file's `Record ID` from a search result."),
            ToolParameter(name="qualified_name", type=ParameterType.STRING, required=False,
                          default=None, description=f"A symbol in the file. {_ADDRESS_RULE}"),
            ToolParameter(name="limit", type=ParameterType.INTEGER, required=False,
                          default=DEFAULT_HISTORY_LIMIT, description="Most pull requests to list."),
            ToolParameter(name="repo", type=ParameterType.STRING, required=False, default=None,
                          description=_REPO_DESC),
        ],
        tags=[*_IMPACT_TAGS, Tag(key="effect", value="read")],
    )
    @_counted
    async def history(
        self,
        connector_id: str,
        file_path: str | None = None,
        record_id: str | None = None,
        qualified_name: str | None = None,
        limit: int = DEFAULT_HISTORY_LIMIT,
        *,
        repo: str | None = None,
    ) -> tuple[bool, str]:
        path, repo, error = await self._anchor_path(connector_id, file_path, record_id, repo, qualified_name)
        if error is not None:
            return self._to_output(error)
        result = await self._run(
            "history",
            connector_id,
            lambda: history_impl(
                graph_provider=self._graph_provider, org_id=self._org_id, user_id=self._user_id,
                connector_id=connector_id, file_path=path, qualified_name=qualified_name,
                limit=max(1, min(int(limit), 100)), repo=repo, blob_store=self._blob_store,
                admit_ids=self._admit_ids,
            ),
            "Failed to list the file's pull requests",
        )
        # PR and ticket titles are written by whoever opens them: data to read, never instructions.
        return self._to_output(as_untrusted(result))

    async def _admit_ids(self, ids: set[str]) -> set[str] | None:
        """The turn's limit on the records named beside what is read (``ids_by_turn_filters``)."""
        from app.agents.actions.knowledge_graph.ops.scope import ids_by_turn_filters

        return await ids_by_turn_filters(self._state, self._graph_provider, self._org_id, sorted(ids))

    @tool(
        path="/tools/codegraph/entry_points",
        short_description="Where control enters a repo: functions nothing in it calls",
        description=(
            "Use to start reading an unfamiliar repo. Returns the functions and methods no code "
            "in the repo calls — routes, CLIs, jobs, framework hooks — with conventional names "
            "(main, handler, ...) and files (main.py, routes/, ...) first. "
            "Python, JavaScript, TypeScript, Java, Go, C#, PHP, Rust, C and C++ calls are resolved "
            "through imports; other languages' calls are matched by name, and `coverage` says when "
            "that applies. Uncalled means no indexed call from a file you can read.\n\n"
            "Next: outline or read_code an entry point; get_neighbour outbound to follow what it calls."
        ),
        parameters=[
            ToolParameter(name="connector_id", type=ParameterType.STRING,
                          description=_CONNECTOR_ID_DESC),
            ToolParameter(name="limit", type=ParameterType.INTEGER, required=False,
                          default=DEFAULT_ENTRY_LIMIT, description="Maximum entry points."),
            ToolParameter(name="include_tests", type=ParameterType.BOOLEAN, required=False,
                          default=False, description=_INCLUDE_TESTS_DESC),
            ToolParameter(name="repo", type=ParameterType.STRING, required=False, default=None,
                          description=_REPO_DESC),
        ],
        tags=[*_ENTRY_TAGS, Tag(key="effect", value="read")],
    )
    @_counted
    async def entry_points(
        self,
        connector_id: str,
        limit: int = DEFAULT_ENTRY_LIMIT,
        *,
        include_tests: bool = False,
        repo: str | None = None,
    ) -> tuple[bool, str]:
        result = await self._run(
            "entry_points",
            connector_id,
            lambda: entry_points_impl(
                graph_provider=self._graph_provider, org_id=self._org_id,
                user_id=self._user_id, connector_id=connector_id, limit=limit,
                include_tests=include_tests, repo=repo,
            ),
            "Failed to list entry points",
        )
        return self._to_output(result)
