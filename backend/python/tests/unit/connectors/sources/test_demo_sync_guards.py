"""The demo sync stops before it writes what it cannot know, and keeps slow work off the event loop."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.sources.demo import connector as demo_connector
from app.connectors.sources.demo.accounts import sync_accounts
from app.connectors.sources.demo.fixture_loader import FixtureError, load_fixture

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

ORG_ID = "org-demo"


class _Graph:
    """A provider whose organisation read fails, answering ``[]`` unless asked to raise, as the real ones do."""

    def __init__(self) -> None:
        self.upserted: list[dict] = []

    async def get_all_orgs(self, is_external: bool = False, *, raise_on_error: bool = False) -> list[dict]:
        if raise_on_error:
            raise ConnectionError("graph down")
        return []

    async def batch_upsert_orgs(self, orgs: list[dict]) -> None:
        self.upserted.extend(orgs)

    async def batch_create_edges(self, edges: list[dict], collection: str) -> None:
        return None

    async def delete_edges_from(self, *args: Any) -> None:  # noqa: ANN401
        return None

    async def delete_edges_to(self, **kwargs: Any) -> None:  # noqa: ANN401
        return None


class _Store:
    def __init__(self) -> None:
        self.graph = _Graph()

    @contextlib.asynccontextmanager
    async def transaction(self) -> AsyncIterator[_Graph]:
        yield self.graph


async def test_a_failed_read_of_the_existing_organisations_writes_no_second_organisation() -> None:
    store = _Store()
    group = SimpleNamespace(id="rg-vandelay")
    with pytest.raises(ConnectionError):
        await sync_accounts(store, ORG_ID, "demo-1", [(group, {"id": "vandelay", "name": "Vandelay Industries"})], 1)
    assert store.graph.upserted == []


async def test_opening_a_full_company_record_with_the_option_off_loads_it_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    on_loop: list[bool] = []
    real = demo_connector.load_fixture

    def watched(*args: Any, **kwargs: Any) -> dict:  # noqa: ANN401
        on_loop.append(threading.current_thread() is threading.main_thread())
        return real(*args, **kwargs)

    connector = demo_connector.DemoConnector(
        logging.getLogger("demo-guards"), MagicMock(), MagicMock(), MagicMock(), "demo-1",
    )
    await connector._load_fixture()
    default_ids = set(demo_connector.render_bodies(load_fixture()))
    volume_only = next(i for i in demo_connector.render_bodies(load_fixture(volume=True)) if i not in default_ids)
    monkeypatch.setattr(demo_connector, "load_fixture", watched)

    response = await connector.stream_record(SimpleNamespace(external_record_id=volume_only))

    assert b"".join([chunk async for chunk in response.body_iterator])
    assert on_loop == [False]


async def test_a_relation_type_the_graph_does_not_have_fails_loading_before_the_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    fx = load_fixture()
    fx["records"][0]["relations"] = [{"type": "RELTAED", "to": fx["records"][1]["id"]}]
    monkeypatch.setattr(demo_connector, "load_fixture", lambda **_: fx)
    connector = demo_connector.DemoConnector(
        logging.getLogger("demo-guards"), MagicMock(), MagicMock(), MagicMock(), "demo-1",
    )
    with pytest.raises(FixtureError, match="RELTAED"):
        await connector._load_fixture()
    assert connector._fixture is None


@pytest.mark.parametrize("volume", [False, True], ids=["default", "full_company"])
async def test_loading_the_company_reads_and_renders_it_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch, volume: bool,
) -> None:
    on_loop: list[bool] = []
    real_load, real_render = demo_connector.load_fixture, demo_connector.render_bodies

    def watched_load(*args: Any, **kwargs: Any) -> dict:  # noqa: ANN401
        on_loop.append(threading.current_thread() is threading.main_thread())
        return real_load(*args, **kwargs)

    def watched_render(*args: Any, **kwargs: Any) -> dict:  # noqa: ANN401
        on_loop.append(threading.current_thread() is threading.main_thread())
        return real_render(*args, **kwargs)

    monkeypatch.setattr(demo_connector, "load_fixture", watched_load)
    monkeypatch.setattr(demo_connector, "render_bodies", watched_render)
    connector = demo_connector.DemoConnector(
        logging.getLogger("demo-guards"), MagicMock(), MagicMock(), MagicMock(), "demo-1",
    )
    connector._volume = volume

    fx = await connector._load_fixture()

    assert on_loop == [False, False]
    assert fx["records"] and connector._bodies


async def test_a_load_that_finishes_after_the_option_changed_does_not_replace_the_current_company(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release_default = threading.Event()
    real = demo_connector._read_fixture

    def gated(*, volume: bool) -> tuple[dict, dict]:
        if not volume:
            release_default.wait(timeout=30)
        return real(volume=volume)

    monkeypatch.setattr(demo_connector, "_read_fixture", gated)
    connector = demo_connector.DemoConnector(
        logging.getLogger("demo-guards"), MagicMock(), MagicMock(), MagicMock(), "demo-1",
    )
    stale = asyncio.ensure_future(connector._load_fixture())
    await asyncio.sleep(0)
    # The full company option is switched on while the default load is still running.
    connector._volume, connector._fixture = True, None
    full = await connector._load_fixture()
    release_default.set()
    await stale

    assert connector._fixture is full
    full_ids = set(demo_connector.render_bodies(full))
    assert set(connector._bodies) == full_ids
    assert len(full_ids) > len(demo_connector.render_bodies(load_fixture()))


def _connector(processor: Any = None) -> demo_connector.DemoConnector:  # noqa: ANN401
    return demo_connector.DemoConnector(
        logging.getLogger("demo-guards"), processor or MagicMock(), MagicMock(), MagicMock(), "demo-1",
    )


# ------------------------------------------------------- an account created after the sync


async def test_an_account_created_after_the_sync_gets_its_groups_without_another_sync() -> None:
    fx = load_fixture()
    new, absent = [p for p in fx["people"] if p.get("login") and p.get("groups")][:2]

    async def account(email: str, *, raise_on_error: bool) -> object | None:
        # Whoever has no account may hold a row a sync wrote, which is not active.
        return SimpleNamespace(is_active=email == new["email"])

    processor = MagicMock(org_id=ORG_ID, get_user_by_email=account, on_new_app_users=AsyncMock(), on_new_user_groups=AsyncMock())
    connector = _connector(processor)

    await connector.link_new_users()

    (linked,) = processor.on_new_app_users.await_args.args
    assert new["email"] in {u.email for u in linked}
    assert absent["email"] not in {u.email for u in linked}
    (memberships,) = processor.on_new_user_groups.await_args.args
    joined = {group.source_user_group_id for group, members in memberships if new["email"] in {m.email for m in members}}
    assert joined == set(new["groups"])
    assert not processor.on_new_records.called


@pytest.mark.parametrize("failing", ["get_user_by_email", "get_user_by_user_id"])
async def test_a_failed_read_ends_the_link_pass_before_it_changes_a_group(failing: str) -> None:
    async def down(*_: object, raise_on_error: bool = False, **__: object) -> None:
        if raise_on_error:
            raise ConnectionError("graph down")

    processor = MagicMock(
        org_id=ORG_ID, on_new_app_users=AsyncMock(), on_new_user_groups=AsyncMock(),
        get_user_by_email=AsyncMock(return_value=SimpleNamespace(is_active=True)),
        get_user_by_user_id=AsyncMock(return_value=None),
    )
    setattr(processor, failing, down)
    connector = _connector(processor)
    connector.created_by = "installer-1"

    with pytest.raises(ConnectionError):
        await connector._link_people()

    assert not processor.on_new_app_users.called
    assert not processor.on_new_user_groups.called


# ------------------------------------------------------- restricted records inherit nothing


async def test_a_record_with_a_group_of_its_own_inherits_nothing_from_its_container() -> None:
    """The entity processor hangs a record that inherits off its container's group. A record the fixture
    restricts to another group would then be read by everyone who reads the folder."""
    fx = load_fixture(volume=True)
    processor = MagicMock(org_id=ORG_ID, on_new_records=AsyncMock())
    connector = _connector(processor)
    connector._bodies = demo_connector.render_bodies(fx)
    containers = {c["id"]: c for c in fx["containers"]}
    await connector._sync_records(fx, {cid: SimpleNamespace(id=f"rg-{cid}") for cid in containers}, 1)

    (batch,) = processor.on_new_records.await_args.args
    by_id = {record.external_record_id: (record, permissions) for record, permissions in batch}
    restricted = {
        r["id"]: r["group"] for r in fx["records"]
        if r.get("group") and r["group"] != containers[r["container"]]["group"]
    }
    assert restricted, "the full company must carry records restricted inside a shared folder"
    for rid, group in restricted.items():
        record, permissions = by_id[rid]
        assert record.inherit_permissions is False, rid
        assert [p.external_id for p in permissions] == [group], rid
    # A record that names no group of its own, or the folder's own, keeps reading with the folder.
    assert all(record.inherit_permissions for rid, (record, _) in by_id.items() if rid not in restricted)


async def test_a_thread_restricted_to_its_own_group_inherits_nothing_from_its_channel() -> None:
    fx = load_fixture()
    containers = {c["id"]: c for c in fx["containers"]}
    thread = next(t for t in fx["threads"] if t["id"] == "slack-pricing-0402")
    channel = containers[thread["container"]]
    for message in fx["records"]:
        if message.get("thread") == thread["id"]:
            message["group"] = "engineering-readers"
    assert channel["group"] != "engineering-readers"
    processor = MagicMock(org_id=ORG_ID, on_new_records=AsyncMock())
    connector = _connector(processor)
    connector._bodies = demo_connector.render_bodies(fx)
    await connector._sync_records(fx, {cid: SimpleNamespace(id=f"rg-{cid}") for cid in containers}, 1)

    (batch,) = processor.on_new_records.await_args.args
    record, permissions = next((r, p) for r, p in batch if r.external_record_id == thread["id"])
    assert record.inherit_permissions is False
    assert [p.external_id for p in permissions] == ["engineering-readers"]


async def test_a_full_sync_reads_the_access_of_every_record_so_a_licence_limit_lifts() -> None:
    """One record whose access counts as unread keeps the connector limited to its creator after a renewal
    (``access_kept_unread``). Linear's records count as read only when they say their shared groups are complete."""
    fx = load_fixture()
    processor = MagicMock(org_id=ORG_ID, on_new_records=AsyncMock())
    connector = _connector(processor)
    connector._bodies = demo_connector.render_bodies(fx)
    await connector._sync_records(fx, {c["id"]: SimpleNamespace(id=f"rg-{c['id']}") for c in fx["containers"]}, 1)
    (batch,) = processor.on_new_records.await_args.args

    real = DataSourceEntitiesProcessor(logging.getLogger("test"), MagicMock(), MagicMock())
    seen = real.begin_full_sync_run(connector.connector_id)
    for record, _ in batch:
        real._note_record_access(record, listed=True)
    unread = [r.external_record_id for r, _ in batch if (CollectionNames.RECORDS.value, r.id) not in seen.access_read]
    assert batch and not unread


# ------------------------------------------------------- the first-run personas


class _Stop(Exception):
    pass


@pytest.mark.parametrize("volume", [False, True], ids=["default", "full_company"])
async def test_the_sync_waits_longer_only_for_the_default_companys_sign_in_personas(
    monkeypatch: pytest.MonkeyPatch, volume: bool,
) -> None:
    seen: dict[str, Any] = {}

    async def fake_wait(emails: list[str], lookup: Any, logger: Any, **kwargs: Any) -> list[str]:  # noqa: ANN401
        seen.update(emails=emails, **kwargs)
        raise _Stop

    monkeypatch.setattr(demo_connector, "_wait_for_members", fake_wait)
    connector = _connector()
    connector._volume = volume
    connector._read_options = AsyncMock()
    with pytest.raises(_Stop):
        await connector.run_sync()

    default_personas = [p["email"] for p in load_fixture()["people"] if p.get("login")]
    assert list(seen["expected"]) == default_personas
    assert set(default_personas) <= set(seen["emails"])
    assert (len(seen["emails"]) > len(default_personas)) is volume


# ------------------------------------------------------- removing what the fixture dropped


def _stored(external_id: str | None, key: str) -> dict:
    return {"_key": key, "externalRecordId": external_id}


def _cleaning_processor(records: list[dict], groups: list[dict] | None = None) -> MagicMock:
    async def nodes(collection: str, *_args: Any, **_kwargs: Any) -> list[dict]:  # noqa: ANN401
        return records if collection == "records" else (groups or [])

    processor = MagicMock()
    processor.get_nodes_by_filters = AsyncMock(side_effect=nodes)
    processor.on_records_deleted_cascade = AsyncMock()
    processor.on_record_group_deleted = AsyncMock()
    return processor


async def test_a_record_the_fixture_dropped_is_removed_and_one_it_has_stays() -> None:
    kept = next(iter(demo_connector.render_bodies(load_fixture())))
    processor = _cleaning_processor([_stored(kept, "k-kept"), _stored("renamed-away", "k-stale")])
    connector = _connector(processor)

    await connector._remove_what_the_fixture_dropped()

    processor.on_records_deleted_cascade.assert_awaited_once()
    assert processor.on_records_deleted_cascade.await_args.args[0] == ["k-stale"]


async def test_a_stored_record_with_no_external_id_is_not_taken_for_stale() -> None:
    """None is not a fixture id, and not knowing a record's id is not knowing it is gone."""
    processor = _cleaning_processor([_stored(None, "k-unnamed")])
    connector = _connector(processor)

    await connector._remove_what_the_fixture_dropped()

    processor.on_records_deleted_cascade.assert_not_awaited()


async def test_a_fixture_that_cannot_be_read_removes_nothing_and_does_not_fail_the_sync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The sync has written its records by now: failing here would report a failed sync, and
    deleting on a partial answer would remove what the fixture still has."""
    processor = _cleaning_processor([_stored("renamed-away", "k-stale")])
    connector = _connector(processor)

    def broken(**_kwargs: Any) -> dict:  # noqa: ANN401
        raise FixtureError("acme-corp.volume.d: the extension directory is missing")

    monkeypatch.setattr(demo_connector, "load_fixture", broken)

    await connector._remove_what_the_fixture_dropped()

    processor.get_nodes_by_filters.assert_not_awaited()
    processor.on_records_deleted_cascade.assert_not_awaited()
    processor.on_record_group_deleted.assert_not_awaited()


async def test_a_store_that_cannot_be_read_removes_nothing() -> None:
    processor = _cleaning_processor([])
    processor.get_nodes_by_filters = AsyncMock(side_effect=ConnectionError("store down"))
    connector = _connector(processor)

    await connector._remove_what_the_fixture_dropped()

    processor.on_records_deleted_cascade.assert_not_awaited()
