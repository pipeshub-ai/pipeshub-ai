"""An item that went to the trash because its connector's source removed it, and that the source reports again: when it
comes back, and whom it opens to then. An item a person deleted in PipesHub stays in the trash.

Each combination runs a connector's own sync code (OneDrive, Dropbox, Gmail, Jira Cloud, Jira Data Center) on a
simulated source, through the real processor and the PostgreSQL provider the services build. A test loops over its
combinations and names every one that fails. Each starts with the item synced once and opened by both people, so an
item nobody opens later is not just one that never opened.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import contextlib
import itertools
import logging
import os
import secrets
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
from dropbox.files import DeletedMetadata, FileMetadata

from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    DeleteSource,
    OriginTypes,
)
from app.connectors.core.registry.filters import FilterCollection
from app.connectors.sources.dropbox.connector import DropboxConnector
from app.core.org_context import OrgContext, bind
from app.models.entities import (
    AppUser,
    MailRecord,
    RecordGroup,
    RecordGroupType,
    RecordType,
)
from app.models.permission import EntityType, Permission, PermissionType
from app.services.graph_db.common.record_visibility import RecordVisibility
from tests.integration.graph_db import (
    test_jira_dc_issue_security_real_backends as jira_dc,
)
from tests.integration.graph_db import (
    test_jira_issue_security_real_backends as jira_cloud,
)
from tests.integration.graph_permissions.processor_harness import build_processor
from tests.integration.graph_permissions.write_path_support import TS, _seed_app
from tests.support.harness_edition import default_harness_edition  # noqa: F401 - the fixture, used by name

from .pg_support import OrgBound

# The simulated sources the unit tests of these connectors run on.
SOURCES = Path(__file__).parents[3] / "unit" / "connectors" / "sources"
for _dir in ("microsoft/behaviour", "google/common", "google/behaviour"):
    sys.path.insert(0, str(SOURCES / _dir))

import ms_graph_fakes as ms  # noqa: E402
import test_gmail_mailbox_sync as gmail  # noqa: E402
import test_onedrive_sync_behaviour as onedrive  # noqa: E402

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300), pytest.mark.usefixtures("default_harness_edition")]

ANA, CAROL = "alice", "carol"  # the names the simulated Jira worlds use; Ana owns the item
BOTH = (ANA, CAROL)
UNREAD = None  # the source does not say who may open the item
TRASH, LIVE, NOT_STORED = "in the trash", "live", "not stored"


class Source:
    """One organization's connector on its simulated source, writing into the graph under test."""

    name, app, group = "", "", ""
    item = "f1"

    def __init__(self, graph: Any, org: str, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN401
        self.graph, self.org, self.monkeypatch = graph, org, monkeypatch
        self.connector_id = f"back-{uuid.uuid4().hex[:8]}"
        self.user_ids: dict[str, str] = {}

    def email(self, name: str) -> str:
        return f"{name}@acme.com"

    async def seed(self) -> None:
        await _seed_app(SimpleNamespace(provider=self.graph), self.connector_id, name=self.name, app_type=self.app,
                        app_group=self.group, org=self.org)
        self.user_ids = {n: f"u{uuid.uuid4().hex[:10]}" for n in BOTH}
        await self.graph.batch_upsert_nodes(
            [{"_key": k, "userId": k, "email": self.email(n), "fullName": n, "orgId": self.org, "isActive": True,
              "createdAtTimestamp": TS, "updatedAtTimestamp": TS} for n, k in self.user_ids.items()],
            collection=CollectionNames.USERS.value)
        await self.graph.batch_create_edges(
            [{"from_id": k, "from_collection": CollectionNames.USERS.value, "to_id": self.org,
              "to_collection": CollectionNames.ORGS.value, "entityType": "ORGANIZATION",
              "createdAtTimestamp": TS, "updatedAtTimestamp": TS} for k in self.user_ids.values()],
            collection=CollectionNames.BELONGS_TO.value)
        self.processor, _ = build_processor(self.graph, self.org)
        await self.processor.on_new_app_users([AppUser(
            app_name=Connectors(self.app), connector_id=self.connector_id, source_user_id=f"at-source-{n}", org_id=self.org,
            email=self.email(n), full_name=n, is_active=True) for n in BOTH])

    async def shows(self, back: str, people: tuple[str, ...] | None, item: str | None = None) -> None:
        """The source reports the item, open to ``people``, and the connector syncs."""
        raise NotImplementedError

    async def removes(self) -> None:
        """The source reports the item gone, and the connector syncs."""
        raise NotImplementedError

    async def stored(self, item: str | None = None) -> Any:  # noqa: ANN401
        return await self.graph.get_record_by_external_id(
            self.connector_id, item or self.item, visibility=RecordVisibility.ALL)

    async def opened_by(self, item: str | None = None) -> set[str]:
        record = await self.stored(item)
        return {n for n, u in self.user_ids.items() if record is not None
                and await self.graph.check_record_access_with_details(u, self.org, record.id)}

    async def state(self, item: str | None = None) -> tuple[str, list[str]]:
        """Where the item is, and who opens it."""
        record = await self.stored(item)
        where = NOT_STORED if record is None else TRASH if record.is_deleted else LIVE
        return where, sorted(await self.opened_by(item))

    def grants(self, people: tuple[str, ...]) -> list[Permission]:
        return [Permission(entity_type=EntityType.USER, email=self.email(n), type=PermissionType.READ) for n in people]


class OneDrive(Source):
    name, app, group = "OneDrive", Connectors.ONEDRIVE.value, "Microsoft"

    async def seed(self) -> None:
        await super().seed()
        self.monkeypatch.setattr(onedrive, "CONNECTOR_ID", self.connector_id)
        cloud = ms.MicrosoftCloudStub()
        ms.route_microsoft_http(self.monkeypatch, cloud, onedrive.MODULE)
        self.tenant = onedrive.Tenant(cloud, SimpleNamespace(add_active_user=lambda _email: None))
        self.feed = self.tenant.add_user("u-ana", self.email(ANA), ANA)
        carols = self.tenant.add_user("u-carol", self.email(CAROL), CAROL)
        carols.by_token[None] = carols.by_token["C"] = ms.page([], delta_link=onedrive.delta_link("u-carol", "C"))
        self.token: str | None = None
        self.connector = await onedrive.ready_connector(self.processor, ms.FakeCheckpointStore())
        self.connector.connector_id = self.connector_id

    async def _reports(self, change: dict[str, Any]) -> None:
        after = f"D{int((self.token or 'D0')[1:]) + 1}"
        link = onedrive.delta_link("u-ana", after)
        self.feed.by_token[self.token] = ms.page([change], delta_link=link)
        self.feed.by_token[after] = ms.page([], delta_link=link)
        self.token = after
        await self.connector.run_sync()

    async def shows(self, back: str, people: tuple[str, ...] | None, item: str | None = None) -> None:
        item = item or self.item
        ids = {ANA: "u-ana", CAROL: "u-carol"}
        self.tenant.share(item, ms.graph_error(403, "accessDenied") if people is UNREAD else [
            onedrive.user_grant(ids[n], self.email(n), "owner" if n == ANA else "read") for n in people])
        self.tenant.download_url(item)
        await self._reports(onedrive.drive_item(item, f"{item}.pdf") if back == "unchanged" else onedrive.drive_item(
            item, f"{item}-b.pdf" if back == "renamed" else f"{item}.pdf", etag="v2", modified="2024-06-01T10:00:00Z",
            **({"quick_xor": "hash-2"} if back == "edited" else {})))

    async def removes(self) -> None:
        await self._reports(onedrive.deleted_business_item(self.item))


class Dropbox(Source):
    name, app, group = "Dropbox", Connectors.DROPBOX.value, "Dropbox"
    item = "id:f1"
    folder = "dbmid:m"
    folder_readers: tuple[str, ...] = (ANA,)
    shared_folder = False
    exists: bool | None = True  # what Dropbox answers for the file's id; None: a rate limit, so no clear answer

    async def seed(self) -> None:
        await super().seed()
        connector = self.connector = DropboxConnector(
            logging.getLogger("dropbox-sim"), self.processor, self.processor.data_store_provider, AsyncMock(),
            self.connector_id, "team", "admin")
        connector.sync_filters = connector.indexing_filters = FilterCollection()
        connector.data_source = AsyncMock()
        connector._links = lambda: SimpleNamespace(link_for=AsyncMock(return_value="https://dropbox.example"))

        async def still_exists(*_: object) -> bool | None:
            return self.exists
        connector._team_item_still_exists = still_exists

        async def metadata(path: str, **__: object) -> object:
            error = {True: None, False: "not_found", None: "RateLimitError"}[self.exists]
            return SimpleNamespace(success=self.exists is True, error=error, data=SimpleNamespace(id=path))
        connector.data_source.files_get_metadata = metadata
        connector._ask_parent_id = AsyncMock(return_value=None)
        await self.processor.on_new_record_groups([(RecordGroup(
            org_id=self.org, name="Drive", external_group_id=self.folder, connector_name=Connectors.DROPBOX,
            connector_id=self.connector_id, group_type=RecordGroupType.DRIVE), self.grants(self.folder_readers))])

    async def _reports(self, entry: FileMetadata | DeletedMetadata) -> None:
        update = await self.connector._process_dropbox_entry(entry, self.folder, self.email(ANA), self.folder, not self.shared_folder)
        if update is not None:
            await self.connector._write_updates([update], "t")

    async def shows(self, back: str, people: tuple[str, ...] | None, item: str | None = None) -> None:
        item = item or self.item
        self.connector._convert_dropbox_permissions_to_permissions = AsyncMock(
            return_value=None if people is UNREAD else self.grants(people))
        name = item.split(":")[1] + ("-b.txt" if back == "renamed" else ".txt")
        at = datetime(2024, 5, 1, tzinfo=timezone.utc)
        edited = back == "edited"
        await self._reports(FileMetadata(
            name=name, id=item, client_modified=at, server_modified=at, rev="1123456789" if edited else "0123456789", size=5,
            path_lower=f"/{name}", path_display=f"/{name}", content_hash=("b" if edited else "a") * 64,
            has_explicit_shared_members=True, is_downloadable=True))

    async def removes(self) -> None:
        self.exists = False
        await self._reports(DeletedMetadata(name="f1.txt", path_lower="/f1.txt", path_display="/f1.txt"))


class SharedDropbox(Dropbox):
    """The same file in a shared folder both read."""

    folder = "84528192421"
    folder_readers = BOTH
    shared_folder = True


class Gmail(Source):
    name, app, group = "Gmail", Connectors.GOOGLE_MAIL.value, "Google Workspace"
    item = "m0"

    async def seed(self) -> None:
        await super().seed()
        self.mailbox, self.point = gmail.mailbox_of(1), gmail.FakeSyncPoint()
        self.people: tuple[str, ...] = BOTH
        await self.processor.on_new_record_groups([(RecordGroup(
            org_id=self.org, name=n, external_group_id=f"{gmail.MAILBOX}:{n}", connector_name=Connectors.GOOGLE_MAIL,
            connector_id=self.connector_id, group_type=RecordGroupType.MAILBOX), self.grants((ANA,)))
            for n in ("INBOX", "SENT", "OTHERS")])

    async def _build(self, message: dict[str, Any], thread_id: str) -> list[tuple[MailRecord, list[Permission]]]:
        labels = message.get("labelIds") or []
        stored = await self.processor.get_record_by_external_id(self.connector_id, message["id"])
        at = int(message["internalDate"])
        folder = "SENT" if "SENT" in labels else "INBOX" if "INBOX" in labels else "OTHERS"
        return [(MailRecord(
            id=stored.id if stored else str(uuid.uuid4()), org_id=self.org, record_name="Hello", record_type=RecordType.MAIL,
            record_group_type=RecordGroupType.MAILBOX, external_record_id=message["id"], external_revision_id="1",
            external_record_group_id=f"{gmail.MAILBOX}:{folder}", version=0, origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.GOOGLE_MAIL, connector_id=self.connector_id, mime_type="text/gmail_content",
            source_created_at=at, source_updated_at=at, thread_id=thread_id, subject="Hello", from_email=gmail.MAILBOX),
            self.grants(self.people))]

    async def _sync(self) -> None:
        sync = gmail.make(self.mailbox, self.processor, self.point)
        sync.connector_id, sync.build_records = self.connector_id, self._build
        await sync.run()

    async def shows(self, back: str, people: tuple[str, ...] | None, item: str | None = None) -> None:
        assert item is None and people is not UNREAD, "a message is open to its mailbox, which is always read"
        self.people = people
        if (await self.stored()) is not None:
            self.mailbox.relabel(self.item, [] if back == "other folder" else ["INBOX"])
        if back == "full read":
            self.point.data.clear()
        await self._sync()

    async def removes(self) -> None:
        self.mailbox.relabel(self.item, ["TRASH"])
        await self._sync()


class Jira(Source):
    """A project Ana and Carol browse. An issue only Ana may open has the security level she holds."""

    it: Any = None
    item = "1"
    ANAS_LEVEL = "10101"

    async def seed(self) -> None:
        self.run = uuid.uuid4().hex[:10]
        self.world = await self.it.new_world(self.graph, self.run, self.org, self.connector_id, [])
        self.connector, self.processor = self.world["connector"], self.world["processor"]
        self.user_ids = {n: self.world["user_ids"][n] for n in BOTH}
        await self.processor.on_new_record_groups([(RecordGroup(
            org_id=self.org, name="Project", short_name=self.it.PROJECT_KEY, external_group_id=self.it.PROJECT_ID,
            connector_name=Connectors.JIRA, connector_id=self.connector_id, group_type=RecordGroupType.PROJECT), self.grants(BOTH))])
        await self.processor.on_new_app_users(self.it._users(self.world))

    def email(self, name: str) -> str:
        return self.it._email(name, self.run)

    async def shows(self, back: str, people: tuple[str, ...] | None, item: str | None = None) -> None:
        item = item or self.item
        await self._levels(readable=people is not UNREAD)
        issue = self.it._issue(item, f"PROJ-{item}", "Task", level=None if people == BOTH else self.ANAS_LEVEL,
                               reporter=CAROL if people == BOTH else ANA)
        issue["fields"]["attachment"] = [{"id": f"7{item}", "filename": "a.txt", "mimeType": "text/plain", "size": 3,
                                          "created": "2024-01-01T00:00:00.000+0000"}]
        if back.startswith("changed"):
            issue["fields"]["updated"] = "2024-07-15T10:00:00.000+0000"
        await self.it._write(self.world, [issue], again=back.endswith("full sync"))

    async def _levels(self, *, readable: bool) -> None:
        raise NotImplementedError

    async def removes(self) -> None:
        ids = [(await self.stored(e)).id for e in (self.item, f"attachment_7{self.item}")]
        await self.processor.on_records_deleted_cascade(ids, self.connector_id, cascade_children=False, include_trashed_roots=True)


class JiraCloud(Jira):
    it = jira_cloud

    async def _levels(self, *, readable: bool) -> None:
        it = self.it
        self.connector._issue_security[it.PROJECT_ID] = it.IssueSecurityContext(
            knowledge=it.SchemeKnowledge.PRESENT, scheme_id="10050", members_readable=True,
            members_by_level={self.ANAS_LEVEL: [it._user_holder(ANA)]},
        ) if readable else it.IssueSecurityContext(knowledge=it.SchemeKnowledge.UNKNOWN, defer_checkpoint=True, read_status=503)
        if readable:
            await it._write_levels(self.world)


class JiraDataCenter(Jira):
    it = jira_dc

    async def _levels(self, *, readable: bool) -> None:
        self.connector._issue_security[self.it.PROJECT_ID] = self.it._context() if readable else self.it._context(
            members_readable=False, members_by_level={}, defer_checkpoint=True, read_status=503)
        self.connector._get_issue_with_retry = AsyncMock(side_effect=self.it._get_source_issue)


FILE = ("unchanged", "renamed", "edited")
ISSUE = ("unchanged", "changed", "unchanged, full sync", "changed, full sync")
RETURNS = {OneDrive: FILE, Dropbox: FILE, Gmail: ("same folder", "other folder", "full read"), JiraCloud: ISSUE,
           JiraDataCenter: ISSUE}

each_source = pytest.mark.parametrize("kind", RETURNS, ids=lambda k: k.__name__)


@pytest.fixture
def graph(pg_service_provider: Any, monkeypatch: pytest.MonkeyPatch) -> Callable[[str], OrgBound]:  # noqa: ANN401
    if not os.environ.get("SECRET_KEY"):
        monkeypatch.setenv("SECRET_KEY", "simulated")
    assert OrgBound(pg_service_provider, "any").opens_explicit_transaction(None) is True, "the blocks run as in a deployment: in one real transaction"
    return lambda org: OrgBound(pg_service_provider, org)


@contextlib.asynccontextmanager
async def _synced(kind: type[Source], graph: Callable[[str], OrgBound], combination: str) -> AsyncIterator[Source]:
    """A new organization with the item synced once, and opened by both."""
    org = secrets.token_hex(12)
    with pytest.MonkeyPatch.context() as patches, bind(OrgContext(org, None, "job", "job:test", "t")):
        try:
            source = kind(graph(org), org, patches)
            await source.seed()
            await source.shows("unchanged", BOTH)
            assert await source.state() == (LIVE, sorted(BOTH)), "the start"
            yield source
        except Exception as e:
            e.add_note(f"combination: {combination}")
            raise


async def _removed(source: Source) -> None:
    await source.removes()
    assert await source.state() == (TRASH, []), "removed at the source"


def _report(failing: dict[str, str]) -> None:
    assert not failing, "\n".join(f"{combination}: {what}" for combination, what in failing.items())


@each_source
async def test_an_item_back_at_the_source_opens_to_whom_the_source_names_now(kind: type[Source], graph: Callable[[str], OrgBound]) -> None:
    failing = {}
    for back in RETURNS[kind]:
        async with _synced(kind, graph, back) as source:
            before = (await source.stored()).id
            await _removed(source)
            source.exists = True
            await source.shows(back, (ANA,))
            seen = ((await source.stored()).id == before, *await source.state())
            if seen != (True, LIVE, [ANA]):
                failing[back] = f"same record, state, opened by: {seen}"
    _report(failing)


@pytest.mark.parametrize("kind", [k for k in RETURNS if k is not Gmail], ids=lambda k: k.__name__)
async def test_an_item_back_with_its_members_unread_is_treated_as_a_new_one(kind: type[Source], graph: Callable[[str], OrgBound]) -> None:
    """A message has no such case: it opens to its mailbox, which is always read."""
    failing = {}
    for back in RETURNS[kind]:
        async with _synced(kind, graph, back) as source:
            await _removed(source)
            source.exists = True
            new = f"{source.item}9"
            await source.shows("unchanged", UNREAD, new)
            await source.shows(back, UNREAD)
            (as_new, new_readers), (where, readers) = await source.state(new), await source.state()
            if (where, readers) != (TRASH if as_new == NOT_STORED else as_new, new_readers) or CAROL in readers:
                failing[back] = f"{where}, opened by {readers}; a new one: {as_new}, opened by {new_readers}"
    _report(failing)


@each_source
async def test_an_item_a_person_deleted_here_stays_in_the_trash(kind: type[Source], graph: Callable[[str], OrgBound]) -> None:
    failing = {}
    for back in RETURNS[kind]:
        async with _synced(kind, graph, back) as source:
            await source.processor.on_records_deleted_cascade(
                [(await source.stored()).id], source.connector_id, delete_source=DeleteSource.USER)
            assert await source.state() == (TRASH, []), "deleted here"
            await source.shows(back, BOTH)
            seen = (*await source.state(), (await source.stored()).delete_source)
            if seen != (TRASH, [], DeleteSource.USER):
                failing[back] = f"state, opened by, deleted by: {seen}"
    _report(failing)


@pytest.mark.parametrize("answer", [True, False, None], ids=["confirmed", "not_found", "unclear"])
@pytest.mark.parametrize("folder", [Dropbox, SharedDropbox], ids=["own_folder", "shared_folder"])
async def test_a_dropbox_file_listed_again_comes_back_once_dropbox_confirms_its_id(
    folder: type[Dropbox], answer: bool | None, graph: Callable[[str], OrgBound],
) -> None:
    """Listed three times with ``answer`` for its id, then with the id confirmed. ``not_found`` and ``unclear`` fail
    on a connector that takes the listed entry alone: the file is live after the first listing."""
    failing = {}
    for back, members in itertools.product(FILE, (UNREAD, BOTH)):
        combination = f"{back}, members {'unread' if members is UNREAD else 'read'}"
        async with _synced(folder, graph, combination) as source:
            await _removed(source)
            confirmed = (LIVE, sorted(BOTH if folder is SharedDropbox or members == BOTH else (ANA,)))
            seen = []
            for exists in (answer, answer, answer, True):
                source.exists = exists
                await source.shows(back, members)
                seen.append(await source.state())
            if seen != [confirmed if answer else (TRASH, [])] * 3 + [confirmed]:
                failing[combination] = f"{seen}, expected {confirmed} once confirmed"
    _report(failing)
