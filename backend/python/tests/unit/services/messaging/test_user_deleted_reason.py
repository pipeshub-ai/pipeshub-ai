"""What the ``reason`` of a userDeleted event adds to the deactivation, and the userPurged dispatch."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.messaging.kafka.handlers import entity
from app.services.principal_lifecycle.user_transfer import (
    HeirNotActiveError,
    HeirNotFoundError,
    TransferResult,
)


@pytest.fixture
def steps(monkeypatch: pytest.MonkeyPatch) -> dict[str, AsyncMock]:
    mocks = {
        "disable_personal_connectors": AsyncMock(return_value=1),
        "delete_user_everywhere": AsyncMock(return_value=0),
        "org_connector_ids": AsyncMock(return_value=["c1"]),
        "transfer_user_ownership": AsyncMock(return_value=TransferResult(heir_key="hk", kbs=1)),
        "transfer_skill_author": AsyncMock(return_value=(1, 0)),
        "erase_skill_author": AsyncMock(return_value=(0, 0)),
        "stop_user_runs": AsyncMock(),
        "allow_user_runs": AsyncMock(),
    }
    for name, mock in mocks.items():
        monkeypatch.setattr(entity, name, mock)
    return mocks


def _service() -> entity.EntityEventService:
    graph = AsyncMock()
    graph.get_user_by_user_id = AsyncMock(return_value={"_key": "uk", "email": "u1@test.local"})
    container = MagicMock()
    store = container.config_service.return_value
    store.list_keys_in_directory = AsyncMock(return_value=[])
    store.get_raw_service.return_value = store
    container.messaging_producer = AsyncMock()
    svc = entity.EntityEventService(logger=MagicMock(), graph_provider=graph, app_container=container)
    for step in ("_remove_mcp_data", "_remove_personal_toolsets", "_remove_api_toolset_data", "_remove_personal_oauth_apps"):
        setattr(svc, step, AsyncMock())
    return svc


def _event(**extra: object) -> dict:
    return {"orgId": "org-1", "userId": "u1", "email": "u1@test.local", **extra}


async def test_no_reason_keeps_legacy_behaviour(steps: dict[str, AsyncMock]) -> None:
    assert await _service()._handle_user_deleted(_event()) is True
    steps["erase_skill_author"].assert_awaited_once()
    for name in ("disable_personal_connectors", "delete_user_everywhere", "transfer_user_ownership"):
        steps[name].assert_not_called()


def _in_order(svc: entity.EntityEventService, steps: dict[str, AsyncMock], monkeypatch: pytest.MonkeyPatch) -> list[str]:
    order: list[str] = []
    monkeypatch.setattr(entity, "notify_principals_changed", AsyncMock(side_effect=lambda org: order.append(f"read again {org}")))
    svc.graph_provider.close_push_doors.side_effect = lambda org, users: order.append(f"close {org} {users}")
    for step in ("_remove_mcp_data", "_remove_personal_toolsets", "_remove_api_toolset_data", "_remove_personal_oauth_apps"):
        getattr(svc, step).side_effect = lambda *_, step=step: order.append(step)
    for step in ("stop_user_runs", "disable_personal_connectors", "delete_user_everywhere", "transfer_user_ownership"):
        done = steps[step].return_value
        steps[step].side_effect = lambda *_, step=step, done=done, **__: order.append(step) or done
    return order


ACCESS_GOES = [
    "read again org-1", "stop_user_runs", "read again org-1", "_remove_mcp_data", "_remove_personal_toolsets", "_remove_api_toolset_data",
    "_remove_personal_oauth_apps", "disable_personal_connectors", "delete_user_everywhere",
]
CLOSED = ["close org-1 ['u1']"]


async def test_a_removal_takes_access_and_credentials_before_it_closes_custom_sources(
    steps: dict[str, AsyncMock], monkeypatch: pytest.MonkeyPatch,
) -> None:
    svc = _service()
    order = _in_order(svc, steps, monkeypatch)
    assert await svc._handle_user_deleted(_event(reason="delete", heirUserId="admin1")) is True
    assert order == [*ACCESS_GOES, *CLOSED, "transfer_user_ownership"]
    order.clear()
    await svc._handle_user_deleted(_event(reason="suspend"))
    assert not [step for step in order if step.startswith("close")]


async def test_a_store_too_busy_to_close_holds_nothing_else_up_and_the_repeat_closes(
    steps: dict[str, AsyncMock], monkeypatch: pytest.MonkeyPatch,
) -> None:
    svc = _service()
    order, close = _in_order(svc, steps, monkeypatch), svc.graph_provider.close_push_doors
    closes, close.side_effect = close.side_effect, TimeoutError("busy")
    with pytest.raises(TimeoutError, match="busy"):      # so that the event is delivered again
        await svc._handle_user_deleted(_event(reason="delete", heirUserId="admin1"))
    assert order == [*ACCESS_GOES, "transfer_user_ownership"]
    order.clear()
    close.side_effect = closes
    assert await svc._handle_user_deleted(_event(reason="delete", heirUserId="admin1")) is True
    assert order == [*ACCESS_GOES, *CLOSED, "transfer_user_ownership"]


@pytest.mark.parametrize("step", ["_remove_mcp_data", "_remove_personal_oauth_apps", "delete_user_everywhere"])
async def test_a_step_that_fails_before_does_not_leave_custom_sources_open(
    steps: dict[str, AsyncMock], monkeypatch: pytest.MonkeyPatch, step: str,
) -> None:
    svc = _service()
    order = _in_order(svc, steps, monkeypatch)
    (steps.get(step) or getattr(svc, step)).side_effect = ConnectionError(step)
    with pytest.raises(ConnectionError, match=step):
        await svc._handle_user_deleted(_event(reason="delete", heirUserId="admin1"))
    assert order == [*ACCESS_GOES[:ACCESS_GOES.index(step)], *CLOSED]


async def test_suspend_disables_connectors_without_transfer(steps: dict[str, AsyncMock]) -> None:
    svc = _service()
    assert await svc._handle_user_deleted(_event(reason="suspend")) is True
    steps["disable_personal_connectors"].assert_awaited_once()
    for name in ("delete_user_everywhere", "transfer_user_ownership", "erase_skill_author"):
        steps[name].assert_not_called()
    svc._remove_personal_toolsets.assert_awaited_once()


async def test_a_deactivated_account_stops_its_answers_and_personal_connectors(steps: dict[str, AsyncMock]) -> None:
    svc = _service()
    # A profile change says nothing about the account, and switching it on again turns nothing on.
    for quiet in ({}, {"isDisabled": False}):
        steps["allow_user_runs"].assert_not_called()
        assert await svc._handle_user_updated(_event(**quiet)) is True
    # Switched on again within the seconds the stop lasts, the next answer is not stopped by it.
    steps["allow_user_runs"].assert_awaited_once_with("org-1", "u1")
    steps["stop_user_runs"].assert_not_called()
    steps["disable_personal_connectors"].assert_not_called()
    # The store for the answers being away does not keep the connectors running.
    steps["stop_user_runs"].side_effect = ConnectionError("store unreachable")
    assert await svc._handle_user_updated(_event(isDisabled=True)) is True
    steps["stop_user_runs"].assert_awaited_once_with("org-1", "u1")
    assert steps["disable_personal_connectors"].await_args.args[2:] == ("org-1", "u1")
    # A connector that could not be told is tried again with the event.
    steps["disable_personal_connectors"].side_effect = RuntimeError("not sent")
    with pytest.raises(RuntimeError):
        await svc._handle_user_updated(_event(isDisabled=True))


async def test_a_removed_person_has_their_answers_stopped(steps: dict[str, AsyncMock]) -> None:
    assert await _service()._handle_user_deleted(_event(reason="delete")) is True
    steps["stop_user_runs"].assert_awaited_once_with("org-1", "u1")


async def test_org_deleted_reason_skips_all_new_steps(steps: dict[str, AsyncMock]) -> None:
    assert await _service()._handle_user_deleted(_event(reason="orgDeleted", heirUserId="admin1")) is True
    steps["erase_skill_author"].assert_awaited_once()
    for name in ("disable_personal_connectors", "delete_user_everywhere", "transfer_user_ownership"):
        steps[name].assert_not_called()


async def test_delete_transfers_with_heir(steps: dict[str, AsyncMock]) -> None:
    assert await _service()._handle_user_deleted(_event(reason="delete", heirUserId="admin1")) is True
    steps["disable_personal_connectors"].assert_awaited_once()
    steps["delete_user_everywhere"].assert_awaited_once()
    assert steps["delete_user_everywhere"].await_args.args[1:] == (["c1"], "u1")
    kwargs = steps["transfer_user_ownership"].await_args.kwargs
    assert {k: kwargs[k] for k in ("user_key", "user_id", "heir_user_id")} == {"user_key": "uk", "user_id": "u1", "heir_user_id": "admin1"}
    assert steps["transfer_skill_author"].await_args.args[1:] == ("org-1", ["uk", "u1"], "hk")
    # Both record what they move, under the user, for a restore to give back.
    assert kwargs["record"] is steps["transfer_skill_author"].await_args.kwargs["record"]
    assert kwargs["only_shared"] is False
    steps["erase_skill_author"].assert_not_called()


async def test_delete_data_hands_over_only_what_is_shared(steps: dict[str, AsyncMock]) -> None:
    # The rest, skills included, waits for the purge, so a restore inside the grace window still finds it.
    await _service()._handle_user_deleted(_event(reason="delete", heirUserId="admin1", deleteData=True))
    assert steps["transfer_user_ownership"].await_args.kwargs["only_shared"] is True
    steps["transfer_skill_author"].assert_not_called()
    steps["erase_skill_author"].assert_not_called()


async def test_a_restored_user_gets_the_hand_over_back_before_a_default_is_looked_for(monkeypatch: pytest.MonkeyPatch) -> None:
    order: list[str] = []
    give_back = AsyncMock(side_effect=lambda *a, **k: order.append("give_back") or 3)
    monkeypatch.setattr(entity, "give_back_handover", give_back)
    svc = _service()
    svc.graph_provider.get_document = AsyncMock(return_value={"_key": "org-1"})
    svc._adopt_existing_person = AsyncMock()
    svc._get_or_create_knowledge_base = AsyncMock(side_effect=lambda *a, **k: order.append("default_kb"))
    svc._get_or_create_all_team_and_add_user = AsyncMock()
    svc._schedule_connector_link = MagicMock()
    assert await svc._handle_user_added(_event(restored=True)) is True
    assert give_back.await_args.args[2:] == ("org-1", "u1", "uk")
    assert give_back.await_args.kwargs == {"heir_user_id": None, "returned": None, "projects_to_follow": False}
    assert order == ["give_back", "default_kb"]
    # Any other add of a known user (a rename, an invite resent) reads no record.
    assert await svc._handle_user_added(_event()) is True
    give_back.assert_awaited_once()
    projects = [{"id": "kb-1", "heirRole": "WRITER"}, {"id": "kb-2", "heirRole": None}]
    assert await svc._handle_user_added(_event(restored=True, heirUserId="admin1", returnedCollections=projects)) is True
    assert give_back.await_args.kwargs == {"heir_user_id": "admin1", "returned": {"kb-1": "WRITER", "kb-2": None}, "projects_to_follow": False}
    assert await svc._handle_user_added(_event(restored=True, returnedCollections=[])) is True
    assert give_back.await_args.kwargs == {"heir_user_id": None, "returned": {}, "projects_to_follow": False}
    assert await svc._handle_user_added(_event(restored=True, projectsToFollow=True)) is True
    assert give_back.await_args.kwargs == {"heir_user_id": None, "returned": None, "projects_to_follow": True}


@pytest.mark.parametrize(("kind", "deletes"), [("service", 1), ("human", 0)])
async def test_nothing_shared_with_a_deleted_service_account_waits_for_the_next_of_its_name(
    steps: dict[str, AsyncMock], kind: str, deletes: int,
) -> None:
    svc = _service()
    svc.graph_provider.get_document = AsyncMock(return_value={"_key": "uk", "kind": kind})
    await svc._handle_user_deleted(_event(reason="delete", heirUserId="admin1"))
    shares = [c for c in svc.graph_provider.delete_edges_from.await_args_list if c.args[:3] == ("uk", "users", "permission")]
    assert len(shares) == deletes
    steps["transfer_user_ownership"].assert_awaited_once()      # what it owned is the heir's before its edges go


async def test_delete_without_heir_erases_skills(steps: dict[str, AsyncMock]) -> None:
    assert await _service()._handle_user_deleted(_event(reason="delete", heirUserId=None)) is True
    steps["erase_skill_author"].assert_awaited_once()
    steps["delete_user_everywhere"].assert_awaited_once()
    steps["transfer_user_ownership"].assert_not_called()


async def test_failed_transfer_raises_for_redelivery(steps: dict[str, AsyncMock]) -> None:
    steps["transfer_user_ownership"].side_effect = RuntimeError("graph down")
    with pytest.raises(RuntimeError):
        await _service()._handle_user_deleted(_event(reason="delete", heirUserId="admin1"))


@pytest.mark.parametrize(("kind", "deletes", "gets"), [("service", 1, "everything"), ("human", 0, "project files")])
async def test_an_heir_removed_or_switched_off_leaves_a_persons_hand_over_to_the_purge(
    steps: dict[str, AsyncMock], kind: str, deletes: int, gets: str,
) -> None:
    """All but the files of the projects the heir has by now. A service account never comes back, so it
    keeps nothing."""
    steps["transfer_user_ownership"].side_effect = [HeirNotActiveError("off"), TransferResult(heir_key="hk", kbs=1)]
    svc = _service()
    svc.graph_provider.get_document = AsyncMock(return_value={"_key": "uk", "kind": kind})
    # Handled, so it is not delivered again: another delivery would find the same heir.
    assert await svc._handle_user_deleted(_event(reason="delete", heirUserId="admin1")) is True
    assert [c.kwargs.get("also_to_inactive") for c in steps["transfer_user_ownership"].await_args_list] == [None, gets]
    assert steps["transfer_skill_author"].await_count == deletes
    steps["erase_skill_author"].assert_not_called()
    shares = [c for c in svc.graph_provider.delete_edges_from.await_args_list if c.args[:3] == ("uk", "users", "permission")]
    assert len(shares) == deletes


async def test_an_heir_the_graph_does_not_have_yet_raises_for_redelivery(steps: dict[str, AsyncMock]) -> None:
    steps["transfer_user_ownership"].side_effect = HeirNotFoundError("no graph user")
    with pytest.raises(HeirNotFoundError):
        await _service()._handle_user_deleted(_event(reason="delete", heirUserId="admin1"))


async def test_user_purged_dispatches_to_purge(monkeypatch: pytest.MonkeyPatch) -> None:
    purge = AsyncMock(return_value={"state": "done", "counts": {}})
    monkeypatch.setattr(entity, "purge_user", purge)
    monkeypatch.setattr("app.modules.transformers.blob_storage.BlobStorage", MagicMock())
    svc = _service()
    assert await svc.process_event("userPurged", _event(heirUserId="admin1", deletedAt=1, dryRun=False)) is True
    args, kwargs = purge.await_args
    assert args[1:] == ("org-1", "u1", "uk", "admin1")
    assert kwargs == {"dry_run": False, "connector_deletes": [], "delete_data": False, "requested_at": None, "passed_on_chats": None, "project_owners": {}}
    await svc.process_event("userPurged", _event(heirUserId=None, deletedAt=1))
    assert purge.await_args.kwargs == {
        "dry_run": True, "connector_deletes": [], "delete_data": False, "requested_at": None, "passed_on_chats": None, "project_owners": {},
    }
    # Whose the files of a project are, when not the heir's.
    owned = [{"id": "kb-p", "ownerUserId": "admin2"}]
    await svc.process_event("userPurged", _event(heirUserId="admin1", deletedAt=1, dryRun=False, projectCollections=owned))
    assert purge.await_args.kwargs["project_owners"] == {"kb-p": "admin2"}
    # The connectors an earlier answer listed as deleting come back with the next request.
    await svc.process_event("userPurged", _event(heirUserId="admin1", deletedAt=1, dryRun=False, connectorDeletes=["c-1"]))
    assert purge.await_args.kwargs == {
        "dry_run": False, "connector_deletes": ["c-1"], "delete_data": False, "requested_at": None, "passed_on_chats": None, "project_owners": {},
    }
    # The admin's choice at the delete reaches the purge, with a way to delete knowledge bases.
    await svc.process_event("userPurged", _event(heirUserId="admin1", deletedAt=1, dryRun=False, deleteData=True))
    assert purge.await_args.kwargs["delete_data"] is True and purge.await_args.args[0].delete_kb is not None
    # The request names itself, so its answer can be told from an answer to an earlier one.
    await svc.process_event("userPurged", _event(heirUserId="admin1", deletedAt=1, dryRun=False, requestedAt=1766))
    assert purge.await_args.kwargs["requested_at"] == 1766
    # The chats that are someone else's now; an empty list says there are none, no list that it is not known.
    for chats in (["c-1"], []):
        await svc.process_event("userPurged", _event(heirUserId="admin1", deletedAt=1, dryRun=False, passedOnChats=chats))
        assert purge.await_args.kwargs["passed_on_chats"] == chats
    for odd in ("1766", 17.5, True):
        await svc.process_event("userPurged", _event(heirUserId="admin1", deletedAt=1, dryRun=False, requestedAt=odd))
        assert purge.await_args.kwargs["requested_at"] is None
