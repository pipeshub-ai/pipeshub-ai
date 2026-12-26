"""A person who belongs to two organizations has one user node in each, with the same userId. Every read that resolves the
asking user (or a user named in the request) must take the node of the request's organization, on Neo4j and ArangoDB.

The other organization's node is stored first, so a lookup by userId alone finds it. Each path below then answered with the
wrong person record: the other organization's email, a key that holds none of this organization's grants, or "not a user of
this org". (PostgreSQL reads every user in the ambient organization already, so it never had this flaw.)
"""

from __future__ import annotations

import logging
import uuid
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from app.api.routes.chatbot import (
    _attachment_caller,
    _org_user_keys,
    _records_owned_by,
    _resolve_user_keys,
    readable_for_reader,
)
from app.config.constants.arangodb import CollectionNames
from app.connectors.sources.localKB.handlers.kb_service import KnowledgeBaseService
from app.connectors.sources.localKB.handlers.knowledge_hub_service import (
    KnowledgeHubService,
)
from app.core.org_context import for_org
from app.models.entities import USER_EMAIL_PLACEHOLDER
from app.modules.retrieval.selection_scope import resolve_user_key
from app.services.artifact_registry.access import AccessPolicy
from app.services.artifact_registry.gallery import ArtifactGalleryService
from app.services.artifact_registry.models import Actor
from app.services.artifact_registry.sharing import ArtifactSharingService
from app.services.cache.interface import NoopAccessibleRecordsCache
from app.utils.cache_helpers import get_cached_user_info
from app.utils.chat_helpers import accessible_node_ids
from app.utils.pattern_match import _viewer_email_for

from .fixture_graph import _node, app, bt, ip, nr, perm, rec, rg, user_app
from .loaders import arango_shape, load_into_arango, load_into_neo4j

if TYPE_CHECKING:
    from collections.abc import Awaitable

pytestmark = pytest.mark.integration


@pytest.fixture(params=["arango", "neo4j"])
def provider(request: pytest.FixtureRequest) -> object:
    return request.getfixturevalue(f"{request.param}_provider")


async def _world(provider, neo4j_settings, arango_settings) -> dict:
    run = uuid.uuid4().hex[:8]
    w = {"graph": provider, "org": f"org-here-{run}", "other": f"org-there-{run}", "person": f"p-{run}",
         "here": f"here-{run}", "there": f"there-{run}", "kb": f"kb-{run}", "sharer": f"s-{run}",
         "app": f"app-{run}", "group": f"g-{run}", "record": f"r-{run}", "kb_there": f"kbt-{run}"}
    nodes = [
        # Stored first: a lookup by userId alone returns this node.
        _node("User", w["there"], orgId=w["other"], userId=w["person"], email=f"there-{run}@example.com", fullName="There",
              isActive=True),
        _node("User", w["here"], orgId=w["org"], userId=w["person"], email=f"here-{run}@example.com", fullName="Here",
              isActive=True),
        _node("User", f"sk-{run}", orgId=w["org"], userId=w["sharer"], email=f"s-{run}@example.com", fullName="Sharer",
              isActive=True),
        _node("Organization", w["org"], with_org=False, name="Here", accountType="enterprise", isActive=True),
        _node("Organization", w["other"], with_org=False, name="There", accountType="enterprise", isActive=True),
        app(w["kb"], f"KB {run}", connector="KB", app_group="Collections", orgId=w["org"], vectorMembershipBackfilled=True),
        # A connector this org's node passes the gate of, with an indexed record open to whoever does.
        app(w["app"], f"Jira {run}", connector="JIRA", app_group="Atlassian", orgId=w["org"], permissionModel="APP_LEVEL",
            vectorMembershipBackfilled=True),
        rg(w["group"], w["group"], group_type="PROJECT", connector="JIRA", connectorId=w["app"], orgId=w["org"]),
        rec(w["record"], w["record"], record_type="TICKET", connector_id=w["app"], orgId=w["org"],
            virtualRecordId=f"v-{run}", indexingStatus="COMPLETED"),
        # An upload in each org's collection: this org's node owns the one here, the other org's node the one there.
        rec(f"u-{run}", f"u-{run}", connector_id=w["kb"], orgId=w["org"], origin="UPLOAD", virtualRecordId=f"vu-{run}",
            indexingStatus="COMPLETED"),
        app(w["kb_there"], f"KB there {run}", connector="KB", app_group="Collections", orgId=w["other"],
            vectorMembershipBackfilled=True),
        rec(f"ut-{run}", f"ut-{run}", connector_id=w["kb_there"], orgId=w["other"], origin="UPLOAD",
            virtualRecordId=f"vut-{run}", indexingStatus="COMPLETED"),
        # A collection of the other org that this org's node holds a grant on: an edge across orgs no writer makes.
        # Search in this org must still leave it out.
        app(f"kbx-{run}", f"KB across {run}", connector="KB", app_group="Collections", orgId=w["other"],
            vectorMembershipBackfilled=True),
        rec(f"ux-{run}", f"ux-{run}", connector_id=f"kbx-{run}", orgId=w["other"], origin="UPLOAD",
            virtualRecordId=f"vux-{run}", indexingStatus="COMPLETED"),
        rec(f"att-{run}", f"att-{run}", connector_id=w["kb"], orgId=w["org"], origin="UPLOAD"),
    ]
    edges = [
        bt(w["here"], w["org"], entity_type="ORGANIZATION"), bt(w["there"], w["other"], entity_type="ORGANIZATION"),
        perm(w["here"], w["kb"], role="OWNER"), bt(f"u-{run}", w["kb"]),
        perm(w["there"], w["kb_there"], role="OWNER"), bt(f"ut-{run}", w["kb_there"]),
        perm(w["here"], f"kbx-{run}", role="OWNER"), bt(f"ux-{run}", f"kbx-{run}"),
        # a chat attachment this org's record uploaded: the upload writes its OWNER edge from that record
        perm(w["here"], f"att-{run}", role="OWNER"),
        user_app(w["here"], w["app"]),
        nr(w["app"], w["group"]), bt(w["group"], w["app"]), ip(w["group"], w["app"]),
        nr(w["group"], w["record"]), bt(w["record"], w["group"]), ip(w["record"], w["group"]),
    ]
    if provider.__class__.__name__.startswith("Arango"):
        await load_into_arango(arango_settings, *arango_shape(nodes, edges))
    else:
        await load_into_neo4j(neo4j_settings, nodes, edges)
    return w


def _request(org: str, person: str) -> object:
    """What a route reads off a request: the caller's claims."""
    return SimpleNamespace(state=SimpleNamespace(user={"orgId": org, "userId": person}))


def _key(user: object) -> object:
    """A user record's key, or what came back instead (an error's text, or None)."""
    return (user.get("_key") or user.get("id")) if isinstance(user, dict) else user


async def _answer(call: Awaitable[object]) -> object:
    """The path's answer, or the error it raised, so one run names every wrong path."""
    try:
        return await call
    except Exception as exc:
        return repr(exc)


async def _resolved(w: dict) -> dict[str, tuple[object, object]]:
    """What each path answered, and what it should, for the person asking in ``w["org"]``."""
    graph, org, person, here = w["graph"], w["org"], w["person"], w["here"]
    email = f"{here}@example.com"
    actor = Actor(org_id=org, user_id=person)
    linked = [{"webUrl": f"https://mail.example.com/?u={USER_EMAIL_PLACEHOLDER}"}]
    user_info, _ = await get_cached_user_info(graph, person, org)
    folder = await graph._validate_folder_creation(w["kb"], person, org_id=org)
    upload = await graph._validate_upload_context(w["kb"], person, org)
    vrid = w["record"].replace("r-", "v-", 1)
    upload_vrid = w["record"].replace("r-", "vu-", 1)
    containers = await _answer(graph.get_accessible_containers(person, org))
    record_check = await _answer(graph.check_record_access_with_details(person, org, w["record"]))
    context = await _answer(graph.get_entity_access_context(person, org))
    kb_service = KnowledgeBaseService(logging.getLogger(__name__), graph, None)
    kb_access = await _answer(kb_service._resolve_user_and_kb_access(w["kb"], person))
    created = await _answer(kb_service.create_knowledge_base(person, org, f"Made {w['kb']}"))
    made_kb = (created or {}).get("id") if isinstance(created, dict) else None
    made_role = await _answer(graph.get_user_kb_permission(made_kb, here)) if made_kb else created
    sharer = Actor(org_id=org, user_id=w["sharer"])
    return {
        # search and chat scopes, chat attachments
        "selection scope": (await _answer(resolve_user_key(graph, person, org)), here),
        # artifacts: reading, the gallery, and naming whom to share with
        "artifact access": (await _answer(AccessPolicy(graph).resolve_user_key(actor)), here),
        "artifact gallery": (await _answer(ArtifactGalleryService(graph)._resolve_user_key(actor)), here),
        "artifact share target": (await _answer(ArtifactSharingService(graph)._resolve_targets(sharer, [person])),
                                  {person: here}),
        # a chat attachment: who may delete it (its uploader), and whether the person owns it to share it onward
        "attachment deleter": (await _answer(_attachment_caller(_request(org, person), graph)), (org, here, False)),
        "attachment ownership": (await _answer(_records_owned_by(graph, org, person, [w["record"].replace("r-", "att-", 1)])),
                                 {w["record"].replace("r-", "att-", 1)}),
        # sharing a conversation's records: the grantor, and the people named
        "conversation grantor": (await _answer(_resolve_user_keys(graph, org, [person])), [here]),
        "conversation share target": (await _answer(_org_user_keys(graph, org, [person])), [here]),
        # the viewer's email in mail links, and the cached user of a chat turn
        "viewer email": (await _answer(_viewer_email_for(linked, graph, person, org, logging.getLogger(__name__))), email),
        "cached user": (user_info["email"], email),
        # the access check names this org's grants: the collection this org's node owns
        "access check": (await _answer(accessible_node_ids(graph, {w["kb"]}, person, org)), {w["kb"]}),
        # browsing the Knowledge Hub: whose access context the browse is built from
        "knowledge hub browse": (_key(await _answer(KnowledgeHubService(logging.getLogger(__name__), graph)._resolve_user(person, org))),
                                 here),
        # who may open a shared chat's records: through the lookup hook, whose default is the requesting org
        "shared chat reader": (set(await _answer(readable_for_reader(graph, {w["kb"]}, person, org)) or ()), {w["kb"]}),
        # creating a folder in that collection
        "folder creation": ((folder.get("valid"), folder.get("user_key")), (True, here)),
        # uploading into it
        "upload": ((upload.get("valid"), upload.get("user_key")), (True, here)),
        # search: the record ids, the containers it filters by, the filters on hits, and the single-record check
        "search record ids": (set(await _answer(graph.get_accessible_virtual_record_ids(person, org, raise_on_error=True))),
                              {vrid, upload_vrid}),
        "search containers": ((w["app"] in getattr(containers, "app_ids", ()), getattr(containers, "fallback_reason", None)),
                              (True, None)),
        "filter record ids": (await _answer(graph.filter_accessible_record_ids([w["record"]], person, org)), {w["record"]}),
        "filter virtual record ids": (set(await _answer(graph.filter_accessible_virtual_record_ids([vrid], person, org))),
                                      {vrid}),
        "record check": (isinstance(record_check, dict), True),
        # collections: the role behind delete, rename, share, move and restore, and who owns a new collection
        "collection access": (kb_access[:2] if isinstance(kb_access, tuple) else kb_access, (here, "OWNER")),
        "collection creation": (made_role, "OWNER"),
        # entity search and unindexed name matches: whose grants the context is built from
        "entity access context": ((context.get("user_key") if isinstance(context, dict) else context,
                                   w["app"] in {a["id"] for a in (context or {}).get("apps", [])} if isinstance(context, dict) else False),
                                  (here, True)),
    }


class _PassThroughCache(NoopAccessibleRecordsCache):
    """An enabled accessible-records cache that always computes: search takes its cached paths (on Neo4j, the
    collections a person reaches are read apart from their records), and every answer is fresh."""

    @property
    def enabled(self) -> bool:
        return True


@pytest.mark.parametrize("cache", ["live", "cached"])
async def test_every_lookup_takes_the_persons_node_in_the_request_org(
    provider, neo4j_settings, arango_settings, cache: str,
) -> None:
    world = await _world(provider, neo4j_settings, arango_settings)
    kept = getattr(provider, "accessible_records_cache", None)
    provider.accessible_records_cache = _PassThroughCache() if cache == "cached" else None
    try:
        with for_org(world["org"], job="it"):
            resolved = await _resolved(world)
    finally:
        provider.accessible_records_cache = kept
    wrong = {path: got for path, (got, want) in resolved.items() if got != want}
    assert wrong == {}


async def test_a_verified_email_lands_on_the_persons_node_in_the_request_org(
    provider, neo4j_settings, arango_settings,
) -> None:
    """The verified-email write sets the record's email and orgId and moves stub grants onto it: on the record of this
    org, never on the person's record in the other org."""
    world = await _world(provider, neo4j_settings, arango_settings)
    graph, org = world["graph"], world["org"]
    email = f"verified-{world['here']}@example.com"
    with for_org(org, job="it"):
        assert await graph.apply_verified_user_email(world["person"], org, email) is not None
    here = await graph.get_document(world["here"], CollectionNames.USERS.value)
    there = await graph.get_document(world["there"], CollectionNames.USERS.value)
    assert (here["email"], here["orgId"]) == (email, org)
    assert (there["email"], there["orgId"]) == (f"{world['there']}@example.com", world["other"])
