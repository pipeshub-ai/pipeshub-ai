"""The storage-release finisher completes a knowledge-base delete that is stuck DELETING."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.services import storage_release
from app.connectors.services.storage_release import (
    GRACE_MS,
    StorageReleaseReconciler,
    list_pending_storage_releases,
    record_pending_storage_release,
    retry_delay_ms,
)
from app.connectors.sources.localKB.handlers.delete_lease import (
    lease_is_held,
    lease_key,
)
from app.core.org_context import ambient_org, current_org_id
from tests.support.config_double import bridge_cas_class


@pytest.fixture(autouse=True)
def _one_request_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keys these tests can name: each delete request's entry is stored as ``r``."""
    monkeypatch.setattr("app.connectors.services.connector_intents.uuid4", lambda: SimpleNamespace(hex="r"))

NOW = 10 * 24 * 60 * 60 * 1000
ORG, KB = "org1", "kb1"


class Config:
    def __init__(self) -> None:
        self.kv: dict[str, object] = {}

    async def get_config(self, key, default=None, use_cache=True, **_kw) -> object:
        return self.kv.get(key, default)

    async def set_config(self, key, value, **_kw) -> bool:
        self.kv[key] = value
        return True

    async def delete_config(self, key) -> bool:
        return self.kv.pop(key, None) is not None

    async def list_keys_in_directory(self, directory) -> list[str]:
        return [k for k in self.kv if k.startswith(directory)]

bridge_cas_class(Config)


class Graph:
    def __init__(self, app: dict | None) -> None:
        self.app = app

    async def get_document(self, key, collection, **_kw) -> object:
        return self.app

    async def get_edges_to_node(self, _node_id, _edge_collection, *, raise_on_error=False) -> list[dict]:
        return [{"_from": f"organizations/{ORG}"}]


async def reconciler(app: dict | None, *, age_ms: int, finish=None, lease=None, heartbeat=0.01, attempts=0, leader=True) -> tuple[StorageReleaseReconciler, Config, SimpleNamespace]:
    config = Config()
    await record_pending_storage_release(config, org_id=ORG, connector_id=KB, now_ms=NOW - age_ms)
    if attempts:
        key = f"/services/storageRelease/pending/{ORG}/{KB}/r"
        config.kv[key] = {**config.kv[key], "attempts": attempts}
    lock = SimpleNamespace(try_acquire=AsyncMock(return_value=leader), refresh=AsyncMock(return_value=True))
    return StorageReleaseReconciler(
        logger=MagicMock(), graph_provider=Graph(app), config_service=config, lock=lock, now_ms=lambda: NOW,
        finish_kb_delete=finish, lease_held=lease, heartbeat_seconds=heartbeat,
    ), config, lock


DELETING_KB = {"_key": KB, "type": "KB", "status": "DELETING"}


@pytest.mark.asyncio
async def test_a_stuck_kb_is_finished_after_the_grace_period() -> None:
    finish = AsyncMock(return_value={"success": True})
    r, config, _ = await reconciler(DELETING_KB, age_ms=GRACE_MS + 1, finish=finish)

    assert await r.tick() == "deleted"

    finish.assert_awaited_once_with(ORG, KB)
    # The storage release is still owed: the next pass finds the KB gone and runs it.
    assert [i["connectorId"] for i in await list_pending_storage_releases(config)] == [KB]


@pytest.mark.asyncio
async def test_with_the_finisher_off_a_stuck_kb_stays_stuck() -> None:
    """Negative control: no finisher wired, as before this change."""
    r, config, _ = await reconciler(DELETING_KB, age_ms=GRACE_MS + 1, finish=None)

    assert await r.tick() == "idle"


@pytest.mark.asyncio
async def test_within_the_grace_period_the_owner_is_left_to_finish() -> None:
    finish = AsyncMock(return_value={"success": True})
    r, _, _ = await reconciler(DELETING_KB, age_ms=GRACE_MS - 60_000, finish=finish)

    assert await r.tick() == "idle"
    finish.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_held_lease_is_a_hint_to_wait() -> None:
    finish = AsyncMock(return_value={"success": True})
    r, _, _ = await reconciler(DELETING_KB, age_ms=GRACE_MS + 1, finish=finish, lease=AsyncMock(return_value=True))

    assert await r.tick() == "idle"
    finish.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_finish_runs_bound_to_the_intents_org(monkeypatch: pytest.MonkeyPatch) -> None:
    """The loop runs with no ambient org; the org-checked graph calls of the delete fail closed without one."""
    monkeypatch.setenv("ORG_CONTEXT_MODE", "enforce")
    seen: list[str | None] = []

    async def finish(org_id: str, kb_id: str) -> dict:
        seen.append(ambient_org(org_id, site="delete_connector_instance"))
        seen.append(current_org_id())
        return {"success": True}

    r, _, _ = await reconciler(DELETING_KB, age_ms=GRACE_MS + 1, finish=finish)

    assert await r.tick() == "deleted"
    assert seen == [ORG, ORG]


@pytest.mark.asyncio
async def test_the_lease_is_read_in_the_intents_org_so_the_delete_resumes(monkeypatch: pytest.MonkeyPatch) -> None:
    """A store that keys settings by org refuses the read with no org bound, and a refused read counts as held: read
    outside the org, the delete was never resumed and nothing said so."""
    monkeypatch.setenv("ORG_CONTEXT_MODE", "enforce")

    class ByOrg(Config):
        async def get_config(self, key, default=None, use_cache=True, **_kw) -> object:
            if key.startswith("/services/connectors/"):
                ambient_org(None, site="settings")
                key = f"{current_org_id()}{key}"
            return self.kv.get(key, default)

    settings = ByOrg()
    finish = AsyncMock(return_value={"success": True})
    r, _, _ = await reconciler(DELETING_KB, age_ms=GRACE_MS + 1, finish=finish, lease=lambda kb: lease_is_held(settings, kb))

    settings.kv[f"{ORG}{lease_key(KB)}"] = {"owner": "a running delete"}
    assert await r.tick() == "idle"
    finish.assert_not_awaited()

    settings.kv.clear()
    assert await r.tick() == "deleted"
    finish.assert_awaited_once_with(ORG, KB)


@pytest.mark.asyncio
async def test_a_delete_that_keeps_failing_says_so_with_its_next_try() -> None:
    finish = AsyncMock(return_value={"success": False})
    r, _, _ = await reconciler(DELETING_KB, age_ms=GRACE_MS + 1, finish=finish, attempts=2)

    assert await r.tick() == "retrying"
    said = [c.args for c in r.logger.warning.call_args_list if "still unfinished" in c.args[0]]
    assert [a[1:] for a in said] == [(ORG, KB, 3, retry_delay_ms(2) // 1000)]


@pytest.mark.asyncio
async def test_a_failed_finish_is_rescheduled_with_backoff() -> None:
    finish = AsyncMock(return_value={"success": False, "code": 500})
    r, config, _ = await reconciler(DELETING_KB, age_ms=GRACE_MS + 1, finish=finish)

    assert await r.tick() == "retrying"

    (intent,) = await list_pending_storage_releases(config)
    assert intent["attempts"] == 1 and intent["nextAttemptAt"] == NOW + retry_delay_ms(0)
    assert await r.tick() == "idle"  # not due yet


@pytest.mark.asyncio
async def test_a_finish_that_raises_is_a_failed_attempt_not_a_crash() -> None:
    finish = AsyncMock(side_effect=RuntimeError("boom"))
    r, config, _ = await reconciler(DELETING_KB, age_ms=GRACE_MS + 1, finish=finish)

    assert await r.tick() == "retrying"
    assert (await list_pending_storage_releases(config))[0]["attempts"] == 1


@pytest.mark.asyncio
async def test_only_the_leader_finishes() -> None:
    finish = AsyncMock(return_value={"success": True})
    r, _, _ = await reconciler(DELETING_KB, age_ms=GRACE_MS + 1, finish=finish, leader=False)

    assert await r.tick() == "not_leader"
    finish.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_connector_being_deleted_is_not_a_kb_and_is_left_to_its_own_delete() -> None:
    finish = AsyncMock(return_value={"success": True})
    r, _, _ = await reconciler({"_key": KB, "type": "JIRA", "status": "DELETING"}, age_ms=GRACE_MS + 1, finish=finish)

    assert await r.tick() == "idle"
    finish.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_live_kb_is_never_finished() -> None:
    finish = AsyncMock(return_value={"success": True})
    r, _, _ = await reconciler({"_key": KB, "type": "KB"}, age_ms=GRACE_MS + 1, finish=finish)

    assert await r.tick() == "idle"
    finish.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_leader_lock_is_renewed_while_the_delete_runs() -> None:
    """a long delete must not let a second replica start the same one."""
    async def slow(org_id: str, kb_id: str) -> dict:
        await asyncio.sleep(0.12)
        return {"success": True}

    r, _, lock = await reconciler(DELETING_KB, age_ms=GRACE_MS + 1, finish=slow, heartbeat=0.02)

    assert await r.tick() == "deleted"
    assert lock.refresh.await_count >= 3


@pytest.mark.asyncio
async def test_the_heartbeat_stops_with_the_delete() -> None:
    finish = AsyncMock(return_value={"success": True})
    r, _, lock = await reconciler(DELETING_KB, age_ms=GRACE_MS + 1, finish=finish, heartbeat=0.01)

    await r.tick()
    seen = lock.refresh.await_count
    await asyncio.sleep(0.05)
    assert lock.refresh.await_count == seen


@pytest.mark.asyncio
async def test_a_retry_after_a_failed_attempt_is_due_without_the_grace_wait() -> None:
    finish = AsyncMock(return_value={"success": True})
    r, _, _ = await reconciler(DELETING_KB, age_ms=60_000, finish=finish, attempts=1)

    assert await r.tick() == "deleted"


DELETING_CONNECTOR = {"_key": KB, "type": "DRIVE", "status": "DELETING"}


@pytest.mark.asyncio
async def test_a_connector_stuck_deleting_is_finished_by_the_connector_finisher_not_the_kb_one() -> None:
    kb, connector = AsyncMock(return_value={"success": True}), AsyncMock(return_value={"success": True})
    r, _, _ = await reconciler(DELETING_CONNECTOR, age_ms=GRACE_MS + 1, finish=kb)
    r.finish_connector_delete = connector

    assert await r.tick() == "deleted"

    connector.assert_awaited_once_with(ORG, KB)
    kb.assert_not_awaited()


@pytest.mark.asyncio
async def test_without_a_connector_finisher_a_connector_stuck_deleting_is_left_alone() -> None:
    r, _, _ = await reconciler(DELETING_CONNECTOR, age_ms=GRACE_MS + 1, finish=AsyncMock())

    assert await r.tick() == "idle"


def finisher_with(monkeypatch: pytest.MonkeyPatch, result: dict, *, gone: bool = False) -> tuple:
    import app.connectors.services.storage_release as sr
    monkeypatch.setattr(sr, "notify_principals_changed", AsyncMock())
    monkeypatch.setattr(sr, "free_lane_of_deleted_connector", AsyncMock())
    # The conversation-redaction intent is the key-value store's business, pinned in test_storage_release_connector_cleanup.
    monkeypatch.setattr(sr, "record_redaction_intent", AsyncMock(return_value=[]))
    monkeypatch.setattr(sr, "settle_after_delete", AsyncMock())
    graph = SimpleNamespace(delete_connector_instance=AsyncMock(return_value=result), get_document=AsyncMock(return_value=None if gone else DELETING_CONNECTOR))
    kafka = SimpleNamespace(publish_event=AsyncMock(return_value=True))
    return sr._connector_finisher(MagicMock(), graph, kafka), graph, kafka


@pytest.mark.asyncio
async def test_the_connector_finisher_runs_the_graph_delete_and_publishes_the_vector_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    finish, graph, kafka = finisher_with(monkeypatch, {"success": True, "vector_membership_backfilled": True, "connector_name": "DRIVE", "record_group_ids": ["g"], "virtual_record_ids": []})

    assert await finish(ORG, KB) == {"success": True}

    graph.delete_connector_instance.assert_awaited_once_with(connector_id=KB, org_id=ORG)
    assert kafka.publish_event.await_count >= 1


@pytest.mark.asyncio
async def test_the_connector_finisher_fails_while_the_graph_delete_fails_and_publishes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.connectors.services.storage_release as sr
    finish, _, kafka = finisher_with(monkeypatch, {"success": False, "partial": True, "error": "x"})
    assert await finish(ORG, KB) == {"success": False}
    kafka.publish_event.assert_not_awaited()
    sr.free_lane_of_deleted_connector.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_connector_finisher_of_an_app_that_is_gone_publishes_the_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    """Its answer was lost (or a redelivery finished it): the cleanup goes out without the answer's ids."""
    import app.connectors.services.storage_release as sr
    finish, _, kafka = finisher_with(monkeypatch, {"success": False, "error": "not found"}, gone=True)
    assert await finish(ORG, KB) == {"success": True}
    assert [(c.args[1]["eventType"], c.args[1]["payload"]) for c in kafka.publish_event.await_args_list] == [
        ("deleteConnectorEmbeddings", {"orgId": ORG, "connectorId": KB, "connectorName": None, "recordGroupIds": []}),
        ("deleteConnectorEntities", {"orgId": ORG, "connectorId": KB, "connectorName": None, "recordGroupIds": None}),
    ]
    sr.free_lane_of_deleted_connector.assert_awaited_once()


@pytest.mark.asyncio
async def test_the_connector_finisher_leaves_a_connector_that_was_put_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """The loop saw it DELETING; a delete event that failed before the graph delete then put it back."""
    finish, graph, kafka = finisher_with(monkeypatch, {"success": True})
    graph.get_document = AsyncMock(return_value={**DELETING_CONNECTOR, "status": None})

    assert await finish(ORG, KB) == {"success": False}
    graph.delete_connector_instance.assert_not_awaited()
    kafka.publish_event.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_finisher_whose_reread_fails_publishes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.connectors.services.storage_release as sr
    finish, graph, kafka = finisher_with(monkeypatch, {"success": False, "error": "reply lost"})
    graph.get_document = AsyncMock(side_effect=[DELETING_CONNECTOR, ConnectionError("store down")])
    assert await finish(ORG, KB) == {"success": False}
    graph.delete_connector_instance.assert_awaited_once()
    kafka.publish_event.assert_not_awaited()
    sr.free_lane_of_deleted_connector.assert_not_awaited()


async def test_a_release_whose_intent_cannot_be_cleared_is_held_back_not_run_again_at_once() -> None:
    class Keeps(Config):
        async def delete_config(self, key: str) -> bool:
            return False

    config = Keeps()
    await record_pending_storage_release(config, org_id=ORG, connector_id=KB, now_ms=1)
    helper = SimpleNamespace(release_connector_storage=AsyncMock(return_value=SimpleNamespace(completed=True)))
    [intent] = await storage_release.list_pending_storage_releases(config)
    assert not await storage_release.release_connector_storage(
        MagicMock(), helper, config, org_id=ORG, connector_id=KB, intent=intent, now_ms=lambda: NOW,
    )
    [kept] = config.kv.values()
    assert kept["nextAttemptAt"] > NOW


async def test_a_delete_recorded_while_the_release_runs_stays_pending(monkeypatch: pytest.MonkeyPatch) -> None:
    ids = iter(["first", "second"])
    monkeypatch.setattr("app.connectors.services.connector_intents.uuid4", lambda: SimpleNamespace(hex=next(ids)))
    config = Config()
    await record_pending_storage_release(config, org_id=ORG, connector_id=KB, now_ms=1)

    async def release(*_a: object) -> SimpleNamespace:
        await record_pending_storage_release(config, org_id=ORG, connector_id=KB, now_ms=2)
        return SimpleNamespace(completed=True)

    helper = SimpleNamespace(release_connector_storage=release)
    assert await storage_release.release_connector_storage(MagicMock(), helper, config, org_id=ORG, connector_id=KB)
    assert [i["requestedAt"] for i in await storage_release.list_pending_storage_releases(config)] == [2]
