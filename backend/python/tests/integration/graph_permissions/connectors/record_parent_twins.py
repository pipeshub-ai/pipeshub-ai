"""Twin worlds for what a reader is told of a file above which a folder is hidden from them, written the way a
connector sync writes them (the real ``DataSourceEntitiesProcessor``, through ``build_processor``).

Each world is a drive of one connector shape (OneDrive, SharePoint, Dropbox team, Box, Google Drive) holding
``report.pdf`` under a chain of folders; OneDrive and SharePoint keep their library ``root`` as a folder record, as
those connectors do. Each record stores its source path and link the way that connector stores them. Ana owns the
drive. Cal is the viewer:

- **name twins**: ``<drive> / <HIDDEN> / report.pdf``. Cal holds the file alone; the two worlds differ only in the
  hidden folder's name.
- **existence twins**: Cal reads the drive, its ``root``, the folder ``Visible`` and the file. One world has a folder
  only Ana reads between ``root`` and ``Visible``; the other has none.

Whatever Cal is told must be byte-identical across each pair (ids, timestamps and revisions aside), and must name no
hidden folder. Ana, who reads everything, keeps every parent. Shared by
``test_record_parent_twins.py`` (Neo4j, ArangoDB) and ``graph_db/postgres/test_record_parent_twins_pg.py``.
"""

from __future__ import annotations

import json
import random
import re
import uuid
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from app.config.constants.arangodb import CollectionNames, Connectors, OriginTypes
from app.models.entities import (
    AppUser,
    FileRecord,
    RecordGroup,
    RecordGroupType,
    RecordType,
    learn_app_types,
)
from app.models.permission import EntityType, Permission, PermissionType

from ..processor_harness import build_processor
from ..write_path_support import TS, _seed_app, _suffix

DEMO_CHECK = "app.modules.demo_data.access.is_hidden_demo_record"
HIDDEN_NAMES = ("Project-Falcon-Layoffs-2027", "Team-Offsite-Photos")
FILE = "report.pdf"
ROOT = "root"
#: The shapes whose stored link names only the item (Box, Drive); every other one answers the record's page (the
#: rule, written out here for the five shapes).
ITEM_LINK_SHAPES = frozenset({"box", "drive"})
FRONTEND = "https://app.example"


def _onedrive_path(chain: list[str], own: str, *, is_file: bool) -> str:
    return "/drive/root:" + "".join(f"/{n}" for n in chain)                  # the parent's parentReference.path


def _dropbox_path(chain: list[str], own: str, *, is_file: bool) -> str:
    return "/" + "/".join(n.lower() for n in [*chain, own])                  # path_lower


def _box_path(chain: list[str], own: str, *, is_file: bool) -> str:
    return "/" + "/".join(["All Files", *chain, own])                         # the path_collection names, then its own


def _no_path(chain: list[str], own: str, *, is_file: bool) -> None:
    return None                                                               # Drive v3 returns no path


@dataclass(frozen=True)
class Shape:
    connector: Connectors
    app_type: str
    app_group: str
    has_root: bool
    path: Any
    link: Any            # (folder chain, own name, own id) -> the link the connector stores


SHAPES: dict[str, Shape] = {
    "onedrive": Shape(Connectors.ONEDRIVE, "ONEDRIVE", "Microsoft", True, _onedrive_path,
                      lambda chain, own, _id: "https://acme-my.sharepoint.com/personal/ana/Documents/" + "/".join([*chain, own])),
    "sharepoint": Shape(Connectors.SHAREPOINT_ONLINE, "SHAREPOINT ONLINE", "Microsoft", True, _onedrive_path,
                        lambda chain, own, _id: "https://acme.sharepoint.com/sites/Ops/Shared%20Documents/" + "/".join([*chain, own])),
    "dropbox": Shape(Connectors.DROPBOX, "DROPBOX", "Dropbox", False, _dropbox_path,
                     lambda chain, own, _id: "https://www.dropbox.com/home/" + "/".join([*chain, own])),
    "box": Shape(Connectors.BOX, "BOX", "Box", False, _box_path, lambda chain, own, rid: f"https://app.box.com/file/{rid}"),
    "drive": Shape(Connectors.GOOGLE_DRIVE_WORKSPACE, "DRIVE WORKSPACE", "Google Workspace", False, _no_path,
                   lambda chain, own, rid: f"https://drive.google.com/file/d/{rid}/view"),
}


def _nextcloud_path(chain: list[str], own: str, *, is_file: bool) -> str:
    return "/" + "/".join([*chain, own])                                      # the WebDAV path under the user's root


#: A source whose access was taken to be the container's (its stored path was answered as stored): only the census
#: builds it, so the twins' strict expectations per shape stay as they are.
EXTRA_SHAPES: dict[str, Shape] = {
    "nextcloud": Shape(Connectors.NEXTCLOUD, "NEXTCLOUD", "Nextcloud", False, _nextcloud_path,
                       lambda chain, own, rid: f"https://cloud.acme.test/index.php/f/{rid}"),
}


@dataclass
class World:
    org_id: str
    connector_id: str
    drive: str
    records: dict[str, FileRecord] = field(default_factory=dict)       # role -> record ("file", "hidden", "visible", "root")
    users: dict[str, tuple[str, str]] = field(default_factory=dict)    # person -> (graph key, userId)

    @property
    def file(self) -> FileRecord:
        return self.records["file"]

    def neutral(self, value: object) -> str:
        """``value`` as JSON with this world's own ids, timestamps and revisions replaced by fixed tokens; a folder's
        name is never replaced, so two twins compare equal exactly when they tell the same thing."""
        text = json.dumps(value, sort_keys=True, default=str)
        names = {self.connector_id: "<CONN>", self.drive: "<DRIVE>", self.org_id: "<ORG>"}
        for role, rec in self.records.items():
            names[rec.id] = f"<{role.upper()}_ID>"
            names[rec.external_record_id] = f"<{role.upper()}_EXT>"
        for person, (key, uid) in self.users.items():
            names[key], names[uid] = f"<{person}_KEY>", f"<{person}_UID>"
        for real in sorted(names, key=len, reverse=True):
            text = text.replace(real, names[real])
        # Any other generated id (the drive's node id, inside a rendered Location too): one token, so an extra or a
        # missing id still shows.
        text = re.sub(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", "<UUID>", text)
        text = re.sub(r'"_rev": "[^"]*"', '"_rev": "<REV>"', text)
        # A listing (``record_line``) shows the day a record was last updated: two worlds built either side of midnight show
        # two days. Only that field: a day in a name, a path or a link is a difference.
        text = re.sub(r"( \| modified: )\d{4}-\d{2}-\d{2}\b", r"\1<DAY>", text)
        text = re.sub(r'"(\w*(?:Timestamp|At|timestamp))": \d+', r'"\1": 0', text)
        return re.sub(r"(Created At|Last Updated At): [^\\]*", r"\1: <T>", text)


def grant(email: str, role: PermissionType = PermissionType.READ) -> Permission:
    return Permission(email=email, type=role, entity_type=EntityType.USER)


async def _user(provider: Any, org_id: str, email: str) -> tuple[str, str]:  # noqa: ANN401
    key, uid = f"user-{_suffix()}", f"uid-{_suffix()}"
    await provider.batch_upsert_nodes(
        [{"_key": key, "userId": uid, "email": email, "orgId": org_id, "fullName": email.split("@")[0],
          "isActive": True, "createdAtTimestamp": TS, "updatedAtTimestamp": TS}],
        collection=CollectionNames.USERS.value,
    )
    return key, uid


async def build_world(backend: Any, org_id: str, shape_name: str, kind: str, variant: str,  # noqa: ANN401
                      *, hide_link: bool = False) -> World:
    """One world. ``kind`` is ``name`` (``variant`` is the hidden folder's name) or ``exists`` (``variant`` is
    ``with`` or ``without`` the hidden folder). ``hide_link``: the file hides its link, as an object-store
    connector writes it."""
    shape = {**SHAPES, **EXTRA_SHAPES}[shape_name]
    provider = backend.provider
    processor, _ = build_processor(provider, org_id)
    connector_id = f"conn-{_suffix()}"
    await _seed_app(backend, connector_id, name=shape.app_group, app_type=shape.app_type, app_group=shape.app_group)
    emails = {p: f"{p}-{_suffix()}@acme.com" for p in ("ana", "cal")}
    w = World(org_id=org_id, connector_id=connector_id, drive=f"drive-{_suffix()}")
    w.users = {p: await _user(provider, org_id, e) for p, e in emails.items()}
    await processor.on_new_app_users([
        AppUser(app_name=shape.connector, connector_id=connector_id, source_user_id=f"u-{p}", email=e, full_name=p, is_active=True)
        for p, e in emails.items()
    ])
    ana, cal = grant(emails["ana"], PermissionType.OWNER), grant(emails["cal"])
    drive_grants = [ana] if kind == "name" else [ana, cal]
    await processor.on_new_record_groups([(RecordGroup(
        org_id=org_id, name="Ops Drive", external_group_id=w.drive, connector_name=shape.connector, connector_id=connector_id,
        group_type=RecordGroupType.DRIVE, inherit_permissions=False), drive_grants)])

    def record(name: str, parent: FileRecord | None, chain: list[str], *, folder: bool, hide: bool = False) -> FileRecord:
        rid = str(uuid.uuid4())
        return FileRecord(
            id=rid, org_id=org_id, record_name=name, record_type=RecordType.FILE,
            record_group_type=RecordGroupType.DRIVE.value, external_record_group_id=w.drive,
            external_record_id=f"ext-{_suffix()}", version=0, origin=OriginTypes.CONNECTOR.value,
            connector_name=shape.connector, connector_id=connector_id, is_file=not folder,
            extension=None if folder else "pdf", mime_type="text/directory" if folder else "application/pdf",
            parent_external_record_id=parent.external_record_id if parent else None,
            parent_record_type=RecordType.FILE if parent else None,
            inherit_permissions=False, rewrite_permissions=True, updated_at=TS,      # a listing shows its day: one for every world
            path=shape.path(chain, name, is_file=not folder), weburl=shape.link(chain, name, rid), hide_weburl=hide,
        )

    batch: list[tuple[FileRecord, list[Permission]]] = []
    chain: list[str] = []
    parent: FileRecord | None = None
    if shape.has_root:
        parent = w.records["root"] = record(ROOT, None, [], folder=True)
        batch.append((parent, [ana] if kind == "name" else [ana, cal]))
    hidden = variant if kind == "name" else ("Ana-Private" if variant == "with" else None)
    if hidden:
        parent = w.records["hidden"] = record(hidden, parent, chain, folder=True)
        batch.append((parent, [ana]))
        chain = [*chain, hidden]
    if kind == "exists":
        parent = w.records["visible"] = record("Visible", parent, chain, folder=True)
        batch.append((parent, [ana, cal]))
        chain = [*chain, "Visible"]
    w.records["file"] = record(FILE, parent, chain, folder=False, hide=hide_link)
    batch.append((w.records["file"], [ana, cal]))
    await processor.on_new_records(batch)
    return w


# -- what the viewer is told -----------------------------------------------------------------------------------


def _request(uid: str, org_id: str) -> SimpleNamespace:
    container = MagicMock()
    container.logger.return_value = MagicMock()
    container.config_service.return_value = AsyncMock()
    container.redis_provider = AsyncMock(return_value=None)
    return SimpleNamespace(app=SimpleNamespace(container=container, state=SimpleNamespace()),
                           state=SimpleNamespace(user={"userId": uid, "orgId": org_id}))


async def record_api(provider: Any, w: World, person: str, record_id: str | None = None) -> dict | int:  # noqa: ANN401
    """``GET /api/v1/records/{id}`` (Node ``GET /knowledgeBase/record/:id`` passes it through), or its refusal code."""
    from fastapi import HTTPException

    from app.connectors.api.router import get_record_by_id

    try:
        with patch(DEMO_CHECK, AsyncMock(return_value=False)):
            return await get_record_by_id(record_id or w.file.id, _request(w.users[person][1], w.org_id), graph_provider=provider)
    except HTTPException as exc:
        return exc.status_code


async def search_api(provider: Any, w: World, person: str) -> dict:  # noqa: ANN401
    """``POST /search`` for the person, the vector search answering with the stored file as the retrieval service
    shapes a hit (its record document and the hit's metadata)."""
    from app.api.routes import search as routes
    from app.exceptions.fastapi_responses import Status

    stored = dict(await provider.get_document(w.file.id, CollectionNames.RECORDS.value) or {})
    vrid = f"v-{w.file.id}"
    meta = _hit_metadata(stored, w.file.id)
    retrieval = MagicMock()
    retrieval.search_with_filters = AsyncMock(return_value={
        "searchResults": [{"content": "Quarterly numbers", "score": 0.9, "virtual_record_id": vrid, "block_index": 0, "metadata": meta}],
        "records": [dict(stored)], "virtual_to_record_map": {vrid: dict(stored)},
        "status": Status.SUCCESS.value, "status_code": 200,
    })
    chain = MagicMock(ainvoke=AsyncMock(return_value=""))
    with patch.object(routes, "setup_query_transformation", return_value=(chain, chain)), \
         patch.object(routes, "resolve_llm_for_search", AsyncMock(return_value=MagicMock())):
        response = await routes.search(request=_request(w.users[person][1], w.org_id), body=routes.SearchQuery(query="numbers"),
                                       retrieval_service=retrieval, graph_provider=provider)
    body = json.loads(response.body)
    assert response.status_code == 200 and body.get("records"), body
    return body


def _hit_metadata(stored: dict[str, Any], record_id: str) -> dict[str, Any]:
    """A hit's metadata as ``RetrievalService.search_with_filters`` fills it from the record, through the same rule
    (``stored_link_fields``) where the code has one."""
    from app.models import entities

    link = getattr(entities, "stored_link_fields", None)
    meta = {"recordId": record_id, "virtualRecordId": f"v-{record_id}", "recordName": stored.get("recordName"),
            "connector": stored.get("connectorName"), "connectorId": stored.get("connectorId"), "origin": stored.get("origin"),
            "webUrl": stored.get("webUrl"), "hideWeburl": stored.get("hideWeburl", False), "mimeType": stored.get("mimeType")}
    return {**meta, **(link(stored, record_id) if link else {})}


async def model_view(provider: Any, w: World, person: str) -> dict[str, Any]:  # noqa: ANN401
    """What the model is given of the file: its header with the person's Location, as retrieval builds them, and the
    citation the answer links to."""
    from app.agents.actions.knowledge_graph.location import resolve_ancestor_locations
    from app.utils.chat_helpers import (
        _build_record_dict_from_graph_base,
        create_record_instance_from_dict,
        get_enhanced_metadata,
    )

    stored = dict(await provider.get_document(w.file.id, CollectionNames.RECORDS.value) or {})
    # Retrieval reads the record's app from the store before it decides a link (``learn_app_types``).
    await learn_app_types(provider, [stored.get("connectorId")])
    locations = await resolve_ancestor_locations([w.file.id], graph_provider=provider, org_id=w.org_id,
                                                 user_key=w.users[person][0], record_docs={w.file.id: stored})
    rec_dict = _build_record_dict_from_graph_base({**stored, "location": locations.get(w.file.id, "")})
    record = create_record_instance_from_dict(rec_dict)
    citation = get_enhanced_metadata(rec_dict, {"block_index": 0}, _hit_metadata(stored, w.file.id))
    return {"header": record.to_llm_context() if record else None, "location": locations.get(w.file.id),
            "citation": {k: citation.get(k) for k in ("webUrl", "hideWeburl", "recordName", "recordId")}}


async def knowledge_hub(provider: Any, w: World, person: str) -> dict[str, Any]:  # noqa: ANN401
    """The Knowledge Hub's flat listing for the person (the rows, with where each is placed)."""
    import logging

    from app.connectors.sources.localKB.handlers.knowledge_hub_service import (
        KnowledgeHubService,
    )

    found = await KnowledgeHubService(logging.getLogger("record-parent-twins"), provider).get_nodes(
        user_id=w.users[person][1], org_id=w.org_id, flattened=True, limit=200, sort_by="name", sort_order="asc",
    )
    assert found.success, found.error
    listed = found.model_dump(mode="json", by_alias=True, exclude={"typed_records"})
    assert any(FILE in json.dumps(item) for item in listed.get("items") or []), listed
    return {"items": listed.get("items")}


#: Spec worlds (from independent QA): name -> (drive readable, library root readable, folder chain [(label,
#: readable)] from the top down to the file). Cal reads what is marked readable and the file.
SPECS: dict[str, tuple[bool, bool, list[tuple[str, bool]]]] = {
    "E1_hidden_directly_above_readable_above_it": (True, True, [("A", True), ("H", False)]),
    "E2_hidden_directly_under_root": (True, True, [("H", False)]),
    "E3_interleaved_several_hidden": (True, True, [("H1", False), ("A", True), ("H2", False), ("H3", False), ("B", True)]),
    "E4_hidden_top_readable_below": (True, True, [("H", False), ("V", True)]),
    "E5_deep_hidden_middle": (True, True, [("A", True)] + [(f"H{i}", False) for i in range(5)] + [("B", True)]),
    "E6_drive_hidden_folder_readable": (False, False, [("H", False), ("A", True)]),
    "E7_file_only_deep": (False, False, [("H1", False), ("H2", False), ("H3", False)]),
    "E8_root_readable_drive_hidden": (False, True, [("H", False)]),
    "E9_deep_hidden_past_one_read": (True, True, [("A", True)] + [(f"H{i}", False) for i in range(22)]),
}

#: Knowledge Hub placement still treats a hidden folder as deleted, not as never there (the placement walk, not this
#: rule): the cases where its rows differ across existence twins, measured; every other case must match.
HUB_PLACEMENT_DIFFERS = {(spec, shape) for spec in ("E1", "E3", "E5", "E9") for shape in SHAPES} | {
    (spec, shape) for spec in ("E2", "E4", "E8") for shape in ("onedrive", "sharepoint")
}


def spec_names(seed: int, chain: list[tuple[str, bool]]) -> dict[str, str]:
    rng = random.Random(seed)
    return {label: "".join(rng.choice("ABCDEFGHJKLMNPQRSTUVWXYZ") for _ in range(4)) + f"-{rng.randrange(1000, 9999)}"
            for label, _ in chain}


async def build_spec_world(backend: Any, org_id: str, shape_name: str, spec: str,  # noqa: ANN401
                           names: dict[str, str], *, without_hidden: bool = False) -> World:
    """The spec's world, as a connector sync writes it; ``without_hidden`` leaves out every folder Cal cannot read
    (its children hang from its parent, as if it had never existed)."""
    drive_ok, root_ok, chain_spec = SPECS[spec]
    if without_hidden:
        chain_spec = [c for c in chain_spec if c[1]]
    shape = SHAPES[shape_name]
    provider = backend.provider
    processor, _ = build_processor(provider, org_id)
    connector_id = f"conn-{_suffix()}"
    await _seed_app(backend, connector_id, name=shape.app_group, app_type=shape.app_type, app_group=shape.app_group)
    emails = {p: f"{p}-{_suffix()}@acme.com" for p in ("ana", "cal")}
    w = World(org_id=org_id, connector_id=connector_id, drive=f"drive-{_suffix()}")
    w.users = {p: await _user(provider, org_id, e) for p, e in emails.items()}
    await processor.on_new_app_users([
        AppUser(app_name=shape.connector, connector_id=connector_id, source_user_id=f"u-{p}", email=e, full_name=p, is_active=True)
        for p, e in emails.items()
    ])
    ana, cal = grant(emails["ana"], PermissionType.OWNER), grant(emails["cal"])
    await processor.on_new_record_groups([(RecordGroup(
        org_id=org_id, name="Ops Drive", external_group_id=w.drive, connector_name=shape.connector, connector_id=connector_id,
        group_type=RecordGroupType.DRIVE, inherit_permissions=False), [ana, cal] if drive_ok else [ana])])

    def record(name: str, parent: FileRecord | None, chain: list[str], *, folder: bool) -> FileRecord:
        rid = str(uuid.uuid4())
        return FileRecord(
            id=rid, org_id=org_id, record_name=name, record_type=RecordType.FILE,
            record_group_type=RecordGroupType.DRIVE.value, external_record_group_id=w.drive,
            external_record_id=f"ext-{_suffix()}", version=0, origin=OriginTypes.CONNECTOR.value,
            connector_name=shape.connector, connector_id=connector_id, is_file=not folder,
            extension=None if folder else "pdf", mime_type="text/directory" if folder else "application/pdf",
            parent_external_record_id=parent.external_record_id if parent else None,
            parent_record_type=RecordType.FILE if parent else None,
            inherit_permissions=False, rewrite_permissions=True, updated_at=TS,      # a listing shows its day: one for every world
            path=shape.path(chain, name, is_file=not folder), weburl=shape.link(chain, name, rid),
        )

    batch: list[tuple[FileRecord, list[Permission]]] = []
    chain: list[str] = []
    parent: FileRecord | None = None
    if shape.has_root:
        parent = w.records["root"] = record(ROOT, None, [], folder=True)
        batch.append((parent, [ana, cal] if root_ok else [ana]))
    hidden = 0
    for label, readable in chain_spec:
        parent = record(names[label], parent, chain, folder=True)
        w.records[label.lower() if readable else ("hidden" if not hidden else f"hidden{hidden}")] = parent
        hidden += 0 if readable else 1
        batch.append((parent, [ana, cal] if readable else [ana]))
        chain = [*chain, names[label]]
    w.records["file"] = record(FILE, parent, chain, folder=False)
    batch.append((w.records["file"], [ana, cal]))
    await processor.on_new_records(batch)
    return w


async def link_view(provider: Any, w: World, person: str) -> dict[str, Any]:  # noqa: ANN401
    """The links the agent's tools give for the file: lookup (``_record_to_match``), navigate rows
    (``GraphNavigator._enrich_rows_from_typed_records``), entity listings (``record_line``) and the knowledge-search
    rows (grep, entity neighbours: ``shown_web_url`` on the stored document, as those routes do)."""
    from app.agents.actions.knowledge_graph.models import NodeRow
    from app.agents.actions.knowledge_graph.navigator import GraphNavigator
    from app.agents.actions.knowledge_graph.ops.entity_records import record_line
    from app.agents.actions.knowledge_graph.resolver import _record_to_match
    from app.models.entities import shown_web_url
    from app.utils.chat_helpers import (
        _build_record_dict_from_graph_base,
        create_record_instance_from_dict,
    )

    stored = dict(await provider.get_document(w.file.id, CollectionNames.RECORDS.value) or {})
    stored.setdefault("_key", w.file.id)
    # The tools' connector catalog reads each app from the store first (``ConnectorCatalog.build``).
    await learn_app_types(provider, [stored.get("connectorId")])
    record = create_record_instance_from_dict(_build_record_dict_from_graph_base(stored))
    match = _record_to_match(record, w.file.id, FRONTEND) if record else None
    row = NodeRow(id=w.file.id, name=FILE, node_type="record", sub_type=None, is_record=True, has_children=False, detail=None)
    navigator = GraphNavigator(provider, w.users[person][1], w.users[person][0], w.org_id, frontend_url=FRONTEND)
    navigator._enrich_rows_from_typed_records([row], {w.file.id: record})
    return {
        "lookup": getattr(match, "web_url", None),
        "navigate": row.web_url,
        "entity": record_line(stored, SimpleNamespace(app_names={}), None, FRONTEND),
        "knowledge search": shown_web_url(stored.get("webUrl"), stored.get("hideWeburl"), stored.get("connectorName"),
                                          w.file.id, FRONTEND, connector_id=stored.get("connectorId")),
    }


async def update_api(provider: Any, w: World, person: str) -> dict[str, Any]:  # noqa: ANN401
    """``PUT /knowledgeBase/record/:id`` for the person: the route's own response shaping over the stored file (the
    update itself is the knowledge-base service's, stood in by one that answers the stored document)."""
    from app.connectors.sources.localKB.api.kb_router import update_record

    stored = dict(await provider.get_document(w.file.id, CollectionNames.RECORDS.value) or {})
    kb_service = MagicMock()
    kb_service.update_record = AsyncMock(return_value={"success": True, "updatedRecord": stored})
    request = _request(w.users[person][1], w.org_id)
    request.app.state.graph_provider = provider
    request.json = AsyncMock(return_value={"updates": {"recordName": FILE}})
    with patch(DEMO_CHECK, AsyncMock(return_value=False)):
        body = await update_record(w.file.id, request, kb_service=kb_service, kafka_service=AsyncMock())
    body = dict(body)
    body.pop("timestamp", None)
    return body


def names_told(w: World, told: object) -> set[str]:
    """Which hidden folders (by name, PipesHub id or source id) ``told`` names; a name in any case."""
    text = json.dumps(told, default=str).lower()
    marks = {f"{role} {kind}": mark for role, rec in w.records.items() if role.startswith("hidden")
             for kind, mark in (("name", rec.record_name), ("id", rec.id), ("source id", rec.external_record_id))}
    return {label for label, mark in marks.items() if mark.lower() in text}


# -- the cases ---------------------------------------------------------------------------------------------------

FIELDS = ("parentNodeId", "externalParentId", "recordGroupId", "externalGroupId", "rootRecordGroupId")


def _record(api: object) -> dict[str, Any]:
    assert isinstance(api, dict) and isinstance(api.get("record"), dict), api
    return api["record"]


async def _cal_view(writer: Any, reader: Any, w: World, *, with_hub: bool = True) -> dict[str, Any]:  # noqa: ANN401
    told: dict[str, Any] = {
        "record api": await record_api(reader, w, "cal"),
        "search": await search_api(reader, w, "cal"),
        "model": await model_view(reader, w, "cal"),
        "links": await link_view(reader, w, "cal"),
        "update": await update_api(reader, w, "cal"),
    }
    if with_hub:
        told["knowledge hub"] = await knowledge_hub(reader, w, "cal")
    return told


async def case_name_twins(writer: Any, reader: Any, org_id: str, shape: str) -> None:  # noqa: ANN401
    """Cal holds the file alone. The two worlds differ only in the name of the folder above it: Cal is told the same
    in both on every surface, and none of the folder's names or ids; the folder itself is refused to Cal."""
    seen, leaks = [], {}
    for name in HIDDEN_NAMES:
        w = await build_world(writer, org_id, shape, "name", name)
        assert await record_api(reader, w, "cal", w.records["hidden"].id) == 404
        told = await _cal_view(writer, reader, w)
        leaks |= {f"{surface} ({name})": sorted(found) for surface, value in told.items() if (found := names_told(w, value))}
        seen.append({surface: w.neutral(value) for surface, value in told.items()})
    assert not leaks, f"Cal is told the hidden folder: {leaks}"
    differ = [s for s in seen[0] if seen[0][s] != seen[1][s]]
    assert not differ, f"the twins differ on {differ}: {[(seen[0][s], seen[1][s]) for s in differ][:1]}"


async def case_existence_twins(writer: Any, reader: Any, org_id: str, shape: str) -> None:  # noqa: ANN401
    """Cal reads the drive, its root, ``Visible`` and the file. One world has a folder only Ana reads above
    ``Visible``, the other has none: Cal is told the same in both (the Knowledge Hub's placement aside, below)."""
    seen = []
    for variant in ("without", "with"):
        w = await build_world(writer, org_id, shape, "exists", variant)
        told = await _cal_view(writer, reader, w, with_hub=False)
        assert not any(names_told(w, value) for value in told.values()), told
        seen.append({surface: w.neutral(value) for surface, value in told.items()})
    differ = [s for s in seen[0] if seen[0][s] != seen[1][s]]
    assert not differ, f"the twins differ on {differ}: {[(seen[0][s], seen[1][s]) for s in differ][:1]}"


class PlacementMismatch(AssertionError):
    """The Knowledge Hub rows of two twins differ in where a row is placed: the known gap the hub cases declare. Any
    other failure of those cases (a hidden name or id told, a setup error) stays an ordinary failure."""


async def case_existence_twins_knowledge_hub(writer: Any, reader: Any, org_id: str, shape: str) -> None:  # noqa: ANN401
    """The Knowledge Hub rows of the existence twins. Red today: the listing places ``Visible`` beside ``root`` when a
    hidden folder sits between them, until the placement walk skips a hidden folder as the trail does."""
    seen = []
    for variant in ("without", "with"):
        w = await build_world(writer, org_id, shape, "exists", variant)
        seen.append(w.neutral(await knowledge_hub(reader, w, "cal")))
    if seen[0] != seen[1]:
        raise PlacementMismatch(f"the Knowledge Hub rows differ: {seen[0]} != {seen[1]}")


async def case_full_reader(writer: Any, reader: Any, org_id: str, shape: str) -> None:  # noqa: ANN401
    """Ana reads every folder: she keeps the parent (the last record of her trail), its source id and the drive, and
    her path names every folder above the file (the library ``root`` aside). The link is kept only for a source whose
    links name the item alone, for every reader alike."""
    w = await build_world(writer, org_id, shape, "exists", "with")
    record = _record(await record_api(reader, w, "ana"))
    stored = await reader.get_document(w.file.id, CollectionNames.RECORDS.value)
    told = {k: record.get(k) for k in FIELDS}
    assert told["externalParentId"] == w.records["visible"].external_record_id, told
    assert told["parentNodeId"] == w.records["visible"].id, told     # the last record of her trail
    assert told["recordGroupId"] == stored.get("recordGroupId") and told["recordGroupId"], (told, stored)
    assert told["externalGroupId"] == stored.get("externalGroupId"), told
    path = (record.get("fileRecord") or {}).get("path")
    if SHAPES[shape].path(["x"], FILE, is_file=True) is None:
        assert path is None, path
    else:
        assert path == "/Ops Drive/Ana-Private/Visible", path
    link = record.get("webUrl")
    if shape in ITEM_LINK_SHAPES:
        assert link == w.file.weburl, link
    else:
        assert link == f"/record/{w.file.id}" and record.get("hideWeburl") is True, record


def _file_row(listed: dict[str, Any]) -> dict[str, Any]:
    [row] = [item for item in listed["items"] if item.get("name") == FILE]
    return row


async def case_hidden_link_is_not_listed(writer: Any, reader: Any, org_id: str, shape: str) -> None:  # noqa: ANN401
    """The store's Knowledge Hub rows and node lookup carry the file's ``hideWeburl``, so a link the file hides is
    listed for nobody, and the record API gives its page; a twin that keeps its link lists it (a source whose links
    name the item alone) or its page."""
    from app.config.constants.arangodb import FOLDER_MIME_TYPES

    hidden = await build_world(writer, org_id, shape, "exists", "without", hide_link=True)
    kept = await build_world(writer, org_id, shape, "exists", "without")
    for person in ("ana", "cal"):
        assert _file_row(await knowledge_hub(reader, hidden, person)).get("webUrl") is None, (shape, person)
        node = await reader.get_knowledge_hub_node_access(
            hidden.file.id, hidden.users[person][0], org_id, list(FOLDER_MIME_TYPES))
        # The store answers no link for a node that hides it, and the flag travels with the row.
        assert node and node.get("hideWeburl") is True and node.get("webUrl") is None, node
        record = _record(await record_api(reader, hidden, person))     # the record API: one meaning for the flag
        assert (record.get("webUrl"), record.get("hideWeburl")) == (f"/record/{hidden.file.id}", True), record
        assert hidden.file.weburl not in json.dumps(record), record
        shown = _file_row(await knowledge_hub(reader, kept, person)).get("webUrl")
        assert shown == (kept.file.weburl if shape in ITEM_LINK_SHAPES else f"/record/{kept.file.id}"), (shape, shown)


async def case_fail_closed(writer: Any, reader: Any, org_id: str, shape: str) -> None:  # noqa: ANN401
    """When the access check cannot answer, even Ana is told no parent and no path."""
    from app.api.record_parents import hide_record_parents_from_reader
    from app.exceptions.graph_db_exceptions import (
        PermissionVerificationUnavailableError,
    )

    w = await build_world(writer, org_id, shape, "exists", "with")
    api = await record_api(reader, w, "ana")
    assert isinstance(api, dict)
    details = await reader.check_record_access_with_details(w.users["ana"][1], org_id, w.file.id)
    assert details and details["record"].get("externalParentId"), details

    class Refusing:
        def __getattr__(self, name: str) -> Any:  # noqa: ANN401
            return getattr(reader, name)

        async def check_access(self, *_a: object, **_k: object) -> Any:  # noqa: ANN401
            raise PermissionVerificationUnavailableError

    await hide_record_parents_from_reader(Refusing(), org_id, w.users["ana"][1], details, containers=("knowledgeBase", "folder"))
    record = details["record"]
    assert not {k: record.get(k) for k in FIELDS if record.get(k)}, record
    assert (record.get("fileRecord") or {}).get("path") is None, record.get("fileRecord")


async def _spec_view(writer: Any, reader: Any, org_id: str, shape: str, spec: str, names: dict[str, str],  # noqa: ANN401
                     *, without_hidden: bool, hub: bool) -> tuple[World, dict[str, str]]:
    w = await build_spec_world(writer, org_id, shape, spec, names, without_hidden=without_hidden)
    told = {"knowledge hub": await knowledge_hub(reader, w, "cal")} if hub else await _cal_view(writer, reader, w, with_hub=False)
    leaked = {surface: sorted(found) for surface, value in told.items() if (found := names_told(w, value))}
    assert not leaked, f"{spec}/{shape}: Cal is told a hidden folder: {leaked}"
    return w, {surface: w.neutral(value) for surface, value in told.items()}


async def case_spec_twins(writer: Any, reader: Any, org_id: str, shape: str, spec: str, *, hub: bool = False,  # noqa: ANN401
                          seed: int = 15) -> None:
    """The spec's three worlds (with its hidden folders, with them renamed, without them): Cal is told the same in
    all three, on every surface, and none of a hidden folder's names or ids. ``hub`` compares the Knowledge Hub rows
    instead."""
    chain = SPECS[spec][2]
    names = spec_names(seed, chain)
    renamed = {label: (name if readable else f"{name}-B") for (label, readable), name in zip(chain, names.values(), strict=True)}
    seen = {}
    for key, nm, without in (("with", names, False), ("renamed", renamed, False), ("without", names, True)):
        _, seen[key] = await _spec_view(writer, reader, org_id, shape, spec, nm, without_hidden=without, hub=hub)
    differ = {pair: [s for s in seen["with"] if seen["with"][s] != seen[other][s]]
              for pair, other in (("name", "renamed"), ("existence", "without"))}
    if any(differ.values()):
        # The leak check in _spec_view has already run on each world; what is left to differ in the hub rows is placement.
        raise (PlacementMismatch if hub else AssertionError)(f"{spec}/{shape}: the twins differ: {differ}")


# -- The stored source name ---------------------------------------------------------------------------------------

#: What ArangoDB's own collection schema answers for a source name it does not list.
REFUSED = object()


async def store_source_name(writer: Any, reader: Any, rid: str, name: object,  # noqa: ANN401
                            collection: str = CollectionNames.RECORDS.value) -> dict | object:
    """Store ``name`` as the node's ``connectorName`` (None: no name), as another build or older code wrote it: the
    app's schema check is off. ArangoDB's collection schema refuses a name it does not list, or a missing one where the
    name is required (``REFUSED``); a missing name is removed there with ``keepNull`` false."""
    provider = writer.provider
    try:
        if "arango" in str(getattr(writer, "name", "")).lower() and name is None:
            await reader.execute_query(
                f"UPDATE {{_key: @k}} WITH {{connectorName: null}} IN {collection} OPTIONS {{keepNull: false}}",
                bind_vars={"k": rid})
        else:
            with patch("app.schema.node_validator._enforced", return_value=False):
                await provider.update_node(rid, collection, {"connectorName": name})
    except Exception as exc:
        if "1620" in str(exc):
            return REFUSED
        raise
    return dict(await provider.get_document(rid, collection) or {})


async def case_write_back_keeps_the_source_name(writer: Any, reader: Any, org_id: str, name: object, via: str) -> None:  # noqa: ANN401
    """A parsed record written back (the sync processor: KB rename, move and push, Box descendants, the Jira close, the
    Slack edit, the OneDrive and Confluence DC permission syncs; ``batch_upsert_records`` itself: the Confluence mime
    fix) leaves a missing or unknown stored name as it was, and a file-only reader keeps getting the record page."""
    w = await build_world(writer, org_id, "sharepoint", "exists", "without")
    doc = await store_source_name(writer, reader, w.file.id, name)
    if doc is REFUSED:
        # Only ArangoDB refuses it, on the server: such a name cannot be stored there to be overwritten.
        assert "arango" in str(getattr(writer, "name", "")).lower(), writer
        return
    before = doc.get("connectorName")
    parsed = await writer.provider.get_record_by_id(w.file.id)
    assert parsed is not None and parsed.connector_name.value == "KB", parsed
    parsed = parsed.model_copy(update={"record_name": "renamed.pdf"})
    if via == "processor":
        processor, _ = build_processor(writer.provider, org_id)
        await processor.on_record_metadata_update(parsed)
    else:
        await writer.provider.batch_upsert_records([parsed])
    after = dict(await reader.get_document(w.file.id, CollectionNames.RECORDS.value) or {})
    assert after.get("recordName") == "renamed.pdf", after       # the write happened
    assert after.get("connectorName") == before, (repr(name), via, before, after.get("connectorName"))
    for person in ("ana", "cal"):
        record = _record(await record_api(reader, w, person))
        assert record.get("webUrl") == f"/record/{w.file.id}", (repr(name), via, person, record.get("webUrl"))
        assert w.file.weburl not in json.dumps(record), (repr(name), via, person)


async def case_a_source_name_that_is_not_the_apps_keeps_no_link(writer: Any, reader: Any, org_id: str, shape: str) -> None:  # noqa: ANN401
    """The link follows the record's app: a SharePoint or OneDrive file whose stored name an older write turned into the
    knowledge base's, or a Box file stored with another source's name, gives every reader its page on the record API,
    the model's header and citation, the tools' links and the Knowledge Hub rows. A file holding its own app's name
    keeps what its source keeps (the controls)."""
    w = await build_world(writer, org_id, shape, "exists", "without")
    own = SHAPES[shape].connector.value
    other = "KB" if shape != "box" else "DRIVE"
    for name, kept in ((own, shape in ITEM_LINK_SHAPES), (other, False)):
        doc = await store_source_name(writer, reader, w.file.id, name)
        assert doc is not REFUSED and doc.get("connectorName") == name, doc
        page = f"/record/{w.file.id}"
        for person in ("ana", "cal"):
            record = _record(await record_api(reader, w, person))
            assert record.get("webUrl") == (w.file.weburl if kept else page), (shape, name, person, record.get("webUrl"))
            model = await model_view(reader, w, person)
            assert (w.file.weburl in json.dumps(model)) is kept, (shape, name, person, model)
            assert f"Connector: {own}" in (model["header"] or ""), model["header"]     # the app's, whatever is stored
            links = await link_view(reader, w, person)
            assert (w.file.weburl in json.dumps(links)) is kept, (shape, name, person, links)
            row = _file_row(await knowledge_hub(reader, w, person)).get("webUrl")
            assert row == (w.file.weburl if kept else page), (shape, name, person, row)


async def case_group_write_back_keeps_the_source_name(writer: Any, reader: Any, org_id: str) -> None:  # noqa: ANN401
    """A record group read from the store and written back (``batch_upsert_record_groups``) leaves a missing source
    name missing: the write goes through, and the parser's knowledge-base default is not stored."""
    from app.models.entities import RecordGroup

    w = await build_world(writer, org_id, "sharepoint", "exists", "without")
    group = await writer.provider.get_record_group_by_external_id(w.connector_id, w.drive)
    assert group is not None, w.drive
    doc = await store_source_name(writer, reader, group.id, None, CollectionNames.RECORD_GROUPS.value)
    if doc is REFUSED or doc.get("connectorName") is not None:
        # ArangoDB's record group schema requires the name, so a group without one cannot be stored there.
        assert "arango" in str(getattr(writer, "name", "")).lower(), (writer, doc)
        return
    parsed = RecordGroup.from_arango_base_record_group(doc)
    assert parsed.connector_name.value == "KB", parsed
    await writer.provider.batch_upsert_record_groups([parsed.model_copy(update={"name": "Ops Drive renamed"})])
    after = dict(await reader.get_document(group.id, CollectionNames.RECORD_GROUPS.value) or {})
    assert after.get("groupName") == "Ops Drive renamed", after        # the write happened
    assert after.get("connectorName") is None, after


# -- the census: every surface that answers record documents --------------------------------------------------------

async def retrieve_api(provider: Any, w: World, person: str) -> dict:  # noqa: ANN401
    """``POST /retrieve`` for the person, the vector search answering with the stored file (as ``search_api``)."""
    from app.api.routes import search as routes
    from app.exceptions.fastapi_responses import Status

    stored = dict(await provider.get_document(w.file.id, CollectionNames.RECORDS.value) or {})
    vrid = f"v-{w.file.id}"
    retrieval = MagicMock()
    retrieval.search_with_filters = AsyncMock(return_value={
        "searchResults": [{"content": "Quarterly numbers", "score": 0.9, "virtual_record_id": vrid, "block_index": 0,
                           "metadata": _hit_metadata(stored, w.file.id)}],
        "records": [dict(stored)], "virtual_to_record_map": {vrid: dict(stored)},
        "status": Status.SUCCESS.value, "status_code": 200,
    })
    retrieval.blob_store = None
    response = await routes.retrieve(request=_request(w.users[person][1], w.org_id), body=routes.RetrieveQuery(query="numbers"),
                                     retrieval_service=retrieval, graph_provider=provider)
    body = json.loads(response.body)
    assert response.status_code == 200, body
    return body


#: Every HTTP route that answers record documents (``tests/unit/api/test_record_docs_census.py`` keeps this list whole),
#: each driven as the route runs it, with the org bound as the auth middleware binds it.
CENSUS_SURFACES: dict[str, Any] = {
    "GET /api/v1/records/{record_id}": record_api,
    "POST /api/v1/search": search_api,
    "POST /api/v1/retrieve": retrieve_api,
    "PUT /api/v1/kb/record/{record_id}": update_api,
    "GET /api/v1/knowledge-hub/nodes": knowledge_hub,
}


async def _told_as(reader: Any, w: World, person: str, surface: Any) -> object:  # noqa: ANN401
    from app.core.org_context import OrgContext, bind

    with bind(OrgContext(w.org_id, w.users[person][1], "user", "jwt", f"census-{person}")):
        return await surface(reader, w, person)


async def case_census(writer: Any, reader: Any, org_id: str, shape: str) -> None:  # noqa: ANN401
    """A file-only reader (Cal) is told no folder, drive or root above the file on any surface: no name, no id, no
    source id, no path segment. A reader of every container (Ana) is told the parent and the path (the control)."""
    w = await build_world(writer, org_id, shape, "name", HIDDEN_NAMES[0])
    group = await writer.provider.get_record_group_by_external_id(w.connector_id, w.drive)
    above = {role: rec for role, rec in w.records.items() if role != "file"}
    marks = {f"{role} {kind}": mark for role, rec in above.items()
             for kind, mark in (("name", rec.record_name), ("id", rec.id), ("source id", rec.external_record_id))
             if mark and (kind != "name" or rec.record_name != ROOT)}
    marks |= {"drive id": group.id if group else None, "drive source id": w.drive}
    for name, surface in CENSUS_SURFACES.items():
        told = json.dumps(await _told_as(reader, w, "cal", surface), default=str)
        leaked = sorted(label for label, mark in marks.items() if mark and mark.lower() in told.lower())
        assert not leaked, (shape, name, leaked)
    record = _record(await _told_as(reader, w, "ana", record_api))
    assert record.get("parentNodeId") == w.records["hidden"].id, (shape, record.get("parentNodeId"))
    path = (record.get("fileRecord") or {}).get("path")
    if SHAPES.get(shape, EXTRA_SHAPES.get(shape)).path(["x"], FILE, is_file=True) is not None:
        assert path and HIDDEN_NAMES[0] in path, (shape, path)
