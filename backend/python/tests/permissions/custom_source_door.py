"""The door of custom sources, checked against a twin: the same world with the source typed as an ordinary connector. Closed,
every reader answers as the twin does less what belongs to the source; open, exactly as the twin. Store-neutral: a caller loads
the worlds and hands over the provider."""

from __future__ import annotations

import inspect
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from app.config.constants.arangodb import CollectionNames
from app.core.org_context import OrgContext, bind
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

from . import gen
from .graph import TS
from .model import Grant, Node, Parent, World
from .scenario import load_all

if TYPE_CHECKING:
    from .graph import Namespace

SOURCE_TYPE = "Custom Source"
USERS = CollectionNames.USERS.value
#: One per limit value: each takes another arm of every gate.
LIMITS = [(None, None), ("CREATOR", "APP_LEVEL"), ("ORG", "APP_LEVEL")]


def link_world(limit: str | None, model: str | None) -> World:
    """RULE-L11 (every link kind, from inside and outside the org, on a connector A and a connector B) with a record group
    nested in A's, so that a grant reaches a record two groups down."""
    base = next(s.final_world() for s in load_all() if s.id == "RULE-L11")
    base = base.with_node(replace(base.node("A"), access_limit=limit, model=model))
    nested = (Node("d2", "group", connector="A", rule="OPEN", parents=(Parent("d"),), belongs=("A",), inherits=("d",)),
              Node("n2", "record", connector="A", rule="OPEN", parents=(Parent("d2"),), inherits=("d2",), vrid="nested"))
    return replace(base, nodes=(*base.nodes, *nested), grants=(*base.grants, Grant("u_rg", "d2")))


def generated_worlds() -> list[World]:
    """A few generated worlds: groups inside groups, inheritance and restricted nodes the hand-written one has no shape for."""
    return [w for kind in sorted(gen.GENERATORS) for w in gen.generate(kind, gen.seeds()[0], 3, access_limits=False)]


def as_custom(world: World, apps: set[str]) -> World:
    return replace(world, nodes=tuple(replace(n, app_type=SOURCE_TYPE) if n.id in apps else n for n in world.nodes))


def source_apps(world: World) -> set[str]:
    """The apps a test turns into custom sources: A of the link world, every one but a knowledge base of a generated one."""
    apps = [n for n in world.nodes if n.kind == "app" and n.app_type != "KB"]
    return {"A"} if any(n.id == "A" for n in apps) else {n.id for n in apps}


def belonging(world: World, apps: set[str]) -> set[str]:
    return apps | {n.id for n in world.nodes if n.connector in apps}


def without(world: World, apps: set[str]) -> World:
    """The world in which the sources were never connected: none of their nodes, and nothing that names one."""
    gone = belonging(world, apps)
    nodes = tuple(
        replace(n, parents=tuple(p for p in n.parents if p.id not in gone), inherits=tuple(i for i in n.inherits if i not in gone),
                belongs=tuple(b for b in n.belongs if b not in gone))
        for n in world.nodes if n.id not in gone)
    return replace(world, nodes=nodes, grants=tuple(g for g in world.grants if g.node not in gone),
                   gates=tuple(g for g in world.gates if g.app not in gone),
                   links=tuple(k for k in world.links if k.connector not in gone))


class InOrg:
    """The provider, each call under the org of the world its ids name, as a request binds it: a comparison reads two."""

    def __init__(self, provider, spaces: list[Namespace]) -> None:
        self._p, self._spaces = provider, spaces

    def __getattr__(self, name: str):  # noqa: ANN204
        call = getattr(self._p, name)

        async def bound(*args: object, **kwargs: object) -> object:
            text = repr((args, kwargs))
            ns = next(s for s in self._spaces if f"{s.prefix}-" in text or s.org in text)
            with bind(OrgContext(ns.org, None, "job", "job:test", "t")):
                return await call(*args, **kwargs)
        return bound


async def link_org(provider, world: World, ns: Namespace) -> None:
    """The org's edge to each of its apps, which the connector lists require and the worlds do not write."""
    edges = [{"from_id": ns.org_node, "from_collection": CollectionNames.ORGS.value, "to_id": ns.id(n.id),
              "to_collection": CollectionNames.APPS.value, "createdAtTimestamp": TS}
             for n in world.nodes if n.kind == "app" and n.org is None]
    await provider.batch_create_edges(edges, CollectionNames.ORG_APP_RELATION.value)


#: One closed state for the generated worlds, whose point is their shapes; the link world takes every state.
SHAPE_STATES = ("wrong", "open")
#: How the door is left. Every one but ``open`` is closed.
CLOSED = ("unset", "empty", "null", "wrong")
STATES = (*CLOSED, "open")
#: The generated worlds have some hundred records each: the record-details reader, one query per record, takes the first few.
DETAILS = 8


async def _never_written(provider, user: str) -> None:
    """The person as before their first push: no field at all, which a world of a custom source is not loaded as."""
    assert await provider.update_node_fields_if_match(user, USERS, {}, {"userId": user}, unset=("pushOpenFor",))
    stored = await provider.get_document(user, USERS)
    assert stored.get("userId") == user and "pushOpenFor" not in stored, stored


async def set_door(provider, world: World, ns: Namespace, state: str) -> None:
    users = [ns.id(u) for u in world.users()]
    for i, user in enumerate(users):
        if state == "unset":
            await _never_written(provider, user)
            continue
        value = {"empty": "", "null": None, "wrong": users[(i + 1) % len(users)], "open": user}[state]
        await provider.update_node(user, USERS, {"pushOpenFor": value})


def _ids(ns: Namespace, ids) -> frozenset[str]:
    return frozenset(ns.local(str(i)) for i in ids)


def _keys(docs) -> list[str]:
    return [d.get("id") or d.get("_key") for d in docs or []]


async def key_answers(provider, world: World, ns: Namespace, user: str) -> dict[str, frozenset[str]]:
    """The readers that start from the person node's key."""
    nodes = [ns.id(n.id) for n in world.nodes]
    check = await provider.check_access(user, ns.org, node_ids=nodes)
    v3 = await provider.get_knowledge_hub_access_v3(user, ns.org)
    v2 = await provider.get_knowledge_hub_access_context_v2(user, ns.org)
    return {
        "check": _ids(ns, check.node_ids),
        "gated": _ids(ns, _keys(await provider.get_gated_apps(user, ns.org))),
        "hub": _ids(ns, v3["gated_app_ids"]),
        "hub_context": _ids(ns, v2["gated_app_ids"]),
        "user_apps": _ids(ns, _keys(await provider.get_user_apps(user))),
    }


async def answers(provider, world: World, ns: Namespace, viewer: str, apps: set[str]) -> dict[str, frozenset[str]]:
    """Everything each reader says ``viewer`` reaches, in the world's local ids."""
    user = ns.id(viewer)
    out = await key_answers(provider, world, ns, user)
    listed = await provider.get_accessible_virtual_record_ids(user, ns.org, raise_on_error=True)
    out["search"] = _ids(ns, listed.values())
    # Search names one record for each virtual id: which ids it lists is the answer, the record it names for one may differ.
    out["search_vrids"] = _ids(ns, listed.keys())
    # Every record the walks reach, of which search names the smallest of each virtual id, "whoever can open it".
    copies = await provider.get_accessible_virtual_record_copies(user, ns.org)
    out["search_copies"] = _ids(ns, [record for ids in copies.values() for record in ids])
    filtered, _ = await provider.record_filter_readable(
        user, ns.org, connector_ids=[ns.id(a) for a in sorted(apps)], filters=None, time_range=None, ceiling=1000)
    out["record_filter"] = _ids(ns, filtered)
    entity = await provider.get_entity_access_context(user, ns.org) or {}
    out["entity_apps"] = _ids(ns, _keys(entity.get("apps")))
    out["entity_groups"] = _ids(ns, entity.get("record_group_ids") or ())
    out["containers"] = _ids(ns, (await provider.get_accessible_containers(user, ns.org)).app_ids)
    out["details"] = frozenset([
        n.id for n in [n for n in world.nodes if n.kind == "record"][:DETAILS]
        if await provider.check_record_access_with_details(user, ns.org, ns.id(n.id)) is not None])
    collection = CollectionNames.APPS.value
    mine = await provider.get_user_connector_instances(
        collection=collection, user_id=user, org_id=ns.org, team_scope="team", personal_scope="personal", apply_access_limit=True)
    out["instances"] = _ids(ns, _keys(mine))
    for name, scope, limited in (("list", None, True), ("list_unlimited", None, False), ("team_list", "team", True)):
        page, _ = await provider.get_filtered_connector_instances(
            collection=collection, edge_collection=CollectionNames.ORG_APP_RELATION.value, org_id=ns.org, user_id=user,
            scope=scope, limit=1000, is_admin=False, apply_access_limit=limited)
        out[name] = _ids(ns, _keys(page))
    return out


def _unread_names(world: World, got: dict, reference: dict, *, exact: bool) -> set[str]:
    """The records search names that the viewer may not read. A store whose list is ``exact`` names none, and none names one of an
    app-level connector. Otherwise the list is what retrieval then checks record by record, and only the very records that the walks of
    the ``reference`` world reach for this viewer may be among them."""
    whole = {n.id for n in world.nodes if n.kind == "app" and (n.access_limit or n.opens and n.app_type != "KB")}    # limited or not
    listed = set() if exact else reference["search_copies"] - {n.id for n in world.nodes if n.connector in whole}
    return got["search"] - got["check"] - listed


def _closed_findings(world: World, apps: set[str], got: dict, twin: dict, absent: dict, *, exact: bool = True) -> list[str]:
    """``absent``: what each reader answers the viewer in the world ``without`` the sources; ``twin``: with them as ordinary ones.
    A closed source answers as if it were not there: nothing of it, and of everything else neither more nor less than that."""
    hidden = belonging(world, apps)
    found = []
    for reader, seen in got.items():
        if reader == "record_filter":       # asked of the source alone
            if seen:
                found.append(f"{reader}: {sorted(seen)}")
            continue
        if leaked := seen & hidden:
            found.append(f"{reader}: leaks {sorted(leaked)}")
        there = absent[reader]
        if reader == "search":              # it may name another copy of a virtual id: which ids it lists is judged by search_vrids
            if unread := _unread_names(world, got, absent, exact=exact) - hidden:
                found.append(f"{reader}: names {sorted(unread)}, which the viewer may not read")
            there = there | absent["search_copies"]
        elif lost := there - seen:
            found.append(f"{reader}: loses {sorted(lost)}, there without the source")
        if extra := seen - hidden - there:
            found.append(f"{reader}: adds {sorted(extra)}, not there without the source")
    if exact:                               # such a store lists every record the viewer may open, whatever its walks do elsewhere
        open_here = {n.vrid or f"v-{n.id}" for n in world.nodes if n.kind == "record" and n.id in got["check"]}
        if unlisted := (open_here - got["search_vrids"]) & twin["search_vrids"]:
            found.append(f"search_vrids: leaves out {sorted(unlisted)}, which the viewer may open")
    return found


async def door_findings(
        provider, world: World, custom_ns: Namespace, twin_ns: Namespace, absent_ns: Namespace, states: tuple[str, ...] = STATES,
        *, exact: bool = True) -> list[str]:
    """Every disagreement over every viewer and door state. ``custom_ns`` holds ``as_custom(world, ...)``, ``twin_ns`` the
    world as it is, ``absent_ns`` the one ``without`` the sources; the caller has linked each to its org and binds nothing that
    the provider needs per call. ``exact``: see ``_unread_names``."""
    apps = source_apps(world)
    custom = as_custom(world, apps)
    found: list[str] = []
    # the twin is no custom source, so no door state changes what it answers
    twins = {viewer: await answers(provider, world, twin_ns, viewer, apps) for viewer in world.users()}
    # asked for the ids of the whole world, so that every reader is asked the same
    absent = {viewer: await answers(provider, world, absent_ns, viewer, apps) for viewer in world.users()}
    for state in states:
        await set_door(provider, custom, custom_ns, state)
        for viewer in world.users():
            got = await answers(provider, custom, custom_ns, viewer, apps)
            twin = twins[viewer]
            if state == "open":
                bad = [f"{r}: {sorted(got[r])} not {sorted(twin[r])}" for r in got if got[r] != twin[r] and r != "search"]
                if unread := _unread_names(world, got, twin, exact=exact):
                    bad.append(f"search: names {sorted(unread)}, which the viewer may not read")
            else:
                bad = _closed_findings(world, apps, got, twin, absent[viewer], exact=exact)
            found += [f"{state} {viewer} {b}" for b in bad]
    # A node that names no account is closed even where the two empty values are equal (``userId`` is never stored null).
    for viewer in world.users():
        user = custom_ns.id(viewer)
        await provider.update_node(user, USERS, {"userId": "", "pushOpenFor": ""})
        got = await key_answers(provider, custom, custom_ns, user)
        found += [f"empty userId {viewer} {r}: leaks {sorted(s & belonging(world, apps))}"
                  for r, s in got.items() if s & belonging(world, apps)]
        await provider.update_node(user, USERS, {"userId": user, "pushOpenFor": user})
    return found


def reaches_something(world: World, twin: dict[str, frozenset[str]]) -> bool:
    return bool(twin["check"] & belonging(world, source_apps(world)))


# ---------------------------------------------------------------- every provider method that takes a user


@dataclass(frozen=True)
class _Asked:
    """What a swept read is asked with: the person, and targets that all belong to the source."""

    user: str
    org: str
    app: str
    group: str
    record: str
    records: list[str]
    vrids: list[str]
    nodes: list[str]


Read = Callable[[object, _Asked], Awaitable[object]]
async def _root_nodes(p: object, a: _Asked) -> object:
    """As the listing asks: of the apps the gate let the person into."""
    gated = [d.get("_key") or d.get("id") for d in await p.get_gated_apps(a.user, a.org)]
    return await p.get_knowledge_hub_root_nodes_v2(a.user, a.org, gated, 100)


async def _filter_access(p: object, a: _Asked) -> object:
    access = dict(await p.record_filter_access(a.user, a.org, a.app) or {})
    probe = dict(access.pop("probe", None) or {})
    probe.pop("connector_id", None)      # the connector that was asked about
    return access, probe


_APPS = CollectionNames.APPS.value
_ORG_APP = CollectionNames.ORG_APP_RELATION.value


def _each_node(call: Callable[[object, _Asked, str], Awaitable[object]]) -> Read:
    async def every(p: object, a: _Asked) -> list[object]:
        return [await call(p, a, n) for n in (a.app, a.group, a.record)]
    return every


#: Reads that name nothing of the source even while it is open, and why the closed check of each still means something.
QUIET: frozenset[str] = frozenset()

#: Each must show something of the source while the door is open (``QUIET`` aside), and nothing of it while closed.
READS: dict[str, Read] = {
    "check_access": lambda p, a: p.check_access(a.user, a.org, node_ids=a.nodes),
    "check_record_access_with_details": lambda p, a: p.check_record_access_with_details(a.user, a.org, a.record),
    "filter_accessible_record_ids": lambda p, a: p.filter_accessible_record_ids(a.records, a.user, a.org),
    "filter_accessible_virtual_record_ids": lambda p, a: p.filter_accessible_virtual_record_ids(a.vrids, a.user, a.org),
    "filter_nodes_with_permission_role": lambda p, a: p.filter_nodes_with_permission_role(
        [{"id": i, "type": "record"} for i in a.records], a.user, a.org),
    "get_accessible_connector_types": lambda p, a: p.get_accessible_connector_types(a.user, a.org),
    "get_accessible_containers": lambda p, a: p.get_accessible_containers(a.user, a.org),
    "get_accessible_virtual_record_copies": lambda p, a: p.get_accessible_virtual_record_copies(a.user, a.org),
    "get_accessible_virtual_record_ids": lambda p, a: p.get_accessible_virtual_record_ids(a.user, a.org, raise_on_error=True),
    "get_entity_access_context": lambda p, a: p.get_entity_access_context(a.user, a.org),
    "get_filtered_connector_instances": lambda p, a: _both(lambda limited: p.get_filtered_connector_instances(
        _APPS, _ORG_APP, a.org, a.user, limit=1000, apply_access_limit=limited)),
    "get_gated_apps": lambda p, a: p.get_gated_apps(a.user, a.org),
    "get_knowledge_hub_access_context_v2": lambda p, a: p.get_knowledge_hub_access_context_v2(a.user, a.org),
    "get_knowledge_hub_access_v3": lambda p, a: p.get_knowledge_hub_access_v3(a.user, a.org),
    "get_knowledge_hub_breadcrumbs": _each_node(lambda p, a, n: p.get_knowledge_hub_breadcrumbs(n, a.user, a.org)),
    "get_knowledge_hub_filter_options": lambda p, a: p.get_knowledge_hub_filter_options(a.user, a.org, raise_on_error=True),
    "get_knowledge_hub_node_access": _each_node(
        lambda p, a, n: p.get_knowledge_hub_node_access(n, a.user, a.org, ["application/vnd.folder"])),
    "get_knowledge_hub_root_nodes_v2": lambda p, a: _root_nodes(p, a),
    "get_linked_records": lambda p, a: p.get_linked_records(a.record, a.org, a.user, ["LINKED_TO"]),
    "get_user_apps": lambda p, a: p.get_user_apps(a.user),
    "get_user_connector_instances": lambda p, a: _both(lambda limited: p.get_user_connector_instances(
        _APPS, a.user, a.org, "team", "personal", apply_access_limit=limited)),
    "record_filter_access": lambda p, a: _filter_access(p, a),
    "record_filter_readable": lambda p, a: p.record_filter_readable(
        a.user, a.org, connector_ids=[a.app], filters=None, time_range=None, ceiling=1000),
}

#: The others that take a user, and why the sweep does not ask them.
NO_CALLER = ("get_connector_instances_with_filters", "get_knowledge_hub_connector_grants")
NOT_SWEPT = {
    **dict.fromkeys(
        ("add_user_to_all_team", "apply_verified_user_email", "create_kb_permissions", "delete_agent", "delete_agent_template",
         "delete_record", "delete_record_by_external_id", "migrate_person_to_user", "reindex_record_group_records",
         "reindex_single_record", "remove_user_access_to_connector", "remove_user_access_to_record", "set_directory_link",
         "update_agent", "update_agent_template", "update_kb_permission"),
        "writes; who may call one is decided by a swept read or by an administrator's role"),
    **dict.fromkeys(
        ("check_agent_permission", "get_all_agent_templates", "get_all_agents", "get_template"),
        "agents and templates, which belong to no connector"),
    **dict.fromkeys(
        ("get_knowledge_base", "get_user_kb_permission", "list_user_knowledge_bases", "validate_folder_for_upload"),
        "Collections only; a custom source is none"),
    **dict.fromkeys(("get_artifact_detail", "get_artifact_details", "list_accessible_artifacts"), "artifacts of conversations, not of a connector"),
    **dict.fromkeys(("get_team_users", "get_team_with_users", "get_user_team_roles", "get_user_teams"), "teams and their members"),
    **dict.fromkeys(
        ("get_knowledge_hub_connector_page_v3", "name_knowledge_hub_parents", "kh_pages_read_grants", "kh_warm_flat_reads"),
        "given the access the caller read with a swept method (get_knowledge_hub_access_v3 and the gate)"),
    "get_permitted_entity_records": "weighs the connectors the caller lists from get_entity_access_context",
    "get_record_by_conversation_index": "asks for an OWNER grant, and only the two Outlook connectors call it",
    "get_user_by_user_id": "the person node itself",
    "close_push_doors": "the write that closes doors; it answers a count",
    "get_knowledge_hub_context_permissions": "role and flags, no name or id; asked about a node the listing has already opened",
    **dict.fromkeys(
        ("get_records_by_parent_record", "get_records_by_record_group"),
        "listed for a sync or a reindex by connector; no caller names a person (tested), and on Neo4j and ArangoDB the "
        "person filter these take weighs neither the gate nor the door"),
    "get_ref_access": "documents a Collection upload links; a custom source's record makes a document readable to nobody",
    "get_user_directory_groups": "names of groups; a custom source takes none (groups_not_supported). With groups it needs the door",
    **dict.fromkeys(NO_CALLER, "answers before any gate and nothing outside the store calls it"),
    "get_user_granted_records": "direct grants as a sync reads them; its one route serves per-user connector types only",
    **dict.fromkeys(("get_graph_user_keys_by_mongo_user_ids", "get_graph_user_keys_by_mongo_user_ids_all_orgs"),
                    "ids of person nodes"),
    **dict.fromkeys(("get_kb_permissions", "remove_kb_permission"), "Collections only; a custom source is none"),
    **dict.fromkeys(("delete_team_member_edges", "get_team_owner_removal_info", "get_team_permissions_and_owner_count"),
                    "teams and their members"),
    "check_connector_name_exists": "answers whether a name is taken, to whoever is naming a connector",
    "check_connector_name_uniqueness": "the same",
    "count_connector_instances_by_scope": "a number, to whoever may add a connector",
}

async def add_links(provider, world: World, ns: Namespace) -> None:
    """A link between two records of the source, which no permission world writes."""
    mine = [n for n in world.nodes if n.kind == "record" and n.connector in source_apps(world)]
    one, other = sorted(mine, key=lambda n: n.id != "n2")[:2]
    records = CollectionNames.RECORDS.value
    await provider.batch_create_edges([{
        "from_id": ns.id(one.id), "from_collection": records, "to_id": ns.id(other.id), "to_collection": records,
        "relationshipType": "LINKED_TO", "createdAtTimestamp": TS, "updatedAtTimestamp": TS,
    }], CollectionNames.RECORD_LINKS.value)


def sweep_world() -> World:
    """The link world with its connector A as a custom source."""
    return as_custom(link_world(None, None), {"A"})


USER_PARAMETERS = ("user_id", "user_key", "requester_id", "creator_id", "user_ids", "user")


def methods_that_take_a_user() -> set[str]:
    return {
        name for name, method in vars(IGraphDBProvider).items()
        if inspect.isfunction(method) and not name.startswith("_")
        and set(inspect.signature(method).parameters) & set(USER_PARAMETERS)
    }


async def _both(ask: Callable[[bool], Awaitable[object]]) -> list[object]:
    return [await ask(True), await ask(False)]


def _named(answer: object, hidden: set[str]) -> list[str]:
    text = repr(answer)
    return sorted(h for h in hidden if re.search(re.escape(h) + r"(?![\w-])", text))


#: Per store, the reads it has no version of, so the interface's answer (None) stands even through an open door, and why
#: that hides nothing. A store that gets its own version turns this red.
NOT_IN_STORE = {
    "PostgresGraphProvider": {
        "record_filter_access": "a hint search may pass to check_access; without it check_access reads the grants itself, "
                                "and both check_access and record_filter_readable are swept",
    },
}


async def sweep_findings(provider, world: World, ns: Namespace) -> list[str]:
    """``world`` is custom (``as_custom``) and loaded. Every read, for every viewer, closed and open."""
    apps = source_apps(world)
    mine = belonging(world, apps)
    records = [n for n in world.nodes if n.kind == "record" and n.connector in apps]
    # A virtual id shared with a record of another connector is that record's too.
    elsewhere = {n.vrid for n in world.nodes if n.kind == "record" and n.id not in mine and n.vrid}
    hidden = {SOURCE_TYPE, SOURCE_TYPE.upper()} | {ns.id(n) for n in mine} | {ns.id(n.vrid or f"v-{n.id}") for n in records if n.vrid not in elsewhere}
    groups = [n for n in world.nodes if n.id == "d2"]
    records.sort(key=lambda n: n.id != "n2")       # the targets: the nested record, which has the link, and its group
    showed: set[str] = set()
    broken: dict[str, str] = {}
    found: list[str] = []
    store = type(getattr(provider, "_p", provider))
    for state in ("open", "unset", "wrong"):
        await set_door(provider, world, ns, state)
        for viewer in world.users():
            asked = _Asked(
                ns.id(viewer), ns.org, ns.id(sorted(apps)[0]), ns.id(groups[0].id), ns.id(records[0].id),
                [ns.id(n.id) for n in records], [ns.id(n.vrid or f"v-{n.id}") for n in records], [ns.id(n) for n in mine])
            for name, read in READS.items():
                try:
                    answer = await read(provider, asked)
                except Exception as error:      # a refusal names nothing; a read that always fails is caught below
                    broken[name] = f"{type(error).__name__}: {error}"[:200]
                    continue
                named = _named(answer, hidden)
                if state == "open":
                    showed |= {name} if named else set()
                elif named:
                    found.append(f"{state} {viewer} {name}: {named}")
    found += [f"{name}: shows nothing of the source even when open ({broken.get(name, 'empty')})"
              for name in READS if name not in showed | QUIET | set(NOT_IN_STORE.get(store.__name__, {}))]
    found += [f"{name}: {store.__name__} has its own version now; take it out of NOT_IN_STORE"
              for name in NOT_IN_STORE.get(store.__name__, {}) if getattr(store, name) is not getattr(IGraphDBProvider, name)]
    return found
