"""A requested re-index of a Google Drive file does not save over what a later sync saved: the re-index ends queued
again and what the sync saved stays. The real Drive for Workspace connector over a fake Google HTTP API, the real
processor and store; the re-index goes through ``EventService`` and the sync through ``run_sync_task``. Run by the same
files as ``legacy_page_reindex_contract``."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import logging
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from app.config.constants.arangodb import CollectionNames, ProgressStatus
from app.connectors.core.base.data_processor import (
    data_source_entities_processor as processor_module,
)
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.connectors.core.sync.sync_runner import run_sync_task
from app.connectors.core.sync.task_manager import reindex_task_manager
from app.connectors.services.event_service import EventService
from app.connectors.sources.google.drive.team.connector import GoogleDriveTeamConnector
from app.core.org_context import for_org
from app.sources.external.google.admin.admin import GoogleAdminDataSource
from app.sources.external.google.drive.drive import GoogleDriveDataSource
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.integration.graph_db.outsider_reindex_support import Organizations
from tests.support.in_memory_config import InMemoryConfigService

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "unit/connectors/sources/google/behaviour"))
from drive_world import DriveWorld
from google_behaviour_fakes import TOKEN_URI, FakeGoogleHttp

logger = logging.getLogger("drive-reindex-after-sync-it")
RECORDS = CollectionNames.RECORDS.value
PEOPLE = ("alice", "bob", "carol")


def _service_account() -> dict:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
    return {"type": "service_account", "project_id": "t", "private_key_id": "k", "private_key": key,
            "client_email": "s@t.iam.gserviceaccount.com", "client_id": "1", "token_uri": TOKEN_URI}


async def _reindex_of_a_file(graph: Any, monkeypatch: pytest.MonkeyPatch, *, split: bool, sync_meanwhile: bool) -> None:  # noqa: ANN401
    """``split``: a shared drive turns members-only, so the re-index splits a group into people (``bob`` among them).
    Otherwise an outside owner's file, which the re-index reads as one of its readers."""
    run = uuid.uuid4().hex[:8]
    org_id, connector_id = uuid.uuid4().hex[:24], f"drive-{run}"
    mail = lambda name: f"{name}-{run}@example.com"  # noqa: E731
    keys = {name: f"{name}-{run}" for name in PEOPLE}
    drive_id = f"sd-{run}"
    http = FakeGoogleHttp()
    http.install(monkeypatch)
    world = DriveWorld(http)
    world.admin_email, world.page_size = mail("admin"), 50
    for name in ("admin", *PEOPLE):
        world.add_user(mail(name))

    def reader(name: str) -> dict:
        return {"type": "user", "role": "reader", "emailAddress": mail(name)}

    if split:
        world.add_group(mail("other"), [mail("bob"), mail("carol")])
        world.add_group(mail("crew"), [mail("alice"), mail("bob")])
        world.add_drive(drive_id, "Board", {mail("alice"): "organizer", mail("bob"): "reader"})
        world.add_item("f", "plan.txt", parent=drive_id,
                       perms=[{"type": "group", "role": "reader", "emailAddress": mail("other")}])
    else:
        world.add_item("f", "plan.txt", parent=f"root-{mail('alice').split('@')[0]}", owner="dana@partner.test",
                       perms=[reader("bob"), reader("carol")])
        world.files["f"].meta["parents"] = []
        world.files["f"].perm_access = "forbidden"

    stamps = {"createdAtTimestamp": get_epoch_timestamp_in_ms(), "updatedAtTimestamp": get_epoch_timestamp_in_ms()}
    config = InMemoryConfigService()
    await config.set_config(f"/services/connectors/{connector_id}/config",
                            {"auth": {"serviceAccountJson": json.dumps(_service_account()), "adminEmail": mail("admin")}})
    processor = DataSourceEntitiesProcessor(logger, GraphDataStore(logger, graph), config)
    processor.org_id = org_id
    send = AsyncMock(side_effect=lambda _topic, messages, **_: [True] * len(messages))
    processor.messaging_producer = MagicMock(send_messages=send, send_message=AsyncMock(return_value=True))

    async def connector() -> GoogleDriveTeamConnector:
        made = GoogleDriveTeamConnector(
            logger, processor, processor.data_store_provider, config, connector_id, "team", keys["alice"])
        assert await made.init()
        return made

    problems: list[str] = []

    async def sync(made: GoogleDriveTeamConnector) -> None:
        with for_org(org_id, job="drive-reindex-it"):
            try:
                await run_sync_task(made, connector_id, graph, logger)
            except Exception as e:  # shown by the assertion on the sync's outcome
                problems.append(f"{type(e).__name__}: {e}"[:200])

    with for_org(org_id, job="drive-reindex-it"):
        made: list[GoogleDriveTeamConnector] = []
        try:
            assert await graph.batch_upsert_nodes(
                [{"id": org_id, "name": "Acme", "accountType": "enterprise", "isActive": True, **stamps}],
                collection=CollectionNames.ORGS.value)
            assert await graph.batch_upsert_nodes(
                [{"id": connector_id, "orgId": org_id, "name": "Drive", "type": "Drive Workspace",
                  "appGroup": "Google Workspace", "scope": "team", "isActive": True, "createdBy": keys["alice"],
                  **stamps}], collection=CollectionNames.APPS.value)
            assert await graph.batch_upsert_nodes(
                [{"id": keys[n], "userId": keys[n], "orgId": org_id, "email": mail(n), "isActive": True, **stamps}
                 for n in PEOPLE], collection=CollectionNames.USERS.value)
            assert await graph.batch_create_edges(
                [{"from_id": keys[n], "from_collection": CollectionNames.USERS.value, "to_id": org_id,
                  "to_collection": CollectionNames.ORGS.value, "entityType": "ORGANIZATION", **stamps}
                 for n in PEOPLE], collection=CollectionNames.BELONGS_TO.value)

            made.append(await connector())
            await sync(made[0])
            record = await processor.get_record_by_external_id(connector_id, "f")
            assert record is not None, problems

            async def readers() -> list[str]:
                return sorted([
                    n for n in PEOPLE
                    if record.id in (await graph.check_access(keys[n], org_id, node_ids=[record.id])).node_ids])

            async def grants() -> tuple[list[str], list[str]]:
                people, groups = await processor.get_roles_on_record(record.id)
                return sorted(x.split("-")[0] for x in people), sorted(x.split("-")[0] for x in groups)

            assert await readers() == (list(PEOPLE) if split else ["bob", "carol"])
            if split:  # no sync has run since the drive turned members-only and lost its manager
                world.drives[drive_id]["restrictions"] = {"driveMembersOnly": True}
                world.drives[drive_id]["members"][mail("alice")] = "reader"
                world.files["f"].perm_access = "forbidden"

            made += [await connector(), await connector()]
            reindexing, syncing = made[1], made[2]
            seen: list[Any] = []
            saved_by_the_sync: list[tuple] = []

            async def meanwhile(read_as: str) -> None:
                stamp = processor_module._REINDEX_STAMP.get()
                if stamp is None or seen:
                    return
                seen.append(stamp)
                if not sync_meanwhile:
                    return
                if split:
                    world.drives[drive_id]["members"].pop(mail("bob"))
                    world.groups[mail("other")]["members"].remove(mail("bob"))
                    world._mutate("f", lambda: world._bump("f"))
                else:
                    world.unshare("f", read_as)
                await asyncio.create_task(sync(syncing), context=contextvars.Context())
                saved_by_the_sync.append((await readers(), await grants()))

            # The source's answer is taken, then the sync runs, then the re-index writes what it was told.
            if split:
                members_list = GoogleAdminDataSource.members_list

                async def members(self: GoogleAdminDataSource, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
                    answer = await members_list(self, *args, **kwargs)
                    if mail("other") in (kwargs.get("groupKey"), *args):
                        await meanwhile(mail("bob"))
                    return answer

                monkeypatch.setattr(GoogleAdminDataSource, "members_list", members)
            else:
                permissions_list = GoogleDriveDataSource.permissions_list

                async def listed(self: GoogleDriveDataSource, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
                    try:
                        return await permissions_list(self, *args, **kwargs)
                    finally:
                        if kwargs.get("fileId") == "f":
                            await meanwhile(http.calls("GET", "/drive/v3/files/f/permissions")[-1].identity)

                monkeypatch.setattr(GoogleDriveDataSource, "permissions_list", listed)

            send.reset_mock()
            service = EventService(logger, SimpleNamespace(connectors_map={connector_id: reindexing}), graph)
            assert await service._handle_reindex(
                "drive workspace", {"connectorId": connector_id, "orgId": org_id, "recordId": record.id, "depth": 0})
            for key, task in list(reindex_task_manager._tasks.items()):
                if connector_id in key:
                    await asyncio.wait_for(asyncio.shield(task), 200)

            assert seen, "the re-index did not ask the source"
            assert problems == []
            status = (await graph.get_document(record.id, RECORDS))["indexingStatus"]
            if not sync_meanwhile:
                assert await readers() == (["alice", "bob"] if split else ["bob", "carol"])
                assert status != ProgressStatus.FAILED.value
                return
            (want_readers, want_grants), = saved_by_the_sync
            assert len(want_readers) == 1 and want_readers[0] in (("alice",) if split else ("bob", "carol")), want_readers
            assert await readers() == want_readers, f"readers {await readers()}, the sync saved {want_readers}"
            assert await grants() == want_grants
            assert status == ProgressStatus.QUEUED.value, "the file is not queued again"
            assert [
                m["payload"]["recordId"] for c in send.await_args_list for _k, m in c.args[1]
                if m["eventType"] == "reindexRecord"
            ] == [record.id]
        finally:
            for each in made:
                with contextlib.suppress(Exception):
                    await each.cleanup()
            with contextlib.suppress(Exception):
                await graph.delete_connector_instance(connector_id, org_id)
            for collection, ids in ((CollectionNames.USERS.value, list(keys.values())),
                                    (CollectionNames.ORGS.value, [org_id])):
                with contextlib.suppress(Exception):
                    await graph.delete_nodes(ids, collection)


async def a_sync_during_a_reindex_of_a_shared_file_is_kept(graph: Any) -> None:  # noqa: ANN401
    with pytest.MonkeyPatch.context() as monkeypatch:
        await _reindex_of_a_file(graph, monkeypatch, split=False, sync_meanwhile=True)


async def a_sync_during_a_reindex_of_a_group_shared_file_is_kept(graph: Any) -> None:  # noqa: ANN401
    with pytest.MonkeyPatch.context() as monkeypatch:
        await _reindex_of_a_file(graph, monkeypatch, split=True, sync_meanwhile=True)


async def control_a_reindex_of_a_shared_file_without_a_sync(graph: Any) -> None:  # noqa: ANN401
    with pytest.MonkeyPatch.context() as monkeypatch:
        await _reindex_of_a_file(graph, monkeypatch, split=False, sync_meanwhile=False)


async def control_a_reindex_of_a_group_shared_file_without_a_sync(graph: Any) -> None:  # noqa: ANN401
    with pytest.MonkeyPatch.context() as monkeypatch:
        await _reindex_of_a_file(graph, monkeypatch, split=True, sync_meanwhile=False)


async def _reindex_of_a_folder(graph: Any, monkeypatch: pytest.MonkeyPatch, *, when: str | None) -> None:  # noqa: ANN401
    """Two files of one folder, both shared with a person outside the Workspace, re-indexed together while a sync runs:

    ``after_one``: once the first file's grant is saved, while the second is read;
    ``between_batch_and_grant``: one file's content changed, so it is saved after the other's grant;
    ``after_batch``: both changed and saved as one batch, then the sync;
    ``before_any``: before anything is saved;
    ``removed``: the same, and the sync takes the person off both files;
    None: no sync."""
    run = uuid.uuid4().hex[:8]
    connector_id = f"drive-{run}"
    mail = lambda name: f"{name}-{run}@example.com"  # noqa: E731
    key = f"alice-{run}"
    orgs = Organizations(graph, run, connector_id, {
        "name": "Drive", "type": "Drive Workspace", "appGroup": "Google Workspace", "scope": "team", "isActive": True,
        "createdBy": key})
    org_id, outsider = orgs.org_id, orgs.outsider
    http = FakeGoogleHttp()
    http.install(monkeypatch)
    world = DriveWorld(http)
    world.admin_email, world.page_size = mail("admin"), 50
    for name in ("admin", "alice"):
        world.add_user(mail(name))
    root = f"root-{mail('alice').split('@')[0]}"
    world.add_item("d", "plans", parent=root, owner=mail("alice"), mime="application/vnd.google-apps.folder")
    for file_id in ("a", "b"):
        world.add_item(file_id, f"{file_id}.txt", parent="d", owner=mail("alice"))

    config = InMemoryConfigService()
    await config.set_config(f"/services/connectors/{connector_id}/config",
                            {"auth": {"serviceAccountJson": json.dumps(_service_account()), "adminEmail": mail("admin")}})
    processor = DataSourceEntitiesProcessor(logger, GraphDataStore(logger, graph), config)
    processor.org_id = org_id
    send = AsyncMock(side_effect=lambda _topic, messages, **_: [True] * len(messages))
    processor.messaging_producer = MagicMock(send_messages=send, send_message=AsyncMock(return_value=True))

    async def connector() -> GoogleDriveTeamConnector:
        made = GoogleDriveTeamConnector(logger, processor, processor.data_store_provider, config, connector_id, "team", key)
        assert await made.init()
        return made

    problems: list[str] = []

    async def sync(made: GoogleDriveTeamConnector) -> None:
        with for_org(org_id, job="drive-reindex-it"):
            try:
                await run_sync_task(made, connector_id, graph, logger)
            except Exception as e:
                problems.append(f"{type(e).__name__}: {e}"[:200])

    def share_quietly() -> None:
        # Nothing in the change log, so a later sync does not bring it itself.
        for file_id in ("a", "b"):
            world.files[file_id].perms.append({"type": "user", "role": "reader", "emailAddress": outsider})

    with for_org(org_id, job="drive-reindex-it"):
        made: list[GoogleDriveTeamConnector] = []
        try:
            await orgs.make({key: mail("alice")})
            if when == "removed":
                share_quietly()
            made.append(await connector())
            await sync(made[0])
            records = {f: await processor.get_record_by_external_id(connector_id, f) for f in ("d", "a", "b")}
            assert all(records.values()), problems
            ids = {f: records[f].id for f in ("a", "b")}
            syncing = await connector()
            made.append(syncing)
            if when == "removed":
                await orgs.check(processor, ids, ["a", "b"])
            else:
                share_quietly()
            for file_id, changes in (("a", when == "after_batch"), ("b", when in ("after_batch", "between_batch_and_grant"))):
                if changes:
                    world._bump(file_id, headRevisionId=f"{file_id}-rev9")  # new content, unlogged too

            ran: list[bool] = []
            asked: list[str] = []
            dropped: list[bool] = []

            async def start_the_sync() -> None:
                if processor_module._REINDEX_STAMP.get() is None or ran or when is None:
                    return
                ran.append(True)

                async def meanwhile() -> None:
                    if when == "removed":
                        for file_id in ("a", "b"):
                            world.unshare(file_id, outsider)
                    await sync(syncing)
                    if when == "removed":
                        dropped.append(await orgs.drop_membership())

                await asyncio.create_task(meanwhile(), context=contextvars.Context())

            on_new_records = processor.on_new_records

            async def saved(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
                if when == "between_batch_and_grant":
                    await start_the_sync()
                out = await on_new_records(*args, **kwargs)
                if when == "after_batch":
                    await start_the_sync()
                return out

            monkeypatch.setattr(processor, "on_new_records", saved)
            permissions_list = GoogleDriveDataSource.permissions_list

            async def listed(self: GoogleDriveDataSource, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
                answer = await permissions_list(self, *args, **kwargs)
                file_id = kwargs.get("fileId")
                if processor_module._REINDEX_STAMP.get() is not None and file_id in ("a", "b"):
                    if file_id not in asked:
                        asked.append(file_id)
                    if len(asked) == (2 if when == "after_one" else 1) and when in ("after_one", "before_any", "removed"):
                        await start_the_sync()
                return answer

            monkeypatch.setattr(GoogleDriveDataSource, "permissions_list", listed)

            service = EventService(logger, SimpleNamespace(connectors_map={connector_id: made[0]}), graph)
            assert await service._handle_reindex(
                "drive workspace", {"connectorId": connector_id, "orgId": org_id, "recordId": records["d"].id, "depth": 1})
            for task_key, task in list(reindex_task_manager._tasks.items()):
                if connector_id in task_key:
                    await asyncio.wait_for(asyncio.shield(task), 200)

            assert problems == []
            assert bool(ran) == (when is not None), "the sync did not start inside the re-index"
            assert dropped == ([True] if when == "removed" else []), "the person was not removed before the re-index went on"
            granted = {
                "after_one": asked[:1], "between_batch_and_grant": ["a"], "after_batch": ["a", "b"],
                "before_any": [], "removed": [], None: ["a", "b"],
            }[when]
            await orgs.check(processor, ids, granted)
        finally:
            for each in made:
                with contextlib.suppress(Exception):
                    await each.cleanup()
            await orgs.remove()


async def a_grant_saved_before_a_refused_write_comes_with_its_membership(graph: Any) -> None:  # noqa: ANN401
    with pytest.MonkeyPatch.context() as monkeypatch:
        await _reindex_of_a_folder(graph, monkeypatch, when="after_one")


async def a_grant_saved_before_a_refused_batch_comes_with_its_membership(graph: Any) -> None:  # noqa: ANN401
    with pytest.MonkeyPatch.context() as monkeypatch:
        await _reindex_of_a_folder(graph, monkeypatch, when="between_batch_and_grant")


async def a_grant_of_a_changed_file_comes_with_its_membership_when_a_sync_follows(graph: Any) -> None:  # noqa: ANN401
    with pytest.MonkeyPatch.context() as monkeypatch:
        await _reindex_of_a_folder(graph, monkeypatch, when="after_batch")


async def a_refused_grant_gives_no_membership(graph: Any) -> None:  # noqa: ANN401
    with pytest.MonkeyPatch.context() as monkeypatch:
        await _reindex_of_a_folder(graph, monkeypatch, when="before_any")


async def a_person_a_sync_removed_gets_neither_grant_nor_membership_back(graph: Any) -> None:  # noqa: ANN401
    with pytest.MonkeyPatch.context() as monkeypatch:
        await _reindex_of_a_folder(graph, monkeypatch, when="removed")


async def control_a_reindex_of_a_folder_shared_outside_makes_the_member(graph: Any) -> None:  # noqa: ANN401
    with pytest.MonkeyPatch.context() as monkeypatch:
        await _reindex_of_a_folder(graph, monkeypatch, when=None)


DRIVE_SCENARIOS = (
    a_sync_during_a_reindex_of_a_shared_file_is_kept,
    a_sync_during_a_reindex_of_a_group_shared_file_is_kept,
    control_a_reindex_of_a_shared_file_without_a_sync,
    control_a_reindex_of_a_group_shared_file_without_a_sync,
    a_grant_saved_before_a_refused_write_comes_with_its_membership,
    a_grant_saved_before_a_refused_batch_comes_with_its_membership,
    a_grant_of_a_changed_file_comes_with_its_membership_when_a_sync_follows,
    a_refused_grant_gives_no_membership,
    a_person_a_sync_removed_gets_neither_grant_nor_membership_back,
    control_a_reindex_of_a_folder_shared_outside_makes_the_member,
)
