"""The purge of a deleted user: graph last, a stored answer every time."""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.services.principal_lifecycle import user_purge
from app.services.principal_lifecycle.purge_results import user_result_key
from app.services.principal_lifecycle.user_purge import PurgeDeps, purge_user
from tests.unit.services.principal_lifecycle.support import FakeGraph, FakeKv

ORG = "org-1"


def _world() -> FakeGraph:
    g = FakeGraph()
    g.put("users", "uk", userId="u1", email="u1@test.local", isActive=False)
    g.put("users", "hk", userId="admin1", isActive=True)
    g.put("apps", "kb-1", orgId=ORG, type="KB", createdBy="u1", name="U1-kb")
    g.link("permission", "users", "uk", "apps", "kb-1", role="OWNER")
    g.put("records", "art-1", orgId=ORG, recordType="ARTIFACT", externalRecordId="doc-1")
    g.put("artifacts", "art-1", orgId=ORG)
    g.link("permission", "users", "uk", "records", "art-1", role="OWNER")
    g.put("records", "rec-shared", orgId=ORG, recordType="FILE")
    g.link("permission", "users", "uk", "records", "rec-shared", role="OWNER")
    return g


class _Blobs:
    def __init__(self) -> None:
        self.purged: list[str] = []

    async def purge_document(self, org_id: str, document_id: str) -> int:
        self.purged.append(document_id)
        return 1


@pytest.fixture
def dirs(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    removed: list[tuple[str, str]] = []

    def remove_user_dir(org_id: str, user_id: str) -> bool:
        removed.append((org_id, user_id))
        return True

    monkeypatch.setattr(user_purge.local_repo_store, "remove_user_dir", remove_user_dir)
    return removed


def _deps(g: FakeGraph, kv: FakeKv, blobs: Any = None) -> PurgeDeps:  # noqa: ANN401
    producer = AsyncMock()
    producer.send_message = AsyncMock(return_value=True)
    return PurgeDeps(
        graph=g, config_service=kv, producer=producer, blobs=blobs or _Blobs(),
        erase_user_kv=AsyncMock(), logger=logging.getLogger("test"),
    )


async def _purge(deps: PurgeDeps, *, heir: str | None = "admin1", dry_run: bool = False, key: str | None = "uk") -> dict:
    return await purge_user(deps, ORG, "u1", key, heir, dry_run=dry_run)


async def test_active_user_refused(dirs: list) -> None:
    g, kv = _world(), FakeKv({})
    g.docs["users"]["uk"]["isActive"] = True
    assert (await _purge(_deps(g, kv)))["state"] == "refused"
    assert g.docs["users"]["uk"] and kv.keys[user_result_key(ORG, "u1")]["state"] == "refused"


async def test_missing_user_done(dirs: list) -> None:
    kv = FakeKv({})
    assert (await _purge(_deps(FakeGraph(), kv), key=None))["state"] == "done"
    assert kv.keys[user_result_key(ORG, "u1")]["counts"] == {}


async def test_busy_while_personal_connector_present(dirs: list) -> None:
    g, kv = _world(), FakeKv({})
    g.put("apps", "c-1", orgId=ORG, type="Google Drive", scope="personal", createdBy="u1", isActive=False)
    deps = _deps(g, kv)
    result = await _purge(deps)
    assert result["state"] == "busy"
    assert g.docs["apps"]["c-1"]["status"] == "DELETING"
    topics = [c.kwargs["topic"] for c in deps.producer.send_message.await_args_list]
    assert topics == ["entity-events", "sync-events"]
    assert "uk" in g.docs["users"]
    # A second pass while the delete runs sends nothing again.
    await _purge(deps)
    assert deps.producer.send_message.await_count == 2


async def test_order_graph_last(dirs: list) -> None:
    g, kv = _world(), FakeKv({})
    deps = _deps(g, kv)
    result = await _purge(deps)
    assert result["state"] == "done"
    assert g.calls[-1] == "delete_nodes_and_edges:users"
    assert "uk" not in g.docs["users"]
    assert g.docs["apps"]["kb-1"]["createdBy"] == "admin1"
    assert "art-1" not in g.docs["records"] and "art-1" not in g.docs["artifacts"]
    assert "rec-shared" in g.docs["records"]
    deps.erase_user_kv.assert_awaited_once()
    assert result["counts"]["artifacts"] == 1 and result["counts"]["kbs"] == 1


async def test_dry_run_counts_only(dirs: list) -> None:
    g, kv = _world(), FakeKv({})
    result = await _purge(_deps(g, kv), dry_run=True)
    assert result == {"state": "dryRun", "counts": {"personalConnectors": 0, "kbs": 1, "agents": 0, "templates": 0}}
    assert "uk" in g.docs["users"] and g.docs["apps"]["kb-1"]["createdBy"] == "u1"
    assert dirs == [] and g.calls == []


async def test_no_heir_erases_skills_instead(dirs: list) -> None:
    g, kv = _world(), FakeKv({})
    g.put("agentSkills", "org-1_mine", orgId=ORG, name="mine", createdBy="uk")
    result = await _purge(_deps(g, kv), heir=None)
    assert result["state"] == "done" and result["counts"]["skillsErased"] == 1
    assert "org-1_mine" not in g.docs["agentSkills"]
    assert g.docs["apps"]["kb-1"]["createdBy"] == "u1"


async def test_local_repo_user_dir_removed(dirs: list) -> None:
    await _purge(_deps(_world(), FakeKv({})))
    assert dirs == [(ORG, "u1")]


async def test_result_written_even_on_failure(dirs: list) -> None:
    g, kv = _world(), FakeKv({})

    real = g.delete_nodes_and_edges

    async def boom(keys: list[str], collection: str, **kw: object) -> None:
        if collection == "users":
            raise RuntimeError("store down")
        await real(keys, collection, **kw)

    g.delete_nodes_and_edges = boom  # type: ignore[method-assign]
    result = await _purge(_deps(g, kv))
    assert result["state"] == "failed" and result["error"] == "graph"
    assert kv.keys[user_result_key(ORG, "u1")]["error"] == "graph"


async def test_unstored_answer_raises(dirs: list) -> None:
    kv = FakeKv({})
    kv.set_config = AsyncMock(return_value=False)  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        await _purge(_deps(_world(), kv))
