"""An independent hidden-twin check of the record route, kept beside ``test_record_parent_twins.py`` as a second gate.

Hidden twin: two worlds that differ only in the name of a folder the reader cannot
read. Cal holds a per-item share on ``q3-report.pdf``; its parent folder is shared
with the owner only. The record API (``get_record_by_id``, the route Node proxies as
``GET /knowledgeBase/record/:id``) is called as Cal, on the production
provider classes, against real Neo4j and ArangoDB, with records written by the real
``DataSourceEntitiesProcessor``. ``path`` is shaped the way each connector stores it.
"""

import json
import re
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import CollectionNames, Connectors, OriginTypes
from app.connectors.api.router import get_record_by_id
from app.models.entities import (
    AppUser,
    FileRecord,
    RecordGroup,
    RecordGroupType,
    RecordType,
)
from app.models.permission import EntityType, Permission, PermissionType
from app.utils.chat_helpers import (
    _build_record_dict_from_graph_base,
    create_record_instance_from_dict,
)

from ..processor_harness import build_processor
from ..write_path_support import ORG, TS, _seed_app, _seed_org, _suffix

pytestmark = pytest.mark.integration

DEMO_CHECK = "app.modules.demo_data.access.is_hidden_demo_record"

# connector -> (enum, app type, app group, path as the connector stores it for a file under <hidden>)
SHAPES = {
    "box": (Connectors.BOX, "BOX", "Box", lambda h: f"/All Files/{h}/q3-report.pdf"),
    "dropbox": (Connectors.DROPBOX, "DROPBOX", "Dropbox", lambda h: f"/{h.lower()}/q3-report.pdf"),
    "onedrive": (Connectors.ONEDRIVE, "ONEDRIVE", "Microsoft", lambda h: f"/drive/root:/{h}"),
}
HIDDEN = ("Project-Falcon-Layoffs-2027", "Team-Offsite-Photos")


def grant(email: str, role: PermissionType = PermissionType.READ) -> Permission:
    return Permission(email=email, type=role, entity_type=EntityType.USER)


async def _user(backend, email: str) -> tuple[str, str]:
    key, uid = f"user-{_suffix()}", f"uid-{_suffix()}"
    await backend.provider.batch_upsert_nodes(
        [{"_key": key, "userId": uid, "email": email, "orgId": ORG,
          "isActive": True, "createdAtTimestamp": TS, "updatedAtTimestamp": TS}],
        collection=CollectionNames.USERS.value,
    )
    return key, uid


def _request(uid: str) -> SimpleNamespace:
    container = MagicMock()
    container.config_service.return_value = AsyncMock()
    return SimpleNamespace(app=SimpleNamespace(container=container),
                           state=SimpleNamespace(user={"userId": uid, "orgId": ORG}))


async def _world(backend, kind: str, hidden: str) -> dict:
    enum, app_type, group, path_of = SHAPES[kind]
    processor, _ = build_processor(backend.provider, ORG)
    connector_id = f"conn-{_suffix()}"
    await _seed_app(backend, connector_id, name=group, app_type=app_type, app_group=group)
    emails = {p: f"{p}-{_suffix()}@acme.com" for p in ("ana", "cal")}
    users = {p: await _user(backend, e) for p, e in emails.items()}
    await processor.on_new_app_users([
        AppUser(app_name=enum, connector_id=connector_id, source_user_id=f"u-{p}", email=e, full_name=p, is_active=True)
        for p, e in emails.items()
    ])
    drive = f"drive-{_suffix()}"
    await processor.on_new_record_groups([(RecordGroup(
        org_id=ORG, name="Ana's drive", external_group_id=drive, connector_name=enum, connector_id=connector_id,
        group_type=RecordGroupType.DRIVE, inherit_permissions=False), [grant(emails["ana"], PermissionType.OWNER)])])
    owner = grant(emails["ana"], PermissionType.OWNER)

    def rec(name: str, parent: FileRecord | None, *, folder: bool, path: str | None) -> FileRecord:
        return FileRecord(
            id=str(uuid.uuid4()), org_id=ORG, record_name=name, record_type=RecordType.FILE,
            record_group_type=RecordGroupType.DRIVE.value, external_record_group_id=drive,
            external_record_id=f"ext-{_suffix()}", version=0, origin=OriginTypes.CONNECTOR.value,
            connector_name=enum, connector_id=connector_id, is_file=not folder,
            extension=None if folder else "pdf", mime_type="text/directory" if folder else "application/pdf",
            parent_external_record_id=parent.external_record_id if parent else None,
            parent_record_type=RecordType.FILE if parent else None,
            inherit_permissions=False, rewrite_permissions=True, path=path,
        )
    folder = rec(hidden, None, folder=True, path=None)
    report = rec("q3-report.pdf", folder, folder=False, path=path_of(hidden))
    await processor.on_new_records([(folder, [owner]), (report, [owner, grant(emails["cal"])])])
    return {"folder": folder, "report": report, "users": users, "connector_id": connector_id, "drive": drive}


async def _get(backend, uid: str, record_id: str) -> dict | int:
    from fastapi import HTTPException
    try:
        with patch(DEMO_CHECK, AsyncMock(return_value=False)):
            return await get_record_by_id(record_id, _request(uid), graph_provider=backend.provider)
    except HTTPException as exc:
        return exc.status_code


def _normal(payload: dict, w: dict) -> str:
    text = json.dumps(payload, sort_keys=True, default=str)
    names = {w["folder"].id: "<FOLDER_ID>", w["report"].id: "<REPORT_ID>",
             w["folder"].external_record_id: "<FOLDER_EXT>", w["report"].external_record_id: "<REPORT_EXT>",
             w["connector_id"]: "<CONN>", w["drive"]: "<DRIVE>"}
    for p, (key, uid) in w["users"].items():
        names[key], names[uid] = f"<{p}_KEY>", f"<{p}_UID>"
    for real, ph in names.items():
        text = text.replace(real, ph)
    text = re.sub(r'"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"', '"<UUID>"', text)
    text = re.sub(r'"_rev": "[^"]*"', '"_rev": "<REV>"', text)
    return re.sub(r'(Timestamp|At)": \d+', r'\1": 0', text)


@pytest.fixture
async def production_backend(backend):  # noqa: ANN201
    """The backend's store, read through the class production builds (``app.edition_services``)."""
    from app import edition_services
    base = type(backend.provider)
    backend.production_cls = getattr(edition_services, base.__name__)
    backend.base_cls = base
    await _seed_org(backend)
    yield backend
    backend.provider.__class__ = base


@pytest.mark.parametrize("kind", sorted(SHAPES))
async def test_the_record_route_names_no_hidden_folder(production_backend, kind: str) -> None:
    backend = production_backend
    # Written by the shared processor through the base class (the harness's writer); read through the production class.
    backend.provider.__class__ = backend.base_cls
    worlds = [await _world(backend, kind, h) for h in HIDDEN]
    backend.provider.__class__ = backend.production_cls
    out = {"store": backend.name, "connector": kind, "provider": type(backend.provider).__module__, "worlds": []}
    normals = []
    for hidden, w in zip(HIDDEN, worlds):
        cal_key, cal_uid = w["users"]["cal"]
        ana_key, ana_uid = w["users"]["ana"]
        # Controls: Cal reads the file, not the folder; Ana reads both.
        cal_on = set((await backend.provider.check_access(cal_key, ORG, node_ids=[w["report"].id, w["folder"].id])).node_ids)
        ana_on = set((await backend.provider.check_access(ana_key, ORG, node_ids=[w["report"].id, w["folder"].id])).node_ids)
        assert w["report"].id in cal_on and w["folder"].id not in cal_on, cal_on
        assert {w["report"].id, w["folder"].id} <= ana_on
        folder_as_cal = await _get(backend, cal_uid, w["folder"].id)
        assert folder_as_cal == 404, folder_as_cal
        body = await _get(backend, cal_uid, w["report"].id)
        assert isinstance(body, dict), body
        rec = body["record"]
        llm = create_record_instance_from_dict(_build_record_dict_from_graph_base(rec), graph_doc=rec.get("fileRecord") or {})
        llm_text = llm.to_llm_context() if llm else ""
        text = json.dumps(body, default=str)
        out["worlds"].append({
            "hidden": hidden, "folder_as_cal": folder_as_cal,
            "hidden_name_in_response": hidden in text or hidden.lower() in text,
            "fileRecord.path": (rec.get("fileRecord") or {}).get("path"),
            "externalParentId": rec.get("externalParentId"), "folder_external_id": w["folder"].external_record_id,
            "parentNodeId": rec.get("parentNodeId"), "folder_node_id": w["folder"].id,
            "recordGroupId": rec.get("recordGroupId"), "externalGroupId": rec.get("externalGroupId"),
            "llm_external_parent_line": next((ln for ln in llm_text.split("\n") if ln.startswith("External Parent ID")), None),
            "record_keys": sorted(rec), "top_keys": sorted(body),
        })
        normals.append(_normal(body, w))
    out["twin_responses_differ"] = normals[0] != normals[1]
    masked = [n.replace(h, "<HIDDEN>").replace(h.lower(), "<HIDDEN>") for n, h in zip(normals, HIDDEN)]
    out["equal_once_hidden_name_masked"] = masked[0] == masked[1]
    a, b = normals
    i = next((k for k in range(min(len(a), len(b))) if a[k] != b[k]), None)
    out["first_diff"] = None if i is None else {"a": a[max(0, i - 60):i + 60], "b": b[max(0, i - 60):i + 60]}
    # The claim, stated as the assertion a fix must turn red -> green: the reader is told the hidden name.
    assert not any(wd["hidden_name_in_response"] for wd in out["worlds"]), json.dumps(out, indent=1, default=str)[:3000]
