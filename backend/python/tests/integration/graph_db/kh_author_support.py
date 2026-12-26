"""The Knowledge listing's Author filter (``authorIds``) and Author options on a real store, against a fixed world.

The world (org A, plus org B for the cross-org cases), one Drive connector ``app`` with a record group ``g`` and one
Collection ``kb``; Arjun is the viewer:

- P1 (page): AUTHORED_BY Priya, LAST_MODIFIED_BY Arjun. K1 (file): only CREATED_BY Priya (Author is AUTHORED_BY alone).
- K2 (file): AUTHORED_BY Mei, readable by Mei alone. P2 (page): AUTHORED_BY Lena, a person node of org A.
- X1: AUTHORED_BY Priya's namesake person node in org B (same email). X2: AUTHORED_BY Sam, a user of org B.
- F1: a folder with an AUTHORED_BY edge to Priya (folders have no author). Q1-Q5: files AUTHORED_BY Priya, sizes 10-50.
- C1: a Collection upload AUTHORED_BY Priya.

Every Drive record belongs to ``g`` and carries a direct READER grant for each org A user except where noted; the
Collection is read through Arjun's and Priya's READER grant on it. ``Kit`` adapts one store: ``scope(org)`` binds an org
(PostgreSQL), ``after_load`` makes the store ready to list (PostgreSQL promotes its typed copy).

The answers are the oracle's (``EXPECTED``): the same for every store, so a store that passes matches the others
(TS-KH-07 on PostgreSQL).
"""
from __future__ import annotations

import contextlib
import logging
import os
import random
import time
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

from app.config.constants.arangodb import CollectionNames
from app.connectors.sources.localKB.handlers.knowledge_hub_service import (
    KnowledgeHubService,
)
from app.services.graph_db.common.utils import KH_DATES_RECORDS_ONLY
from tests.permissions.kh_layer import _Config

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from contextlib import AbstractContextManager

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

logger = logging.getLogger("kh-author-it")

APPS, GROUPS, RECS, USERS, PEOPLE = (CollectionNames.APPS.value, CollectionNames.RECORD_GROUPS.value, CollectionNames.RECORDS.value,
                                     CollectionNames.USERS.value, CollectionNames.PEOPLE.value)
FOLDER_MIME = "application/vnd.folder"
A_USERS = ("priya", "arjun", "mei")
# name -> (record type, size, author edges as (role edge, person name), readers (None: every org A user), in the Collection)
RECORDS: dict[str, tuple[str, int | None, list[tuple[str, str]], tuple[str, ...] | None, bool]] = {
    "P1": ("WEBPAGE", None, [("AUTHORED_BY", "priya"), ("LAST_MODIFIED_BY", "arjun")], None, False),
    "K1": ("FILE", 5, [("CREATED_BY", "priya")], None, False),
    "K2": ("FILE", 5, [("AUTHORED_BY", "mei")], ("mei",), False),
    "P2": ("WEBPAGE", None, [("AUTHORED_BY", "lena")], None, False),
    "X1": ("FILE", 5, [("AUTHORED_BY", "priya_b")], None, False),
    "X2": ("FILE", 5, [("AUTHORED_BY", "sam")], None, False),
    "F1": ("FILE", None, [("AUTHORED_BY", "priya")], None, False),
    **{f"Q{i}": ("FILE", 10 * i, [("AUTHORED_BY", "priya")], None, False) for i in range(1, 6)},
    "C1": ("FILE", 7, [("AUTHORED_BY", "priya")], (), True),
}
UUID_NAMES = frozenset({"app", "kb", "jira", "app_b"})
PRIYA_AUTHORED = {"P1", "Q1", "Q2", "Q3", "Q4", "Q5", "C1"}
UNREADABLE_TO_ARJUN = {"K2"}


# Every world written in this process, so a store's fixture can clear each one (the unreadable-records twin included).
MADE: list[Kit] = []


@dataclass
class Kit:
    provider: IGraphDBProvider
    scope: Callable[[str], AbstractContextManager[object]] = lambda _org: contextlib.nullcontext()
    after_load: Callable[[str], Awaitable[None]] | None = None
    # The store's scan and count bounds set low, one context each (PostgreSQL: the page loop's; Neo4j: the browse split's).
    low_caps: tuple[Callable[[], AbstractContextManager[object]], ...] = ()
    # A bound on the rows groups hiding their children hide, set below the world's hidden rows: PostgreSQL's former ``HIDDEN_MAX``,
    # patched where it exists, so a run on a tree that still has it shows the refusal and a run on one without it shows none.
    hidden_cap: Callable[[], AbstractContextManager[object]] = contextlib.nullcontext
    # The store's bound on a view too wide, set to ``n`` rows (PostgreSQL's ``SCOPE_MAX``); None where the store has none (the case then runs without it).
    scope_cap: Callable[[int], AbstractContextManager[object]] | None = None
    run: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    # Ids written beyond the fixed world (cleared with it), and the people of org A that exist: the ids an echo keeps.
    extra_ids: list[str] = field(default_factory=list)
    people_a: set[str] = field(default_factory=set)
    # person name -> (collection, org "a" or "b"); group name -> app name
    people: dict[str, tuple[str, str]] = field(default_factory=dict)
    groups: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        MADE.append(self)

    def twin(self) -> Kit:
        """An empty world on the same store, for the unreadable-records comparison."""
        return Kit(self.provider, self.scope, self.after_load, self.low_caps, self.hidden_cap, self.scope_cap)

    def id(self, name: str) -> str:
        if name in UUID_NAMES:      # the route asks a parent's id to be a UUID
            return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{name}-{self.run}"))
        return f"{name.lower()}-{self.run}"

    @property
    def org_a(self) -> str:
        return f"{'a' * 16}{self.run}"  # 24 hex digits, the org id form every store accepts

    @property
    def org_b(self) -> str:
        return f"{'b' * 16}{self.run}"

    def name_of(self, node_id: str) -> str:
        for name in UUID_NAMES:
            if node_id == self.id(name):
                return name.upper()
        return node_id.rsplit("-", 1)[0].upper() if node_id.endswith(self.run) else node_id

    def all_ids(self) -> list[str]:
        return [self.id(n) for n in (*RECORDS, *A_USERS, "sam", "lena", "priya_b", "app", "kb", "g")] + self.extra_ids


def _e(frm: tuple[str, str], to: tuple[str, str], **props: object) -> dict[str, Any]:
    return {"from_collection": frm[0], "from_id": frm[1], "to_collection": to[0], "to_id": to[1],
            "createdAtTimestamp": 1, "updatedAtTimestamp": 1, **props}


async def load(kit: Kit, *, without: frozenset[str] = frozenset(),
               extra: Callable[[Kit, frozenset[str]], Awaitable[None]] | None = None) -> None:
    """Write the world, leaving out the records named in ``without`` (the unreadable-records property: the same world with the
    viewer's unreadable records deleted). ``extra`` writes more of the world (told ``without`` too) before the store is
    made ready to list."""
    g, i = kit.provider, kit.id
    kit.people.update(dict.fromkeys(A_USERS, (USERS, "a")) | {"lena": (PEOPLE, "a"), "sam": (USERS, "b"), "priya_b": (PEOPLE, "b")})
    kit.people_a |= {i(u) for u in (*A_USERS, "lena")}
    kit.groups["g"] = "app"
    ts = {"createdAtTimestamp": 1, "updatedAtTimestamp": 1}
    names = {"priya": "Priya Patel", "arjun": "Arjun Rao", "mei": "Mei Lin", "sam": "Sam Ortiz", "lena": "Lena Berg", "priya_b": "Priya Patel"}
    records = {n: spec for n, spec in RECORDS.items() if n not in without}
    with kit.scope(kit.org_b):
        await g.batch_upsert_nodes([{"_key": kit.org_b, "name": "B", "accountType": "individual", "isActive": True}], "organizations")
        await g.batch_upsert_nodes([{"_key": i("sam"), "userId": f"tok-{i('sam')}", "orgId": kit.org_b, "email": "sam@b.test",
                                     "fullName": names["sam"], "isActive": True, **ts}], USERS)
        await g.batch_upsert_nodes([{"_key": i("priya_b"), "orgId": kit.org_b, "email": "priya@a.test", "fullName": names["priya_b"], **ts}], PEOPLE)
    with kit.scope(kit.org_a):
        await g.batch_upsert_nodes([{"_key": kit.org_a, "name": "A", "accountType": "individual", "isActive": True}], "organizations")
        await g.batch_upsert_nodes([
            {"_key": i("app"), "name": "Drive", "type": "DRIVE", "orgId": kit.org_a, "appGroup": "Google Workspace", "scope": "team", "isActive": True, **ts},
            {"_key": i("kb"), "name": "Collection", "type": "KB", "orgId": kit.org_a, "appGroup": "Local Storage", "scope": "team", "isActive": True, **ts},
        ], APPS)
        await g.batch_upsert_nodes([{"_key": i("g"), "groupName": "Shared", "connectorId": i("app"), "orgId": kit.org_a, "accessRule": "OPEN",
                                     "permissionModel": "RECORD_LEVEL", "groupType": "DRIVE", "connectorName": "DRIVE", **ts}], GROUPS)
        await g.batch_upsert_nodes([{"_key": i(u), "userId": f"tok-{i(u)}", "orgId": kit.org_a, "email": f"{u}@a.test", "fullName": names[u],
                                     "isActive": True, **ts} for u in A_USERS], USERS)
        await g.batch_upsert_nodes([{"_key": i("lena"), "orgId": kit.org_a, "email": "lena@outside.test", "fullName": names["lena"], **ts}], PEOPLE)
        await g.batch_upsert_nodes([
            {"_key": i(n), "orgId": kit.org_a, "recordName": n, "recordType": kind, "origin": "UPLOAD" if kb else "CONNECTOR",
             "connectorName": "KB" if kb else "DRIVE", "connectorId": i("kb") if kb else i("app"), "externalRecordId": f"ext-{i(n)}",
             "mimeType": FOLDER_MIME if n == "F1" else "application/pdf", "indexingStatus": "COMPLETED",
             "virtualRecordId": f"v-{i(n)}", "sizeInBytes": size, "version": 1, "sourceCreatedAtTimestamp": 1000, "sourceLastModifiedTimestamp": 1000, **ts}
            for n, (kind, size, _, _, kb) in records.items()
        ], RECS)
        await g.batch_create_edges([_e((USERS, i(u)), ("organizations", kit.org_a), entityType="ORGANIZATION") for u in A_USERS], CollectionNames.BELONGS_TO.value)
        await g.batch_create_edges(
            [_e((GROUPS, i("g")), (APPS, i("app")))]
            + [_e((RECS, i(n)), (APPS, i("kb")) if spec[4] else (GROUPS, i("g"))) for n, spec in records.items()],
            CollectionNames.BELONGS_TO.value,
        )
        await g.batch_create_edges([_e((APPS, i("app")), (GROUPS, i("g")), relationshipType="PARENT_CHILD")], CollectionNames.NODE_RELATIONS.value)
        await g.batch_create_edges([_e((USERS, i(u)), (APPS, i("app")), syncState="COMPLETED", lastSyncUpdate=1) for u in A_USERS],
                                   CollectionNames.USER_APP_RELATION.value)
        grants = [_e((USERS, i(u)), (RECS, i(n)), type="USER", role="READER")
                  for n, (_, _, _, readers, kb) in records.items() if not kb for u in (A_USERS if readers is None else readers)]
        grants += [_e((USERS, i(u)), (APPS, i("kb")), type="USER", role="READER") for u in ("arjun", "priya")]
        await g.batch_create_edges(grants, CollectionNames.PERMISSION.value)
        person_coll = {"lena": PEOPLE, "priya_b": PEOPLE, "sam": USERS}
        await g.batch_create_entity_relations([
            _e((RECS, i(n)), (person_coll.get(p, USERS), i(p)), edgeType=edge, origin="CONNECTOR")
            for n, (_, _, edges, _, _) in records.items() for edge, p in edges
        ])
    if extra is not None:
        await extra(kit, without)
    if kit.after_load is not None:
        await kit.after_load(kit.org_a)


@dataclass
class Rec:
    """A record beyond the fixed world: its author edges as (edge, person name), the org A users granted it directly."""
    name: str
    authors: list[tuple[str, str]]
    readers: tuple[str, ...]
    group: str = "g"
    kind: str = "FILE"
    size: int = 5
    internal: bool = False
    org: str = "a"


def _kind(app: str) -> str:
    return "DRIVE" if app == "app" else "JIRA"


def _org(kit: Kit, org: str) -> str:
    return kit.org_a if org == "a" else kit.org_b


async def add_people(kit: Kit, people: list[tuple[str, str, str]]) -> None:
    """People as (name, collection, org); org A users belong to the org and hold the Drive app."""
    g, i, ts = kit.provider, kit.id, {"createdAtTimestamp": 1, "updatedAtTimestamp": 1}
    for name, coll, org in people:
        kit.people[name] = (coll, org)
        kit.extra_ids.append(i(name))
        if org == "a":
            kit.people_a.add(i(name))
        with kit.scope(_org(kit, org)):
            doc = {"_key": i(name), "orgId": _org(kit, org), "email": f"{name}@{org}.test", "fullName": f"{name.title()} Example", **ts}
            if coll == USERS:
                doc |= {"userId": f"tok-{i(name)}", "isActive": True}
            await g.batch_upsert_nodes([doc], coll)
            if coll == USERS and org == "a":
                await g.batch_create_edges([_e((USERS, i(name)), ("organizations", kit.org_a), entityType="ORGANIZATION")],
                                           CollectionNames.BELONGS_TO.value)


async def add_app(kit: Kit, app: str, group: str, *, org: str = "a", hide: bool = False, users: tuple[str, ...] = A_USERS) -> None:
    """A connector app with one record group (``hide``: the group hides its children), held by ``users``."""
    g, i, ts = kit.provider, kit.id, {"createdAtTimestamp": 1, "updatedAtTimestamp": 1}
    kit.groups[group] = app
    with kit.scope(_org(kit, org)):
        if app != "app" and i(app) not in kit.extra_ids:
            kit.extra_ids.append(i(app))
            await g.batch_upsert_nodes([{"_key": i(app), "name": app.title(), "type": "JIRA", "orgId": _org(kit, org), "appGroup": "Atlassian",
                                         "scope": "team", "isActive": True, **ts}], APPS)
            await g.batch_create_edges([_e((USERS, i(u)), (APPS, i(app)), syncState="COMPLETED", lastSyncUpdate=1) for u in users],
                                       CollectionNames.USER_APP_RELATION.value)
        kit.extra_ids.append(i(group))
        await g.batch_upsert_nodes([{"_key": i(group), "groupName": group, "connectorId": i(app), "orgId": _org(kit, org), "accessRule": "OPEN",
                                     "permissionModel": "RECORD_LEVEL", "groupType": "DRIVE" if app == "app" else "PROJECT", "connectorName": _kind(app), "hideChildren": hide, **ts}], GROUPS)
        await g.batch_create_edges([_e((GROUPS, i(group)), (APPS, i(app)))], CollectionNames.BELONGS_TO.value)
        await g.batch_create_edges([_e((APPS, i(app)), (GROUPS, i(group)), relationshipType="PARENT_CHILD")], CollectionNames.NODE_RELATIONS.value)


async def add_records(kit: Kit, recs: list[Rec]) -> None:
    g, i, ts = kit.provider, kit.id, {"createdAtTimestamp": 1, "updatedAtTimestamp": 1}
    for org in ("a", "b"):
        mine = [r for r in recs if r.org == org]
        if not mine:
            continue
        kit.extra_ids += [i(r.name) for r in mine]
        with kit.scope(_org(kit, org)):
            await g.batch_upsert_nodes([
                {"_key": i(r.name), "orgId": _org(kit, org), "recordName": r.name, "recordType": r.kind, "origin": "CONNECTOR",
                 "connectorName": _kind(kit.groups[r.group]), "connectorId": i(kit.groups[r.group]), "externalRecordId": f"ext-{i(r.name)}",
                 "mimeType": "application/pdf", "indexingStatus": "COMPLETED", "virtualRecordId": f"v-{i(r.name)}", "sizeInBytes": r.size,
                 "version": 1, "sourceCreatedAtTimestamp": 1000, "sourceLastModifiedTimestamp": 1000,
                 **({"isInternal": True} if r.internal else {}), **ts}
                for r in mine
            ], RECS)
            await g.batch_create_edges([_e((RECS, i(r.name)), (GROUPS, i(r.group))) for r in mine], CollectionNames.BELONGS_TO.value)
            grants = [_e((USERS, i(u)), (RECS, i(r.name)), type="USER", role="READER") for r in mine for u in r.readers]
            if grants:
                await g.batch_create_edges(grants, CollectionNames.PERMISSION.value)
            links = [_e((RECS, i(r.name)), (kit.people[p][0], i(p)), edgeType=edge, origin="CONNECTOR") for r in mine for edge, p in r.authors]
            if links:
                await g.batch_create_entity_relations(links)


async def snapshot(kit: Kit, viewer: str, *, author_ids: list[str], limit: int = 3, parent: str | None = None,
                   flattened: bool | None = True) -> list[tuple[Any, ...]]:
    """Every page of the listing as the caller sees it: rows by name, the totals, ``hasNext``, the counts and the echo."""
    hub = KnowledgeHubService(logger, kit.provider, _Config())
    pages: list[tuple[Any, ...]] = []
    cursor: str | None = None
    for _ in range(400):
        with kit.scope(kit.org_a):
            page = await hub.get_nodes(
                user_id=f"tok-{kit.id(viewer)}", org_id=kit.org_a, limit=limit, sort_by="name", sort_order="asc", include=["counts"],
                **({"parent_id": kit.id(parent), "parent_type": "app"} if parent else {}),
                **({"cursor": cursor} if cursor else {"author_ids": author_ids, "flattened": flattened}),
            )
        assert page.success, page.error
        p, c = page.pagination, page.counts
        pages.append((
            [kit.name_of(item.id) for item in page.items], p.totalItems, p.totalCapped, p.hasNext,
            None if c is None else (c.total, c.capped, sorted((x.label, x.count) for x in c.items)),
            [kit.name_of(a) for a in page.filters.applied.authorIds or ()],
        ))
        cursor = p.nextCursor
        if not cursor:
            return pages
    raise AssertionError("the listing did not end")


def rows_of(pages: list[tuple[Any, ...]]) -> list[str]:
    return [name for page in pages for name in page[0]]


async def listing(kit: Kit, viewer: str, *, author_ids: list[str] | None, limit: int = 100, sort_by: str = "name", **filters: Any) -> list[str]:  # noqa: ANN401
    """Every row the global Knowledge listing gives ``viewer`` under the filters, by name, paged by cursor (each page's
    applied filters must still carry the authors)."""
    hub = KnowledgeHubService(logger, kit.provider, _Config())
    rows: list[str] = []
    cursor: str | None = None
    for _ in range(100):
        with kit.scope(kit.org_a):
            page = await hub.get_nodes(
                user_id=f"tok-{kit.id(viewer)}", org_id=kit.org_a, limit=limit, sort_by=sort_by, sort_order="asc",
                **({"cursor": cursor} if cursor else {"author_ids": author_ids, "flattened": True, **filters}),
            )
        assert page.success, page.error
        # The ids are echoed as sent, whoever they name: the echo never depends on what the caller can read.
        assert (page.filters.applied.authorIds or []) == list(author_ids or ())
        rows += [kit.name_of(item.id) for item in page.items]
        cursor = page.pagination.nextCursor
        if not cursor:
            return rows
    raise AssertionError("the listing did not end")


# Every person the kit writes is found by one of these: the fixed world's first names, and "<name> Example" for the rest.
OPTION_QUERIES = ("priya", "arjun", "mei", "sam", "lena", "example")


async def options(kit: Kit, viewer: str, *, parent: str | None = None, parent_type: str = "app",
                  knowledge_limit: dict[str, list[str]] | None = None) -> list[tuple[str, bool]]:
    """The Author options the filter offers from records (``linked`` true), in a request as the filter sends it
    (``members=true``); ``directory`` answers the same request's other members."""
    return [(name, mine) for name, mine, linked in await _option_rows(
        kit, viewer, parent=parent, parent_type=parent_type, knowledge_limit=knowledge_limit) if linked]


async def directory(kit: Kit, viewer: str, *, parent: str | None = None, parent_type: str = "app",
                    knowledge_limit: dict[str, list[str]] | None = None) -> list[tuple[str, bool]]:
    """The "Other members" the Author filter lists after those options (``linked`` false): org-wide, so ``parent`` and
    ``knowledge_limit`` narrow the people found on records and not this list."""
    return [(name, mine) for name, mine, linked in await _option_rows(
        kit, viewer, parent=parent, parent_type=parent_type, knowledge_limit=knowledge_limit) if not linked]


async def _option_rows(kit: Kit, viewer: str, *, parent: str | None = None, parent_type: str = "app",
                       knowledge_limit: dict[str, list[str]] | None = None) -> list[tuple[str, bool, bool]]:
    """The Author options the Knowledge listing's filter offers: ``GET /search/people`` (the route itself) asked for
    each name in ``OPTION_QUERIES``, inside the open app (``connectorIds``) when ``parent`` is an app; the union, the
    caller first, then by name. With ``knowledge_limit`` asked by a connected app holding that limit (names in the
    limit are the world's), its state built as ``knowledge_search._entity_state`` builds it."""
    from unittest.mock import AsyncMock, patch

    from app.api.middlewares.auth import connection_limit
    from app.api.routes import entity_tools as et
    from app.api.routes.knowledge_search import _turn_scope
    from app.core.org_context import OrgContext, bind

    user_id, org_id = f"tok-{kit.id(viewer)}", kit.org_a
    user: dict[str, Any] = {"userId": user_id, "orgId": org_id, "role": "member"}
    if knowledge_limit is not None:
        user |= {"isOAuth": True, "knowledgeLimit": {k: [kit.id(n) for n in v] for k, v in knowledge_limit.items()}}
    request = MagicMock()
    request.state.user = user
    request.app.container.logger.return_value = MagicMock()
    within = kit.id(parent) if parent and parent_type == "app" else None
    found: dict[str, tuple[str, bool, bool]] = {}
    # As the route runs: the token's org bound for the request (PostgreSQL also binds it in ``kit.scope``).
    with kit.scope(org_id), bind(OrgContext(org_id, user_id, "user", "jwt", "req-kh-options")):
        filters = await _turn_scope(kit.provider, user_id, org_id, {}, connection_limit(user))
        state = {"org_id": org_id, "user_id": user_id, "graph_provider": kit.provider, "filters": filters}
        with patch.object(et, "_entity_state", AsyncMock(side_effect=lambda *_: dict(state))):
            for q in OPTION_QUERIES:
                for person in await et.search_people(
                    request, q=q, agentKey=None, role="author", limit=20, connectorIds=within, members=True,
                    graph_provider=kit.provider,
                ):
                    found[person.id] = (person.name, person.isCurrentUser, person.linked)
    ordered = sorted(found.items(), key=lambda kv: (not kv[1][1], kv[1][0].casefold(), kv[0]))
    return [(kit.name_of(pid), mine, linked) for pid, (_, mine, linked) in ordered]


# ---- the cases ----------------------------------------------------------------------------------------------------

async def check_author_ids_lists_p1_k1(kit: Kit) -> None:
    """TS-KH-01: AUTHORED_BY only (K1's CREATED_BY is not authorship, F1 is a folder); several ids OR; unknown lists nothing."""
    await load(kit)
    assert sorted(await listing(kit, "arjun", author_ids=[kit.id("priya")])) == sorted(PRIYA_AUTHORED)
    assert sorted(await listing(kit, "arjun", author_ids=[kit.id("priya"), kit.id("lena")])) == sorted(PRIYA_AUTHORED | {"P2"})
    assert await listing(kit, "arjun", author_ids=[f"nobody-{kit.run}"]) == []



async def _browse(kit: Kit, viewer: str, *, parent: str, parent_type: str, flattened: bool, **filters: Any) -> list[str]:  # noqa: ANN401
    """Every row of one listing under ``parent``, by name, paged by cursor."""
    hub = KnowledgeHubService(logger, kit.provider, _Config())
    rows: list[str] = []
    cursor: str | None = None
    for _ in range(100):
        with kit.scope(kit.org_a):
            page = await hub.get_nodes(
                user_id=f"tok-{kit.id(viewer)}", org_id=kit.org_a, limit=5, sort_by="name", sort_order="asc",
                **({"cursor": cursor} if cursor else {"parent_id": kit.id(parent), "parent_type": parent_type, "flattened": flattened, **filters}),
            )
        assert page.success, page.error
        rows += [kit.name_of(item.id) for item in page.items]
        cursor = page.pagination.nextCursor
        if not cursor:
            return rows
    raise AssertionError("the listing did not end")


async def check_dates_hold_records_not_containers(kit: Kit) -> None:
    """A date window marked records-only (what a chat turn's dates send) bounds records alone: the old folder OLDF, holding
    NEWIN (inside the dates) and OLDOUT (before them), is listed in a browse of its group and opens onto NEWIN alone; the
    group's other records (all dated before the window) are not listed, F1 (a folder) is. A flat listing of the Drive lists
    NEWIN and the folders, never OLDOUT. Unmarked, the window bounds every node as before: OLDF itself is left out. Paging by
    cursor keeps the mark."""
    async def extra(k: Kit, without: frozenset[str]) -> None:
        g, i = k.provider, k.id
        k.extra_ids += [i(n) for n in ("OLDF", "NEWIN", "OLDOUT")]
        with k.scope(k.org_a):
            await g.batch_upsert_nodes([
                {"_key": i(n), "orgId": k.org_a, "recordName": n, "recordType": "FILE", "origin": "CONNECTOR", "connectorName": "DRIVE",
                 "connectorId": i("app"), "externalRecordId": f"ext-{i(n)}", "mimeType": FOLDER_MIME if n == "OLDF" else "application/pdf",
                 "indexingStatus": "COMPLETED", "virtualRecordId": f"v-{i(n)}", "sizeInBytes": None if n == "OLDF" else 5, "version": 1,
                 "sourceCreatedAtTimestamp": ts, "sourceLastModifiedTimestamp": ts, "createdAtTimestamp": ts, "updatedAtTimestamp": ts}
                for n, ts in (("OLDF", 10), ("NEWIN", 5000), ("OLDOUT", 100))
            ], RECS)
            await g.batch_create_edges([_e((RECS, i(n)), (GROUPS, i("g"))) for n in ("OLDF", "NEWIN", "OLDOUT")], CollectionNames.BELONGS_TO.value)
            await g.batch_create_edges([_e((RECS, i("OLDF")), (RECS, i(n)), relationshipType="PARENT_CHILD") for n in ("NEWIN", "OLDOUT")],
                                       CollectionNames.NODE_RELATIONS.value)
            # A grant on the group too, so it can be opened as the start of a browse.
            await g.batch_create_edges([_e((USERS, i(u)), (RECS, i(n)), type="USER", role="READER") for n in ("OLDF", "NEWIN", "OLDOUT") for u in A_USERS]
                                       + [_e((USERS, i(u)), (GROUPS, i("g")), type="USER", role="READER") for u in A_USERS],
                                       CollectionNames.PERMISSION.value)

    await load(kit, extra=extra)
    marked = {"gte": 4000, "lte": 6000, KH_DATES_RECORDS_ONLY: True}
    group = await _browse(kit, "arjun", parent="g", parent_type="recordGroup", flattened=False, created_at=marked)
    assert {"OLDF", "F1"} <= set(group), group
    assert not set(group) & ({*RECORDS} - {"F1"} | {"OLDOUT"}), group
    assert await _browse(kit, "arjun", parent="OLDF", parent_type="folder", flattened=False, created_at=marked) == ["NEWIN"]
    assert await _browse(kit, "arjun", parent="OLDF", parent_type="folder", flattened=False,
                         updated_at={"gte": 4000, KH_DATES_RECORDS_ONLY: True}) == ["NEWIN"]
    flat = await _browse(kit, "arjun", parent="app", parent_type="app", flattened=True, created_at=marked)
    assert "NEWIN" in flat and "OLDOUT" not in flat and {"OLDF", "F1"} <= set(flat), flat
    assert not set(flat) & ({*RECORDS} - {"F1"}), flat
    unmarked = await _browse(kit, "arjun", parent="g", parent_type="recordGroup", flattened=False, created_at={"gte": 4000, "lte": 6000})
    assert "OLDF" not in unmarked and "F1" not in unmarked, unmarked


async def _dated_rows(kit: Kit, *, page_size: int, sort_by: str, sort_order: str, **filters: Any) -> list[tuple[str, int, int]]:  # noqa: ANN401
    """Every row of Arjun's flat listing of the Collection as (name, createdAt, updatedAt), in page order, ``page_size`` rows a page by cursor."""
    hub = KnowledgeHubService(logger, kit.provider, _Config())
    rows: list[tuple[str, int, int]] = []
    cursor: str | None = None
    for _ in range(100):
        with kit.scope(kit.org_a):
            page = await hub.get_nodes(
                user_id=f"tok-{kit.id('arjun')}", org_id=kit.org_a, limit=page_size, sort_by=sort_by, sort_order=sort_order,
                **({"cursor": cursor} if cursor else {"parent_id": kit.id("kb"), "parent_type": "app", "flattened": True, **filters}),
            )
        assert page.success, page.error
        rows += [(kit.name_of(item.id), item.createdAt, item.updatedAt) for item in page.items]
        cursor = page.pagination.nextCursor
        if not cursor:
            return rows
    raise AssertionError("the listing did not end")


async def check_dated_listing_keeps_one_clock(kit: Kit, *, page_size: int = 2) -> None:
    """A dated listing filters, prints and sorts each row by one date: every row it keeps shows a date inside the window, and the
    page order is the order of the printed dates. Collection items carry a file date (``sourceCreatedAtTimestamp``) and an added
    date (``createdAtTimestamp``) that disagree: KSRCOUT (file 100, added 5000), KSRCIN (file 5000, added 100), KZERO (file 5000,
    added 0). Whichever date the store reads, a filter on one date with the other printed or sorted fails here. Marked records-only
    (a chat turn's dates) or not, created and updated, each sort direction. ``page_size``: rows a page (2 pages the order by cursor too)."""
    stamps = {"KSRCOUT": (100, 5000), "KSRCIN": (5000, 100), "KZERO": (5000, 0)}

    async def extra(k: Kit, without: frozenset[str]) -> None:
        g, i = k.provider, k.id
        k.extra_ids += [i(n) for n in stamps]
        with k.scope(k.org_a):
            await g.batch_upsert_nodes([
                {"_key": i(n), "orgId": k.org_a, "recordName": n, "recordType": "FILE", "origin": "UPLOAD", "connectorName": "KB",
                 "connectorId": i("kb"), "externalRecordId": f"ext-{i(n)}", "mimeType": "application/pdf", "indexingStatus": "COMPLETED",
                 "virtualRecordId": f"v-{i(n)}", "sizeInBytes": 5, "version": 1, "sourceCreatedAtTimestamp": source,
                 "sourceLastModifiedTimestamp": source, "createdAtTimestamp": added, "updatedAtTimestamp": added}
                for n, (source, added) in stamps.items()
            ], RECS)
            await g.batch_create_edges([_e((RECS, i(n)), (APPS, i("kb"))) for n in stamps], CollectionNames.BELONGS_TO.value)

    await load(kit, extra=extra)
    for marked in (True, False):
        mark = {KH_DATES_RECORDS_ONLY: True} if marked else {}
        for label, field_, at in (("created_at", "createdAt", 1), ("updated_at", "updatedAt", 2)):
            for window, inside in (({"gte": 4000}, lambda v: v >= 4000), ({"lte": 3000}, lambda v: v <= 3000)):
                for order in ("asc", "desc"):
                    rows = [r for r in await _dated_rows(kit, page_size=page_size, sort_by=field_, sort_order=order, **{label: {**window, **mark}}) if r[0] in {*stamps, "C1"}]
                    case = (label, window, marked, order, rows)
                    assert rows, case          # the fixture puts rows on both sides of each window, by either date
                    assert all(inside(r[at]) for r in rows), case
                    dates = [r[at] for r in rows]
                    assert dates == sorted(dates, reverse=order == "desc"), case


async def check_collection_items_are_dated_by_their_own_date(kit: Kit) -> None:
    """A Collection item is dated by its own (file) date first, as any record, and by when it was added only when it has none.
    KSRCOUT (file 100, added 5000: an old file uploaded late) is outside a window from 4000 and inside one to 3000; KSRCIN (file
    5000, added 100) the reverse; KZERO (file 5000, added 0) is inside the first; KNOSRC has no file date (added 5000): dated by
    when it was added. KTRASH (trashed) and KORGB (another org's record wired under this Collection) are never listed. KAIN/KAOUT
    are authored by Priya (file 5000 / 100), KNOAU is not: with the Author filter only KAIN is inside a window from 4000.
    Marked records-only (a chat turn's dates) or not, created and updated; the date a row prints is the one it is filtered by."""
    # name -> (file date or None, added, org, trashed)
    stamps = {
        "KSRCOUT": (100, 5000, "a", False), "KSRCIN": (5000, 100, "a", False), "KZERO": (5000, 0, "a", False),
        "KNOSRC": (None, 5000, "a", False), "KTRASH": (5000, 100, "a", True), "KORGB": (5000, 5000, "b", False),
        "KAIN": (5000, 100, "a", False), "KAOUT": (100, 5000, "a", False), "KNOAU": (5000, 100, "a", False),
    }

    async def extra(k: Kit, without: frozenset[str]) -> None:
        g, i = k.provider, k.id
        k.extra_ids += [i(n) for n in stamps]
        for org in ("a", "b"):
            names = [n for n, s in stamps.items() if s[2] == org]
            org_id = k.org_a if org == "a" else k.org_b
            with k.scope(org_id):
                docs = []
                for n in names:
                    source, added, _, trashed = stamps[n]
                    doc = {"_key": i(n), "orgId": org_id, "recordName": n, "recordType": "FILE", "origin": "UPLOAD", "connectorName": "KB",
                           "connectorId": i("kb"), "externalRecordId": f"ext-{i(n)}", "mimeType": "application/pdf",
                           "indexingStatus": "COMPLETED", "virtualRecordId": f"v-{i(n)}", "sizeInBytes": 5, "version": 1,
                           "createdAtTimestamp": added, "updatedAtTimestamp": added, "isDeleted": trashed}
                    if source is not None:
                        doc |= {"sourceCreatedAtTimestamp": source, "sourceLastModifiedTimestamp": source}
                    docs.append(doc)
                await g.batch_upsert_nodes(docs, RECS)
                await g.batch_create_edges([_e((RECS, i(n)), (APPS, i("kb"))) for n in names], CollectionNames.BELONGS_TO.value)
                if org == "a":
                    await g.batch_create_entity_relations([
                        _e((RECS, i(n)), (USERS, i("priya")), edgeType="AUTHORED_BY", origin="CONNECTOR") for n in ("KAIN", "KAOUT")
                    ])

    await load(kit, extra=extra)
    for marked in (True, False):
        mark = {KH_DATES_RECORDS_ONLY: True} if marked else {}
        for label in ("created_at", "updated_at"):
            late = {r[0]: r for r in await _dated_rows(kit, page_size=100, sort_by="name", sort_order="asc", **{label: {"gte": 4000, **mark}}) if r[0] in stamps}
            case = (label, marked, late)
            assert set(late) == {"KSRCIN", "KZERO", "KNOSRC", "KAIN", "KNOAU"}, case
            assert all(r[1] == 5000 and r[2] == 5000 for r in late.values()), case
            early = {r[0]: r for r in await _dated_rows(kit, page_size=100, sort_by="name", sort_order="asc", **{label: {"lte": 3000, **mark}}) if r[0] in stamps}
            assert set(early) == {"KSRCOUT", "KAOUT"}, (label, marked, early)
            assert early["KSRCOUT"][1:] == (100, 100), early
    with_author = {
        n for n in await _listing_names(kit, author_ids=[kit.id("priya")], created_at={"gte": 4000}) if n in stamps
    }
    assert with_author == {"KAIN"}, with_author


async def _listing_names(kit: Kit, **filters: Any) -> list[str]:  # noqa: ANN401
    """Every row of Arjun's flat listing of the Collection, by name, under ``filters`` (one page)."""
    hub = KnowledgeHubService(logger, kit.provider, _Config())
    with kit.scope(kit.org_a):
        page = await hub.get_nodes(
            user_id=f"tok-{kit.id('arjun')}", org_id=kit.org_a, limit=100, sort_by="name", sort_order="asc",
            parent_id=kit.id("kb"), parent_type="app", flattened=True, **filters,
        )
    assert page.success, page.error
    return [kit.name_of(item.id) for item in page.items]


async def check_linked_records_keep_to_the_dates(kit: Kit) -> None:
    """The opened record's linked records under a chat turn's dates: the dates are applied in the store's read, before its cut, so
    links outside them (AOUT, BOUT, which sort first) never fill the first page and hide the one inside (ZIN), and are never
    returned. Without dates the read is as before: every link, cut at the limit."""
    names = ("SRC", "AOUT", "BOUT", "ZIN")
    stamps = {"SRC": 5000, "AOUT": 100, "BOUT": 100, "ZIN": 5000}

    async def extra(k: Kit, without: frozenset[str]) -> None:
        g, i = k.provider, k.id
        k.extra_ids += [i(n) for n in names]
        with k.scope(k.org_a):
            await g.batch_upsert_nodes([
                {"_key": i(n), "orgId": k.org_a, "recordName": n, "recordType": "FILE", "origin": "CONNECTOR", "connectorName": "DRIVE",
                 "connectorId": i("app"), "externalRecordId": f"ext-{i(n)}", "mimeType": "application/pdf", "indexingStatus": "COMPLETED",
                 "virtualRecordId": f"v-{i(n)}", "sizeInBytes": 5, "version": 1, "sourceCreatedAtTimestamp": ts, "sourceLastModifiedTimestamp": ts,
                 "createdAtTimestamp": ts, "updatedAtTimestamp": ts}
                for n, ts in stamps.items()
            ], RECS)
            await g.batch_create_edges([_e((RECS, i(n)), (GROUPS, i("g"))) for n in names], CollectionNames.BELONGS_TO.value)
            await g.batch_create_edges([_e((RECS, i("SRC")), (RECS, i(n)), relationshipType="LINKED_TO") for n in ("AOUT", "BOUT", "ZIN")],
                                       CollectionNames.RECORD_LINKS.value)
            await g.batch_create_edges([_e((USERS, i(u)), (RECS, i(n)), type="USER", role="READER") for n in names for u in A_USERS],
                                       CollectionNames.PERMISSION.value)

    await load(kit, extra=extra)
    with kit.scope(kit.org_a):
        async def linked(**dates: Any) -> list[str]:  # noqa: ANN401
            got = await kit.provider.get_linked_records(kit.id("SRC"), kit.org_a, kit.id("arjun"), ["LINKED_TO"], limit=1, **dates)
            return [kit.name_of(r["id"]) for r in got]
        assert await linked(created_at={"gte": 4000, "lte": 6000}) == ["ZIN"]
        assert await linked(updated_at={"gte": 4000}) == ["ZIN"]
        assert await linked(created_at={"lte": 3000}) in (["AOUT"], ["BOUT"])
        assert await linked(created_at={"gte": 7000}) == []
        undated = await kit.provider.get_linked_records(kit.id("SRC"), kit.org_a, kit.id("arjun"), ["LINKED_TO"], limit=10)
        assert sorted(kit.name_of(r["id"]) for r in undated) == ["AOUT", "BOUT", "ZIN"]


async def check_record_rows_carry_people(kit: Kit) -> None:
    """TS-KH-05: in the flat listing of the Drive, each record row carries its Author and Last modified by (the viewer's
    own user marked); the folder F1 carries neither despite its edge, nor does any group row. CREATED_BY is not
    authorship (K1), and a person or user of org B is never shown (X1, X2). K2, which Arjun cannot read, is not listed."""
    await load(kit)
    hub = KnowledgeHubService(logger, kit.provider, _Config())
    with kit.scope(kit.org_a):
        page = await hub.get_nodes(user_id=f"tok-{kit.id('arjun')}", org_id=kit.org_a, parent_id=kit.id("app"), parent_type="app",
                                   flattened=True, limit=100, sort_by="name", sort_order="asc")
    assert page.success, page.error

    def shown(person: Any) -> tuple[str | None, bool] | None:  # noqa: ANN401
        return None if person is None else (person.name, person.isCurrentUser)

    records = {kit.name_of(item.id): (shown(item.author), shown(item.lastModifiedBy)) for item in page.items if item.nodeType == "record"}
    others = {kit.name_of(item.id): (shown(item.author), shown(item.lastModifiedBy)) for item in page.items if item.nodeType != "record"}
    priya = ("Priya Patel", False)
    assert records == {
        "P1": (priya, ("Arjun Rao", True)),
        "P2": (("Lena Berg", False), None),
        "K1": (None, None),
        "X1": (None, None),
        "X2": (None, None),
        **{f"Q{i}": (priya, None) for i in range(1, 6)},
    }, records
    assert set(others.values()) <= {(None, None)}, others


async def check_depth_bounded_author_search_from_the_root(kit: Kit) -> None:
    """The agent's listing shape (a depth bound from the root, typed records, one connector): depth 1 reaches the Apps
    alone, so an Author filter lists nothing and the store is not asked for a walk of zero hops; deeper bounds list the
    authored records within reach."""
    await load(kit)
    hub = KnowledgeHubService(logger, kit.provider, _Config())
    got = {}
    for depth in (1, 3):
        with kit.scope(kit.org_a):
            page = await hub.get_nodes(
                user_id=f"tok-{kit.id('arjun')}", org_id=kit.org_a, page=1, limit=20, connector_ids=[kit.id("app")],
                flattened=depth > 1, depth=depth, include_typed_records=True, author_ids=[kit.id("priya")],
            )
        assert page.success, (depth, page.error)
        got[depth] = sorted(kit.name_of(item.id) for item in page.items)
    assert got == {1: [], 3: sorted(PRIYA_AUTHORED - {"C1"})}, got


async def check_author_ids_and_other_filters(kit: Kit) -> None:
    """TS-KH-02: AND with type, size, connector and origin, in All records (the Drive) and Collections."""
    await load(kit)
    priya = [kit.id("priya")]
    assert await listing(kit, "arjun", author_ids=priya, record_types=["WEBPAGE"]) == ["P1"]
    assert sorted(await listing(kit, "arjun", author_ids=priya, size={"gte": 30, "lte": None})) == ["Q3", "Q4", "Q5"]
    assert sorted(await listing(kit, "arjun", author_ids=priya, connector_ids=[kit.id("app")])) == sorted(PRIYA_AUTHORED - {"C1"})
    assert await listing(kit, "arjun", author_ids=priya, origins=["COLLECTION"]) == ["C1"]
    assert await listing(kit, "arjun", author_ids=priya, indexing_status=["FAILED"]) == []


async def check_paging_returns_each_match_once(kit: Kit) -> None:
    """TS-KH-03: pages of two, by cursor: every match once, the cursor carrying the filter."""
    await load(kit)
    rows = await listing(kit, "arjun", author_ids=[kit.id("priya")], limit=2)
    assert sorted(rows) == sorted(PRIYA_AUTHORED) and len(rows) == len(set(rows))


async def check_unknown_or_foreign_id_lists_nothing(kit: Kit) -> None:
    """TS-ISO-01, 02, 08: org B's user, org B's same-email person and a made-up id all list nothing, the same way."""
    await load(kit)
    for foreign in (kit.id("sam"), kit.id("priya_b"), f"made-up-{kit.run}", "0b9a4f1e-2c3d-4e5f-8a9b-0c1d2e3f4a5b"):
        assert await listing(kit, "arjun", author_ids=[foreign]) == [], foreign


async def check_unreadable_record_never_decides(kit: Kit) -> None:
    """TS-ISO-04 and the unreadable-records property: Mei's private K2 makes Mei match nothing for Arjun and appear in no option;
    both answers are those of the same world with K2 deleted."""
    await load(kit)
    seen = (await listing(kit, "arjun", author_ids=[kit.id("mei")]), await listing(kit, "arjun", author_ids=[kit.id("priya")]),
            await options(kit, "arjun"))
    assert seen[0] == []
    assert await listing(kit, "mei", author_ids=[kit.id("mei")]) == ["K2"]
    bare = kit.twin()
    await load(bare, without=frozenset(UNREADABLE_TO_ARJUN))
    assert (await listing(bare, "arjun", author_ids=[bare.id("mei")]), await listing(bare, "arjun", author_ids=[bare.id("priya")]),
            await options(bare, "arjun")) == seen


async def check_options_only_from_listable_records(kit: Kit) -> None:
    """TS-KH-04: people on records Arjun can read, by name; Mei (K2 only), org B's nodes and creators are absent."""
    await load(kit)
    assert await options(kit, "arjun") == [("LENA", False), ("PRIYA", False)]
    assert await options(kit, "mei") == [("MEI", True), ("LENA", False), ("PRIYA", False)]
    # The filter also asks for the org's other members, listed apart ("Other members", ``linked`` false): the caller
    # (no record of theirs is readable by them) and Mei, though no record Arjun can read links her. Org B's people
    # are never members here.
    assert await directory(kit, "arjun") == [("ARJUN", True), ("MEI", False)], await directory(kit, "arjun")


async def check_options_caller_first(kit: Kit) -> None:
    await load(kit)
    assert (await options(kit, "priya"))[0] == ("PRIYA", True)


async def check_store_outage_raises(kit: Kit, break_store: Callable[[], AbstractContextManager[object]]) -> None:
    """TS-ISO-09: a failing store fails the listing and the options; neither answers empty."""
    from fastapi import HTTPException

    await load(kit)
    hub = KnowledgeHubService(logger, kit.provider, _Config())
    with break_store(), kit.scope(kit.org_a):
        page = await hub.get_nodes(user_id=f"tok-{kit.id('arjun')}", org_id=kit.org_a, author_ids=[kit.id("priya")],
                                   include=["availableFilters"], flattened=True)
    assert page.success is False and page.items == []
    with break_store():
        try:
            await options(kit, "arjun")
        except HTTPException as exc:
            assert exc.status_code == 503
        else:
            raise AssertionError("the options answered while the store was down")


# ---- fix round 1: scale past the stores' bounds, a connected app's limit, the listing's own rule, generated worlds ----

PAST_COUNT_SCAN = 510      # more unreadable matches than any count or first scan window reads


async def check_unreadable_matches_past_every_cap(kit: Kit) -> None:
    """Review R1-1: Mei authored PAST_COUNT_SCAN records Arjun cannot read, sorting before the three he can. Every page, total,
    ``totalCapped``, ``hasNext`` and count is that of the same world with those records deleted, under the store's own bounds
    and with each of them set low, from the root and from the app (asked to browse: an Author filter searches)."""
    unread = [Rec(f"A{n:04d}", [("AUTHORED_BY", "mei")], ("mei",)) for n in range(PAST_COUNT_SCAN)]
    shown = [Rec(f"ZR{n}", [("AUTHORED_BY", "mei")], A_USERS) for n in range(3)]

    async def extra(k: Kit, without: frozenset[str]) -> None:
        await add_records(k, [r for r in unread + shown if r.name not in without])

    await load(kit, extra=extra)
    bare = kit.twin()
    await load(bare, without=frozenset(UNREADABLE_TO_ARJUN | {r.name for r in unread}), extra=extra)
    for caps in (contextlib.nullcontext, *kit.low_caps):
        with caps():
            for ask in ({"limit": 2}, {"limit": 100}, {"limit": 2, "parent": "app", "flattened": False}):
                got = await snapshot(kit, "arjun", author_ids=[kit.id("mei")], **ask)
                want = await snapshot(bare, "arjun", author_ids=[bare.id("mei")], **ask)
                assert got == want, (caps, ask)
                assert sorted(rows_of(got)) == ["ZR0", "ZR1", "ZR2"], (caps, ask)
    first = (await snapshot(kit, "arjun", author_ids=[kit.id("mei")], limit=100))[0]
    assert first[1:4] == (3, False, False)
    assert len(await listing(kit, "mei", author_ids=[kit.id("mei")])) == PAST_COUNT_SCAN + 4      # K2 too: the records exist


async def check_options_keep_to_whole_apps_of_a_limit(kit: Kit) -> None:
    """Review R1-2: Zed's only record is B1 in a second app Arjun can read. A connected app limited to the Drive, listing the
    Drive, is offered the people of the world without the second app; Zed is offered without the limit, and inside the
    second app, but not inside the Drive (the options keep to the open app)."""
    async def extra(k: Kit, without: frozenset[str]) -> None:
        await add_people(k, [("zed", USERS, "a")])
        if "B1" not in without:
            await add_app(k, "jira", "gj")
            await add_records(k, [Rec("B1", [("AUTHORED_BY", "zed")], A_USERS, group="gj")])

    await load(kit, extra=extra)
    bare = kit.twin()
    await load(bare, without=frozenset({"B1"}), extra=extra)
    assert ("ZED", False) in await options(kit, "arjun")
    assert ("ZED", False) in await options(kit, "arjun", parent="jira")
    assert ("ZED", False) not in await options(kit, "arjun", parent="app")
    # The members list is the org's, not the open app's: inside the Drive Zed is no option from a record (above) but is
    # still listed under "Other members", as are Arjun and Mei; inside the second app Zed is an option and not a member row.
    in_drive = [("ARJUN", True), ("MEI", False), ("ZED", False)]
    assert await directory(kit, "arjun", parent="app") == in_drive, await directory(kit, "arjun", parent="app")
    assert ("ZED", False) not in await directory(kit, "arjun", parent="jira")
    to_drive = {"apps": ["app"], "recordGroups": [], "records": []}
    for parent in ("app", None):
        got = await options(kit, "arjun", parent=parent, knowledge_limit=to_drive)
        assert got == await options(bare, "arjun", parent=parent) == [("LENA", False), ("PRIYA", False)], parent
        # An app's token without the user scope is given no members list.
        assert await directory(kit, "arjun", parent=parent, knowledge_limit=to_drive) == [], parent


async def check_hidden_and_internal_records_alike(kit: Kit) -> None:
    """Review R1-3: a record under a group hiding its children (H1, Hana's) and an internal record (I1, Ivy's), both readable,
    are not listed under their author. The options come from ``GET /search/people`` (every record the caller can read,
    as the composer's filter), so they may offer Hana and Ivy; either way they equal the world's without H1 and I1 or
    with them, never a person the caller cannot read."""
    async def extra(k: Kit, without: frozenset[str]) -> None:
        await add_people(k, [("hana", USERS, "a"), ("ivy", USERS, "a")])
        await add_app(k, "app", "h", hide=True)
        await add_records(k, [r for r in (Rec("H1", [("AUTHORED_BY", "hana")], A_USERS, group="h"),
                                          Rec("I1", [("AUTHORED_BY", "ivy")], A_USERS, internal=True)) if r.name not in without])

    await load(kit, extra=extra)
    for who in ("hana", "ivy"):
        assert await listing(kit, "arjun", author_ids=[kit.id(who)]) == [], who
    names = {name for name, _ in await options(kit, "arjun")}
    assert names <= {"HANA", "IVY", "PRIYA", "LENA"}, names
    print(f"hidden and internal: options={sorted(names)}")


def _generated(seed: int) -> tuple[list[tuple[str, str, str]], list[Rec], dict[str, set[str]]]:
    """A random world: extra people (org A users and a person, org B's), records of org A and of org B with random authors
    (author and non-author edges, other-org people too), readers, internal records and a group hiding its children. Also
    the oracle: author name -> the records Arjun can list that the author authored."""
    rnd = random.Random(seed)
    people = [(f"u{n}", USERS, "a") for n in range(4)] + [("p0", PEOPLE, "a"), ("gone", USERS, "a"), ("b0", USERS, "b"), ("pb", PEOPLE, "b")]
    a_people = ["priya", "mei", "arjun", "lena", "u0", "u1", "u2", "u3", "p0", "gone"]
    foreign = ["b0", "pb", "priya_b", "sam"]
    recs: list[Rec] = []
    for n in range(24):
        authors = [(rnd.choice(["AUTHORED_BY", "AUTHORED_BY", "CREATED_BY", "LAST_MODIFIED_BY"]), p)
                   for p in rnd.sample(a_people + foreign, rnd.randint(0, 3))]
        readers = tuple(u for u in A_USERS if rnd.random() < (0.6 if u == "arjun" else 0.5))
        recs.append(Rec(f"G{n:02d}", authors, readers, group="h" if rnd.random() < 0.15 else "g",
                        kind=rnd.choice(["FILE", "WEBPAGE"]), size=rnd.randint(1, 90), internal=rnd.random() < 0.1))
    recs += [Rec(f"BR{n}", [("AUTHORED_BY", rnd.choice(["b0", "pb", "priya"]))], (), group="gb", org="b") for n in range(6)]
    listed: dict[str, set[str]] = {}
    for r in recs:
        if r.org == "a" and "arjun" in r.readers and not r.internal and r.group == "g":
            for edge, p in r.authors:
                if edge == "AUTHORED_BY" and p in a_people and p != "gone":
                    listed.setdefault(p, set()).add(r.name)
    return people, recs, listed


def fresh_seed() -> int:
    """A new seed per run (printed in each failure), or KH_AUTHOR_SEED to replay one."""
    return int(os.environ.get("KH_AUTHOR_SEED") or time.time_ns() % 1_000_000_007)


async def check_generated_world(kit: Kit, seed: int) -> None:
    """Review R1-4, the unreadable-records property on a generated world: for every author id (org A people, a removed member, org B's
    people, a made-up id), one at a time and in sets, the whole answer (pages, totals, counts, echo) and the options equal those
    of the same world with every record Arjun cannot read deleted (org B's records included); the rows are the oracle's."""
    people, recs, listed = _generated(seed)
    unreadable = frozenset(r.name for r in recs if r.org == "b" or "arjun" not in r.readers)

    async def extra(k: Kit, without: frozenset[str]) -> None:
        await add_people(k, people)
        await add_app(k, "app", "h", hide=True)
        await add_app(k, "app_b", "gb", org="b", users=("sam",))
        await add_records(k, [r for r in recs if r.name not in without])
        with k.scope(k.org_a):      # a removed member: their user is deleted, their author edges stay where the store keeps them
            await k.provider.delete_nodes([k.id("gone")], USERS)
        k.people_a.discard(k.id("gone"))

    await load(kit, extra=extra)
    bare = kit.twin()
    await load(bare, without=unreadable | UNREADABLE_TO_ARJUN, extra=extra)
    names = ["priya", "mei", "arjun", "lena", "u0", "u1", "u2", "u3", "p0", "gone", "b0", "pb", "priya_b", "sam"]
    rnd = random.Random(seed + 1)
    asks: list[list[str]] = [[n] for n in names] + [rnd.sample(names, 3) for _ in range(3)] + [names[:10]]
    for ask in asks:
        got = await snapshot(kit, "arjun", author_ids=[kit.id(n) for n in ask] + [f"made-up-{kit.run}"])
        want = await snapshot(bare, "arjun", author_ids=[bare.id(n) for n in ask] + [f"made-up-{bare.run}"])
        assert got == want, (seed, ask)
        fixed = {"priya": PRIYA_AUTHORED, "lena": {"P2"}}
        expected = set().union(*(listed.get(n, set()) | fixed.get(n, set()) for n in ask))
        assert sorted(rows_of(got)) == sorted(expected), (seed, ask)
        assert got[0][1] == len(expected) and got[0][2] is False, (seed, ask)
    assert await options(kit, "arjun") == await options(bare, "arjun"), seed


HIDDEN_UNREAD = 6       # more than a patched hidden-row bound; a Slack workspace's private messages stand in for them at scale


async def check_options_ignore_hidden_unreadable_rows(kit: Kit) -> None:
    """Review R2-1: a second app's group hides its children, and holds HIDDEN_UNREAD records only Mei can read (private channel
    messages). Arjun's root listing with the Author options, under the store's hidden-row bound set below them, answers as the
    world with those records deleted: the same rows, totals and options, and no error."""
    secret = [Rec(f"S{n}", [("AUTHORED_BY", "mei")], ("mei",), group="hj") for n in range(HIDDEN_UNREAD)]

    async def extra(k: Kit, without: frozenset[str]) -> None:
        await add_app(k, "jira", "hj", hide=True)
        await add_records(k, [r for r in secret if r.name not in without])

    await load(kit, extra=extra)
    bare = kit.twin()
    await load(bare, without=frozenset(r.name for r in secret), extra=extra)

    async def root(k: Kit) -> tuple[Any, ...]:
        hub = KnowledgeHubService(logger, k.provider, _Config())
        with k.scope(k.org_a):
            page = await hub.get_nodes(user_id=f"tok-{k.id('arjun')}", org_id=k.org_a, include=["availableFilters", "counts"], limit=5,
                                       sort_by="name", sort_order="asc")
        assert page.success, (page.errorCode, page.error)
        return ([k.name_of(i.id) for i in page.items], page.pagination.totalItems, page.pagination.hasNext,
                await options(k, "arjun"))

    with kit.hidden_cap():
        got, want = await root(kit), await root(bare)
    assert got == want, (got, want)
    assert got[0] and got[3], got      # the root lists the apps, and Priya and Lena are offered: the comparison is not of two empty answers


async def check_listing_ignores_hidden_unreadable_rows(kit: Kit) -> None:
    """Review R3-1: a second app's group hides its children and holds HIDDEN_UNREAD records by Priya that only Mei can read
    (private channel messages), beside a readable record by Priya in a group that hides nothing (J1) and a readable one under
    the hider (H2). Under the hidden-row bound set below the unreadable rows, Arjun's root Author search, the app's browse, its
    flatten and its Author-filtered flatten answer as the world with those records deleted: the same pages, totals and counts,
    and no error. Which rows a hider hides is decided per row, so no count of unreadable rows can refuse a listing."""
    secret = [Rec(f"S{n}", [("AUTHORED_BY", "priya")], ("mei",), group="hj") for n in range(HIDDEN_UNREAD)]

    async def extra(k: Kit, without: frozenset[str]) -> None:
        await add_app(k, "jira", "hj", hide=True)
        await add_app(k, "jira", "jv")
        await add_records(k, [r for r in (*secret, Rec("J1", [("AUTHORED_BY", "priya")], A_USERS, group="jv"),
                                          Rec("H2", [("AUTHORED_BY", "priya")], A_USERS, group="hj")) if r.name not in without])

    await load(kit, extra=extra)
    bare = kit.twin()
    await load(bare, without=frozenset(r.name for r in secret), extra=extra)

    async def views(k: Kit) -> dict[str, list[tuple[Any, ...]]]:
        priya = [k.id("priya")]
        return {"root author search": await snapshot(k, "arjun", author_ids=priya),
                "app browse": await snapshot(k, "arjun", author_ids=None, parent="jira", flattened=False),
                "app flatten": await snapshot(k, "arjun", author_ids=None, parent="jira", flattened=True),
                "app author flatten": await snapshot(k, "arjun", author_ids=priya, parent="jira", flattened=True)}

    with kit.hidden_cap():
        got, want = await views(kit), await views(bare)
    for view in want:
        assert got[view] == want[view], (view, got[view], want[view])
    for view in ("root author search", "app flatten", "app author flatten"):      # not a comparison of two empty answers
        assert "J1" in rows_of(got[view]) and "H2" not in rows_of(got[view]), (view, got[view])
