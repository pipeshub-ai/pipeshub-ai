"""Against the connectors simulator: one Drive sync's labels end to end over HTTP. The Labels API is listed through
``drivelabels`` v2, the label ids are named in ``includeLabels`` on the Drive data source's file calls, and each file's
``labelInfo`` is read into values, as the Drive connectors do. Checked here:

- the reader a label is shown to gets its values;
- a reader it is not shown to gets them as unknown, never as no value;
- a token without a labels scope reads nothing and says so once.

Needs a simulator serving Google Workspace (CONNSIM_URL):

  rtest-remote.sh --sim <ref> --sim-serve google_workspace oss <branch> <label> -- \\
    tests/integration/graph_db/test_drive_labels_simulator.py -m integration
"""

from __future__ import annotations

import logging
import uuid
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import httpx
import pytest

from app.config.constants.arangodb import Connectors
from app.connectors.core.attributes.kit import field_ref
from app.connectors.sources.google.common.drive_label_sync import DriveLabelSync
from app.models import entities
from app.modules.attributes.claims import is_unreadable
from app.sources.external.google.drive.drive import GoogleDriveDataSource
from tests.integration.connector_sim.harness import SIM, point_google_at
from tests.support.in_memory_config import InMemoryConfigService

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300),
              pytest.mark.skipif(not SIM, reason="needs the connectors simulator (CONNSIM_URL)")]

CONN = "drive-sim-1"
logger = logging.getLogger("drive-labels-sim-it")


def _label(label_id: str) -> dict[str, Any]:
    def field(fid: str, name: str, options: dict[str, Any]) -> dict[str, Any]:
        return {"id": fid, "queryKey": f"labels/{label_id}.{fid}", "properties": {"displayName": name},
                "lifecycle": {"state": "PUBLISHED"}, **options}

    def choice(cid: str, name: str) -> dict[str, Any]:
        return {"id": cid, "properties": {"displayName": name}, "lifecycle": {"state": "PUBLISHED"}}

    return {"id": label_id, "revisionId": "1", "labelType": "SHARED", "properties": {"title": "Sim Contract"},
            "lifecycle": {"state": "PUBLISHED"}, "fields": [
                field("f1", "Stage", {"selectionOptions": {"choices": [choice("c-signed", "Signed")]}}),
                field("f2", "Regions", {"selectionOptions": {"listOptions": {}, "choices": [
                    choice("r-eu", "EU"), choice("r-us", "US")]}}),
                field("f3", "Value", {"integerOptions": {}}),
            ]}


class _World:
    def __init__(self, http: httpx.AsyncClient, owner: str, outsider: str, label_id: str, file_id: str) -> None:
        self.http, self.owner, self.outsider, self.label_id, self.file_id = http, owner, outsider, label_id, file_id

    def key(self, field_id: str) -> str:
        return f"{CONN}/{field_ref(self.label_id, field_id)}"


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_World]:
    monkeypatch.setattr(entities, "SOURCE_ATTRIBUTE_WRITERS", frozenset({Connectors.GOOGLE_DRIVE_WORKSPACE}))
    point_google_at(monkeypatch, SIM)
    http = httpx.AsyncClient(base_url=SIM, timeout=60)
    people = [p["email"] for p in (await http.get("/_sim/google/users")).json() if p["active"] and not p["is_admin"]]
    # A file two people can read: the label is shown to the first and not to the second.
    seen: dict[str, set[str]] = {}
    owner = outsider = file_id = ""
    for person in people[:12]:
        seen[person] = await _readable_files(http, person)
        for other, files in seen.items():
            common = sorted(files & seen[person]) if other != person else []
            if common:
                owner, outsider, file_id = other, person, common[0]
                break
        if file_id:
            break
    assert file_id, "no file two of the simulator's people can read"
    label_id = f"lbl-it-{uuid.uuid4().hex[:8]}"
    r = await http.post("/_sim/google/labels", json={"label": _label(label_id), "readers": [owner]})
    assert r.status_code == 200, r.text[:300]
    r = await http.post(f"/_sim/google/files/{file_id}/labels", json={"label_id": label_id, "fields": {
        "f1": ["c-signed"], "f2": ["r-eu", "r-us"], "f3": [120000]}})
    assert r.status_code == 200, r.text[:300]
    yield _World(http, owner, outsider, label_id, file_id)
    await http.post(f"/_sim/google/files/{file_id}/labels", json={"label_id": label_id, "remove": True})
    await http.aclose()


async def _readable_files(http: httpx.AsyncClient, person: str) -> set[str]:
    files: set[str] = set()
    token = ""
    while True:
        r = await http.get("/drive/v3/files", headers={"Authorization": f"Bearer sim:{person}"},
                           params={"q": "trashed = false", "pageSize": 1000, "pageToken": token,
                                   "fields": "nextPageToken, files(id, mimeType)"})
        assert r.status_code == 200, r.text[:300]
        body = r.json()
        files |= {f["id"] for f in body["files"] if f["mimeType"] != "application/vnd.google-apps.folder"}
        token = body.get("nextPageToken") or ""
        if not token:
            return files


def _sync(admin: str) -> DriveLabelSync:
    from app.sources.client.google import google as google_client

    async def build(reader: str | None) -> Any:  # noqa: ANN401
        return google_client.build("drivelabels", "v2", credentials=SimpleNamespace(subject=reader or admin))

    connector = SimpleNamespace(connector_name=Connectors.GOOGLE_DRIVE_WORKSPACE, connector_id=CONN, logger=logger,
                                config_service=InMemoryConfigService(),
                                data_entities_processor=SimpleNamespace(org_id="org-drive-labels-sim"))
    return DriveLabelSync(connector, build)


async def _file_as(w: _World, sync: DriveLabelSync, reader: str) -> dict[str, Any]:
    from app.sources.client.google import google as google_client

    drive = GoogleDriveDataSource(google_client.build("drive", "v3", credentials=SimpleNamespace(subject=reader)))
    return await sync.wrap(drive).files_get(fileId=w.file_id, fields="id, labelInfo")


async def test_a_reader_the_label_is_shown_to_reads_its_values_through_include_labels(world: _World) -> None:
    w = world
    sync = _sync(w.owner)
    await sync.load()
    assert sync.state == "read" and w.label_id in sync.include
    payload = await _file_as(w, sync, w.owner)
    assert [label["id"] for label in payload["labelInfo"]["labels"]] == [w.label_id]
    values = sync.values(payload, await sync.readable_for(w.owner))
    assert values == {w.key("f1"): "c-signed", w.key("f2"): ["r-eu", "r-us"], w.key("f3"): 120000}


async def test_a_reader_the_label_is_not_shown_to_holds_its_fields_as_unknown(world: _World) -> None:
    w = world
    sync = _sync(w.owner)
    await sync.load()
    payload = await _file_as(w, sync, w.outsider)
    assert not (payload.get("labelInfo") or {}).get("labels")
    values = sync.values(payload, await sync.readable_for(w.outsider))
    assert set(values) >= {w.key("f1"), w.key("f2"), w.key("f3")}
    assert all(is_unreadable(values[w.key(f)]) for f in ("f1", "f2", "f3"))


async def test_a_token_without_a_labels_scope_reads_no_labels(world: _World, caplog: pytest.LogCaptureFixture) -> None:
    w = world
    caplog.set_level(logging.INFO)
    # The simulator's scoped token form: a consent holding Drive but no labels scope.
    sync = _sync(f"{w.owner};scope=https://www.googleapis.com/auth/drive.readonly")
    await sync.load()
    assert sync.state == "scope_missing" and sync.include == []
    assert [r for r in caplog.records if r.getMessage() == "drive_labels.scope_missing"]
    payload = await _file_as(w, sync, w.owner)
    assert "labelInfo" not in payload and sync.values(payload, frozenset()) is None
