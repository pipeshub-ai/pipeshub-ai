"""Which indexed repositories a caller can read, addressed by name.

The in-product tools take a ``connector_id`` because the agent copies one from
a search hit. A caller outside PipesHub (an MCP client) has no search hit and
no reason to know internal ids, so it names a repo the way a person does --
``acme/shop`` -- and this module turns that into the connector and record
group the tools need.

A repo is listed only when the caller can read at least one of its code files,
so a name is never confirmed to someone who could not read what it holds.
"""
from __future__ import annotations

import asyncio
import difflib
import logging
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from app.config.constants.arangodb import CollectionNames
from app.connectors.core.registry.connector_builder import ConnectorScope
from app.models.entities import RecordType
from app.modules.code_graph.connectors import (
    CODE_GROUP_SUFFIX,
    NORMALIZED_CODE_TYPES,
    normalize_connector_type,
)
from app.modules.code_graph.synced_commit import LAST_SYNCED_COMMIT

from .ops import RecordAccess, _unwrap, held_now, repo_names
from .repo_cache import CACHE

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

logger = logging.getLogger(__name__)

__all__ = [
    "AmbiguousRepoNameError",
    "CodeRepo",
    "RepoNotFoundError",
    "list_code_repos",
    "ambiguous_repo_message",
    "matching_code_repos",
    "repo_for_record",
    "repo_not_found_message",
    "resolve_code_repo",
    "suggest_code_repos",
]

# Code groups are permissioned as a whole (RECORD_GROUP_LEVEL, inherited), so
# a handful of files answers "can this caller read the repo".
_ACCESS_SAMPLE = 5
_ACCESS_CONCURRENCY = 8

# A not-found answer names at most this many close readable repos; a few more are access-checked
# so an unreadable near miss does not crowd out a readable one.
_SUGGESTIONS = 3
_SUGGESTION_POOL = 8
_SUGGESTION_CUTOFF = 0.75


@dataclass(frozen=True)
class CodeRepo:
    name: str
    connector_id: str
    connector_name: str
    group_id: str
    # The commit its connector last synced it to; None before the first sync that writes it.
    synced_commit: str | None = None

    @property
    def qualified(self) -> str:
        """``<connector name>:<repo>``, which tells apart one repo synced twice."""
        return f"{self.connector_name}:{self.name}"


class RepoNotFoundError(Exception):
    pass


class AmbiguousRepoNameError(Exception):
    def __init__(self, repo: str, repos: list[str]) -> None:
        self.repos = repos
        super().__init__(ambiguous_repo_message(repo, repos))


async def _code_connectors(graph_provider: "IGraphDBProvider", org_id: str, user_id: str) -> dict[str, str]:
    # An outage is not an absence: a list that could not be read raises, never reads as "no connectors".
    instances = await graph_provider.get_user_connector_instances(
        collection=CollectionNames.APPS.value,
        user_id=user_id,
        org_id=org_id,
        team_scope=ConnectorScope.TEAM.value,
        personal_scope=ConnectorScope.PERSONAL.value,
        raise_on_error=True,
    ) or []
    out: dict[str, str] = {}
    for inst in instances:
        key = inst.get("_key") or inst.get("id")
        if key and normalize_connector_type(inst.get("type")) in NORMALIZED_CODE_TYPES:
            out[key] = inst.get("name") or inst.get("type") or key
    return out


async def _readable(
    graph_provider: "IGraphDBProvider", org_id: str, user_id: str, repo: CodeRepo, access: RecordAccess,
    gate: asyncio.Semaphore, epochs: "dict[str, int] | None",
) -> bool:
    async def load() -> bool:
        async with gate:
            # Raises on a failed read: a repo is never dropped from the list because the graph did not answer.
            ids = await graph_provider.sample_record_ids_in_group(
                repo.group_id, repo.connector_id, org_id, RecordType.CODE_FILE.value, _ACCESS_SAMPLE,
            )
            return bool(await access.readable(ids))
    if held_now():
        return await load()  # an answer held to an agent's sources is not the user's: not cached for other callers
    return await CACHE.readable(org_id, user_id, repo.connector_id, repo.group_id, epochs, load)


async def _connector_groups(
    graph_provider: "IGraphDBProvider", org_id: str, connector_ids: list[str],
) -> dict[str, list[tuple[str, str, str | None]]]:
    """(group id, name, synced commit) of each connector's code groups, read in one batch; user-independent."""
    wanted = set(connector_ids)
    groups = [
        g for g in (
            _unwrap(row) for row in await graph_provider.get_nodes_by_field_in(
                collection=CollectionNames.RECORD_GROUPS.value, field_name="connectorId",
                field_values=sorted(wanted),
                return_fields=["_key", "orgId", "connectorId", "externalGroupId", LAST_SYNCED_COMMIT],
                raise_on_error=True,
            ) or []
        )
        if g.get("orgId") == org_id and g.get("_key") and g.get("connectorId") in wanted
        and str(g.get("externalGroupId") or "").endswith(CODE_GROUP_SUFFIX)
    ]
    names = await repo_names(graph_provider, org_id, (g["_key"] for g in groups)) if groups else {}
    out: dict[str, list[tuple[str, str, str | None]]] = {cid: [] for cid in connector_ids}
    for g in groups:
        out[g["connectorId"]].append((g["_key"], names.get(g["_key"]) or g["_key"], g.get(LAST_SYNCED_COMMIT) or None))
    return out


async def _candidates_and_epochs(
    graph_provider: "IGraphDBProvider", org_id: str, user_id: str,
) -> tuple[list[CodeRepo], "dict[str, int] | None"]:
    connectors = await _code_connectors(graph_provider, org_id, user_id)
    if not connectors:
        return [], None
    ids = sorted(connectors)
    epochs = await CACHE.epochs(org_id, user_id, ids)
    by_connector = await CACHE.groups(org_id, ids, epochs, lambda wanted: _connector_groups(graph_provider, org_id, wanted))
    out = [CodeRepo(name=n, connector_id=cid, connector_name=connectors[cid], group_id=g, synced_commit=c)
           for cid in ids for g, n, c in by_connector.get(cid, ())]
    return out, epochs


async def _candidates(
    graph_provider: "IGraphDBProvider", org_id: str, user_id: str,
) -> list[CodeRepo]:
    """Code repos in the caller's code connectors, before the per-repo access check."""
    return (await _candidates_and_epochs(graph_provider, org_id, user_id))[0]


async def _keep_readable(
    graph_provider: "IGraphDBProvider", org_id: str, user_id: str, repos: list[CodeRepo],
    epochs: "dict[str, int] | None" = None,
) -> list[CodeRepo]:
    access = RecordAccess(graph_provider, org_id, user_id)
    gate = asyncio.Semaphore(_ACCESS_CONCURRENCY)
    readable = await asyncio.gather(
        *(_readable(graph_provider, org_id, user_id, r, access, gate, epochs) for r in repos)
    )
    return sorted((r for r, ok in zip(repos, readable) if ok),
                  key=lambda r: (r.name.casefold(), r.connector_name))


async def list_code_repos(
    graph_provider: "IGraphDBProvider", org_id: str, user_id: str,
) -> list[CodeRepo]:
    """Every code repo the caller can read, sorted by name."""
    candidates, epochs = await _candidates_and_epochs(graph_provider, org_id, user_id)
    return await _keep_readable(graph_provider, org_id, user_id, candidates, epochs)


def _matches(repo: CodeRepo, wanted: str) -> bool:
    wanted = wanted.strip().strip("/")
    connector, sep, rest = wanted.partition(":")
    if sep and connector.casefold() == repo.connector_name.casefold():
        wanted = rest.strip("/")
    name, wanted = repo.name.casefold(), wanted.casefold()
    return wanted in (name, repo.group_id.casefold()) or name.endswith("/" + wanted)


def _folds_to(repo: CodeRepo, wanted: str) -> bool:
    """`_matches` with names folded, so `django/django` finds `django__django`."""
    connector, sep, rest = wanted.strip().partition(":")
    if sep and connector.casefold() == repo.connector_name.casefold():
        wanted = rest
    key, name = _fold(wanted), _fold(repo.name)
    return bool(key) and (name == key or name.endswith("/" + key))


def repo_not_found_message(
    repo: str | None, record_id: str | None = None, suggestions: Sequence[str] = (),
) -> str:
    """What a caller is told when *repo* (or *record_id*, given no repo) names nothing readable.

    Built from the caller's own input and *suggestions*, which must hold only repos it can read.
    """
    if not (repo or "").strip():
        if record_id:
            return f"record_id {record_id!r} is not an indexed code file you can read."
        return "Give `repo`, e.g. `acme/shop` -- pipeshub_code_repos lists them."
    names = list(dict.fromkeys(suggestions))[:_SUGGESTIONS]
    hint = f" Did you mean {' or '.join(map(repr, names))}?" if names else ""
    return (f"No indexed repository you can read matches {repo!r}.{hint} "
            "pipeshub_code_repos lists the ones you can.")


def _fold(name: str) -> str:
    """``astropy/astropy``, ``astropy__astropy`` and ``Astropy-Astropy`` fold to one key."""
    return re.sub(r"[/_\-]+", "/", name.strip().strip("/").casefold())


async def suggest_code_repos(
    graph_provider: "IGraphDBProvider", org_id: str, user_id: str, repo: str,
) -> list[CodeRepo]:
    """Readable repos whose names are close to *repo*, closest first; for a not-found answer only.

    Only the closest few candidates pay for an access check, and an unreadable one is never returned.
    """
    if not _fold(repo or ""):
        return []
    candidates, epochs = await _candidates_and_epochs(graph_provider, org_id, user_id)
    # A ``<connector>:`` qualifier names that connector's repos, as in `_matches`.
    connector, sep, rest = (repo or "").strip().partition(":")
    if sep and any(r.connector_name.casefold() == connector.casefold() for r in candidates):
        candidates = [r for r in candidates if r.connector_name.casefold() == connector.casefold()]
        repo = rest
    wanted = _fold(repo or "")
    if not wanted:
        return []
    by_key: dict[str, list[CodeRepo]] = {}
    for r in candidates:
        by_key.setdefault(_fold(r.name), []).append(r)
    close = difflib.get_close_matches(wanted, by_key, n=_SUGGESTION_POOL, cutoff=_SUGGESTION_CUTOFF)
    # The budget is repos, not keys: one name synced by many connectors would otherwise check them all.
    pool = [r for key in close for r in by_key[key]][:_SUGGESTION_POOL]
    readable = {r.group_id for r in await _keep_readable(graph_provider, org_id, user_id, pool, epochs)}
    return [r for r in pool if r.group_id in readable]


def ambiguous_repo_message(repo: str, names: list[str]) -> str:
    return (
        f"{repo!r} matches {len(names)} repositories: {', '.join(names)}. "
        "Call again with `repo` set to one of them."
    )


async def matching_code_repos(
    graph_provider: "IGraphDBProvider", org_id: str, user_id: str, repo: str,
    keep: "Callable[[list[CodeRepo]], Awaitable[list[CodeRepo]]] | None" = None,
) -> list[CodeRepo]:
    """The readable repos *repo* names: ``owner/name``, ``name`` or ``<connector>:owner/name``.

    An exact name wins over suffix matches; a blank name matches nothing. With no match, a name
    that folds (``django/django`` -> ``django__django``) to exactly one readable repo is that repo.
    ``keep`` (a connected app's knowledge limit) drops repos before either choice, so a repo
    it drops neither wins nor makes a folded name ambiguous.
    """
    if not (repo or "").strip():
        return []

    candidates, epochs = await _candidates_and_epochs(graph_provider, org_id, user_id)

    async def readable(repos: list[CodeRepo]) -> list[CodeRepo]:
        found = await _keep_readable(graph_provider, org_id, user_id, repos, epochs)
        return await keep(found) if keep and found else found

    # Only the repos the name picks pay for an access check.
    named = [r for r in candidates if _matches(r, repo)]
    matches = await readable(named)
    exact = [r for r in matches if r.name.casefold() == repo.strip().strip("/").casefold()]
    if exact or matches:
        return exact or matches
    # A folded name is a guess, so it answers only when it picks exactly one readable repo.
    folded = [r for r in candidates if _folds_to(r, repo)]
    folded = await readable(folded)
    return folded if len(folded) == 1 else []


async def resolve_code_repo(
    graph_provider: "IGraphDBProvider", org_id: str, user_id: str, repo: str,
) -> CodeRepo:
    """The one readable repo *repo* names.

    Raises ``RepoNotFoundError`` when nothing readable matches, and
    ``AmbiguousRepoNameError`` listing the qualified names when several do.
    """
    matches = await matching_code_repos(graph_provider, org_id, user_id, repo)
    if not matches:
        suggestions = await suggest_code_repos(graph_provider, org_id, user_id, repo)
        raise RepoNotFoundError(repo_not_found_message(repo, suggestions=[r.name for r in suggestions]))
    if len(matches) > 1:
        raise AmbiguousRepoNameError(repo, sorted(r.qualified for r in matches))
    return matches[0]


async def repo_for_record(
    graph_provider: "IGraphDBProvider", org_id: str, user_id: str, record_id: str,
) -> CodeRepo:
    """The readable repo holding *record_id*, for a caller that has a search hit and no repo name.

    An unreadable, missing and non-code record all get the same answer.
    """
    not_found = RepoNotFoundError(repo_not_found_message(None, record_id))
    if not await RecordAccess(graph_provider, org_id, user_id).readable([record_id]):
        raise not_found
    record = await graph_provider.get_document(
        record_id, CollectionNames.RECORDS.value, raise_on_error=True,
    ) or {}
    group_id = record.get("recordGroupId")
    if record.get("orgId") != org_id or record.get("recordType") != RecordType.CODE_FILE.value:
        raise not_found
    # The record itself was readable, so its repo needs no further check.
    for repo in await _candidates(graph_provider, org_id, user_id):
        if repo.group_id == group_id:
            return repo
    raise not_found
