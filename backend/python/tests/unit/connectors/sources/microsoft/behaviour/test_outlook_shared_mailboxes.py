"""Outlook (team): shared mailboxes, listed and permissioned from Exchange Online, mail read through Graph.

Graph and Exchange are both answered by the in-memory Microsoft cloud stub; the sign-in issues a token that
carries ``Exchange.ManageAsApp`` only when a test says the app was given it.
"""

from __future__ import annotations

import base64
import json
from typing import Any
from urllib.parse import parse_qs, unquote

import httpx
import pytest
from ms_graph_fakes import (
    TOKEN_PATH,
    MicrosoftCloudStub,
    graph_error,
    json_response,
    page,
)
from test_outlook_sync_behaviour import (  # noqa: F401
    ANA,
    BO,
    INBOX,
    OutlookRecordsDb,
    api,
    by_id_kind,
    connector,
    db,
    delta_path,
    delta_url,
    file_attachment,
    folder,
    graph_user,
    member,
    message,
    regular_link,
    set_sync_filters,
)

from app.config.constants.arangodb import Connectors, PermissionModel
from app.connectors.sources.microsoft.common import exchange_admin
from app.models.entities import RecordGroup, RecordGroupType
from app.models.permission import EntityType, Permission, PermissionType

HELP = "u-help"
HELP_ADDRESS = "helpdesk@contoso.com"
HELP_INBOX = "help-inbox"
CY = "cy@contoso.com"
READERS = "g-readers"
INVOKE = "/adminapi/beta/tenant-1/InvokeCommand"


def fake_jwt(roles: list[str]) -> str:
    def part(data: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")
    return f"{part({'alg': 'none'})}.{part({'roles': roles})}.sig"


def mailbox_permission(user: str, rights: str = "FullAccess", *, inherited: bool = False, deny: bool = False) -> dict:
    return {"User": user, "AccessRights": [rights], "IsInherited": inherited, "Deny": deny}


ROOT = "root"


def entry_id(folder_id: str) -> bytes:
    return f"E:{folder_id}".encode()


def store_id(folder_id: str) -> str:
    """Exchange's StoreId: a length byte, the entry id, a folder-type byte."""
    entry = entry_id(folder_id)
    return base64.b64encode(bytes([len(entry)]) + entry + b"").decode()


def exchange_folder(folder_id: str, parent: str = ROOT, folder_type: str = "User Created") -> dict:
    return {"FolderId": store_id(folder_id), "ParentFolderId": store_id(parent), "FolderType": folder_type}


def folder_permission(user: str, *rights: str) -> dict:
    return {"User": user, "AccessRights": list(rights)}


NO_ONE = [folder_permission("Default", "None"), folder_permission("Anonymous", "None")]


def translate(request: httpx.Request) -> httpx.Response:
    """Graph's translateExchangeIds: binary ids in URL-safe base64, the last character counting the padding."""
    def encode(raw: bytes) -> str:
        text = base64.urlsafe_b64encode(raw).decode()
        return text.rstrip("=") + str(text.count("="))
    ids = json.loads(request.content)["InputIds"]  # the SDK capitalizes it; Graph ignores the case
    return json_response({"value": [{"sourceId": i, "targetId": encode(entry_id(i))} for i in ids]})


class Exchange:
    """The Exchange REST endpoint: each cmdlet answers from a table, or with an error response."""

    def __init__(self) -> None:
        self.mailboxes: object = [
            {"ExternalDirectoryObjectId": HELP, "PrimarySmtpAddress": HELP_ADDRESS, "DisplayName": "Helpdesk"},
        ]
        self.permissions: dict[str, object] = {HELP: [
            mailbox_permission("NT AUTHORITY\\SELF", "FullAccess, ReadPermission"),
            mailbox_permission("Organization Management", inherited=True, deny=True),
            mailbox_permission("S-1-5-21-1-2-3-4"),  # a deleted account
            mailbox_permission(BO),
            mailbox_permission("Help Readers"),
            mailbox_permission(CY, deny=True),
            mailbox_permission("ana-send-only@contoso.com", "ReadPermission"),
        ]}
        self.recipients: dict[str, dict] = {
            BO: {"ExternalDirectoryObjectId": "u-bo", "RecipientTypeDetails": "UserMailbox", "DisplayName": "Bo"},
            CY: {"ExternalDirectoryObjectId": "u-cy", "RecipientTypeDetails": "UserMailbox", "DisplayName": "Cy"},
            "Help Readers": {
                "ExternalDirectoryObjectId": READERS, "RecipientTypeDetails": "MailUniversalSecurityGroup",
                "DisplayName": "Help Readers",
            },
            "Ana": {"ExternalDirectoryObjectId": "u-ana", "RecipientTypeDetails": "UserMailbox", "DisplayName": "Ana"},
            "Bo": {"ExternalDirectoryObjectId": "u-bo", "RecipientTypeDetails": "UserMailbox", "DisplayName": "Bo"},
            "Cy": {"ExternalDirectoryObjectId": "u-cy", "RecipientTypeDetails": "UserMailbox", "DisplayName": "Cy"},
        }
        # Each mailbox's folders (Get-MailboxFolderStatistics) and each folder's permissions, by (mailbox, folder).
        # Exchange lists every folder Graph does: by default, the Inbox each mailbox serves in Graph.
        self.folders: dict[str, list[dict]] = {
            "u-ana": [exchange_folder(INBOX, folder_type="Inbox")], HELP: [exchange_folder(HELP_INBOX, folder_type="Inbox")],
        }
        self.folder_permissions: dict[tuple[str, str], object] = {}
        # Who has a mailbox of their own (only they may be granted someone else's mail).
        self.user_mailboxes: object = [{"ExternalDirectoryObjectId": u} for u in ("u-ana", "u-bo", "u-cy")]
        self.calls: list[tuple[str, dict, dict]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        cmdlet = json.loads(request.content)["CmdletInput"]
        name, params = cmdlet["CmdletName"], cmdlet.get("Parameters") or {}
        self.calls.append((name, params, dict(request.headers)))
        if name == "Get-Mailbox" and params.get("RecipientTypeDetails") == "UserMailbox":
            answer = self.user_mailboxes
        elif name == "Get-Mailbox":
            answer = self.mailboxes
        elif name == "Get-MailboxPermission":
            answer = self.permissions.get(params["Identity"], [])
        elif name == "Get-MailboxFolderStatistics":
            answer = [exchange_folder(ROOT, "non-ipm", "Root"), *self.folders.get(params["Identity"], [])]
        elif name == "Get-MailboxFolderPermission":
            mailbox, folder = params["Identity"].split(":", 1)
            raw = base64.b64decode(folder)
            answer = self.folder_permissions.get((mailbox, raw[1:1 + raw[0]].decode()[2:]), NO_ONE)
        elif name == "Get-Recipient" and "Filter" in params:
            wanted = params["Filter"].removeprefix("DisplayName -eq '").removesuffix("'").replace("''", "'")
            rows = {(r.get("ExternalDirectoryObjectId"), r.get("DisplayName")): r for r in self.recipients.values()}
            answer = [r for r in rows.values() if r.get("DisplayName") == wanted]
        elif name == "Get-Recipient":
            row = self.recipients.get(params["Identity"])
            if row is None:
                return graph_error(404, "NotFound", "couldn't be found")
            answer = [row]
        else:
            return graph_error(400, "BadRequest")
        if isinstance(answer, list) and answer and isinstance(answer[0], httpx.Response):
            answer = answer.pop(0)  # one page per call
        return answer if isinstance(answer, httpx.Response) else json_response({"value": answer})


@pytest.fixture
def exchange(api: MicrosoftCloudStub, monkeypatch: pytest.MonkeyPatch) -> Exchange:  # noqa: F811
    endpoint = Exchange()
    api.on("POST", INVOKE, endpoint)
    monkeypatch.setattr(exchange_admin, "guarded_async_client", lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(api)))
    return endpoint


def grant_exchange_role(api: MicrosoftCloudStub, roles: tuple[str, ...] = ("Exchange.ManageAsApp",)) -> None:  # noqa: F811
    def issue(request: httpx.Request) -> httpx.Response:
        scope = parse_qs(request.content.decode()).get("scope", [""])[0]
        token = fake_jwt(list(roles)) if "outlook.office365.com" in scope else "fake-graph-token"
        return json_response({"token_type": "Bearer", "expires_in": 3600, "ext_expires_in": 3600, "access_token": token})

    api.on("POST", TOKEN_PATH, issue)


def serve_tenant(api: MicrosoftCloudStub, *, help_enabled: bool = False) -> None:  # noqa: F811
    api.on("GET", "/v1.0/users", page([
        graph_user("u-ana", ANA), graph_user("u-bo", BO), graph_user("u-cy", CY),
        {**graph_user(HELP, HELP_ADDRESS), "accountEnabled": help_enabled},
    ], count=4))
    api.on("GET", f"/v1.0/groups/{READERS}/transitiveMembers", page([member("u-ana", ANA), member("u-cy", CY)]))
    api.on("GET", f"/v1.0/users/{HELP}/mailFolders", page([folder(HELP_INBOX, "Inbox")]))
    api.on("GET", delta_path(HELP, HELP_INBOX), page([message("h1", "Printer broken")], delta_link=delta_url("H1", HELP, HELP_INBOX)))
    for mailbox in (HELP, "u-ana", "u-bo", "u-cy"):
        api.on("POST", f"/v1.0/users/{mailbox}/translateExchangeIds", translate)


def mailbox_grants(db: OutlookRecordsDb, mailbox_id: str = HELP) -> list[tuple[str, PermissionType]]:  # noqa: F811
    return sorted((p.email, p.type) for p in db.record_group_permissions[f"mailbox:{mailbox_id}"])


class TestSharedMailboxes:
    async def test_its_mail_is_granted_to_full_access_holders_through_groups_less_denied(self, connector, api, db, exchange) -> None:  # noqa: F811
        grant_exchange_role(api)
        serve_tenant(api)

        await connector.run_sync()

        # Bo directly; Ana through the group; Cy is in the group but denied; system, inherited, deleted and
        # ReadPermission-only entries name nobody.
        assert mailbox_grants(db) == [(ANA, PermissionType.READ), (BO, PermissionType.READ)]
        assert db.records["h1"].external_record_group_id == HELP_INBOX
        assert db.record_groups[HELP_INBOX].parent_external_group_id == f"mailbox:{HELP}"
        assert connector.full_sync_coverage().complete is True
        looked_up = [p["Identity"] for name, p, _ in exchange.calls if name == "Get-Recipient"]
        assert sorted(looked_up) == sorted([BO, "Help Readers", CY])

    async def test_without_the_exchange_permission_none_is_synced_and_the_run_stays_complete(self, connector, api, db, exchange) -> None:  # noqa: F811
        grant_exchange_role(api, roles=())
        serve_tenant(api)

        await connector.run_sync()

        assert exchange.calls == []
        assert f"mailbox:{HELP}" not in db.record_groups and "h1" not in db.records
        assert connector.full_sync_coverage().complete is True

    async def test_a_failed_listing_syncs_none_and_marks_the_run_incomplete(self, connector, api, db, exchange) -> None:  # noqa: F811
        grant_exchange_role(api)
        serve_tenant(api)
        exchange.mailboxes = graph_error(500, "InternalServerError")

        await connector.run_sync()

        assert "h1" not in db.records
        assert connector.full_sync_coverage().complete is False
        assert connector._skipped["shared mailboxes"] == 1

    async def test_a_failed_permission_read_keeps_the_stored_access_and_skips_the_mailbox(self, connector, api, db, exchange) -> None:  # noqa: F811
        grant_exchange_role(api)
        serve_tenant(api)
        await connector.run_sync()
        exchange.permissions[HELP] = graph_error(503, "ServiceUnavailable")
        api.on("GET", delta_path(HELP, HELP_INBOX), page([message("h2", "Second")], delta_link=delta_url("H2", HELP, HELP_INBOX)))

        await connector.run_sync()

        assert mailbox_grants(db) == [(ANA, PermissionType.READ), (BO, PermissionType.READ)]
        assert "h2" not in db.records
        assert connector.full_sync_coverage().complete is False

    async def test_a_failed_group_member_read_keeps_the_stored_access(self, connector, api, db, exchange) -> None:  # noqa: F811
        grant_exchange_role(api)
        serve_tenant(api)
        await connector.run_sync()
        api.on("GET", f"/v1.0/groups/{READERS}/transitiveMembers", graph_error(500, "ErrorInternalServerError"))

        await connector.run_sync()

        assert mailbox_grants(db) == [(ANA, PermissionType.READ), (BO, PermissionType.READ)]
        assert connector.full_sync_coverage().complete is False

    async def test_a_removed_holder_loses_access_on_the_next_sync(self, connector, api, db, exchange) -> None:  # noqa: F811
        grant_exchange_role(api)
        serve_tenant(api)
        await connector.run_sync()
        exchange.permissions[HELP] = [mailbox_permission(BO)]

        await connector.run_sync()

        assert mailbox_grants(db) == [(BO, PermissionType.READ)]

    async def test_a_user_mailbox_converted_to_shared_loses_its_owner_grant(self, connector, api, db, exchange) -> None:  # noqa: F811
        grant_exchange_role(api)
        serve_tenant(api)
        db.record_groups[f"mailbox:{HELP}"] = RecordGroup(
            org_id=db.org_id, name=HELP_ADDRESS, external_group_id=f"mailbox:{HELP}", connector_name=Connectors.OUTLOOK,
            connector_id="outlook-1", group_type=RecordGroupType.MAILBOX,
        )
        db.record_group_permissions[f"mailbox:{HELP}"] = [
            Permission(email=HELP_ADDRESS, type=PermissionType.OWNER, entity_type=EntityType.USER),
        ]

        await connector.run_sync()

        assert mailbox_grants(db) == [(ANA, PermissionType.READ), (BO, PermissionType.READ)]

    async def test_one_with_sign_in_enabled_is_not_synced_as_its_own_users_mailbox(self, connector, api, db, exchange) -> None:  # noqa: F811
        grant_exchange_role(api)
        serve_tenant(api, help_enabled=True)
        db.add_mailbox_user(HELP_ADDRESS, "pipeshub-help")

        await connector.run_sync()

        assert (HELP_ADDRESS, PermissionType.OWNER) not in mailbox_grants(db)
        assert mailbox_grants(db) == [(ANA, PermissionType.READ), (BO, PermissionType.READ)]

    async def test_a_failed_listing_still_keeps_a_sign_in_enabled_one_out_of_the_users(self, connector, api, db, exchange) -> None:  # noqa: F811
        grant_exchange_role(api)
        serve_tenant(api, help_enabled=True)
        db.add_mailbox_user(HELP_ADDRESS, "pipeshub-help")
        await connector.run_sync()
        exchange.mailboxes = graph_error(500, "InternalServerError")

        await connector.run_sync()

        # Not synced as the account's own mailbox: an owner grant would replace the holders' access.
        assert mailbox_grants(db) == [(ANA, PermissionType.READ), (BO, PermissionType.READ)]
        assert connector.full_sync_coverage().complete is False

    @pytest.mark.parametrize("unreadable", ["listing fails", "permission removed"])
    async def test_a_full_sync_that_cannot_list_them_keeps_a_sign_in_enabled_one_out_of_the_users(
        self, connector, api, db, exchange, checkpoints, monkeypatch, unreadable,  # noqa: F811
    ) -> None:
        grant_exchange_role(api)
        serve_tenant(api, help_enabled=True)
        db.add_mailbox_user(HELP_ADDRESS, "pipeshub-help")
        await connector.run_sync()
        # What a full sync's preparation does: only sync points stored with keepOnFullSync survive.
        for key in [k for k, v in checkpoints.sync_points.items() if not v.get("keepOnFullSync")]:
            del checkpoints.sync_points[key]
        if unreadable == "listing fails":
            exchange.mailboxes = graph_error(500, "InternalServerError")
        else:
            async def no_access(self: exchange_admin.ExchangeAdminClient) -> bool:
                return False

            monkeypatch.setattr(exchange_admin.ExchangeAdminClient, "has_app_access", no_access)

        await connector.run_sync()

        assert mailbox_grants(db) == [(ANA, PermissionType.READ), (BO, PermissionType.READ)]

    async def test_they_sync_even_when_every_user_mailbox_fails(self, connector, api, db, exchange) -> None:  # noqa: F811
        grant_exchange_role(api)
        serve_tenant(api)
        db.add_mailbox_user(ANA, "pipeshub-ana")
        api.on("GET", "/v1.0/users/u-ana/mailFolders", graph_error(500, "InternalServerError"))

        with pytest.raises(Exception, match="mailboxes failed"):
            await connector.run_sync()

        assert "h1" in db.records
        assert mailbox_grants(db) == [(ANA, PermissionType.READ), (BO, PermissionType.READ)]

    async def test_one_with_no_folders_yet_gets_its_holders(self, connector, api, db, exchange) -> None:  # noqa: F811
        grant_exchange_role(api)
        serve_tenant(api)
        api.on("GET", f"/v1.0/users/{HELP}/mailFolders", page([]))  # a mailbox mid-conversion
        db.record_group_permissions[f"mailbox:{HELP}"] = [
            Permission(email=HELP_ADDRESS, type=PermissionType.OWNER, entity_type=EntityType.USER),
        ]

        await connector.run_sync()

        assert mailbox_grants(db) == [(ANA, PermissionType.READ), (BO, PermissionType.READ)]

    async def test_a_disabled_holder_is_not_granted(self, connector, api, db, exchange) -> None:  # noqa: F811
        grant_exchange_role(api)
        serve_tenant(api)
        api.on("GET", "/v1.0/users", page([
            graph_user("u-ana", ANA), {**graph_user("u-bo", BO), "accountEnabled": False}, graph_user("u-cy", CY),
            {**graph_user(HELP, HELP_ADDRESS), "accountEnabled": False},
        ], count=4))

        await connector.run_sync()

        assert mailbox_grants(db) == [(ANA, PermissionType.READ)]

    async def test_without_a_licence_no_access_is_read(self, connector, api, db, exchange) -> None:  # noqa: F811
        grant_exchange_role(api)
        serve_tenant(api)

        async def unlicensed(connector_id: str | None) -> bool:
            return True

        db.skips_permission_writes = unlicensed

        await connector.run_sync()

        assert "h1" in db.records
        assert [name for name, _, _ in exchange.calls] == ["Get-Mailbox", "Get-Mailbox"]
        assert mailbox_grants(db) == []

    async def test_its_mail_opens_and_reindexes_through_the_mailbox_account(self, connector, api, db, exchange) -> None:  # noqa: F811
        grant_exchange_role(api)
        serve_tenant(api)
        await connector.run_sync()
        api.on("GET", f"/v1.0/users/{HELP}/messages/h1", {**message("h1", "Printer broken"), "body": {"content": "<p>jam</p>"}})

        response = await connector.stream_record(db.records["h1"])
        body = b"".join([chunk async for chunk in response.body_iterator])

        assert b"jam" in body

        async def no_owner(record_id: str) -> None:
            return None

        db.get_record_owner_source_user_email = no_owner
        reads = len(api.calls("GET", f"/v1.0/users/{HELP}/messages/h1"))
        await connector._reindex_user_mailbox_records([db.records["h1"]])
        assert len(api.calls("GET", f"/v1.0/users/{HELP}/messages/h1")) == reads + 1

    async def test_its_mail_links_with_the_id_that_names_the_mailbox_and_a_reindex_keeps_it(
        self, connector, api, db, exchange,  # noqa: F811
    ) -> None:
        grant_exchange_role(api)
        serve_tenant(api)
        api.on("GET", delta_path(), page([message("m1", "Plan")], delta_link=delta_url("D1")))
        api.on("GET", delta_path(HELP, HELP_INBOX), by_id_kind(
            message("h1", "Printer broken", attachments=True), delta_link=delta_url("H1", HELP, HELP_INBOX),
        ))
        attachments = f"/v1.0/users/{HELP}/messages/h1/attachments"
        api.on("GET", attachments, page([file_attachment("a1")]))

        await connector.run_sync()

        assert [db.records[i].weburl for i in ("h1", "a1")] == [regular_link("h1")] * 2
        # A user's own mail opens with its permanent id, so their folders are read once.
        assert db.records["m1"].weburl == message("m1", "Plan")["webLink"]
        assert len(api.calls("GET", delta_path())) == 1

        async def no_owner(record_id: str) -> None:
            return None

        db.get_record_owner_source_user_email = no_owner
        api.on("GET", f"/v1.0/users/{HELP}/messages/h1", message("h1", "Printer fixed", attachments=True))
        api.on("GET", attachments, page([file_attachment("a1") | {"lastModifiedDateTime": "2026-02-02T00:00:00Z"}]))
        await connector.reindex_records([db.records["h1"], db.records["a1"]])

        assert db.records["h1"].record_name == "Printer fixed" and db.reindexed == []
        assert [db.records[i].weburl for i in ("h1", "a1")] == [regular_link("h1")] * 2


HELP_SUB = "help-sub"
HELP_PROJECTS = "help-projects"


def serve_help_folders(api: MicrosoftCloudStub, exchange: Exchange) -> None:  # noqa: F811
    """Helpdesk holds Inbox, Inbox/Escalations and a top-level Projects folder, one mail in each; nobody has
    Full Access and no folder permission lets anyone in until a test adds one."""
    api.on("GET", f"/v1.0/users/{HELP}/mailFolders", page([
        {**folder(HELP_INBOX, "Inbox"), "childFolderCount": 1}, folder(HELP_PROJECTS, "Projects"),
    ]))
    api.on("GET", f"/v1.0/users/{HELP}/mailFolders/{HELP_INBOX}/childFolders",
           page([{**folder(HELP_SUB, "Escalations"), "parentFolderId": HELP_INBOX}]))
    for folder_id, mail in ((HELP_SUB, "s1"), (HELP_PROJECTS, "p1")):
        api.on("GET", delta_path(HELP, folder_id), page([message(mail, mail)], delta_link=delta_url(mail, HELP, folder_id)))
    exchange.permissions[HELP] = []
    exchange.folders[HELP] = [
        exchange_folder(HELP_INBOX, folder_type="Inbox"), exchange_folder(HELP_SUB, HELP_INBOX),
        exchange_folder(HELP_PROJECTS),
    ]


def folder_grants(db: OutlookRecordsDb, folder_id: str) -> list[tuple[str, PermissionType]]:  # noqa: F811
    return sorted((p.email, p.type) for p in db.record_group_permissions[folder_id])


def readers(db: OutlookRecordsDb) -> dict[str, list[str]]:  # noqa: F811
    return {f: [email for email, _ in folder_grants(db, f)] for f in (HELP_INBOX, HELP_SUB, HELP_PROJECTS)}


class TestFolderPermissions:
    """Who reads a mail folder through its own permissions: only people Outlook would show its mail to."""

    async def test_a_reviewer_on_the_inbox_reads_it_and_nothing_else(self, connector, api, db, exchange) -> None:  # noqa: F811
        grant_exchange_role(api)
        serve_tenant(api)
        serve_help_folders(api, exchange)
        exchange.folder_permissions[(HELP, HELP_INBOX)] = [*NO_ONE, folder_permission("Ana", "Reviewer")]

        await connector.run_sync()

        assert readers(db) == {HELP_INBOX: [ANA], HELP_SUB: [], HELP_PROJECTS: []}
        assert mailbox_grants(db) == []
        # The Inbox lets in more than the mailbox's audience, so search checks its records one by one; its
        # subfolder neither inherits from it nor sits under a group search trusts for Ana.
        assert db.record_groups[HELP_INBOX].permission_model is None
        assert db.record_groups[HELP_SUB].permission_model == PermissionModel.RECORD_GROUP_LEVEL
        assert all(db.record_groups[f].inherit_permissions is False for f in (HELP_INBOX, HELP_SUB, HELP_PROJECTS))
        # Ana sees the Inbox with no mailbox above it, so its name says whose it is.
        assert db.record_groups[HELP_INBOX].name == f"Inbox ({HELP_ADDRESS})"
        assert db.record_groups[HELP_SUB].name == db.record_groups[HELP_SUB].short_name
        assert db.records["h1"].external_record_group_id == HELP_INBOX
        assert connector.full_sync_coverage().complete is True

    async def test_a_subfolder_is_read_only_when_its_parent_is_visible(self, connector, api, db, exchange) -> None:  # noqa: F811
        grant_exchange_role(api)
        serve_tenant(api)
        serve_help_folders(api, exchange)
        exchange.folder_permissions[(HELP, HELP_SUB)] = [*NO_ONE, folder_permission("Ana", "Reviewer")]

        await connector.run_sync()
        assert readers(db)[HELP_SUB] == []

        exchange.folder_permissions[(HELP, HELP_INBOX)] = [*NO_ONE, folder_permission("Ana", "FolderVisible")]
        await connector.run_sync()
        assert readers(db) == {HELP_INBOX: [], HELP_SUB: [ANA], HELP_PROJECTS: []}

    async def test_a_custom_top_level_folder_needs_the_mailbox_root_visible(self, connector, api, db, exchange) -> None:  # noqa: F811
        grant_exchange_role(api)
        serve_tenant(api)
        serve_help_folders(api, exchange)
        exchange.folder_permissions[(HELP, HELP_PROJECTS)] = [*NO_ONE, folder_permission("Ana", "Reviewer")]

        await connector.run_sync()
        assert readers(db)[HELP_PROJECTS] == []

        exchange.folder_permissions[(HELP, ROOT)] = [*NO_ONE, folder_permission("Ana", "FolderVisible")]
        await connector.run_sync()
        assert readers(db)[HELP_PROJECTS] == [ANA]

    async def test_default_lets_in_everyone_without_an_entry_of_their_own(self, connector, api, db, exchange) -> None:  # noqa: F811
        grant_exchange_role(api)
        serve_tenant(api)
        serve_help_folders(api, exchange)
        exchange.folder_permissions[(HELP, HELP_INBOX)] = [
            folder_permission("Default", "Reviewer"), folder_permission("Anonymous", "None"),
            folder_permission("Bo", "None"),  # Bo's own entry wins over Default
        ]

        await connector.run_sync()

        # The disabled mailbox account and anyone outside the user listing are not granted.
        assert readers(db)[HELP_INBOX] == [ANA, CY]

    async def test_a_group_entry_wins_over_default_for_its_members(self, connector, api, db, exchange) -> None:  # noqa: F811
        grant_exchange_role(api)
        serve_tenant(api)
        serve_help_folders(api, exchange)
        exchange.folder_permissions[(HELP, HELP_INBOX)] = [
            folder_permission("Default", "Reviewer"), folder_permission("Help Readers", "Contributor"),
        ]

        await connector.run_sync()

        assert readers(db)[HELP_INBOX] == [BO]

    async def test_a_group_entry_lets_in_its_nested_members(self, connector, api, db, exchange) -> None:  # noqa: F811
        grant_exchange_role(api)
        serve_tenant(api)
        serve_help_folders(api, exchange)
        exchange.folder_permissions[(HELP, HELP_INBOX)] = [*NO_ONE, folder_permission("Help Readers", "ReadItems, FolderVisible")]

        await connector.run_sync()

        assert readers(db)[HELP_INBOX] == [ANA, CY]

    async def test_a_full_access_deny_wins_over_a_folder_grant(self, connector, api, db, exchange) -> None:  # noqa: F811
        grant_exchange_role(api)
        serve_tenant(api)
        serve_help_folders(api, exchange)
        exchange.permissions[HELP] = [mailbox_permission(CY, deny=True)]
        exchange.folder_permissions[(HELP, HELP_INBOX)] = [*NO_ONE, folder_permission("Help Readers", "Reviewer")]

        await connector.run_sync()

        assert readers(db)[HELP_INBOX] == [ANA]

    async def test_someone_who_cannot_be_told_keeps_default_and_groups_from_granting(self, connector, api, db, exchange) -> None:  # noqa: F811
        grant_exchange_role(api)
        serve_tenant(api)
        serve_help_folders(api, exchange)
        exchange.folder_permissions[(HELP, HELP_INBOX)] = [
            folder_permission("Default", "Reviewer"), folder_permission("Help Readers", "Reviewer"),
            folder_permission("Someone Outside", "None"), folder_permission("Bo", "Reviewer"),
            folder_permission("NT:S-1-5-21-9", "Reviewer"),  # a deleted account names nobody
        ]

        await connector.run_sync()

        # "Someone Outside" may be one of the listed users under another name, with no access.
        assert readers(db)[HELP_INBOX] == [BO]

    async def test_roles_without_read_items_let_no_one_read(self, connector, api, db, exchange) -> None:  # noqa: F811
        grant_exchange_role(api)
        serve_tenant(api)
        serve_help_folders(api, exchange)
        exchange.folder_permissions[(HELP, HELP_INBOX)] = [
            *NO_ONE, folder_permission("Ana", "Contributor"), folder_permission("Bo", "FolderVisible"),
            folder_permission("Cy", "AvailabilityOnly"),
        ]

        await connector.run_sync()

        assert readers(db)[HELP_INBOX] == []

    async def test_a_removed_folder_permission_is_withdrawn_on_the_next_sync(self, connector, api, db, exchange) -> None:  # noqa: F811
        grant_exchange_role(api)
        serve_tenant(api)
        serve_help_folders(api, exchange)
        exchange.folder_permissions[(HELP, HELP_INBOX)] = [*NO_ONE, folder_permission("Ana", "Reviewer")]
        await connector.run_sync()
        assert readers(db)[HELP_INBOX] == [ANA]

        del exchange.folder_permissions[(HELP, HELP_INBOX)]
        await connector.run_sync()

        assert readers(db)[HELP_INBOX] == []
        assert db.record_groups[HELP_INBOX].permission_model == PermissionModel.RECORD_GROUP_LEVEL

    async def test_full_access_holders_read_every_folder_without_folder_entries(self, connector, api, db, exchange) -> None:  # noqa: F811
        grant_exchange_role(api)
        serve_tenant(api)
        serve_help_folders(api, exchange)
        exchange.permissions[HELP] = [mailbox_permission(BO)]

        await connector.run_sync()

        assert mailbox_grants(db) == [(BO, PermissionType.READ)]
        assert readers(db) == {HELP_INBOX: [BO], HELP_SUB: [BO], HELP_PROJECTS: [BO]}
        assert all(db.record_groups[f].permission_model == PermissionModel.RECORD_GROUP_LEVEL for f in readers(db))

    async def test_a_failed_folder_permission_read_keeps_every_folders_stored_access(self, connector, api, db, exchange) -> None:  # noqa: F811
        grant_exchange_role(api)
        serve_tenant(api)
        serve_help_folders(api, exchange)
        exchange.permissions[HELP] = [mailbox_permission(BO)]
        exchange.folder_permissions[(HELP, HELP_INBOX)] = [*NO_ONE, folder_permission("Ana", "Reviewer")]
        await connector.run_sync()
        assert readers(db)[HELP_INBOX] == [ANA, BO]

        exchange.folder_permissions[(HELP, HELP_INBOX)] = NO_ONE
        exchange.folder_permissions[(HELP, HELP_PROJECTS)] = graph_error(503, "ServiceUnavailable")
        await connector.run_sync()

        # Ana keeps the Inbox: the read that would withdraw it failed.
        assert readers(db) == {HELP_INBOX: [ANA, BO], HELP_SUB: [BO], HELP_PROJECTS: [BO]}
        assert db.record_groups[HELP_INBOX].name == f"Inbox ({HELP_ADDRESS})"
        assert all(db.record_groups[f].permission_model is None for f in readers(db))
        assert "h1" in db.records
        assert connector.full_sync_coverage().complete is False

    async def test_a_folder_not_matched_to_exchange_keeps_its_stored_access(self, connector, api, db, exchange) -> None:  # noqa: F811
        grant_exchange_role(api)
        serve_tenant(api)
        serve_help_folders(api, exchange)
        exchange.permissions[HELP] = [mailbox_permission(BO)]
        exchange.folder_permissions[(HELP, HELP_INBOX)] = [*NO_ONE, folder_permission("Ana", "Reviewer")]
        await connector.run_sync()
        # Each grant names its Entra id too: a re-used address takes only a grant naming its current holder.
        assert sorted((p.email, p.external_id) for p in db.record_group_permissions[HELP_INBOX]) == [(ANA, "u-ana"), (BO, "u-bo")]

        exchange.folder_permissions[(HELP, HELP_INBOX)] = NO_ONE

        def translate_all_but_the_inbox(request: httpx.Request) -> httpx.Response:
            body = json.loads(translate(request).content)
            body["value"] = [r for r in body["value"] if r["sourceId"] != HELP_INBOX]
            return json_response(body)

        api.on("POST", f"/v1.0/users/{HELP}/translateExchangeIds", translate_all_but_the_inbox)
        await connector.run_sync()

        # Ana keeps the Inbox: it could not be matched, so its permissions were not read.
        assert readers(db) == {HELP_INBOX: [ANA, BO], HELP_SUB: [BO], HELP_PROJECTS: [BO]}
        assert db.record_groups[HELP_INBOX].name == f"Inbox ({HELP_ADDRESS})"
        assert db.record_groups[HELP_INBOX].permission_model is None
        assert connector.full_sync_coverage().complete is False

    async def test_someone_without_a_mailbox_is_not_let_in(self, connector, api, db, exchange) -> None:  # noqa: F811
        grant_exchange_role(api)
        serve_tenant(api)
        serve_help_folders(api, exchange)
        exchange.user_mailboxes = [{"ExternalDirectoryObjectId": "u-ana"}]  # Bo and Cy can't open Outlook
        exchange.permissions[HELP] = [mailbox_permission(BO)]
        exchange.folder_permissions[(HELP, HELP_INBOX)] = [folder_permission("Default", "Reviewer")]

        await connector.run_sync()

        assert mailbox_grants(db) == []
        assert readers(db)[HELP_INBOX] == [ANA]

    async def test_a_deny_on_someone_with_no_mailbox_is_matched_by_address(self, connector, api, db, exchange) -> None:  # noqa: F811
        grant_exchange_role(api)
        serve_tenant(api)
        serve_help_folders(api, exchange)
        del exchange.recipients[CY]  # Exchange can't look up an account with no mailbox
        exchange.permissions[HELP] = [mailbox_permission(CY.upper(), deny=True)]
        exchange.folder_permissions[(HELP, HELP_INBOX)] = [folder_permission("Default", "Reviewer")]

        await connector.run_sync()

        assert readers(db)[HELP_INBOX] == [ANA, BO]

    async def test_a_deny_on_someone_no_one_can_place_skips_the_mailbox(self, connector, api, db, exchange) -> None:  # noqa: F811
        grant_exchange_role(api)
        serve_tenant(api)
        serve_help_folders(api, exchange)
        exchange.permissions[HELP] = [mailbox_permission("gone@elsewhere.com", deny=True)]
        exchange.folder_permissions[(HELP, HELP_INBOX)] = [folder_permission("Default", "Reviewer")]

        await connector.run_sync()

        assert "h1" not in db.records
        assert connector.full_sync_coverage().complete is False

    async def test_an_unreadable_mailbox_list_keeps_the_stored_access(self, connector, api, db, exchange) -> None:  # noqa: F811
        grant_exchange_role(api)
        serve_tenant(api)
        serve_help_folders(api, exchange)
        exchange.permissions[HELP] = [mailbox_permission(BO)]
        exchange.permissions["u-ana"] = [mailbox_permission(CY)]
        exchange.folders["u-ana"] = [exchange_folder(INBOX, folder_type="Inbox")]
        exchange.folder_permissions[("u-ana", INBOX)] = [*NO_ONE, folder_permission("Bo", "Reviewer")]
        await connector.run_sync()
        stored = (mailbox_grants(db), readers(db), mailbox_grants(db, "u-ana"), folder_grants(db, INBOX))

        exchange.user_mailboxes = graph_error(503, "ServiceUnavailable")
        exchange.permissions[HELP] = []
        exchange.permissions["u-ana"] = []
        exchange.folder_permissions[("u-ana", INBOX)] = NO_ONE
        await connector.run_sync()

        assert (mailbox_grants(db), readers(db), mailbox_grants(db, "u-ana"), folder_grants(db, INBOX)) == stored
        assert folder_grants(db, INBOX) == [(ANA, PermissionType.OWNER), (BO, PermissionType.READ), (CY, PermissionType.READ)]
        assert db.record_groups[INBOX].permission_model is None  # kept grants may be a folder's own readers
        assert connector.full_sync_coverage().complete is False

    async def test_a_folder_entry_naming_someone_else_by_alias_is_not_trusted(self, connector, api, db, exchange) -> None:  # noqa: F811
        grant_exchange_role(api)
        serve_tenant(api)
        serve_help_folders(api, exchange)
        # Get-Recipient also matches an alias: "Bob" is Bo's alias, but the entry is someone named "Bob".
        exchange.recipients["Bob"] = exchange.recipients["Bo"]
        exchange.folder_permissions[(HELP, HELP_INBOX)] = [
            folder_permission("Default", "Reviewer"), folder_permission("Anonymous", "None"), folder_permission("Bob", "Reviewer"),
        ]

        await connector.run_sync()

        # Unknown "Bob" might be any user Default would let in, so only resolved entries of their own count.
        assert readers(db)[HELP_INBOX] == []

    async def test_a_display_name_two_recipients_share_is_not_trusted(self, connector, api, db, exchange) -> None:  # noqa: F811
        grant_exchange_role(api)
        serve_tenant(api)
        serve_help_folders(api, exchange)
        # Exchange keeps names unique, not display names: another "Bo" exists, so the entry may be either.
        exchange.recipients["bo2"] = {"ExternalDirectoryObjectId": "u-bo2", "RecipientTypeDetails": "UserMailbox", "DisplayName": "Bo"}
        exchange.folder_permissions[(HELP, HELP_INBOX)] = [*NO_ONE, folder_permission("Bo", "Reviewer")]

        await connector.run_sync()

        assert readers(db)[HELP_INBOX] == []

    async def test_a_failed_shared_mailbox_listing_keeps_every_mailboxs_stored_access(self, connector, api, db, exchange) -> None:  # noqa: F811
        grant_exchange_role(api)
        serve_tenant(api)
        exchange.permissions["u-ana"] = [mailbox_permission(BO)]
        await connector.run_sync()
        assert mailbox_grants(db, "u-ana") == [(ANA, PermissionType.OWNER), (BO, PermissionType.READ)]

        exchange.mailboxes = graph_error(503, "ServiceUnavailable")
        await connector.run_sync()

        assert mailbox_grants(db, "u-ana") == [(ANA, PermissionType.OWNER), (BO, PermissionType.READ)]
        assert connector.full_sync_coverage().complete is False

    async def test_a_deny_that_names_no_entra_account_skips_the_mailbox(self, connector, api, db, exchange) -> None:  # noqa: F811
        grant_exchange_role(api)
        serve_tenant(api)
        exchange.permissions[HELP] = [mailbox_permission(BO), mailbox_permission("Legacy Group", deny=True)]
        exchange.recipients["Legacy Group"] = {"RecipientTypeDetails": "MailUniversalDistributionGroup"}

        await connector.run_sync()

        # Who the Deny shuts out can't be told, so Bo is not granted on its own.
        assert "h1" not in db.records
        assert f"mailbox:{HELP}" not in db.record_group_permissions
        assert connector.full_sync_coverage().complete is False


class TestUserMailboxDelegation:
    """A user's mailbox: its owner, its Full Access holders, and the people its folder permissions let in."""

    async def test_full_access_and_folder_delegates_read_a_users_mailbox(self, connector, api, db, exchange) -> None:  # noqa: F811
        grant_exchange_role(api)
        serve_tenant(api)
        exchange.permissions["u-ana"] = [mailbox_permission(BO)]
        exchange.folders["u-ana"] = [exchange_folder(INBOX, folder_type="Inbox")]
        exchange.folder_permissions[("u-ana", INBOX)] = [*NO_ONE, folder_permission("Cy", "Reviewer")]

        await connector.run_sync()

        assert mailbox_grants(db, "u-ana") == [(ANA, PermissionType.OWNER), (BO, PermissionType.READ)]
        assert folder_grants(db, INBOX) == [
            (ANA, PermissionType.OWNER), (BO, PermissionType.READ), (CY, PermissionType.READ),
        ]
        assert db.record_groups[INBOX].permission_model is None
        assert connector.full_sync_coverage().complete is True

    async def test_someone_without_a_mailbox_has_nothing_read(self, connector, api, db, exchange) -> None:  # noqa: F811
        grant_exchange_role(api)
        serve_tenant(api)
        exchange.user_mailboxes = [{"ExternalDirectoryObjectId": u} for u in ("u-bo", "u-cy")]
        exchange.permissions["u-ana"] = [mailbox_permission(BO)]

        await connector.run_sync()

        assert folder_grants(db, INBOX) == [(ANA, PermissionType.OWNER)]
        assert not any(p.get("Identity", "").startswith("u-ana") for _, p, _ in exchange.calls)
        assert connector.full_sync_coverage().complete is True

    async def test_a_folder_not_listed_stops_inheriting_from_a_parent_with_readers_of_its_own(
        self, connector, api, db, exchange,  # noqa: F811
    ) -> None:
        grant_exchange_role(api)
        serve_tenant(api)
        exchange.folders["u-ana"] = [exchange_folder(INBOX, folder_type="Inbox")]
        exchange.folder_permissions[("u-ana", INBOX)] = [*NO_ONE, folder_permission("Cy", "Reviewer")]
        # Synced by an earlier version, and not listed this run: it still inherits from the Inbox.
        old = RecordGroup(
            org_id=db.org_id, external_group_id="old-sub", parent_external_group_id=INBOX, connector_id=connector.connector_id,
            name="Old", group_type=RecordGroupType.MAILBOX, connector_name=Connectors.OUTLOOK,
            inherit_permissions=True, permission_model=PermissionModel.RECORD_GROUP_LEVEL,
        )
        db.record_groups["old-sub"] = old

        await connector.run_sync()

        # Only its inherit edges go: written as a group, a full sync would count it as seen and keep it.
        assert (old.id, "recordGroups", "inheritPermissions", "recordGroups", connector.connector_id) in db.deleted_edges
        assert not [g for g, _ in db.record_group_writes if g.external_group_id == "old-sub"]

    async def test_a_failed_full_access_read_keeps_the_stored_access_and_reads_no_folder(self, connector, api, db, exchange) -> None:  # noqa: F811
        grant_exchange_role(api)
        serve_tenant(api)
        exchange.permissions["u-ana"] = [mailbox_permission(BO)]
        exchange.folders["u-ana"] = [exchange_folder(INBOX, folder_type="Inbox")]
        exchange.folder_permissions[("u-ana", INBOX)] = [*NO_ONE, folder_permission("Cy", "Reviewer")]
        await connector.run_sync()
        stored = (mailbox_grants(db, "u-ana"), folder_grants(db, INBOX))
        exchange.calls.clear()

        exchange.permissions["u-ana"] = graph_error(503, "ServiceUnavailable")
        await connector.run_sync()

        assert (mailbox_grants(db, "u-ana"), folder_grants(db, INBOX)) == stored
        assert (BO, PermissionType.READ) in stored[0] and (CY, PermissionType.READ) in stored[1]
        assert not any(p.get("Identity", "").startswith("u-ana:") for name, p, _ in exchange.calls if name.startswith("Get-MailboxFolder"))
        assert connector.full_sync_coverage().complete is False

    async def test_without_the_exchange_permission_only_the_owner_is_granted(self, connector, api, db, exchange) -> None:  # noqa: F811
        serve_tenant(api)

        await connector.run_sync()

        assert folder_grants(db, INBOX) == [(ANA, PermissionType.OWNER)]
        assert exchange.calls == []
        assert connector.full_sync_coverage().complete is True


class TestSharedMailboxesFilter:
    @pytest.mark.parametrize(("operator", "synced"), [("in", True), ("not_in", False)])
    async def test_it_picks_mailboxes_by_address(self, connector, api, db, exchange, operator, synced) -> None:  # noqa: F811
        grant_exchange_role(api)
        serve_tenant(api)
        set_sync_filters(connector, shared_mailboxes={"operator": operator, "value": [HELP_ADDRESS.upper()], "type": "multiselect"})

        await connector.run_sync()

        assert ("h1" in db.records) is synced
        assert any(name == "Get-MailboxPermission" and p["Identity"] == HELP for name, p, _ in exchange.calls) is synced
        assert connector.full_sync_coverage().complete is True

    async def test_its_options_list_the_shared_mailboxes_with_search_and_paging(self, connector, api, exchange) -> None:  # noqa: F811
        grant_exchange_role(api)
        exchange.mailboxes = [
            {"ExternalDirectoryObjectId": "s1", "PrimarySmtpAddress": "sales@contoso.com", "DisplayName": "Sales"},
            {"ExternalDirectoryObjectId": "s2", "PrimarySmtpAddress": "info@contoso.com", "DisplayName": "Info"},
            {"ExternalDirectoryObjectId": HELP, "PrimarySmtpAddress": HELP_ADDRESS, "DisplayName": "Helpdesk"},
        ]

        first = await connector.get_filter_options("shared_mailboxes", page=1, limit=2)
        second = await connector.get_filter_options("shared_mailboxes", page=2, limit=2)
        found = await connector.get_filter_options("shared_mailboxes", search="SAL")

        assert [o.id for o in first.options] == [HELP_ADDRESS, "info@contoso.com"] and first.has_more
        assert [o.id for o in second.options] == ["sales@contoso.com"] and not second.has_more
        assert [(o.id, o.label) for o in found.options] == [("sales@contoso.com", "Sales (sales@contoso.com)")]

    async def test_its_options_say_the_permission_is_missing(self, connector, api, exchange) -> None:  # noqa: F811
        grant_exchange_role(api, roles=())

        response = await connector.get_filter_options("shared_mailboxes")

        assert response.success is False and "Exchange.ManageAsApp" in response.message
        assert exchange.calls == []


class TestSharedMailboxThreads:
    async def test_a_reply_finds_its_parent_synced_in_an_earlier_run(self, connector, api, db, exchange, checkpoints) -> None:  # noqa: F811
        grant_exchange_role(api)
        serve_tenant(api)
        root = base64.b64encode(bytes(22)).decode()
        reply = base64.b64encode(bytes(22) + b"" * 5).decode()
        api.on("GET", delta_path(HELP, HELP_INBOX), page(
            [{**message("h1", "Printer broken"), "conversationId": "conv-1", "conversationIndex": root}],
            delta_link=delta_url("H1", HELP, HELP_INBOX),
        ))
        await connector.run_sync()
        created: list[dict[str, Any]] = []

        async def batch_create_edges(edges: list[dict[str, Any]], collection: str) -> None:
            created.extend(edges)

        checkpoints.batch_create_edges = batch_create_edges
        api.on("GET", delta_path(HELP, HELP_INBOX), page(
            [{**message("h2", "Re: Printer broken"), "conversationId": "conv-1", "conversationIndex": reply}],
            delta_link=delta_url("H2", HELP, HELP_INBOX),
        ))
        second_page = f"https://graph.microsoft.com/v1.0/users/{HELP}/messages?$skiptoken=2"
        api.on("GET", f"/v1.0/users/{HELP}/messages", lambda request: json_response(
            page([{"id": "h1", "conversationIndex": root}]) if "skiptoken" in str(request.url)
            else page([{"id": "h2", "conversationIndex": reply}], next_link=second_page)
        ))

        await connector.run_sync()

        assert [(e["from_id"], e["to_id"]) for e in created] == [(db.records["h1"].id, db.records["h2"].id)]
        first, _ = api.calls("GET", f"/v1.0/users/{HELP}/messages")  # the parent is on the second page
        assert "conversationId eq 'conv-1'" in unquote(str(first.url)).replace("+", " ")


class TestExchangeClient:
    async def test_pages_are_followed_with_the_same_routing_headers(self, api, exchange) -> None:  # noqa: F811
        grant_exchange_role(api)
        second = f"https://outlook.office365.com{INVOKE}?$skiptoken=2"
        pages = [
            json_response({"value": [{"ExternalDirectoryObjectId": "a", "PrimarySmtpAddress": "a@contoso.com"}], "@odata.nextLink": second}),
            json_response({"value": [{"ExternalDirectoryObjectId": "b", "PrimarySmtpAddress": "b@contoso.com"}]}),
        ]
        exchange.mailboxes = pages  # the stub serves list items one per call
        client = exchange_admin.ExchangeAdminClient(_Credential(), "tenant-1")

        mailboxes = await client.shared_mailboxes()
        await client.close()

        assert [m.object_id for m in mailboxes] == ["a", "b"]
        (_, _, h1), (_, _, h2) = exchange.calls
        assert h1["x-anchormailbox"] == h2["x-anchormailbox"] and h1["connection-id"] == h2["connection-id"]
        assert h1["x-anchormailbox"].endswith("@tenant-1")

    async def test_an_ambiguous_identity_fails_the_read(self, api, exchange) -> None:  # noqa: F811
        api.on("POST", INVOKE, lambda request: (
            json_response({"value": [{"ExternalDirectoryObjectId": "x"}, {"ExternalDirectoryObjectId": "y"}]})
            if json.loads(request.content)["CmdletInput"]["CmdletName"] == "Get-Recipient" else exchange(request)
        ))
        client = exchange_admin.ExchangeAdminClient(_Credential(), "tenant-1")

        with pytest.raises(exchange_admin.ExchangeAdminError):
            await client.full_access(HELP)
        await client.close()

    async def test_an_error_names_the_vendor_reason_without_the_message_text(self, api, exchange) -> None:  # noqa: F811
        exchange.mailboxes = json_response({"error": {"code": "NotFound", "details": [{"message":
            "Ex6F9304|Microsoft.Exchange.Configuration.Tasks.ManagementObjectNotFoundException|object 'x@contoso.com' not found"}]}}, 404)
        client = exchange_admin.ExchangeAdminClient(_Credential(), "tenant-1")

        with pytest.raises(exchange_admin.ExchangeAdminError) as error:
            await client.shared_mailboxes()
        await client.close()

        assert str(error.value) == "Get-Mailbox: HTTP 404 NotFound ManagementObjectNotFoundException"
        assert error.value.status == 404


class _Credential:
    async def get_token(self, *scopes: str) -> Any:  # noqa: ANN401
        return type("Token", (), {"token": fake_jwt(["Exchange.ManageAsApp"])})()


def test_full_access_entries_keep_only_explicit_full_access() -> None:
    allowed, denied = exchange_admin.full_access_entries([
        mailbox_permission("NT AUTHORITY\\SELF"),
        mailbox_permission("admins", inherited=True),
        mailbox_permission("S-1-5-21-9"),
        mailbox_permission("a@contoso.com", "FullAccess, ReadPermission"),
        mailbox_permission("b@contoso.com", "ChangeOwner"),
        mailbox_permission("c@contoso.com", deny=True),
        {"User": "d@contoso.com", "AccessRights": "FullAccess", "IsInherited": False, "Deny": False},
    ])

    assert allowed == ["a@contoso.com", "d@contoso.com"]
    assert denied == ["c@contoso.com"]


def test_token_roles_reads_the_roles_claim_and_tolerates_a_non_jwt() -> None:
    assert exchange_admin.token_roles(fake_jwt(["Exchange.ManageAsApp"])) == {"Exchange.ManageAsApp"}
    assert exchange_admin.token_roles("fake-graph-token") == set()
