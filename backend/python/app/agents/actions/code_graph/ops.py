"""What every CodeGraph tool shares: symbol addresses, repo identity and access.

The tools themselves live beside it -- ``neighbours`` (get_neighbour), ``read``
(read_code), ``path`` (find_symbol_path) and ``query`` (query_code_graph) --
kept out of the decorated class so they can be tested directly, without the
``@tool`` wrapper in the way.

A symbol is addressed by ``(file_path, qualified_name)``. Both halves are load
bearing: ``qualified_name`` (``method:BaseClient.send``) is unique only within a
file, so the path is what disambiguates it -- two indexed files can each hold
``function:main``.
"""
from __future__ import annotations

import contextlib
import logging
import unicodedata
from collections import Counter
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import (
    CollectionNames,
    ProgressStatus,
    RecordRelations,
    RecordTypes,
)
from app.models.entities import repo_key
from app.modules.agents.privacy.ledger import note_shown
from app.modules.code_graph.synced_commit import LAST_SYNCED_COMMIT
from app.modules.parsers.code_parser.lang_config import LANGUAGES
from app.utils.error_class import log_failure
from app.utils.user_errors import GENERATED_SYMBOLS_ONLY

from .results import saw_commit

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Iterator

    from app.modules.retrieval.selection_scope import SelectionScope
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

logger = logging.getLogger(__name__)

__all__ = [
    "CODE_RELATIONS",
    "CROSS_FILE_RELATIONS",
    "GENERATED_ROLE",
    "STRUCTURAL_RELATIONS",
    "TEST_ROLE",
    "AmbiguousRepoError",
    "RecordAccess",
    "SymbolRef",
    "attach_file_paths",
    "get_record_roles",
    "indexing_behind",
    "nodes_in_org",
    "repo_names",
    "resolve_symbol",
    "symbols_only_in_scope",
]

TEST_ROLE = "test"
# Machine-written code (gRPC stubs, files a generator marks DO NOT EDIT), indexed symbols-only: ranked last, marked in output.
GENERATED_ROLE = "generated"

# Written at parse time, both endpoints inside one file. METHOD/CONTAINS are
# how a method names its class and a class names its members — without them a
# walk from a method cannot see the type it lives on.
STRUCTURAL_RELATIONS = [
    RecordRelations.CONTAINS.value,
    RecordRelations.DEFINES.value,
    RecordRelations.METHOD.value,
]

# Written by the edge-resolution pass once a repo is indexed: one symbol
# reaching another across files (calls, imports, heritage).
CROSS_FILE_RELATIONS = [
    RecordRelations.CALLS.value,
    # A function handed over as a value (callback, table entry): it may run later.
    RecordRelations.INDIRECT_CALL.value,
    RecordRelations.IMPORTS.value,
    RecordRelations.IMPORTS_FROM.value,
    RecordRelations.RE_EXPORTS.value,
    RecordRelations.EXPORTS.value,
    RecordRelations.INHERITS.value,
    RecordRelations.IMPLEMENTS.value,
    # The polymorphic hop. A call site typed to an interface binds to the
    # abstract method, so without this an inbound walk from a concrete
    # implementation finds no callers at all.
    RecordRelations.OVERRIDES.value,
]

# Heritage subset of CROSS_FILE — what a type is built on. Named for callers
# that want only that slice; `get_neighbour` defaults to CODE_RELATIONS below.
HERITAGE_RELATIONS = frozenset({
    RecordRelations.INHERITS.value,
    RecordRelations.IMPLEMENTS.value,
    RecordRelations.OVERRIDES.value,
})

# Everything the code graph emits. `get_neighbour` and `find_symbol_path`
# default to this full set so one hop from a method returns its class
# (METHOD/CONTAINS) and its callers/callees (CALLS), and the next hop on that
# class returns heritage and usages — no special-case path for overrides.
CODE_RELATIONS = [*STRUCTURAL_RELATIONS, *CROSS_FILE_RELATIONS]

# Degree is counted for at most this many candidates, over at most this many
# edge rows. Both caps are reported rather than applied silently: a truncated
# count ranks the wrong symbol first, which is worse than no ranking at all.
_DEGREE_CANDIDATES = 400
_DEGREE_ROW_LIMIT = 50000
_DEGREE_PAGE = 5000
_MAX_NEIGHBOUR_PAGE = 5000

_BLOCKS = CollectionNames.BLOCKS.value
_RECORDS = CollectionNames.RECORDS.value
_CODE_FILES = CollectionNames.CODE_FILES.value
_RECORD_GROUPS = CollectionNames.RECORD_GROUPS.value
_TEXT_RECORD_TYPES = ("FILE", "CODE_FILE")


# Languages the parser extracts cross-file facts for (calls and imports). Every
# other language has no import edges (name-only calls, symbols only, or containment
# only), so an empty walk there says nothing about the code -- and without saying
# so, it reads as "no callers".
EDGE_LANGUAGES = frozenset(
    name for name, cfg in LANGUAGES.items() if cfg.call_types and cfg.import_handler_name
)
# Calls only, matched by name -- same file first, then a repo-unique name --
# and always INFERRED; no import edges, and heritage only with a heritage handler (P-3).
NAME_ONLY_LANGUAGES = frozenset(
    name for name, cfg in LANGUAGES.items() if cfg.call_types and not cfg.import_handler_name
)
# Named symbols, outline and read_code by symbol, and no facts (T3): a config with no call types. A new language
# config lands here, so the coverage note names it with no hand list.
SYMBOLS_ONLY_LANGUAGES = frozenset(name for name, cfg in LANGUAGES.items() if not cfg.call_types)
# Calls and imports resolve and types have methods, but no INHERITS/IMPLEMENTS/OVERRIDES:
# Go satisfies interfaces implicitly, so nothing in the source names the link. (C has no
# methods, so it has nothing to miss.)
NO_HERITAGE_LANGUAGES = frozenset(
    name for name in EDGE_LANGUAGES
    if LANGUAGES[name].method_types and not LANGUAGES[name].heritage_handler_name
)


# What heritage (and receiver typing) a name-matched language with a heritage handler has, shown in the coverage note.
_HERITAGE_NOTES = {
    "kotlin": "kotlin has INHERITS edges to a superclass (`: Base()`) and between interfaces, and IMPLEMENTS edges to "
              "interfaces, matched by name (confidence INFERRED). A call on a parameter, property or local whose type "
              "is written (`b: Box`, `val b = Box()`) reaches that type's method, and a call on a class or object of "
              "the same package (read from the folder) reaches it without an import; explicit imports are read only "
              "to prefer an imported type over the same package's (star imports and aliases are not followed), and "
              "a match in another module is INFERRED. Generics, smart casts and "
              "extension functions are not typed.",
    "ruby": "ruby has INHERITS edges from a class's superclass and IMPLEMENTS edges from `include`/`extend`: a bare "
            "name is matched by name (confidence INFERRED), a qualified one only to a class or module in that "
            "namespace in the repo; a bare call reaches the class's own, inherited or mixed-in methods only. A call on a "
            "constant (`User.active`) reaches the class-level methods of the class or module it names (looked up "
            "from the enclosing namespaces outward), and a call on a local or `@ivar` assigned `X.new` reaches X's "
            "instance methods (confidence INFERRED).",
}


# Name-matched languages whose notes above say how a receiver's type is read.
_TYPED_RECEIVERS = frozenset({"kotlin", "ruby"})


def coverage_for(blocks: "Iterable[dict[str, Any]]") -> dict[str, Any] | None:
    """The coverage gap for these blocks' languages, or None when there is none."""
    seen = {(b.get("language") or "").lower() for b in blocks} - {""}
    languages = seen - EDGE_LANGUAGES
    no_heritage = sorted(seen & NO_HERITAGE_LANGUAGES)
    if not languages and not no_heritage:
        return None
    name_only = sorted(languages & NAME_ONLY_LANGUAGES)
    symbols_only = sorted(languages & SYMBOLS_ONLY_LANGUAGES)
    missing = sorted(languages - NAME_ONLY_LANGUAGES - SYMBOLS_ONLY_LANGUAGES)
    parts = []
    if no_heritage:
        parts.append(
            f"For {', '.join(n.capitalize() for n in no_heritage)}, calls and imports resolve, but "
            "there are no INHERITS, IMPLEMENTS or OVERRIDES edges: nothing links a type to the "
            "interface it satisfies, so impact does not step from an implementation to callers "
            "that hold the interface, and entry_points may list a method called only through an "
            "interface as uncalled."
        )
    if name_only:
        with_heritage = [n for n in name_only if LANGUAGES[n].heritage_handler_name]
        without = [n for n in name_only if n not in with_heritage]

        def has(names: list[str]) -> str:
            return f"{', '.join(names)} {'has' if len(names) == 1 else 'have'}"

        parts.append(
            f"For {', '.join(name_only)}, CALLS edges are "
            + ("matched by name, or by a receiver's type where noted (confidence mostly INFERRED), and there "
               if any(n in _TYPED_RECEIVERS for n in name_only) else "matched by name only (confidence INFERRED) and there ")
            + ("are no IMPORTS or heritage edges." if not with_heritage else
               "are no IMPORTS edges. " + " ".join(_HERITAGE_NOTES[n] for n in with_heritage)
               + (f" {has(without)} no heritage edges." if without else ""))
        )
    if symbols_only:
        parts.append(f"For {', '.join(symbols_only)}: symbols and outline only; no call, import or inheritance edges.")
    if missing:
        parts.append(
            f"No CALLS, IMPORTS or heritage edges are extracted for {', '.join(missing)}; "
            "only containment is indexed."
        )
    parts.append("A missing caller or path here is not evidence -- confirm with search "
                 "and read_code.")
    return {
        "cross_file_edges": not languages,
        "languages": sorted(languages),
        **({"name_matched_calls": name_only} if name_only else {}),
        **({"no_heritage_edges": no_heritage} if no_heritage else {}),
        "note": " ".join(parts),
    }


class AmbiguousRepoError(Exception):
    """A path names files in several repos of one connector, and no `repo` picked one.

    One GitHub or GitLab connector syncs many repos, and paths are
    repo-relative, so `backend/app/main.py` can be two unrelated files. Merging
    them, or answering from whichever came first, is a wrong answer that looks
    right; naming the repos lets the caller choose.
    """

    def __init__(self, file_path: str, repos: list[str]) -> None:
        self.repos = repos
        super().__init__(
            f"{file_path!r} exists in {len(repos)} repositories in this connector: "
            f"{', '.join(repos)}. Call again with `repo` set to one of them."
        )


class SymbolRef(dict):
    """A symbol as the model addresses it, plus what it needs to read one."""

    @staticmethod
    def from_block(block: dict[str, Any]) -> "SymbolRef":
        ref = SymbolRef(
            file_path=block.get("filePath"),
            qualified_name=block.get("qualifiedName"),
            kind=block.get("kind"),
        )
        if block.get("repo"):
            ref["repo"] = block["repo"]
        if block.get("startLine") is not None:
            ref["start_line"] = block.get("startLine")
        if block.get("endLine") is not None:
            ref["end_line"] = block.get("endLine")
        if block.get("generated"):
            ref["generated"] = True
            if block.get("generatedFrom"):
                ref["generated_from"] = block["generatedFrom"]
                if block.get("generatedFromInferred"):
                    ref["generated_from_inferred"] = True
        return ref


async def resolve_symbol(
    graph_provider: IGraphDBProvider,
    org_id: str,
    file_path: str,
    qualified_name: str,
    connector_id: str,
    *,
    repo: str | None = None,
    access: "RecordAccess | None" = None,
) -> dict[str, Any] | None:
    """Find the block node for ``(file_path, qualified_name)`` in one repo connector.

    Paths are repo-relative, so `(file_path, qualified_name)` is only unique within a
    connector -- two indexed repos can each hold `src/main.py#function:main`.

    Identity is case-sensitive because `Foo` and `foo` are different symbols in
    every language this indexes, but the lookup is not: a model retyping an
    address rather than copying it should not silently get "no such symbol".
    The exact match wins whenever there is one, so a file holding both spellings
    still resolves each correctly.

    A storage failure raises: returning None would tell the caller the symbol
    does not exist.
    """
    record_ids, file_path = await _records_for_path(
        graph_provider, org_id, file_path,
        choose=None if access is None else lambda ids: _choose_records(
            graph_provider, org_id, ids, connector_id,
            file_path=file_path, repo=repo, access=access, ambiguous_ok=True,
        ),
        connector_id=connector_id, repo=repo,
    )
    if not record_ids:
        return None
    found: list[dict[str, Any]] = []
    for record_id in record_ids:
        rows = await graph_provider.get_nodes_by_filters(
            collection=_BLOCKS,
            filters={
                "orgId": org_id,
                "recordId": record_id,
                "qualifiedName": qualified_name,
                "connectorId": connector_id,
            },
            raise_on_error=True,
        )
        found.extend(rows[:1])
    if not found:
        found = [hit for hit in [await _resolve_case_insensitive(
            graph_provider, org_id, record_ids, file_path, qualified_name, connector_id
        )] if hit]
    if not found:
        return None
    # Two repos can each hold the path; only the ones holding the symbol count.
    await _raise_if_several_repos(graph_provider, org_id, file_path, found)
    block = _with_file_path(found[0], file_path)
    await _attach_repos(graph_provider, org_id, [block])
    return block


# The orgs whose code files carry their scope (the backfill's marker): once set it stays, so it is read once a process.
_SCOPED_ORGS: set[str] = set()


async def _path_scope_ready(graph_provider: IGraphDBProvider, org_id: str) -> bool:
    from app.migrations.code_path_scope_migration import scope_ready
    if org_id not in _SCOPED_ORGS and await scope_ready(graph_provider, org_id):
        _SCOPED_ORGS.add(org_id)
    return org_id in _SCOPED_ORGS


async def _repo_groups(graph_provider: IGraphDBProvider, org_id: str, repo: str, connector_id: str) -> list[str]:
    """Every record group ``_repo_matches`` can accept for ``repo``, and maybe more: the group ``repo`` names by id, the groups whose ``repoKey`` is the
    wanted name's (a name matches only if the keys do), and their child groups (named after their parent). A top group is kept only if its name is one ``_repo_matches`` accepts; the caller still applies it."""
    # A group id stands for its repo (``_repo_matches``): the repo's key is the key of the name that group has, not of the id.
    named = (await repo_names(graph_provider, org_id, {repo})).get(repo)
    key = repo_key((named or repo).casefold().strip("/"))
    found = {repo}
    tops = await graph_provider.get_nodes_by_filters(
        collection=_RECORD_GROUPS, filters={"orgId": org_id, "repoKey": key},
        return_fields=["_key", "connectorId", "externalGroupId", "groupName"], raise_on_error=True,
    ) or []
    wanted = repo.casefold().strip("/")
    for top in map(_unwrap, tops):
        name = (top.get("groupName") or "").casefold()
        if named and name != named.casefold() and (top.get("_key") or top.get("id")) != repo:
            continue          # a group id names one repo: another repo that ends in the same segment is not a candidate, and its children are not read
        if not named and name != wanted and not name.endswith("/" + wanted):
            continue          # `acme/shop` is not `other/shop`: a repo the name does not match must not use up a caller's scan budget
        if top.get("connectorId") not in (None, "", connector_id):       # another connector's repo holds none of this connector's files
            continue
        found.add(top.get("_key") or top.get("id"))
        if top.get("connectorId") and top.get("externalGroupId"):
            for child in await graph_provider.get_nodes_by_filters(
                collection=_RECORD_GROUPS,
                filters={"orgId": org_id, "connectorId": top["connectorId"], "parentExternalGroupId": top["externalGroupId"]},
                return_fields=["_key"], raise_on_error=True,
            ) or []:
                found.add(_unwrap(child).get("_key") or _unwrap(child).get("id"))
    return sorted(g for g in found if g)


async def _code_files_at(
    graph_provider: IGraphDBProvider, org_id: str, path: str, connector_id: str | None, groups: list[str] | None,
) -> list[dict[str, Any]]:
    """The code files at ``path``: of the organisation, or, once the scope is filled, of the connector (and the record groups), by their index."""
    fields = ["_key", "commitSha"]
    if connector_id is None:
        return await graph_provider.get_nodes_by_filters(
            collection=_CODE_FILES, filters={"orgId": org_id, "filePath": path}, return_fields=fields, raise_on_error=True,
        ) or []
    scope = {"orgId": org_id, "filePath": path, "connectorId": connector_id}
    if groups is None:
        rows = await graph_provider.get_nodes_by_filters(collection=_CODE_FILES, filters=scope, return_fields=fields, raise_on_error=True) or []
    else:
        rows = []
        for group in groups:
            rows += await graph_provider.get_nodes_by_filters(
                collection=_CODE_FILES, filters={**scope, "recordGroupId": group}, return_fields=fields, raise_on_error=True,
            ) or []
    # A code file written without its scope (by a build that predates it, after the backfill settled) is found by its path and org, and the caller's
    # ``choose`` keeps it only if its record is in the connector and repo. The (orgId, filePath) index serves this; few rows lack the scope.
    unscoped = await graph_provider.get_nodes_by_filters(
        collection=_CODE_FILES, filters={"orgId": org_id, "filePath": path, "connectorId": None}, return_fields=fields, raise_on_error=True,
    ) or []
    seen = {row.get("_key") or row.get("id") for row in rows}
    return rows + [row for row in unscoped if (row.get("_key") or row.get("id")) not in seen]


async def _records_for_path(
    graph_provider: IGraphDBProvider, org_id: str, file_path: str,
    choose: "Callable[[list[str]], Awaitable[list[str]]] | None" = None,
    *, connector_id: str | None = None, repo: str | None = None,
) -> tuple[list[str], str]:
    """Record ids for a repo-relative path, and the indexed path they were found under.

    The path is a property of the file, not of its symbols, so it is stored once
    on ``codeFiles`` (keyed by record id) rather than on every block. Normally one
    id; more than one means two connectors indexed the same path, and the caller
    narrows by connector.

    A path copied from the caller's checkout can carry a prefix the index does
    not -- an absolute path, or a repo indexed from a subdirectory -- so on a
    miss the longest indexed suffix of at least two parts answers instead.
    ``choose`` narrows each candidate's records (to the caller's connector, repo
    and access), so a suffix only another connector holds does not stop the search.
    The path comes back so a result names the file it read, not the one asked for.
    """
    parts = [p for p in file_path.split("/") if p and p != "."]
    candidates = [file_path] + ["/".join(parts[i:]) for i in range(len(parts) - 1)]
    # ``choose`` keeps only the connector's records (and the repo's): read only those code files, once every one carries its scope.
    scoped = choose is not None and connector_id is not None and await _path_scope_ready(graph_provider, org_id)
    groups = await _repo_groups(graph_provider, org_id, repo, connector_id) if scoped and repo else None
    for candidate in dict.fromkeys(candidates):
        rows = await _code_files_at(graph_provider, org_id, candidate, connector_id if scoped else None, groups)
        keys = [key for row in rows or [] if (key := row.get("_key") or row.get("id"))]
        if keys and choose is not None:
            keys = await choose(keys)
        if keys:
            for row in rows or []:
                if (key := row.get("_key") or row.get("id")) in keys:
                    saw_commit(candidate, key, row.get("commitSha"))
            return keys, candidate
    return [], file_path


async def _text_records_for_path(
    graph_provider: IGraphDBProvider, org_id: str, file_path: str,
    choose: "Callable[[list[str]], Awaitable[list[str]]]", *, connector_id: str, exact_only: bool = False,
) -> tuple[list[str], str]:
    """Record ids for a repo-relative path of a file the code graph has no node for, and the path they were found under.

    A repository connector names each file record by its root-relative path (the record's external id), so a
    file indexed as text is found by that path with the connector's own index, whatever its store. The
    same suffix rule as ``_records_for_path`` applies, and ``choose`` narrows to the readable records of
    the caller's connector and repo.
    """
    parts = [p for p in file_path.split("/") if p and p != "."]
    candidates = [file_path] + ["/".join(parts[i:]) for i in range(len(parts) - 1)]
    for candidate in dict.fromkeys(candidates[:1] if exact_only else candidates):
        record = await graph_provider.get_record_by_external_id(
            connector_id, unicodedata.normalize("NFC", candidate), raise_on_error=True,
        )
        if record is None or getattr(record, "org_id", org_id) != org_id or not getattr(record, "id", None):
            continue
        if str(getattr(getattr(record, "record_type", None), "value", None)) not in _TEXT_RECORD_TYPES:
            continue
        if keys := await choose([record.id]):
            return keys, candidate
    return [], file_path


async def _choose_records(
    graph_provider: IGraphDBProvider,
    org_id: str,
    record_ids: list[str],
    connector_id: str,
    *,
    file_path: str,
    repo: str | None,
    access: "RecordAccess",
    ambiguous_ok: bool = False,
) -> list[str]:
    """The records for one path that are in this connector, readable, and in one repo.

    A repo the caller cannot read is never named: listing it in an ambiguity
    error would say the path exists there. With ``ambiguous_ok`` the records of
    every remaining repo come back, for a caller that narrows further (by
    symbol) before deciding.
    """
    if not record_ids:
        return []
    rows = await graph_provider.get_nodes_by_field_in(
        collection=_RECORDS, field_name="_key", field_values=record_ids,
        return_fields=["_key", "orgId", "connectorId", "recordGroupId"], raise_on_error=True,
    )
    rows = [row for row in (_unwrap(r) for r in rows or [])
            if row.get("orgId") == org_id and row.get("connectorId") == connector_id]
    readable = await access.readable(row.get("_key") or row.get("id") for row in rows)
    rows = [row for row in rows if (row.get("_key") or row.get("id")) in readable]
    if repo:
        names = await repo_names(graph_provider, org_id, {repo, *(row.get("recordGroupId") for row in rows)})
        rows = [row for row in rows
                if _repo_matches(repo, row.get("recordGroupId"), names)]
    keys = [row.get("_key") or row.get("id") for row in rows]
    if not ambiguous_ok:
        await _raise_if_several_repos(graph_provider, org_id, file_path, rows)
    return keys


async def _raise_if_several_repos(
    graph_provider: IGraphDBProvider, org_id: str, file_path: str, rows: list[dict[str, Any]],
) -> None:
    groups = {row.get("recordGroupId") for row in rows}
    if len(groups) < 2:
        return
    names = await repo_names(graph_provider, org_id, groups)
    raise AmbiguousRepoError(file_path, sorted(names.get(g) or str(g) for g in groups))


def _repo_matches(repo: str, group_id: str | None, names: dict[str, str]) -> bool:
    """`repo` as the caller wrote it: the group id, `owner/name`, or just `name`."""
    if not group_id:
        return False
    if repo == group_id:
        return True
    name = (names.get(group_id) or "").casefold()
    if repo in names:
        # A group id stands for exactly its repo's name: a connector can file the repo's non-code files in a sibling group of that name.
        return bool(name) and name == names[repo].casefold()
    wanted = repo.casefold().strip("/")
    return bool(name) and (name == wanted or name.endswith("/" + wanted))


async def repo_names(
    graph_provider: IGraphDBProvider, org_id: str, group_ids: "Iterable[str | None]",
) -> dict[str, str]:
    """Repo name per record group, e.g. ``acme/shop``.

    A code-host connector files code under a child group named "Code
    repository" whose parent is the repo (`owner/name`); that parent's name is
    the one a person recognises. A group with no parent (an uploaded folder)
    names itself.
    """
    ids = sorted({g for g in group_ids if g})
    if not ids:
        return {}
    groups = await nodes_in_org(graph_provider, org_id, _RECORD_GROUPS, ids,
                                ["_key", "connectorId", "groupName", "parentExternalGroupId"])
    parent_ids = sorted({g["parentExternalGroupId"] for g in groups if g.get("parentExternalGroupId")})
    parents: dict[tuple[str | None, str], str] = {}
    if parent_ids:
        for row in await graph_provider.get_nodes_by_field_in(
            collection=_RECORD_GROUPS, field_name="externalGroupId", field_values=parent_ids,
            return_fields=["orgId", "connectorId", "externalGroupId", "groupName"],
            raise_on_error=True,
        ) or []:
            parent = _unwrap(row)
            if parent.get("orgId") == org_id and parent.get("groupName"):
                parents[(parent.get("connectorId"), parent["externalGroupId"])] = parent["groupName"]
    out: dict[str, str] = {}
    for g in groups:
        key = g.get("_key") or g.get("id")
        parent = parents.get((g.get("connectorId"), g.get("parentExternalGroupId") or ""))
        name = parent or g.get("groupName")
        if key and name:
            out[key] = name
    return out


async def record_repo_names(
    graph_provider: IGraphDBProvider, org_id: str, record_ids: "Iterable[str]",
) -> dict[str, str]:
    """The repo of each record, named as result rows name it (``repo_names``, else the group id)."""
    ids = sorted(set(record_ids))
    if not ids:
        return {}
    rows = await nodes_in_org(graph_provider, org_id, _RECORDS, ids, ["_key", "recordGroupId"])
    groups = {key: g for row in rows
              if (key := row.get("_key") or row.get("id")) and (g := row.get("recordGroupId"))}
    names = await repo_names(graph_provider, org_id, groups.values())
    return {key: names.get(g) or g for key, g in groups.items()}


async def name_repos_of_shared_paths(
    graph_provider: IGraphDBProvider, org_id: str, rows: "Iterable[tuple[str, dict[str, Any]]]", path_field: str,
) -> None:
    """Set ``repo`` on the ``(record id, row)`` rows whose path a row of another record also shows: two of a
    connector's repos can hold one path, and only the repo tells those rows (and their commits) apart.

    Best effort: the rows are the answer, so a failed lookup leaves them unnamed (their commit then reads
    unknown) rather than failing the call.
    """
    rows = list(rows)
    records_at = Counter(path for path, _ in {(row[path_field], rid) for rid, row in rows})
    shared = [(rid, row) for rid, row in rows if records_at[row[path_field]] > 1]
    if not shared:
        return
    try:
        names = await record_repo_names(graph_provider, org_id, {rid for rid, _ in shared})
    except Exception:
        logger.warning("Repo names for %d rows sharing a path unavailable", len(shared), exc_info=True)
        return
    for rid, row in shared:
        if rid in names:
            row["repo"] = names[rid]


async def synced_commits(
    graph_provider: IGraphDBProvider, org_id: str, group_ids: "Iterable[str]",
) -> dict[str, str]:
    """``lastSyncedCommit`` of each record group that has one (written by the git connectors)."""
    ids = sorted(set(group_ids))
    if not ids:
        return {}
    rows = await nodes_in_org(graph_provider, org_id, _RECORD_GROUPS, ids, ["_key", LAST_SYNCED_COMMIT])
    return {key: commit for row in rows
            if (key := row.get("_key") or row.get("id")) and (commit := row.get(LAST_SYNCED_COMMIT))}


async def nodes_in_org(
    graph_provider: IGraphDBProvider, org_id: str, collection: str, keys: "Iterable[str]", fields: list[str],
) -> list[dict[str, Any]]:
    """The *collection* nodes with these keys that belong to *org_id*, with *fields*.

    A lookup by key is not org-scoped, so its rows are re-filtered against the org the caller already
    validated: the one place the code-graph tools read a stored row's ``orgId`` for that.
    """
    if not org_id:  # `None == None` would keep every row stored without an org
        raise ValueError("nodes_in_org needs the caller's org")
    wanted = sorted({k for k in keys if k})
    if not wanted:
        return []
    rows = await graph_provider.get_nodes_by_field_in(
        collection=collection, field_name="_key", field_values=wanted,
        return_fields=[*fields, "orgId"], raise_on_error=True,
    ) or []
    return [row for row in map(_unwrap, rows) if row.get("orgId") == org_id]


async def _attach_repos(
    graph_provider: IGraphDBProvider, org_id: str, blocks: "Iterable[dict[str, Any]]",
) -> None:
    blocks = list(blocks)
    names = await repo_names(graph_provider, org_id, (b.get("recordGroupId") for b in blocks))
    for block in blocks:
        group = block.get("recordGroupId")
        if group:
            block["repo"] = names.get(group) or group


def _with_file_path(block: dict[str, Any], file_path: str | None) -> dict[str, Any]:
    """Attach the owning record's path so callers can address the block."""
    block["filePath"] = file_path
    return block


async def _resolve_case_insensitive(
    graph_provider: IGraphDBProvider,
    org_id: str,
    record_ids: list[str],
    file_path: str,
    qualified_name: str,
    connector_id: str,
) -> dict[str, Any] | None:
    """Fall back to a casefolded match among that file's blocks.

    Scoped to the one file, so this reads a handful of rows rather than scanning.
    The kind prefix is optional (`Response.close` names `method:Response.close`),
    and so is a leading `path::` the caller may have copied: an agent naming a
    symbol in a file it knows got an empty result, read as "nothing calls this".
    Ambiguous when the file holds several matching spellings -- there is no right
    answer then, so it resolves nothing rather than guess.
    """
    wanted = qualified_name.rpartition("::")[2].casefold()
    rows: list[dict[str, Any]] = []
    for record_id in record_ids:
        rows.extend(await graph_provider.get_nodes_by_filters(
            collection=_BLOCKS,
            filters={"orgId": org_id, "recordId": record_id, "connectorId": connector_id},
            raise_on_error=True,
        ) or [])

    def names(row: dict[str, Any]) -> set[str]:
        stored = (row.get("qualifiedName") or "").casefold()
        return {stored, stored.partition(":")[2]} if ":" in stored else {stored}

    matches = [r for r in rows if wanted in names(r)]
    if len(matches) == 1:
        return _with_file_path(matches[0], file_path)
    if matches:
        logger.debug("Ambiguous case-insensitive match for %s#%s", file_path, qualified_name)
    return None


async def _user_can_read(
    graph_provider: IGraphDBProvider, user_id: str, org_id: str, record_id: str | None
) -> bool:
    """Gate every result on the caller's access to the owning record.

    A denial is reported by the caller as an empty result rather than an error:
    telling an agent that a record it cannot read exists is itself a leak. A check
    the graph could not answer raises, for the caller to log and answer "try again".

    ``_RecordResolver.resolve`` (app/utils/fetch_full_record.py) runs the same
    check, but as a method over that resolver's held state, fused with the
    document fetch -- there is no free function there to delegate to.
    """
    if not record_id:
        return False
    if not user_id:
        return False
    access = await graph_provider.check_record_access_with_details(
        user_id=user_id, org_id=org_id, record_id=record_id
    )
    if access:
        # A result row is shown only after this check admits its record.
        note_shown(records=[record_id])
    return bool(access)


async def _readable_only(
    access: RecordAccess, blocks: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Drop blocks whose owning record the caller cannot read, keeping order."""
    allowed = await access.readable(b.get("recordId") for b in blocks)
    return [b for b in blocks if b.get("recordId") in allowed]


# Raw rows a capped read may scan per row it may return, as `_HOP_SCAN_LIMIT` is for walks.
_PAGE_BUDGET = 4


async def _readable_pages(
    read: Callable[[str | None, int], Awaitable[list[dict[str, Any]] | None]], access: RecordAccess, cap: int,
    accept: Callable[[dict[str, Any]], bool] | None = None,
) -> tuple[list[dict[str, Any]], bool, bool]:
    """Up to ``cap`` rows the caller can read (and ``accept`` keeps), in the store's key order:
    ``(rows, over, incomplete)``.

    ``read(after_key, n)`` returns the next ``n`` rows after ``after_key`` (``None``: from the start). Rows
    filtered out fill neither ``cap`` nor ``over``, so a cap, a count or a hint built on these rows says
    nothing about rows the caller cannot read. At most two reads: ``cap + 1`` rows (one read when the
    caller can read them all), then the rest of the budget, so the second read is short (the store ran
    out) or spends the budget (``incomplete``).
    """
    budget = _PAGE_BUDGET * cap
    kept: list[dict[str, Any]] = []
    scanned, after, n = 0, None, min(cap + 1, budget)
    while True:
        page = list(await read(after, n) or [])
        scanned += len(page)
        kept += await _readable_only(access, [r for r in page if accept is None or accept(r)])
        if len(kept) > cap:
            return kept[:cap], True, False
        if len(page) < n:
            return kept, False, False
        if scanned >= budget:
            # shortcut: stops after `budget` raw rows (said without a count); filter readability in the store query if this bites.
            return kept, False, True
        after, n = _key_of(page[-1]), budget - scanned


async def _readable_blocks(
    graph_provider: IGraphDBProvider,
    org_id: str,
    access: RecordAccess,
    keys: list[str],
    connector_id: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Load block nodes by key, dropping any whose record the user cannot read.

    ``connector_id`` re-applies the repo scope on nodes reached by traversal.

    A failed load raises rather than returning ``{}``: empty here reads as
    "no neighbours" to every caller.
    """
    if not keys:
        return {}
    rows = await graph_provider.get_nodes_by_field_in(
        collection=_BLOCKS, field_name="_key", field_values=keys, raise_on_error=True
    )

    candidates: list[dict[str, Any]] = []
    for row in rows or []:
        if row.get("orgId") != org_id:
            continue
        if connector_id is not None and row.get("connectorId") != connector_id:
            continue
        candidates.append(row)

    kept = await _readable_only(access, candidates)
    out = {(row.get("_key") or row.get("id")): row for row in kept}
    await attach_file_paths(graph_provider, org_id, out.values())
    return out


async def _readable_block_rows(
    graph_provider: IGraphDBProvider, org_id: str, access: RecordAccess, keys: "Iterable[str]",
    connector_id: str | None = None, *, extra_fields: "Iterable[str]" = (),
) -> dict[str, dict[str, Any]]:
    """Block key -> its light row, for the blocks among ``keys`` in this org (and ``connector_id``) the caller may read.

    The one check a traversal applies at every hop (S-7): what is reached
    through a file the caller cannot read, and what is counted, must not
    depend on that file. Loads only key, record, org and connector, plus ``extra_fields``.
    """
    rows = await nodes_in_org(graph_provider, org_id, _BLOCKS, keys, ["_key", "recordId", "connectorId", *extra_fields])
    rows = [r for r in rows if connector_id is None or r.get("connectorId") == connector_id]
    if not rows:
        return {}
    readable = await access.readable(r.get("recordId") for r in rows)
    return {key: r for r in rows
            if r.get("recordId") in readable and (key := r.get("_key") or r.get("id"))}


async def _readable_block_records(
    graph_provider: IGraphDBProvider, org_id: str, access: RecordAccess, keys: "Iterable[str]",
    connector_id: str | None = None,
) -> dict[str, str]:
    """Block key -> record id, for the blocks among ``keys`` the caller may read (see ``_readable_block_rows``)."""
    rows = await _readable_block_rows(graph_provider, org_id, access, keys, connector_id)
    return {key: r["recordId"] for key, r in rows.items()}


async def _readable_kinds(
    graph_provider: IGraphDBProvider, org_id: str, access: RecordAccess, keys: "Iterable[str]",
) -> dict[str, str | None]:
    """Block key -> kind, for the blocks among ``keys`` the caller may read (see ``_readable_block_rows``)."""
    rows = await _readable_block_rows(graph_provider, org_id, access, keys, extra_fields=["kind"])
    return {key: r.get("kind") for key, r in rows.items()}


async def _readable_keys(
    graph_provider: IGraphDBProvider, org_id: str, access: RecordAccess, keys: "Iterable[str]",
) -> set[str]:
    """The keys among ``keys`` of blocks in this org whose file the caller may read."""
    return set(await _readable_block_records(graph_provider, org_id, access, keys))


async def attach_file_paths(
    graph_provider: IGraphDBProvider, org_id: str, blocks: "Iterable[dict[str, Any]]"
) -> None:
    """Fill in each block's ``filePath`` from its owning record.

    The path is stored once per file on ``codeFiles``, so it is joined here
    rather than copied onto every block. Every tool reaches its blocks through
    this or ``resolve_symbol``, which is what lets the rest of the code-graph
    code keep reading ``block["filePath"]`` unchanged.
    """
    blocks = list(blocks)
    record_ids = sorted({b.get("recordId") for b in blocks if b.get("recordId")})
    if not record_ids:
        return
    # Raises on failure: a block without its path cannot be addressed or read.
    file_info = await graph_provider.get_file_paths_for_records(
        org_id=org_id, record_ids=record_ids, raise_on_error=True
    )
    for block in blocks:
        info = file_info.get(block.get("recordId"))
        block["filePath"] = info.file_path if info else None
    for record_id, info in file_info.items():
        saw_commit(info.file_path, record_id, info.commit_sha)
    await _attach_repos(graph_provider, org_id, blocks)


def _key_of(block: dict) -> str:
    return block.get("_key") or block.get("id") or ""


class _WalkFailed(RuntimeError):
    """The store's neighbour query failed (as opposed to the access check)."""


async def _readable_neighbour_rows(
    graph_provider: IGraphDBProvider, org_id: str, access: RecordAccess | None, keys: list[str],
    relations: list[str], direction: str, *, page: int, budget: int, want: int | None = None,
    connector_id: str | None = None, include_tests: bool = True,
    accept: "Callable[[dict[str, Any]], bool] | None" = None, node_collection: str = _BLOCKS,
) -> tuple[list[dict[str, Any]], bool, bool]:
    """Edge rows from ``keys`` (nodes of ``node_collection``) whose far end the caller can read:
    ``(rows, over, incomplete)``.

    Pages the store in a fixed order and filters each page before counting, so
    rows the caller cannot read, rows ``accept`` refuses, blocks outside
    ``connector_id`` and (unless ``include_tests``) test-file blocks neither
    fill ``want`` nor move ``over``. Test rows are still returned, uncounted, so
    the caller can say how many it hid. ``over`` is true when more than ``want``
    counted rows exist (the first ``want`` are returned). ``incomplete`` is true
    when ``budget`` raw rows were scanned before the store ran out or ``want``
    was passed. ``access=None`` skips the readability check.
    """
    counted: list[dict[str, Any]] = []
    tests: list[tuple[int, dict[str, Any]]] = []
    counted_at: list[int] = []     # stream position of each counted row, in the store's own order
    scanned, after = 0, ""
    page = min(page, budget)
    while True:
        try:
            raw = list(await graph_provider.get_neighbors_for_nodes_by_relationship_types(
                node_keys=keys, node_collection=node_collection, relationship_types=relations,
                direction=direction, limit=page, after=after, raise_on_error=True,
            ) or [])
        except Exception as exc:
            raise _WalkFailed("Failed to walk the code graph") from exc
        first = scanned
        scanned += len(raw)
        raw_kept = [(first + i, r) for i, r in enumerate(raw)
                    if r.get("collection") in (_BLOCKS, _RECORDS) and (accept is None or accept(r))]
        block_keys = [r.get("key") for _, r in raw_kept if r.get("collection") == _BLOCKS]
        if access is None:
            ok_blocks, ok_records = dict.fromkeys(k for k in block_keys if k), None
        else:
            ok_blocks = await _readable_block_records(graph_provider, org_id, access, block_keys, connector_id)
            ok_records = await access.readable(r.get("key") for _, r in raw_kept if r.get("collection") == _RECORDS)
        roles = {} if include_tests else await get_record_roles(graph_provider, org_id, set(ok_blocks.values()))
        for pos, r in raw_kept:
            if r.get("collection") == _BLOCKS:
                if r.get("key") not in ok_blocks:
                    continue
                if roles.get(ok_blocks[r["key"]]) == TEST_ROLE:
                    tests.append((pos, r))
                    continue
            elif ok_records is not None and r.get("key") not in ok_records:
                continue
            counted.append(r)
            counted_at.append(pos)
        if want is not None and len(counted) > want:
            # Test rows past the last kept row would depend on where hidden rows put the page breaks.
            # Compared by stream position, not by cursor text: the store's collation is not ours.
            cut = counted_at[want - 1] if want > 0 else -1
            return counted[:want] + [t for pos, t in tests if pos < cut], True, False
        if len(raw) < page:
            return counted + [t for _, t in tests], False, False
        if scanned >= budget:
            # shortcut: the scan stops after `budget` raw rows; filter readability in the store query if hubs routinely exceed it.
            return counted + [t for _, t in tests], False, True
        # A provider that ignores `after` would repeat a page for ever (equality only: the store's collation is not ours).
        if not (nxt := raw[-1].get("cursor")) or nxt == after:
            raise _WalkFailed("Neighbour query did not advance its cursor")
        after = nxt
        # Rows the caller cannot read don't fill the page, so each further read is larger: a hub of hidden
        # rows costs a few reads, not one per page. Where the pages break changes nothing returned, and no
        # read passes the budget, so `incomplete` means the same raw count at any page size.
        page = min(max(page, min(2 * page, _MAX_NEIGHBOUR_PAGE)), budget - scanned)


async def _degrees(
    graph_provider: IGraphDBProvider, blocks: list[dict], relations: list[str],
    org_id: str, access: RecordAccess,
) -> tuple[dict[str, int], bool]:
    """How many edges touch each block, in one batched call.

    Counted undirected, and only over ``relations`` -- degree answers "how
    central is this, for the relationship I asked about", so a CALLS-only query
    should not rank by import count.

    A symbol forty places call and one that calls forty are both hubs, and
    either is worth surfacing first.

    Returns ``(counts, capped)``. When the row cap bites the counts are
    truncated in scan order, which ranks the wrong symbol first -- so the
    caller reports it rather than presenting a skewed order as a ranking.
    """
    keys = [k for k in (_key_of(b) for b in blocks[:_DEGREE_CANDIDATES]) if k]
    if len(keys) < 2:
        return {}, False
    try:
        rows, _, incomplete = await _readable_neighbour_rows(
            graph_provider, org_id, access, keys, relations, "any",
            page=_DEGREE_PAGE, budget=_DEGREE_ROW_LIMIT,
        )
    except _WalkFailed as exc:
        log_failure(logger, "code_graph.degrees.failed", exc, include_error_text=False)
        return {}, False
    counts: Counter = Counter(r["anchorKey"] for r in rows if r.get("anchorKey"))
    # Capped only when the scan budget ran out: hidden edges below it change nothing.
    capped = incomplete or len(blocks) > _DEGREE_CANDIDATES
    return dict(counts), capped


async def path_for_record(
    graph_provider: IGraphDBProvider, org_id: str, record_id: str
) -> str | None:
    """The repo-relative path of a code record, for callers holding only its id.

    A knowledge search hands back a ``Record ID`` and a basename; every tool
    here addresses files by repo-relative path. Resolving here means the id is
    swapped for a path before any lookup, so connector scoping and the ACL
    check run on the path exactly as they do for a caller who typed one. A failed
    lookup raises, for the caller to log and answer "try again".
    """
    file_info = await graph_provider.get_file_paths_for_records(
        org_id=org_id, record_ids=[record_id], raise_on_error=True
    )
    info = (file_info or {}).get(record_id)
    return info.file_path if info else None


def _unwrap(row: dict) -> dict:
    """Providers return either the node itself or {'b': node}."""
    if isinstance(row, dict) and len(row) <= 2 and ("b" in row or "node" in row):
        inner = row.get("b") or row.get("node")
        if isinstance(inner, dict):
            return inner
    return row


async def get_record_roles(
    graph_provider: IGraphDBProvider, org_id: str, record_ids: set[str] | list[str]
) -> dict[str, str]:
    """``fileRole`` per record, read from ``codeFiles``; ``generated`` also for a file the indexer read symbols-only
    because its generator marked it (``records.reason``: the connector writes the role from the path on every walk).

    A failed lookup raises: ``{}`` would let every test file through
    ``include_tests=False``.
    """
    if not record_ids:
        return {}
    ids = sorted(record_ids)
    rows = await graph_provider.get_nodes_by_field_in(
        collection=_CODE_FILES,
        field_name="_key",
        field_values=ids,
        return_fields=["_key", "orgId", "fileRole"],
        raise_on_error=True,
    )
    def in_org(found: list[dict] | None) -> Iterator[tuple[str, dict]]:
        # `get_nodes_by_field_in` takes no filters, so the org scope every other
        # lookup here applies at the query is re-applied on the rows.
        for raw in found or []:
            row = _unwrap(raw)
            key = row.get("_key") or row.get("id")
            if key and row.get("orgId") == org_id:
                yield key, row

    out = {key: row["fileRole"] for key, row in in_org(rows) if row.get("fileRole")}
    # A test file keeps its role: the test filter (``include_tests``) reads it, and a generated test is still a test.
    rest = [k for k in ids if out.get(k) not in (GENERATED_ROLE, TEST_ROLE)]
    if rest:
        reasons = await graph_provider.get_nodes_by_field_in(
            collection=_RECORDS, field_name="_key", field_values=rest, return_fields=["_key", "orgId", "reason"],
            raise_on_error=True,
        )
        out.update((key, GENERATED_ROLE) for key, row in in_org(reasons) if row.get("reason") == GENERATED_SYMBOLS_ONLY)
    return out


# A saved agent's, project's or connected app's sources that name part of a connector (some of its repositories): the
# caller's user key and the scope of each. ``RecordAccess`` then admits only records every one of them holds.
_HELD_TO: ContextVar[tuple[str, tuple[SelectionScope, ...]] | None] = ContextVar("code_graph_held_to", default=None)


@contextlib.contextmanager
def held_to(bounds: tuple[str, tuple[SelectionScope, ...]] | None) -> Iterator[None]:
    """Hold every ``RecordAccess`` in this context to ``bounds`` (None: no bound below app level)."""
    token = _HELD_TO.set(bounds)
    try:
        yield
    finally:
        _HELD_TO.reset(token)


def held_now() -> bool:
    """Whether this context is held to sources below app level (``held_to``)."""
    return _HELD_TO.get() is not None


class RecordAccess:
    """Which records the caller may read, decided per record id and cached.

    Keyed by record id on purpose. The bulk map behind search
    (``get_accessible_virtual_record_ids``) keeps one record per content
    identity, so of two byte-identical files -- a vendored copy, a fork, the
    same helper in two services -- every copy but one vanished from the tools
    while results still said ``truncated: false``.

    A failed check raises: an empty answer would read as "nothing here".
    """

    def __init__(self, graph_provider: IGraphDBProvider, org_id: str, user_id: str) -> None:
        self._graph_provider = graph_provider
        self._org_id = org_id
        self._user_id = user_id
        self._verdicts: dict[str, bool] = {}

    async def readable(self, record_ids: "Iterable[str | None]") -> set[str]:
        wanted = {rid for rid in record_ids if rid}
        if not self._user_id:
            return set()
        unknown = sorted(rid for rid in wanted if rid not in self._verdicts)
        if unknown:
            allowed = await self._graph_provider.filter_accessible_record_ids(
                unknown, self._user_id, self._org_id,
            )
            held = _HELD_TO.get()
            if held is not None:
                # Sources that name some of a connector's repositories admit only records inside them.
                user_key, scopes = held
                inside = (await self._graph_provider.check_access(
                    user_key, self._org_id, node_ids=unknown, scopes=scopes,
                )).node_ids_in_scope
                allowed = [rid for rid in allowed or () if rid in inside]
            for rid in unknown:
                self._verdicts[rid] = rid in (allowed or ())
        admitted = {rid for rid in wanted if self._verdicts.get(rid)}
        # Rows are shown only for records this admits.
        note_shown(records=admitted)
        return admitted


async def _record_in_connector(
    graph_provider: IGraphDBProvider, org_id: str, record_ids: list[str], connector_id: str
) -> str | None:
    """Pick the record from *record_ids* that belongs to this connector."""
    if not record_ids:
        return None
    for record_id in record_ids:
        rows = await graph_provider.get_nodes_by_filters(
            collection=_BLOCKS,
            filters={"orgId": org_id, "recordId": record_id, "connectorId": connector_id},
            raise_on_error=True,
        )
        if rows:
            return record_id
    return None


# Statuses whose record's text is meant for the index but may not be in it: on its way, or failed (its blob can be
# stored without its chunks). Terminal ones that store no text to search (AUTO_INDEX_OFF on test and oversize
# files, FILE_TYPE_NOT_SUPPORTED, SKIPPED, PASSWORD_PROTECTED, EMPTY) hide nothing any search mode could find.
NOT_INDEXED = sorted(s.value for s in (ProgressStatus.NOT_STARTED, ProgressStatus.QUEUED, ProgressStatus.IN_PROGRESS,
                                        ProgressStatus.PAUSED, ProgressStatus.FAILED))


async def symbols_only_in_scope(
    graph_provider: IGraphDBProvider, org_id: str, connector_id: str, groups: set[str] | None,
) -> bool:
    """Whether a code record in scope is generated code indexed for navigation only: its text is in no unit, so a keyword
    miss proves nothing. One existence query; any doubt is a yes."""
    try:
        return await graph_provider.has_nodes_by_filters(
            collection=_RECORDS,
            filters={"orgId": org_id, "connectorId": connector_id, "recordType": RecordTypes.CODE_FILE.value,
                     "reason": GENERATED_SYMBOLS_ONLY},
            in_filters={"recordGroupId": sorted(groups)} if groups else {},
        )
    except Exception as exc:
        log_failure(logger, "code_graph.symbols_only_check.failed", exc, connector_id=connector_id, include_error_text=False)
        return True


async def indexing_behind(
    graph_provider: IGraphDBProvider, org_id: str, connector_id: str, groups: set[str] | None,
) -> bool:
    """Whether a code record in scope (the connector, or ``repo``'s groups) is not indexed yet: one indexed
    existence query. Its text is in no unit, so a miss proves nothing; any doubt is a yes."""
    try:
        return await graph_provider.has_nodes_by_filters(
            collection=_RECORDS,
            filters={"orgId": org_id, "connectorId": connector_id, "recordType": RecordTypes.CODE_FILE.value},
            in_filters={"indexingStatus": NOT_INDEXED, **({"recordGroupId": sorted(groups)} if groups else {})},
        )
    except Exception:
        logger.warning("the indexing status check failed", exc_info=True)
        return True
