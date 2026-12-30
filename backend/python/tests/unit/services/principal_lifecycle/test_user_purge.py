"""The purge of a deleted user: graph last, a stored answer every time."""

from __future__ import annotations

import copy
import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.services.principal_lifecycle import user_purge
from app.services.principal_lifecycle.purge_results import user_result_key
from app.services.principal_lifecycle.user_handover import handover_key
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


@pytest.mark.parametrize("key", [None, "gone"])
async def test_missing_graph_user_still_clears_what_the_user_id_finds(dirs: list, key: str | None) -> None:
    g, kv = FakeGraph(), FakeKv({})
    g.put("users", "hk", userId="admin1", isActive=True)
    g.put("apps", "kb-1", orgId=ORG, type="KB", createdBy="u1", name="U1-kb")
    g.put("agentInstances", "ag-1", createdBy="gone")
    deps = _deps(g, kv)
    result = await _purge(deps, key=key)
    assert result["state"] == "done"
    assert kv.keys[user_result_key(ORG, "u1")]["counts"]["personalConnectors"] == 0
    assert dirs == [(ORG, "u1")]
    deps.erase_user_kv.assert_awaited_once()
    # What the user id (or a known stale key) names still passes to the heir.
    assert g.docs["apps"]["kb-1"]["createdBy"] == "admin1" and g.edge("permission", "users", "hk", "apps", "kb-1")
    assert g.docs["agentInstances"]["ag-1"]["createdBy"] == ("hk" if key == "gone" else "gone")
    assert "graphUser" not in result["counts"]


async def test_removal_markers_and_connections_go(dirs: list) -> None:
    g = _world()
    g.put("apps", "jira", orgId=ORG, type="Jira", scope="team")
    kv = FakeKv({
        "/services/connectors/jira/users/u1": {"userId": "u1"},
        "/services/connectors/jira/removed/u1/100": {"removedAt": 100},
        "/services/connectors/jira/removed/u2/100": {"removedAt": 100},
        "/services/janitor/userPurge/handedOver/org-1/u1": {"heirKey": "hk", "items": []},
    })
    result = await _purge(_deps(g, kv))
    assert result["state"] == "done"
    assert "/services/janitor/userPurge/handedOver/org-1/u1" not in kv.keys  # nothing is left to give back
    assert result["counts"]["perUserConnections"] == 1 and result["counts"]["removalMarkers"] == 2
    assert [k for k in kv.keys if "/jira/" in k] == ["/services/connectors/jira/removed/u2/100"]


async def test_the_files_of_a_project_go_to_its_owner_when_the_hand_over_did_not_move_them(dirs: list) -> None:
    g = _world()
    g.put("users", "jk", userId="admin2", isActive=True)
    g.put("apps", "kb-p", orgId=ORG, type="KB", isHidden=True, createdBy="admin1", name="project:p")
    g.link("permission", "users", "hk", "apps", "kb-p", role="OWNER")
    item = {"c": "apps", "id": "kb-p", "at": 1, "set": {"createdBy": "u1"}, "heirRole": None}
    kv = FakeKv({handover_key(ORG, "u1"): {"heirUserId": "admin1", "heirKey": "hk", "items": [item]}})
    before = copy.deepcopy((g.docs, g.edges, kv.keys[handover_key(ORG, "u1")]))
    counted = await purge_user(_deps(g, kv), ORG, "u1", "uk", "admin2", dry_run=True, project_owners={"kb-p": "admin2"})
    assert (g.docs, g.edges, kv.keys[handover_key(ORG, "u1")]) == before
    result = await purge_user(_deps(g, kv), ORG, "u1", "uk", "admin2", dry_run=False, project_owners={"kb-p": "admin2"})
    assert result["state"] == "done"
    assert counted["counts"]["kbs"] == result["counts"]["kbs"]
    assert g.docs["apps"]["kb-p"]["createdBy"] == "admin2"
    assert g.edge("permission", "users", "jk", "apps", "kb-p")["role"] == "OWNER"
    assert g.edge("permission", "users", "hk", "apps", "kb-p") is None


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


async def test_a_connector_delete_that_failed_is_reported_and_asked_again(dirs: list) -> None:
    g, kv = _world(), FakeKv({})
    g.put("apps", "c-1", orgId=ORG, type="Local Repo", scope="personal", createdBy="u1", isActive=False)
    deps = _deps(g, kv)
    first = await _purge(deps)
    assert first["state"] == "busy" and first["deleting"] == ["c-1"]
    # The delete failed: the connector is back to no status, still there.
    g.docs["apps"]["c-1"]["status"] = None
    again = await purge_user(deps, ORG, "u1", "uk", "admin1", dry_run=False, connector_deletes=first["deleting"])
    assert again["state"] == "failed" and again["error"] == "personalConnectors"
    assert again["counts"]["connectorDeletesFailed"] == 1 and again["deleting"] == ["c-1"]
    assert kv.keys[user_result_key(ORG, "u1")]["state"] == "failed"
    assert g.docs["apps"]["c-1"]["status"] == "DELETING"
    assert deps.producer.send_message.await_count == 4
    assert "uk" in g.docs["users"]
    # Without the earlier answer it is a first request, not a failure.
    g.docs["apps"]["c-1"]["status"] = None
    assert (await _purge(deps))["state"] == "busy"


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


@pytest.mark.parametrize("source", [False, True])
async def test_with_a_custom_source_its_own_step_removes_the_node(
    dirs: list, monkeypatch: pytest.MonkeyPatch, source: bool,
) -> None:
    g, kv, seen = _world(), FakeKv({}), []

    async def remove(org_id: str, node_id: str) -> None:
        seen.append((org_id, node_id, "uk" in g.docs["users"]))
        await g.delete_nodes_and_edges([node_id], "users")

    async def has_source(store: Any, org_id: str) -> bool:  # noqa: ANN401
        return source

    monkeypatch.setattr(user_purge, "has_source", has_source)
    monkeypatch.setattr(user_purge, "doors_for", lambda *_: SimpleNamespace(remove=remove))
    assert (await _purge(_deps(g, kv)))["state"] == "done"
    assert seen == ([(ORG, "uk", True)] if source else [])
    assert "uk" not in g.docs["users"]
    assert g.calls.count("delete_nodes_and_edges:users") == 1


async def test_a_node_that_could_not_be_emptied_is_reported_and_the_next_request_removes_it(
    dirs: list, monkeypatch: pytest.MonkeyPatch,
) -> None:
    g, kv, full = _world(), FakeKv({}), [True]

    async def remove(org_id: str, node_id: str) -> None:
        if full.pop():
            raise RuntimeError("the user node was given new entries each time it was emptied")
        await g.delete_nodes_and_edges([node_id], "users")

    monkeypatch.setattr(user_purge, "has_source", AsyncMock(return_value=True))
    monkeypatch.setattr(user_purge, "doors_for", lambda *_: SimpleNamespace(remove=remove))
    deps = _deps(g, kv)
    first = await purge_user(deps, ORG, "u1", "uk", "admin1", dry_run=False, requested_at=1)
    # What Node reads: "failed" is asked again at the janitor's next run, and "error" is kept as the reason.
    assert (first["state"], first["error"]) == ("failed", "graph")
    assert kv.keys[user_result_key(ORG, "u1")]["state"] == "failed"
    assert "uk" in g.docs["users"]
    full.append(False)
    again = await purge_user(deps, ORG, "u1", "uk", "admin1", dry_run=False, requested_at=2)
    assert (again["state"], kv.keys[user_result_key(ORG, "u1")]["state"]) == ("done", "done")
    assert "uk" not in g.docs["users"]


async def test_records_stop_naming_the_purged_uploader(dirs: list) -> None:
    g, kv = _world(), FakeKv({})
    g.put("records", "up-1", orgId=ORG, recordType="FILE", uploadedBy="u1")
    g.put("records", "up-2", orgId=ORG, recordType="FILE", uploadedBy="someone-else")
    g.put("records", "up-3", orgId="org-2", recordType="FILE", uploadedBy="u1")
    result = await _purge(_deps(g, kv))
    assert result["state"] == "done" and result["counts"]["uploaderCleared"] == 1
    assert "uploadedBy" not in g.docs["records"]["up-1"]
    assert g.docs["records"]["up-2"]["uploadedBy"] == "someone-else"
    assert g.docs["records"]["up-3"]["uploadedBy"] == "u1"
    # Again: nothing names them any more.
    assert await user_purge.forget_uploader(g, ORG, ["u1", "uk"]) == 0


async def test_dry_run_counts_only(dirs: list) -> None:
    g, kv = _world(), FakeKv({})
    result = await _purge(_deps(g, kv), dry_run=True)
    assert result == {"state": "dryRun", "counts": {"personalConnectors": 0, "kbs": 1, "agents": 0, "templates": 0, "teams": 0}}
    assert "uk" in g.docs["users"] and g.docs["apps"]["kb-1"]["createdBy"] == "u1"
    assert dirs == [] and g.calls == []


def _data_world() -> FakeGraph:
    """kb-1, ag-p and tp-p only the user reaches; kb-2 is shared with a team, ag-s with another user."""
    g = _world()
    g.put("apps", "kb-2", orgId=ORG, type="KB", createdBy="u1", name="Team-kb")
    g.link("permission", "users", "uk", "apps", "kb-2", role="OWNER")
    g.link("permission", "teams", "t1", "apps", "kb-2", role="READER")
    for coll, key in (("agentInstances", "ag-p"), ("agentInstances", "ag-s"), ("agentTemplates", "tp-p")):
        g.put(coll, key, createdBy="uk")
        g.link("permission", "users", "uk", coll, key, role="OWNER")
    g.link("permission", "users", "other", "agentInstances", "ag-s", role="READER")
    g.put("agentInstances", "ag-gone", createdBy="uk", isDeleted=True)
    return g


async def test_delete_data_deletes_what_only_the_user_reaches_and_hands_over_the_rest(dirs: list) -> None:
    g, kv = _data_world(), FakeKv({})
    g.put("agentSkills", "org-1_mine", orgId=ORG, name="mine", createdBy="uk")
    deps = _deps(g, kv)
    deps.delete_kb = AsyncMock(return_value={"success": True})
    result = await purge_user(deps, ORG, "u1", "uk", "admin1", dry_run=False, delete_data=True)
    assert result["state"] == "done"
    deps.delete_kb.assert_awaited_once_with("kb-1")
    assert g.docs["apps"]["kb-2"]["createdBy"] == "admin1"
    assert g.docs["agentInstances"]["ag-s"]["createdBy"] == "hk"
    assert g.docs["agentInstances"]["ag-p"]["isDeleted"] is True
    assert g.docs["agentTemplates"]["tp-p"]["isDeleted"] is True
    assert "org-1_mine" not in g.docs["agentSkills"]
    c = result["counts"]
    assert (c["kbs"], c["agents"], c["templates"]) == (1, 1, 0)
    assert (c["kbsDeleted"], c["agentsDeleted"], c["templatesDeleted"]) == (1, 1, 1)


@pytest.mark.parametrize("delete_data", [False, True])
@pytest.mark.parametrize("state", [{"isActive": False}, {"isDisabled": True}])
async def test_an_heir_removed_or_switched_off_fails_the_purge_and_the_next_one_gets_everything(
    dirs: list, state: dict, delete_data: bool,
) -> None:
    g, kv = _data_world(), FakeKv({})
    g.put("agentSkills", "org-1_mine", orgId=ORG, name="mine", createdBy="uk")
    g.docs["users"]["hk"].update(state)
    g.put("users", "jk", userId="admin2", isActive=True)
    before = copy.deepcopy(g.docs)
    deps = _deps(g, kv)
    deps.delete_kb = AsyncMock(return_value={"success": True})

    result = await purge_user(deps, ORG, "u1", "uk", "admin1", dry_run=False, delete_data=delete_data)
    # "failed" is what makes the sender ask again, with an heir chosen again.
    assert (result["state"], result["error"]) == ("failed", "transfer")
    assert kv.keys[user_result_key(ORG, "u1")]["state"] == "failed"
    assert g.docs == before and dirs == []
    deps.delete_kb.assert_not_called()
    deps.erase_user_kv.assert_not_called()

    result = await purge_user(deps, ORG, "u1", "uk", "admin2", dry_run=False, delete_data=delete_data)
    assert result["state"] == "done"
    assert g.docs["apps"]["kb-2"]["createdBy"] == "admin2"
    assert g.docs["apps"]["kb-1"]["createdBy"] == ("u1" if delete_data else "admin2")  # deleted by delete_kb, a mock here
    assert deps.delete_kb.await_count == int(delete_data)
    assert "uk" not in g.docs["users"]


async def test_delete_data_dry_run_counts_only(dirs: list) -> None:
    g, kv = _data_world(), FakeKv({})
    deps = _deps(g, kv)
    deps.delete_kb = AsyncMock()
    result = await purge_user(deps, ORG, "u1", "uk", "admin1", dry_run=True, delete_data=True)
    assert result["counts"] == {
        "personalConnectors": 0, "kbs": 1, "agents": 1, "templates": 0, "teams": 0,
        "kbsDeleted": 1, "agentsDeleted": 1, "templatesDeleted": 1,
    }
    deps.delete_kb.assert_not_awaited()
    assert "isDeleted" not in g.docs["agentInstances"]["ag-p"]


async def test_delete_data_kb_delete_failure_fails_the_step(dirs: list) -> None:
    g, kv = _data_world(), FakeKv({})
    deps = _deps(g, kv)
    deps.delete_kb = AsyncMock(return_value={"success": False, "reason": "x"})
    result = await purge_user(deps, ORG, "u1", "uk", "admin1", dry_run=False, delete_data=True)
    assert result["state"] == "failed" and result["error"] == "privateData"
    assert "uk" in g.docs["users"]  # the graph user stays for the retry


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
    kv.compare_and_set_config = AsyncMock(return_value=False)  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        await _purge(_deps(_world(), kv))


@pytest.mark.parametrize("fail", [False, True])
async def test_answer_names_the_request_it_answers(dirs: list, fail: bool) -> None:
    g, kv = _world(), FakeKv({})
    if fail:
        g.delete_nodes_and_edges = AsyncMock(side_effect=RuntimeError("store down"))  # type: ignore[method-assign]
    result = await purge_user(_deps(g, kv), ORG, "u1", "uk", "admin1", dry_run=False, requested_at=1766)
    assert result["requestedAt"] == 1766
    assert kv.keys[user_result_key(ORG, "u1")]["requestedAt"] == 1766


async def test_answer_without_a_named_request_names_none(dirs: list) -> None:
    kv = FakeKv({})
    await _purge(_deps(_world(), kv))
    assert "requestedAt" not in kv.keys[user_result_key(ORG, "u1")]


async def test_a_late_answer_to_an_earlier_request_leaves_the_later_answer(dirs: list) -> None:
    later = {"state": "busy", "requestedAt": 2000, "at": 5}
    kv = FakeKv({user_result_key(ORG, "u1"): later})
    await purge_user(_deps(_world(), kv), ORG, "u1", "uk", "admin1", dry_run=False, requested_at=1000)
    assert kv.keys[user_result_key(ORG, "u1")] == later


async def test_an_answer_that_names_no_request_leaves_one_that_does(dirs: list) -> None:
    named = {"state": "busy", "requestedAt": 2000, "at": 5}
    kv = FakeKv({user_result_key(ORG, "u1"): named})
    await _purge(_deps(_world(), kv))
    assert kv.keys[user_result_key(ORG, "u1")] == named


@pytest.mark.parametrize(("other", "stands"), [(2000, True), (500, False)])
async def test_an_answer_written_between_the_read_and_the_write_is_seen(dirs: list, other: int, stands: bool) -> None:
    key = user_result_key(ORG, "u1")
    raced = {"state": "busy", "requestedAt": other, "at": 5}

    class RacedKv(FakeKv):
        raced = False

        async def get_config(self, k: str, **kw: object) -> object:
            value = await super().get_config(k, **kw)
            if k == key and not self.raced:
                self.raced = True
                self.keys[key] = raced
            return value

    kv = RacedKv({})
    await purge_user(_deps(_world(), kv), ORG, "u1", "uk", "admin1", dry_run=False, requested_at=1000)
    assert kv.keys[key]["requestedAt"] == (2000 if stands else 1000)


async def test_an_answer_replaces_the_answer_to_an_earlier_request(dirs: list) -> None:
    kv = FakeKv({user_result_key(ORG, "u1"): {"state": "failed", "requestedAt": 1000, "at": 5}})
    await purge_user(_deps(_world(), kv), ORG, "u1", "uk", "admin1", dry_run=False, requested_at=2000)
    assert kv.keys[user_result_key(ORG, "u1")]["requestedAt"] == 2000


async def test_an_answer_is_not_written_over_a_stored_one_it_could_not_read(dirs: list) -> None:
    kv = FakeKv({})
    kv.get_config = AsyncMock(side_effect=RuntimeError("store down"))  # type: ignore[method-assign]
    kv.compare_and_set_config = AsyncMock(return_value=True)  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        await purge_user(_deps(_world(), kv), ORG, "u1", "uk", "admin1", dry_run=False, requested_at=2000)
    kv.compare_and_set_config.assert_not_awaited()


async def test_a_team_the_user_alone_owned_still_has_an_owner_after_the_purge(dirs: list) -> None:
    g, kv = _world(), FakeKv({})
    g.put("teams", "t1", orgId=ORG, name="Design")
    g.link("permission", "users", "uk", "teams", "t1", role="OWNER")
    result = await _purge(_deps(g, kv))
    assert result["state"] == "done" and result["counts"]["teams"] == 1
    assert g.edge("permission", "users", "uk", "teams", "t1") is None
    assert g.edge("permission", "users", "hk", "teams", "t1")["role"] == "OWNER"


async def test_a_chat_file_still_says_whose_it_was_once_the_account_is_gone(dirs: list) -> None:
    g, kv = _world(), FakeKv({})
    upload = {"orgId": ORG, "recordType": "FILE", "connectorName": "ATTACHMENTS"}
    g.put("records", "sent", **upload)
    g.put("records", "named", **upload, uploaderUserId="someone")
    g.put("records", "elsewhere", **{**upload, "orgId": "org-2"})
    g.put("records", "read-only", **upload)
    for key in ("sent", "named", "elsewhere"):
        g.link("permission", "users", "uk", "records", key, role="OWNER")
    g.link("permission", "users", "uk", "records", "read-only", role="READER")

    result = await _purge(_deps(g, kv))

    assert result["state"] == "done" and "uk" not in g.docs["users"]
    named = {key: doc.get("uploaderUserId") for key, doc in g.docs["records"].items()}
    assert named == {"rec-shared": None, "sent": "u1", "named": "someone", "elsewhere": None, "read-only": None}


@pytest.mark.parametrize(
    ("passed_on", "stay"), [(["c-passed"], {"made-passed"}), ([], set()), (None, {"made-passed", "made-own"})],
)
async def test_a_file_made_in_a_chat_that_passed_on_stays_and_names_its_maker(
    dirs: list, passed_on: list[str] | None, stay: set[str],
) -> None:
    g, blobs = _world(), _Blobs()
    for key, chat in (("made-passed", "c-passed"), ("made-own", "c-own")):
        g.put("records", key, orgId=ORG, recordType="ARTIFACT", externalRecordId=f"doc-{key}")
        g.put("artifacts", key, orgId=ORG, conversationId=chat)
        g.link("permission", "users", "uk", "records", key, role="OWNER")

    result = await purge_user(
        _deps(g, FakeKv({}), blobs), ORG, "u1", "uk", "admin1", dry_run=False, passed_on_chats=passed_on,
    )

    assert result["state"] == "done" and "uk" not in g.docs["users"]
    made = {key: doc.get("uploaderUserId") for key, doc in g.docs["records"].items() if key.startswith("made-")}
    assert made == dict.fromkeys(stay, "u1")
    # `art-1` was made in no chat: it always goes.
    assert set(blobs.purged) == {"doc-1", *(f"doc-{key}" for key in {"made-passed", "made-own"} - stay)}


async def test_a_purge_that_can_not_name_the_uploader_keeps_the_account_for_the_next_try(dirs: list) -> None:
    g, kv = _world(), FakeKv({})
    g.get_nodes_by_field_in = AsyncMock(side_effect=ConnectionError("graph down"))
    result = await _purge(_deps(g, kv))
    assert (result["state"], result["error"]) == ("failed", "chatFileUploader")
    assert g.docs["users"]["uk"]
