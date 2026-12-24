"""The hidden twin of ``graph_permissions/connectors/test_record_detail_hidden_parent.py`` on PostgreSQL, written by
the real processor through the base provider and read by the route through the production provider class."""

import json
import uuid
from types import SimpleNamespace

import pytest

from app.core.org_context import OrgContext, bind

from ...graph_permissions import write_path_support as wps
from ...graph_permissions.connectors import test_record_detail_hidden_parent as probe

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("kind", sorted(probe.SHAPES))
async def test_the_record_route_names_no_hidden_folder_pg(pg_provider, pg_service_provider, kind: str, monkeypatch) -> None:
    ORG = uuid.uuid4().hex[:24]   # PostgreSQL checks the org id's format
    monkeypatch.setattr(probe, "ORG", ORG)
    monkeypatch.setattr(wps, "ORG", ORG)
    with bind(OrgContext(ORG, None, "job", "job:test", "t")):
        backend = SimpleNamespace(provider=pg_provider, name="postgres")
        await wps._seed_org(backend)
        worlds = [await probe._world(backend, kind, h) for h in probe.HIDDEN]
        reader = SimpleNamespace(provider=pg_service_provider, name="postgres")
        out = {"store": "postgres", "connector": kind, "provider": type(pg_service_provider).__module__, "worlds": []}
        normals = []
        for hidden, w in zip(probe.HIDDEN, worlds):
            cal_key, cal_uid = w["users"]["cal"]
            cal_on = set((await pg_service_provider.check_access(cal_key, ORG, node_ids=[w["report"].id, w["folder"].id])).node_ids)
            assert w["report"].id in cal_on and w["folder"].id not in cal_on, cal_on
            folder_as_cal = await probe._get(reader, cal_uid, w["folder"].id)
            assert folder_as_cal == 404, folder_as_cal
            body = await probe._get(reader, cal_uid, w["report"].id)
            assert isinstance(body, dict), body
            rec = body["record"]
            text = json.dumps(body, default=str)
            out["worlds"].append({
                "hidden": hidden, "folder_as_cal": folder_as_cal,
                "hidden_name_in_response": hidden in text or hidden.lower() in text,
                "fileRecord.path": (rec.get("fileRecord") or {}).get("path"),
                "externalParentId": rec.get("externalParentId"), "folder_external_id": w["folder"].external_record_id,
            })
            normals.append(probe._normal(body, w))
        masked = [n.replace(h, "<HIDDEN>").replace(h.lower(), "<HIDDEN>") for n, h in zip(normals, probe.HIDDEN)]
        out["twin_responses_differ"] = normals[0] != normals[1]
        out["equal_once_hidden_name_masked"] = masked[0] == masked[1]
        assert not any(wd["hidden_name_in_response"] for wd in out["worlds"]), json.dumps(out, indent=1)
