"""The storage-release loop runs detached, with no org bound: each intent's app is read in the intent's own org."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.services import storage_release
from app.connectors.services.storage_release import (
    GRACE_MS,
    StorageReleaseReconciler,
    record_pending_storage_release,
)
from app.core.org_context import current_or_system, peek

from .test_storage_release_finisher import Config


@pytest.fixture(autouse=True)
def _one_request_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keys these tests can name: each delete request's entry is stored as ``r``."""
    monkeypatch.setattr("app.connectors.services.connector_intents.uuid4", lambda: SimpleNamespace(hex="r"))

NOW = 10 * 24 * 60 * 60 * 1000
ORG_A, ORG_B = "org-a", "org-b"


class PgLikeApps:
    """``get_document`` on ``apps`` as the PostgreSQL provider answers it: nothing bound raises, a system context reads any org's copy
    of the id (``graph.system_app``), an org context reads that org's partition only."""

    def __init__(self, apps: dict[tuple[str, str], dict]) -> None:
        self.apps = apps

    async def get_document(self, key: str, collection: str, **_kw: object) -> dict | None:
        ctx = current_or_system()
        if ctx.kind == "system":
            return next((doc for (_, k), doc in self.apps.items() if k == key), None)
        return self.apps.get((ctx.org_id, key))

    async def get_edges_to_node(self, *_a: object, **_kw: object) -> list[dict]:
        return [{"from_id": current_or_system().org_id}]


# What each release was given to delete the connector's credentials with; None keeps them.
credentials_of: list[object] = []


@pytest.fixture
def released(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, object]]:
    """The connectors whose storage the tick released, with the org context bound at the time."""
    seen: list[tuple[str, object]] = []
    credentials_of.clear()

    async def release(*_a: object, connector_id: str, org_config_service: object = None, **_kw: object) -> bool:
        seen.append((connector_id, peek()))
        credentials_of.append(org_config_service)
        return True

    monkeypatch.setattr(storage_release, "release_connector_storage", release)
    monkeypatch.setattr(storage_release, "StorageCleanupHelper", lambda *_a: SimpleNamespace(close=AsyncMock()))
    return seen


async def tick(apps: dict[tuple[str, str], dict], connector_id: str) -> str:
    config = Config()
    await record_pending_storage_release(config, org_id=ORG_A, connector_id=connector_id, now_ms=NOW - GRACE_MS - 1)
    lock = SimpleNamespace(try_acquire=AsyncMock(return_value=True))
    reconciler = StorageReleaseReconciler(logger=MagicMock(), graph_provider=PgLikeApps(apps), config_service=config, lock=lock, now_ms=lambda: NOW)
    return await reconciler.tick()


def bound_to(ctx: object, org: str) -> bool:
    return (ctx.kind, ctx.org_id, ctx.source) == ("job", org, "job:storage_release")


async def test_an_app_that_still_exists_in_the_intents_org_is_not_released(released: list) -> None:
    assert await tick({(ORG_A, "x"): {"_key": "x", "type": "DRIVE"}}, "x") == "idle"
    assert released == []


async def test_an_id_only_another_org_holds_is_gone_for_this_org_and_released_in_it(released: list) -> None:
    """A system read would answer org B's copy and keep org A's storage forever."""
    assert await tick({(ORG_B, "y"): {"_key": "y", "type": "DRIVE"}}, "y") == "released"
    assert [c for c, _ in released] == ["y"] and bound_to(released[0][1], ORG_A)
    assert credentials_of == [None]  # keyed by the id alone: they are org B's


async def test_a_gone_app_is_released_in_the_intents_org(released: list) -> None:
    assert await tick({}, "z") == "released"
    assert [c for c, _ in released] == ["z"] and bound_to(released[0][1], ORG_A)
    assert credentials_of[0] is not None
    assert peek() is None


class AnyOrgApps:
    """``get_document`` as a store that ignores the bound org answers it: the app, whoever asks."""

    def __init__(self, apps: dict[str, object], links: tuple[str, ...] = ()) -> None:
        self.apps, self.links = apps, links

    async def get_edges_to_node(self, *_a: object, **_kw: object) -> list[dict]:
        return [{"from_id": org} for org in self.links]

    async def get_document(self, key: str, collection: str, **_kw: object) -> object:
        app = self.apps.get(key)
        if isinstance(app, Exception):
            raise app
        return app


async def tick_all(apps: dict[str, object], intents: dict[str, str], links: tuple[str, ...] = ()) -> tuple[str, Config, AsyncMock]:
    config, finish = Config(), AsyncMock(return_value={"success": True})
    for n, (connector_id, org) in enumerate(intents.items()):
        await record_pending_storage_release(config, org_id=org, connector_id=connector_id, now_ms=NOW - GRACE_MS - 100 + n)
    lock = SimpleNamespace(try_acquire=AsyncMock(return_value=True))
    outcome = await StorageReleaseReconciler(
        logger=MagicMock(), graph_provider=AnyOrgApps(apps, links), config_service=config, lock=lock, now_ms=lambda: NOW,
        finish_kb_delete=finish, start_connector_delete=finish,
    ).tick()
    return outcome, config, finish


@pytest.mark.parametrize("status", ["DELETING", "ACTIVE"])
async def test_an_intent_never_finishes_or_settles_another_orgs_connector(released: list, status: str) -> None:
    app = {"_key": "x", "type": "DRIVE", "status": status, "orgId": ORG_B}
    outcome, config, finish = await tick_all({"x": app}, {"x": ORG_A})
    assert outcome == "idle" and released == [] and len(config.kv) == 1
    finish.assert_not_awaited()


@pytest.mark.parametrize(("links", "finished"), [((ORG_A, ORG_B), False), ((ORG_A,), True), ((), True)])
async def test_an_intent_finishes_a_connector_that_names_no_org_only_when_no_other_org_links_it(
    released: list, links: tuple[str, ...], finished: bool,
) -> None:
    outcome, _, finish = await tick_all({"x": {"_key": "x", "type": "DRIVE", "status": "DELETING"}}, {"x": ORG_A}, links)
    assert outcome == ("started" if finished else "idle") and released == []
    assert finish.await_count == int(finished)


async def test_a_connector_that_cannot_be_read_does_not_hold_up_another_orgs_release(released: list) -> None:
    outcome, config, _ = await tick_all({"bad": RuntimeError("unreadable")}, {"bad": ORG_A, "gone": ORG_B})
    assert outcome == "released" and [c for c, _ in released] == ["gone"]
    assert f"/services/storageRelease/pending/{ORG_A}/bad/r" in config.kv


async def test_a_store_that_reads_nothing_fails_the_tick_so_the_loop_backs_off(released: list) -> None:
    with pytest.raises(RuntimeError):
        await tick_all({"x": RuntimeError("down")}, {"x": ORG_A})
    assert released == []


async def test_a_stale_intent_on_another_orgs_connector_is_dropped_so_its_own_org_can_delete_it() -> None:
    config = Config()
    await record_pending_storage_release(config, org_id=ORG_A, connector_id="x", now_ms=NOW - storage_release.STALE_MS - 1)
    lock = SimpleNamespace(try_acquire=AsyncMock(return_value=True))
    app = {"_key": "x", "type": "DRIVE", "status": "DELETING", "orgId": ORG_B}
    finish = AsyncMock()
    outcome = await StorageReleaseReconciler(
        logger=MagicMock(), graph_provider=AnyOrgApps({"x": app}), config_service=config, lock=lock, now_ms=lambda: NOW,
        start_connector_delete=finish,
    ).tick()
    assert outcome == "dropped" and config.kv == {}
    finish.assert_not_awaited()
    await record_pending_storage_release(config, org_id=ORG_B, connector_id="x", now_ms=NOW)


@pytest.mark.parametrize("org_of_app", [ORG_A, ORG_B])
async def test_an_intent_that_cannot_be_cleared_does_not_hold_up_the_later_ones(released: list, org_of_app: str) -> None:
    class KeepsX(Config):
        async def delete_config(self, key: str) -> bool:
            return False if "/x/" in key else await super().delete_config(key)

    config, old = KeepsX(), NOW - storage_release.STALE_MS - 2
    await record_pending_storage_release(config, org_id=ORG_A, connector_id="x", now_ms=old)
    await record_pending_storage_release(config, org_id=ORG_A, connector_id="gone", now_ms=old + 1)
    lock = SimpleNamespace(try_acquire=AsyncMock(return_value=True))
    apps = AnyOrgApps({"x": {"_key": "x", "type": "DRIVE", "status": "ACTIVE", "orgId": org_of_app}})
    outcome = await StorageReleaseReconciler(
        logger=MagicMock(), graph_provider=apps, config_service=config, lock=lock, now_ms=lambda: NOW,
    ).tick()
    assert outcome == "released" and [c for c, _ in released] == ["gone"]


async def test_one_that_keeps_failing_does_not_keep_the_later_ones_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    """It used to end the tick, five minutes long, for every org."""
    released: list[str] = []

    async def release(*_a: object, connector_id: str, **_kw: object) -> bool:
        released.append(connector_id)
        return connector_id != "stuck"

    monkeypatch.setattr(storage_release, "release_connector_storage", release)
    monkeypatch.setattr(storage_release, "StorageCleanupHelper", lambda *_a: SimpleNamespace(close=AsyncMock()))
    outcome, _, _ = await tick_all({}, {"stuck": ORG_A, "gone": ORG_B})
    assert outcome == "released" and released == ["stuck", "gone"]


async def test_deletes_are_started_before_a_release_that_can_take_hours(monkeypatch: pytest.MonkeyPatch, released: list) -> None:
    due = [{"orgId": ORG_A, "connectorId": "files", "requestedAt": 1, "state": storage_release.ROWS_GONE},
           {"orgId": ORG_B, "connectorId": "rows", "requestedAt": 1, "state": storage_release.ASKED}]
    monkeypatch.setattr(storage_release, "list_pending_storage_releases", AsyncMock(return_value=due))
    started: list[tuple[str, int]] = []

    async def start(intent: dict) -> bool:
        started.append((intent["connectorId"], len(released)))
        return True

    reconciler = StorageReleaseReconciler(
        logger=MagicMock(), graph_provider=AnyOrgApps({}), config_service=Config(), now_ms=lambda: NOW, start_connector_delete=start,
        lock=SimpleNamespace(try_acquire=AsyncMock(return_value=True)),
    )
    assert await reconciler.tick() == "released"
    assert started == [("rows", 0)] and [connector_id for connector_id, _ in released] == ["files"]


async def test_a_replica_that_lost_the_lead_during_a_failing_release_stops_there(monkeypatch: pytest.MonkeyPatch) -> None:
    released: list[str] = []

    async def release(*_a: object, connector_id: str, **_kw: object) -> bool:
        released.append(connector_id)
        return False

    monkeypatch.setattr(storage_release, "release_connector_storage", release)
    monkeypatch.setattr(storage_release, "StorageCleanupHelper", lambda *_a: SimpleNamespace(close=AsyncMock()))
    config = Config()
    for n, connector_id in enumerate(("first", "second")):
        await record_pending_storage_release(config, org_id=ORG_A, connector_id=connector_id, now_ms=NOW - GRACE_MS - 100 + n)
    lock = SimpleNamespace(try_acquire=AsyncMock(side_effect=[True, False]))
    reconciler = StorageReleaseReconciler(logger=MagicMock(), graph_provider=AnyOrgApps({}), config_service=config, lock=lock, now_ms=lambda: NOW)
    assert await reconciler.tick() == "retrying" and released == ["first"]


class Marked(AnyOrgApps):
    """Connectors of every org, as Neo4j and ArangoDB answer the search: whatever org is bound."""

    def __init__(self, apps: list[dict], linked: dict[str, list[str]]) -> None:
        super().__init__({app["_key"]: app for app in apps})
        self.linked = linked
        self.used: set[str] = set()
        self.agents_unread = False

    async def get_all_orgs(self, **_kw: object) -> list[dict]:
        return [{"_key": ORG_A}, {"_key": ORG_B}]

    async def get_nodes_by_field_in(self, _collection: str, field: str, values: list, **_kw: object) -> list[dict]:
        return [app for app in self.apps.values() if app.get(field) in values]

    async def get_org_apps(self, org_id: str, **_kw: object) -> list[dict]:
        return [self.apps[key] for key in self.linked.get(org_id, [])]

    async def check_connector_in_use(self, connector_id: str) -> list[dict]:
        assert bound_to(current_or_system(), str(self.apps[connector_id].get("orgId") or ORG_B))
        if self.agents_unread:
            raise ConnectionError("graph busy")
        return [{"id": "agent"}] if connector_id in self.used else []


async def test_a_mark_without_an_intent_is_found_for_the_org_that_owns_it_and_no_other() -> None:
    old, young = NOW - GRACE_MS - 1, NOW - GRACE_MS + 60_000
    graph = Marked([
        {"_key": "a", "orgId": ORG_A, "type": "Drive", "name": "Sales", "status": "DELETING", "updatedAtTimestamp": old},
        {"_key": "of-b", "orgId": ORG_B, "type": "Drive", "status": "DELETING", "updatedAtTimestamp": old},
        {"_key": "legacy", "type": "Drive", "status": "DELETING", "updatedAtTimestamp": old},  # names no org; org B links to it
        {"_key": "kb", "orgId": ORG_A, "type": "KB", "status": "DELETING", "updatedAtTimestamp": old},
        {"_key": "just-asked", "orgId": ORG_A, "type": "Drive", "status": "DELETING", "updatedAtTimestamp": young},
        {"_key": "noted", "orgId": ORG_A, "type": "Drive", "status": "DELETING", "updatedAtTimestamp": old},
        {"_key": "live", "orgId": ORG_A, "type": "Drive", "status": "IDLE", "updatedAtTimestamp": old},
    ], {ORG_B: ["of-b", "legacy"]})
    config, started = Config(), []

    async def start(intent: dict) -> bool:
        started.append((intent["orgId"], intent["connectorId"], intent.get("state"), intent.get("previousIsActive"), intent.get("connectorName")))
        return True

    await record_pending_storage_release(config, org_id=ORG_A, connector_id="noted", now_ms=NOW)
    lock = SimpleNamespace(try_acquire=AsyncMock(return_value=True), refresh=AsyncMock(return_value=True))
    finish_kb = AsyncMock(side_effect=lambda org, kb: started.append((org, kb, None, None, None)) or {"success": False})
    reconciler = StorageReleaseReconciler(
        logger=MagicMock(), graph_provider=graph, config_service=config, lock=lock, now_ms=lambda: NOW,
        start_connector_delete=start, finish_kb_delete=finish_kb,
    )
    await reconciler.tick()
    assert started == []  # only a tick that is asked to search looks for them
    await reconciler.tick(search=True)
    # Without ``previousIsActive`` a delete is never put back: what was deleted before is not known.
    assert sorted(started, key=str) == sorted([
        (ORG_A, "a", storage_release.ASKED, None, "Sales"), (ORG_B, "of-b", storage_release.ASKED, None, None),
        (ORG_B, "legacy", storage_release.ASKED, None, None), (ORG_A, "kb", None, None, None),
    ], key=str)


@pytest.mark.parametrize("agents", ["use it", "cannot be read"])
async def test_a_mark_without_an_intent_is_not_a_delete_while_an_agent_uses_the_connector(agents: str) -> None:
    """Its request may have ended before it looked at the agents again, or after it refused."""
    old = NOW - GRACE_MS - 1
    graph = Marked([{"_key": "a", "orgId": ORG_A, "type": "Drive", "status": "DELETING", "isActive": True, "updatedAtTimestamp": old}], {})
    graph.used, graph.agents_unread = {"a"}, agents == "cannot be read"
    config, started = Config(), []

    async def start(intent: dict) -> bool:
        started.append((intent["connectorId"], intent["state"], intent["previousIsActive"]))
        return True

    lock = SimpleNamespace(try_acquire=AsyncMock(return_value=True))
    await StorageReleaseReconciler(
        logger=MagicMock(), graph_provider=graph, config_service=config, lock=lock, now_ms=lambda: NOW, start_connector_delete=start,
    ).tick(search=True)
    assert started == ([("a", storage_release.PUT_BACK, True)] if agents == "use it" else [])


async def test_a_search_that_fails_does_not_stop_the_tick(released: list) -> None:
    config = Config()
    await record_pending_storage_release(config, org_id=ORG_A, connector_id="gone", now_ms=NOW - GRACE_MS - 1)
    graph = AnyOrgApps({})
    graph.get_all_orgs = AsyncMock(side_effect=ConnectionError("graph busy"))
    lock = SimpleNamespace(try_acquire=AsyncMock(return_value=True))
    reconciler = StorageReleaseReconciler(logger=MagicMock(), graph_provider=graph, config_service=config, lock=lock, now_ms=lambda: NOW)
    assert await reconciler.tick(search=True) == "released"
