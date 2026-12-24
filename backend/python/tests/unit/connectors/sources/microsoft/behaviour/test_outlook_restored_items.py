"""A mail restored from Deleted Items comes back from our trash: the company-wide connector and the personal one.

The connectors, the Graph SDK and the entities processor are real. Microsoft's HTTP is the stub the sync tests use, and
our store keeps what a sync deletes in the trash (``tests/support/trash_store.py``).
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import httpx
import pytest
from ms_graph_fakes import (
    TENANT,
    FakeConfigService,
    graph_error,
    page,
    route_microsoft_http,
)
from test_outlook_shared_mailboxes import (
    INVOKE,
    NO_ONE,
    Exchange,
    folder_permission,
    grant_exchange_role,
    translate,
)
from test_outlook_sync_behaviour import (
    ANA,
    BO,
    CONNECTOR_ID,
    INBOX,
    OAUTH_CONFIG_ID,
    PersonalConfigService,
    delegated_token,
    delta_path,
    delta_url,
    file_attachment,
    folder,
    graph_user,
    message,
    removed,
)

from app.connectors.core.base.connector.connector_service import BaseConnector
from app.connectors.sources.microsoft.common import exchange_admin
from app.connectors.sources.microsoft.outlook.connector import OutlookConnector
from app.connectors.sources.microsoft.outlook_individual.connector import (
    OutlookIndividualConnector,
)
from tests.support.trash_store import LIVE, TRASH, RestoredItemContract, TrashWorld

if TYPE_CHECKING:
    from ms_graph_fakes import MicrosoftCloudStub

ATTACHMENTS = "/v1.0/users/u-ana/messages/m1/attachments"


@pytest.fixture(autouse=True)
def fresh_notification_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    """The notification backoff is shared by every connector in the process; start each test empty."""
    monkeypatch.setattr(BaseConnector, "_notification_cache", {})


class _Mailbox:
    """Ana's mailbox: the mail m1, with one attachment, in her inbox. Its delta reports each change once."""

    item = "m1"
    version_step = 0

    def __init__(self, cloud: MicrosoftCloudStub, *, personal: bool) -> None:
        self.cloud = cloud
        self.personal = personal
        self.trash = TrashWorld(CONNECTOR_ID)
        self.trash.add_user(ANA)
        self.config: dict[str, Any] = {"auth": {"tenantId": TENANT, "clientId": "client-1", "clientSecret": "secret-1"}}
        if personal:
            self.config = {"auth": {"oauthConfigId": OAUTH_CONFIG_ID}, "credentials": {"access_token": delegated_token(1)}}
        self.connector: OutlookConnector | OutlookIndividualConnector | None = None
        self.pages: list[list[dict[str, Any]]] = [[self.mail()]]
        cloud.on("GET", "/v1.0/users", page([graph_user("u-ana", ANA)], count=1))
        cloud.on("GET", "/v1.0/groups", page([]))
        cloud.on("GET", "/v1.0/users/u-ana/mailFolders", page([folder(INBOX, "Inbox")]))
        cloud.on("GET", ATTACHMENTS, page([file_attachment("a1")]))
        cloud.on("GET", delta_path(), self._delta)

    @staticmethod
    def mail(**changes: object) -> dict[str, Any]:
        return {**message("m1", "Plan", attachments=True), **changes}

    def _delta(self, request: httpx.Request) -> object:
        """Every change since the token, which counts the pages already read."""
        read = int(self.cloud.query(request).get("$deltatoken", 0))
        changes = [change for reported in self.pages[read:] for change in reported]
        return self.cloud._render(page(changes, delta_link=delta_url(str(len(self.pages)))), request)

    async def sync(self) -> None:
        if self.connector is None:
            cls = OutlookIndividualConnector if self.personal else OutlookConnector
            config = PersonalConfigService if self.personal else FakeConfigService
            self.connector = cls(
                logging.getLogger("test.outlook"), self.trash.processor, self.trash.provider,
                config(CONNECTOR_ID, self.config), CONNECTOR_ID, "personal" if self.personal else "team", "creator-1",
            )
            self.connector._notification_service = AsyncMock()
            assert await self.connector.init() is True
        await self.connector.run_sync()

    def delete(self) -> None:
        self.pages.append([removed("m1")])

    def restore(self) -> None:
        self.pages.append([self.mail()])


@pytest.fixture(params=[False, True], ids=["company", "personal"])
def source(request: pytest.FixtureRequest, cloud: MicrosoftCloudStub, monkeypatch: pytest.MonkeyPatch) -> _Mailbox:
    route_microsoft_http(monkeypatch, cloud, *([] if request.param else ["app.sources.client.microsoft.microsoft"]))
    mailbox = _Mailbox(cloud, personal=request.param)
    if request.param:
        monkeypatch.setattr(
            mailbox.trash.processor, "get_app_creator_user",
            AsyncMock(return_value=SimpleNamespace(user_id=f"user-{ANA}", email=ANA)),
        )
    return mailbox


class TestOutlook(RestoredItemContract):
    async def test_its_attachments_come_back_with_it(self, source: _Mailbox) -> None:
        await self.deleted_at_the_source(source)
        assert source.trash.where("a1") == TRASH

        source.restore()
        await source.sync()

        assert source.trash.where("a1") == LIVE
        assert source.trash.indexed_again("a1")
        assert source.trash.inherits_from("a1") == {"m1"}

    async def test_an_attachment_taken_off_it_meanwhile_stays_in_the_trash(self, source: _Mailbox) -> None:
        await self.deleted_at_the_source(source)

        source.cloud.on("GET", ATTACHMENTS, page([file_attachment("a2")]))
        source.restore()
        await source.sync()

        assert [source.trash.where(x) for x in ("m1", "a1", "a2")] == [LIVE, TRASH, LIVE]

    async def test_mail_the_received_date_filter_leaves_out_stays(self, source: _Mailbox) -> None:
        """Microsoft applies the lower bound itself, so the upper one is what the connector decides."""
        await self.deleted_at_the_source(source)
        source.config["filters"] = {"sync": {"values": {"received_date": {
            "operator": "is_before", "type": "datetime", "value": {"start": None, "end": 1_600_000_000_000},
        }}}}

        source.restore()
        await source.sync()

        assert source.trash.where("m1") == TRASH
        assert source.trash.events == []


@pytest.mark.parametrize("unread", ["who opens the mailbox", "who reads the folder"])
async def test_a_mail_waits_while_the_readers_of_its_folder_cannot_be_read(
    unread: str, cloud: MicrosoftCloudStub, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mail inherits its folder. Bo reads Ana's inbox by a permission on it, which goes while Exchange does not answer:
    the folder keeps the readers it had, and the mail must not come back to them."""
    route_microsoft_http(monkeypatch, cloud, "app.sources.client.microsoft.microsoft")
    monkeypatch.setattr(
        exchange_admin, "guarded_async_client", lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(cloud))
    )
    source, exchange = _Mailbox(cloud, personal=False), Exchange()
    source.trash.add_user(BO)
    exchange.mailboxes = []      # none is shared
    grant_exchange_role(cloud)
    cloud.on("POST", INVOKE, exchange)
    cloud.on("GET", "/v1.0/users", page([graph_user("u-ana", ANA), graph_user("u-bo", BO)], count=2))
    cloud.on("GET", "/v1.0/users/u-bo/mailFolders", page([]))
    cloud.on("POST", "/v1.0/users/u-ana/translateExchangeIds", translate)
    inbox = ("u-ana", INBOX)
    exchange.folder_permissions[inbox] = [*NO_ONE, folder_permission("Bo", "Reviewer")]
    await TestOutlook().deleted_at_the_source(source)
    assert source.trash.group_readers(INBOX) == {ANA, BO}

    down = graph_error(503, "ServiceUnavailable")
    exchange.permissions["u-ana"] = down if unread == "who opens the mailbox" else []
    exchange.folder_permissions[inbox] = down if unread == "who reads the folder" else NO_ONE
    source.restore()
    source.pages.append([message("m2", "News")])
    await source.sync()
    assert source.trash.group_readers(INBOX) == {ANA, BO}
    assert [source.trash.where(x) for x in ("m1", "a1")] == [TRASH, TRASH]
    assert source.trash.where("m2") == LIVE      # the folder's other mail does not wait

    exchange.permissions["u-ana"], exchange.folder_permissions[inbox] = [], NO_ONE
    await source.sync()      # nothing new happened in the folder: its last change is read again
    assert source.trash.group_readers(INBOX) == {ANA}
    assert [source.trash.where(x) for x in ("m1", "a1")] == [LIVE, LIVE]
