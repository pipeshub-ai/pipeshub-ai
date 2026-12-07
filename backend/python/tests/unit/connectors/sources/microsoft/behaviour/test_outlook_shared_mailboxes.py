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
    OutlookRecordsDb,
    api,
    connector,
    db,
    delta_path,
    delta_url,
    folder,
    graph_user,
    member,
    message,
    set_sync_filters,
)

from app.config.constants.arangodb import Connectors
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
            BO: {"ExternalDirectoryObjectId": "u-bo", "RecipientTypeDetails": "UserMailbox"},
            CY: {"ExternalDirectoryObjectId": "u-cy", "RecipientTypeDetails": "UserMailbox"},
            "Help Readers": {"ExternalDirectoryObjectId": READERS, "RecipientTypeDetails": "MailUniversalSecurityGroup"},
        }
        self.calls: list[tuple[str, dict, dict]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        cmdlet = json.loads(request.content)["CmdletInput"]
        name, params = cmdlet["CmdletName"], cmdlet.get("Parameters") or {}
        self.calls.append((name, params, dict(request.headers)))
        if name == "Get-Mailbox":
            answer = self.mailboxes
        elif name == "Get-MailboxPermission":
            answer = self.permissions[params["Identity"]]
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
        assert [name for name, _, _ in exchange.calls] == ["Get-Mailbox"]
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


class TestSharedMailboxesFilter:
    @pytest.mark.parametrize(("operator", "synced"), [("in", True), ("not_in", False)])
    async def test_it_picks_mailboxes_by_address(self, connector, api, db, exchange, operator, synced) -> None:  # noqa: F811
        grant_exchange_role(api)
        serve_tenant(api)
        set_sync_filters(connector, shared_mailboxes={"operator": operator, "value": [HELP_ADDRESS.upper()], "type": "multiselect"})

        await connector.run_sync()

        assert ("h1" in db.records) is synced
        assert any(name == "Get-MailboxPermission" for name, _, _ in exchange.calls) is synced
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
            await client.full_access(exchange_admin.SharedMailbox(HELP, HELP_ADDRESS, "Helpdesk"))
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
