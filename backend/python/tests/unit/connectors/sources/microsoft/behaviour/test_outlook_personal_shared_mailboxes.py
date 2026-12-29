"""Outlook (personal): shared mailboxes the signed-in user can read (Full Access or folder permissions), read with their own token."""

from __future__ import annotations

import logging
from typing import Any

import httpx
import pytest
import test_outlook_sync_behaviour as behaviour
from ms_graph_fakes import bearer, graph_error, json_response, page
from test_outlook_sync_behaviour import (
    ANA,
    ME_INBOX,
    by_id_kind,
    delegated_token,
    delta_path,
    delta_url,
    file_attachment,
    folder,
    fresh_notification_backoff,  # noqa: F401 - autouse: each test starts with no notice held back as a repeat
    me_delta_path,
    me_delta_url,
    message,
    regular_link,
    run_full_sync,
    serve_me_delta,
)

from app.connectors.core.sync.run_context import (
    SyncRunStats,
    bind_run_stats,
    reset_run_stats,
    unread_parts,
)
from app.connectors.sources.microsoft.common.outlook_folders import notify_sync_outcome
from tests.support.log_capture import assert_not_logged

HELP = "helpdesk@contoso.com"
HELP_INBOX = "help-inbox"
HELP_FOLDERS = f"/v1.0/users/{HELP}/mailFolders"


def pick_shared_mailboxes(connector: object, *addresses: str, **other_filters: dict) -> None:
    connector.config_service.config["filters"] = {"sync": {"values": {
        "shared_mailboxes": {"operator": "in", "value": list(addresses), "type": "list"}, **other_filters,
    }}}


class TestOutlookPersonalSharedMailboxes:
    # Imported through the module: a class imported by name would run its tests here too.
    personal_api = behaviour.TestOutlookPersonal.personal_api
    personal = behaviour.TestOutlookPersonal.personal

    def serve_help(self, api: object, *messages: dict) -> None:
        api.on("GET", HELP_FOLDERS, page([folder(HELP_INBOX, "Inbox")]))
        api.on("GET", delta_path(HELP, HELP_INBOX), page(list(messages), delta_link=delta_url("H1", HELP, HELP_INBOX)))

    async def test_a_picked_shared_mailbox_is_synced_with_the_users_own_token(self, personal, personal_api) -> None:
        serve_me_delta(personal_api, {None: page([message("m1", "Plan")], delta_link=me_delta_url("D1"))})
        self.serve_help(personal_api, message("h1", "Printer down"))
        # Case and the user's own address are ignored.
        pick_shared_mailboxes(personal, "HelpDesk@Contoso.com", ANA)

        await personal.run_sync()

        assert {"m1", "h1"} <= set(self.db.records)
        assert self.db.record_groups[HELP_INBOX].parent_external_group_id == f"mailbox:shared:{HELP}"
        help_calls = [r for r in personal_api.graph_calls() if f"/users/{HELP}/" in personal_api.path_of(r)]
        assert help_calls and all(bearer(r) == f"Bearer {delegated_token(1)}" for r in help_calls)
        assert not [r for r in personal_api.requests if ANA in personal_api.path_of(r)]
        assert personal.full_sync_coverage().complete is True

    async def test_its_log_lines_do_not_hold_its_address(self, personal, personal_api, caplog, monkeypatch) -> None:
        serve_me_delta(personal_api, {
            None: page([], delta_link=me_delta_url("D1")), "D1": page([], delta_link=me_delta_url("D1")),
        })
        self.serve_help(personal_api, message("h1", "Printer down"))
        pick_shared_mailboxes(personal, HELP)

        def fail_for_it(name: str) -> None:
            real = getattr(personal, name)

            async def call(org_id: str, user: Any, *args: object, **kwargs: object) -> Any:  # noqa: ANN401
                if user.source_user_id.startswith("shared:"):
                    raise RuntimeError(f"no answer for {HELP}")
                return await real(org_id, user, *args, **kwargs)

            monkeypatch.setattr(personal, name, call)

        with caplog.at_level(logging.DEBUG, logger=personal.logger.name):
            await personal.run_sync()
            fail_for_it("_create_all_thread_edges_for_user")
            await personal.run_sync()
            fail_for_it("_process_single_folder_messages")
            await personal.run_sync()

        records = [r for r in caplog.records if r.name == personal.logger.name]
        assert any("(shared mailbox)" in r.getMessage() for r in records)
        assert_not_logged(records, HELP)

    async def test_an_exclusion_saved_through_the_api_syncs_no_shared_mailbox(self, personal, personal_api) -> None:
        serve_me_delta(personal_api, {None: page([message("m1", "Plan")], delta_link=me_delta_url("D1"))})
        self.serve_help(personal_api, message("h1", "Printer down"))
        personal.config_service.config["filters"] = {"sync": {"values": {
            "shared_mailboxes": {"operator": "not_in", "value": [HELP], "type": "list"},
        }}}

        await personal.run_sync()

        assert "m1" in self.db.records and "h1" not in self.db.records
        assert not [r for r in personal_api.requests if f"/users/{HELP}/" in personal_api.path_of(r)]

    async def test_an_entry_that_is_not_an_address_is_never_sent_to_graph(self, personal, personal_api) -> None:
        serve_me_delta(personal_api, {None: page([], delta_link=me_delta_url("D1"))})
        self.serve_help(personal_api, message("h1", "Printer down"))
        pick_shared_mailboxes(personal, HELP, "not-an-email", "x@@y")

        await personal.run_sync()

        assert "h1" in self.db.records
        assert not [r for r in personal_api.requests if "not-an-email" in personal_api.path_of(r) or "x@@y" in personal_api.path_of(r)]

    async def test_the_mail_folders_filter_does_not_apply_to_a_shared_mailbox(self, personal, personal_api) -> None:
        serve_me_delta(personal_api, {None: page([message("m1", "Plan")], delta_link=me_delta_url("D1"))})
        self.serve_help(personal_api, message("h1", "Printer down"))
        pick_shared_mailboxes(personal, HELP, folders={"operator": "in", "value": [ME_INBOX], "type": "multiselect"})

        await personal.run_sync()

        assert {"m1", "h1"} <= set(self.db.records)

    async def test_its_mail_and_attachments_open_from_the_shared_mailbox(self, personal, personal_api) -> None:
        serve_me_delta(personal_api, {None: page([], delta_link=me_delta_url("D1"))})
        self.serve_help(personal_api, message("h1", "Printer down", attachments=True))
        personal_api.on("GET", f"/v1.0/users/{HELP}/messages/h1/attachments", page([file_attachment("a1")]))
        pick_shared_mailboxes(personal, HELP)
        await personal.run_sync()

        personal_api.on("GET", f"/v1.0/users/{HELP}/messages/h1", message("h1", "Printer down") | {
            "body": {"contentType": "html", "content": "<p>It jams</p>"},
        })
        personal_api.on("GET", f"/v1.0/users/{HELP}/messages/h1/attachments/a1/$value", httpx.Response(200, content=b"%PDF"))

        mail = await personal.stream_record(self.db.records["h1"])
        attachment = await personal.stream_record(self.db.records["a1"])

        assert b"It jams" in b"".join([chunk async for chunk in mail.body_iterator])
        assert b"".join([chunk async for chunk in attachment.body_iterator]) == b"%PDF"
        assert not [r for r in personal_api.requests if "/me/" in personal_api.path_of(r)]

    async def test_its_mail_links_with_the_id_that_names_the_mailbox(self, personal, personal_api) -> None:
        serve_me_delta(personal_api, {None: page([message("m1", "Plan")], delta_link=me_delta_url("D1"))})
        personal_api.on("GET", HELP_FOLDERS, page([folder(HELP_INBOX, "Inbox")]))
        first = by_id_kind(message("h1", "Printer down", change_key="k1", attachments=True), message("h2", "VPN", change_key="k2"),
                           next_link=delta_url("p2", HELP, HELP_INBOX))
        second = by_id_kind(message("h3", "Badge", change_key="k3"), delta_link=delta_url("H1", HELP, HELP_INBOX))
        personal_api.on("GET", delta_path(HELP, HELP_INBOX),
                        lambda request: (second if "p2" in str(request.url) else first)(request))
        personal_api.on("GET", f"/v1.0/users/{HELP}/messages/h1/attachments", page([file_attachment("a1")]))
        pick_shared_mailboxes(personal, HELP)

        await personal.run_sync()

        assert {i: self.db.records[i].weburl for i in ("h1", "a1", "h2", "h3")} == {
            "h1": regular_link("h1"), "a1": regular_link("h1"), "h2": regular_link("h2"), "h3": regular_link("h3"),
        }
        # The user's own mail opens with its permanent id, so its folders are read once.
        assert self.db.records["m1"].weburl == message("m1", "Plan")["webLink"]
        assert len(personal_api.calls("GET", me_delta_path())) == 1

    async def test_its_mail_is_synced_when_those_links_cannot_be_read(self, personal, personal_api) -> None:
        serve_me_delta(personal_api, dict.fromkeys((None, "D1"), page([], delta_link=me_delta_url("D1"))))
        personal_api.on("GET", HELP_FOLDERS, page([folder(HELP_INBOX, "Inbox")]))
        mails = page([message("h1", "Printer down", attachments=True)], delta_link=delta_url("H1", HELP, HELP_INBOX))
        personal_api.on("GET", f"/v1.0/users/{HELP}/messages/h1/attachments", page([file_attachment("a1")]))
        personal_api.on("GET", delta_path(HELP, HELP_INBOX), lambda request: (
            json_response(mails) if "ImmutableId" in request.headers["Prefer"] else graph_error(403, "ErrorAccessDenied")
        ))
        pick_shared_mailboxes(personal, HELP)

        await personal.run_sync()

        assert self.db.records["h1"].weburl == ""
        assert personal.full_sync_coverage().complete is True

        # Reading the mail in Outlook sends it again, unchanged but for its change key.
        personal_api.on("GET", delta_path(HELP, HELP_INBOX), by_id_kind(
            message("h1", "Printer down", change_key="k2", attachments=True), delta_link=delta_url("H2", HELP, HELP_INBOX),
        ))
        await personal.run_sync()

        assert [self.db.records[i].weburl for i in ("h1", "a1")] == [regular_link("h1")] * 2

    async def test_a_reindex_keeps_its_link(self, personal, personal_api) -> None:
        serve_me_delta(personal_api, {None: page([], delta_link=me_delta_url("D1"))})
        personal_api.on("GET", HELP_FOLDERS, page([folder(HELP_INBOX, "Inbox")]))
        personal_api.on("GET", delta_path(HELP, HELP_INBOX), by_id_kind(
            message("h1", "Printer down", attachments=True), delta_link=delta_url("H1", HELP, HELP_INBOX),
        ))
        attachments = f"/v1.0/users/{HELP}/messages/h1/attachments"
        personal_api.on("GET", attachments, page([file_attachment("a1")]))
        pick_shared_mailboxes(personal, HELP)
        await personal.run_sync()
        # A single mail is read by its permanent id, and Graph answers with the link that has it.
        personal_api.on("GET", f"/v1.0/users/{HELP}/messages/h1", message("h1", "Printer fixed", attachments=True))
        personal_api.on("GET", attachments, page([file_attachment("a1") | {"lastModifiedDateTime": "2026-02-02T00:00:00Z"}]))

        await personal.reindex_records([self.db.records["h1"], self.db.records["a1"]])

        assert self.db.records["h1"].record_name == "Printer fixed" and self.db.reindexed == []
        assert [self.db.records[i].weburl for i in ("h1", "a1")] == [regular_link("h1")] * 2

    async def sync_help_then_answer(self, personal, personal_api, error: httpx.Response) -> None:
        serve_me_delta(personal_api, {
            None: page([message("m1", "Plan")], delta_link=me_delta_url("D1")),
            "D1": page([], delta_link=me_delta_url("D1")),
        })
        self.serve_help(personal_api, message("h1", "Printer down"))
        pick_shared_mailboxes(personal, HELP)
        await personal.run_sync()
        assert "h1" in self.db.records
        personal_api.on("GET", HELP_FOLDERS, error)

    @pytest.mark.parametrize("error", [
        graph_error(403, "ErrorAccessDenied", "Access is denied."),
        graph_error(404, "ErrorInvalidUser", "The requested user is invalid."),
    ])
    async def test_a_full_sync_removes_its_mail_once_the_user_has_no_access(self, personal, personal_api, error) -> None:
        await self.sync_help_then_answer(personal, personal_api, error)

        seen = await run_full_sync(personal, self.db)

        # The sweep ran (the sync counts as complete) and unlinks what it did not see.
        assert ME_INBOX in seen["recordGroups"]
        assert HELP_INBOX not in seen["recordGroups"]
        assert "h1" not in seen["records"]

    async def test_a_normal_sync_links_its_mail_again_once_the_user_has_access_again(
        self, personal, personal_api, checkpoints,
    ) -> None:
        await self.sync_help_then_answer(personal, personal_api, graph_error(404, "ErrorInvalidUser"))
        checkpoints.sync_points.clear()  # what a full sync does first
        assert "h1" not in (await run_full_sync(personal, self.db))["records"]
        self.db.records["h1"].inherit_permissions = False  # what its sweep does to the mail it did not see
        self.serve_help(personal_api, message("h1", "Printer down"))

        await personal.run_sync()

        assert self.db.records["h1"].inherit_permissions is True

    @pytest.mark.parametrize("error", [
        graph_error(403, "ErrorAccessDenied", "Access is denied."),
        graph_error(404, "ErrorInvalidUser", "The requested user is invalid."),
    ], ids=["no-access", "unknown-address"])
    async def test_a_refused_mailbox_is_named_to_the_user_and_is_not_an_error_line(
        self, personal, personal_api, caplog, error,
    ) -> None:
        serve_me_delta(personal_api, {None: page([message("m1", "Plan")], delta_link=me_delta_url("D1"))})
        personal_api.on("GET", HELP_FOLDERS, error)
        pick_shared_mailboxes(personal, HELP)

        with caplog.at_level(logging.DEBUG, logger=personal.logger.name):
            await personal.run_sync()

        assert "m1" in self.db.records
        (note,) = await behaviour.notes(personal)
        assert note["message"].startswith("Microsoft refused access to these shared mailboxes, or does not know them")
        assert HELP in note["message"] and "Check each address" in note["message"]
        assert "Authorize tab" in note["message"]
        refusals = [r for r in caplog.records if "Failed to get folders page 1" in r.getMessage()]
        assert [r.levelno for r in refusals if r.levelno > logging.DEBUG] == [logging.WARNING]
        assert behaviour.end_lines(caplog) == ["Outlook Personal sync completed, except for shared mailboxes Microsoft refused: 1"]

    async def test_every_refused_mailbox_is_named_however_many_there_are(self, personal) -> None:
        refused = [f"box{n:02d}@contoso.com" for n in range(12)]

        await notify_sync_outcome(personal, None, {}, list(reversed(refused)))

        (note,) = await behaviour.notes(personal)
        assert f"synced: {', '.join(refused)}. Check each address" in note["message"]

    async def test_its_mail_is_kept_when_graph_fails_for_another_reason(self, personal, personal_api) -> None:
        await self.sync_help_then_answer(personal, personal_api, graph_error(503, "ServiceUnavailable"))

        await personal.run_sync()

        assert personal.full_sync_coverage().complete is False

    # Folder permissions only (Reviewer on the Inbox, say): Graph refuses the folder list but opens the folder.
    def serve_inbox_only(self, api: object, *messages: dict) -> None:
        api.on("GET", HELP_FOLDERS, graph_error(404, "ErrorItemNotFound", "Default folder Root not found."))
        api.on("GET", f"{HELP_FOLDERS}/inbox", folder(HELP_INBOX, "Inbox"))
        api.on("GET", delta_path(HELP, HELP_INBOX), page(list(messages), delta_link=delta_url("H1", HELP, HELP_INBOX)))

    async def test_a_mailbox_shared_by_folder_permissions_syncs_the_folders_that_open(self, personal, personal_api) -> None:
        serve_me_delta(personal_api, {None: page([], delta_link=me_delta_url("D1"))})
        self.serve_inbox_only(personal_api, message("h1", "Printer down"))
        pick_shared_mailboxes(personal, HELP)

        await personal.run_sync()

        assert "h1" in self.db.records
        assert self.db.record_groups[HELP_INBOX].parent_external_group_id == f"mailbox:shared:{HELP}"
        assert personal.full_sync_coverage().complete is True
        # Deleted Items is never read, as for a mailbox with Full Access.
        assert not [r for r in personal_api.requests if personal_api.path_of(r) == f"{HELP_FOLDERS}/deleteditems/messages/delta()"]

    async def test_a_failed_standard_folder_read_keeps_the_mailboxs_mail(self, personal, personal_api) -> None:
        serve_me_delta(personal_api, {
            None: page([], delta_link=me_delta_url("D1")), "D1": page([], delta_link=me_delta_url("D1")),
        })
        self.serve_inbox_only(personal_api, message("h1", "Printer down"))
        pick_shared_mailboxes(personal, HELP)
        await personal.run_sync()
        personal_api.on("GET", f"{HELP_FOLDERS}/sentitems", graph_error(503, "ServiceUnavailable"))

        await personal.run_sync()

        assert personal.full_sync_coverage().complete is False

    async def test_a_folder_the_user_may_not_read_is_skipped_alone(self, personal, personal_api, caplog) -> None:
        serve_me_delta(personal_api, {None: page([], delta_link=me_delta_url("D1"))})
        personal_api.on("GET", HELP_FOLDERS, page([folder(HELP_INBOX, "Inbox"), folder("help-private", "Private")]))
        personal_api.on("GET", delta_path(HELP, HELP_INBOX), page([message("h1", "Printer down")], delta_link=delta_url("H1", HELP, HELP_INBOX)))
        personal_api.on("GET", delta_path(HELP, "help-private"), graph_error(403, "ErrorAccessDenied", "Access is denied."))
        pick_shared_mailboxes(personal, HELP)

        await personal.run_sync()

        assert "h1" in self.db.records
        # Not a failure: the run stays complete, so a full sync removes what the folder held.
        assert personal.full_sync_coverage().complete is True
        assert personal._skipped["shared mailboxes"] == 0
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR and "Delta query failed" in r.getMessage()]

    async def test_a_full_sync_removes_a_folder_s_mail_once_it_is_no_longer_shared(self, personal, personal_api) -> None:
        serve_me_delta(personal_api, {
            None: page([], delta_link=me_delta_url("D1")), "D1": page([], delta_link=me_delta_url("D1")),
        })
        self.serve_inbox_only(personal_api, message("h1", "Printer down"))
        personal_api.on("GET", f"{HELP_FOLDERS}/sentitems", folder("help-sent", "Sent Items"))
        personal_api.on("GET", delta_path(HELP, "help-sent"), page([message("s1", "Re: Printer")], delta_link=delta_url("S1", HELP, "help-sent")))
        pick_shared_mailboxes(personal, HELP)
        await personal.run_sync()
        assert {"h1", "s1"} <= set(self.db.records)
        personal_api.on("GET", f"{HELP_FOLDERS}/inbox", graph_error(404, "ErrorItemNotFound", "Default folder Inbox not found."))

        seen = await run_full_sync(personal, self.db)

        assert "help-sent" in seen["recordGroups"] and HELP_INBOX not in seen["recordGroups"]
        assert "h1" not in seen["records"]

    async def test_nested_folders_of_a_shared_mailbox_are_synced_under_their_parent(self, personal, personal_api) -> None:
        serve_me_delta(personal_api, {None: page([], delta_link=me_delta_url("D1"))})
        self.serve_inbox_only(personal_api)
        personal_api.on("GET", f"{HELP_FOLDERS}/inbox", folder(HELP_INBOX, "Inbox") | {"childFolderCount": 1})
        personal_api.on("GET", f"{HELP_FOLDERS}/{HELP_INBOX}/childFolders",
                        page([folder("help-vip", "VIP") | {"parentFolderId": HELP_INBOX, "childFolderCount": 1}]))
        personal_api.on("GET", f"{HELP_FOLDERS}/help-vip/childFolders",
                        page([folder("help-vip-2026", "2026") | {"parentFolderId": "help-vip"}]))
        personal_api.on("GET", delta_path(HELP, "help-vip"), page([message("v1", "Contract")], delta_link=delta_url("V1", HELP, "help-vip")))
        personal_api.on("GET", delta_path(HELP, "help-vip-2026"), page([message("v2", "Renewal")], delta_link=delta_url("V2", HELP, "help-vip-2026")))
        pick_shared_mailboxes(personal, HELP)

        await personal.run_sync()

        assert {"v1", "v2"} <= set(self.db.records)
        assert self.db.record_groups["help-vip"].parent_external_group_id == HELP_INBOX
        assert self.db.record_groups["help-vip-2026"].parent_external_group_id == "help-vip"

    def serve_inbox_with_vip(self, api: object) -> None:
        self.serve_inbox_only(api, message("h1", "Printer down"))
        api.on("GET", f"{HELP_FOLDERS}/inbox", folder(HELP_INBOX, "Inbox") | {"childFolderCount": 1})
        api.on("GET", f"{HELP_FOLDERS}/{HELP_INBOX}/childFolders",
               page([folder("help-vip", "VIP") | {"parentFolderId": HELP_INBOX}]))
        api.on("GET", delta_path(HELP, "help-vip"), page([message("v1", "Contract")], delta_link=delta_url("V1", HELP, "help-vip")))

    async def test_subfolders_the_user_may_not_list_are_skipped_without_removing_stored_ones(self, personal, personal_api) -> None:
        serve_me_delta(personal_api, {
            None: page([], delta_link=me_delta_url("D1")), "D1": page([], delta_link=me_delta_url("D1")),
        })
        self.serve_inbox_with_vip(personal_api)
        pick_shared_mailboxes(personal, HELP)
        await personal.run_sync()
        personal_api.on("GET", f"{HELP_FOLDERS}/{HELP_INBOX}/childFolders", graph_error(403, "ErrorAccessDenied"))

        bind_run_stats(SyncRunStats())
        await personal.run_sync()

        assert unread_parts() == 1
        assert {"h1", "v1"} <= set(self.db.records) and "help-vip" in self.db.record_groups
        assert personal._folder_listing_complete is False

    async def test_a_run_that_left_subfolders_unread_does_not_call_itself_completed(self, personal, personal_api, caplog) -> None:
        caplog.set_level(logging.INFO)
        serve_me_delta(personal_api, {None: page([], delta_link=me_delta_url("D1"))})
        self.serve_inbox_with_vip(personal_api)
        personal_api.on("GET", f"{HELP_FOLDERS}/{HELP_INBOX}/childFolders", graph_error(403, "ErrorAccessDenied"))
        personal_api.on("GET", "/v1.0/users/closed@contoso.com/mailFolders", graph_error(403, "ErrorAccessDenied"))
        personal_api.on("GET", "/v1.0/users/closed@contoso.com/mailFolders/inbox", graph_error(403, "ErrorAccessDenied"))
        pick_shared_mailboxes(personal, HELP, "closed@contoso.com")

        token = bind_run_stats(SyncRunStats())
        await personal.run_sync()
        reset_run_stats(token)

        assert behaviour.end_lines(caplog) == [
            "Outlook Personal sync finished in part: parts not read 1, shared mailboxes refused 1",
        ]

    async def test_a_full_sync_keeps_the_stored_subfolders_the_user_may_not_list(self, personal, personal_api) -> None:
        serve_me_delta(personal_api, {
            None: page([], delta_link=me_delta_url("D1")), "D1": page([], delta_link=me_delta_url("D1")),
        })
        self.serve_inbox_with_vip(personal_api)
        pick_shared_mailboxes(personal, HELP)
        await personal.run_sync()
        personal_api.on("GET", f"{HELP_FOLDERS}/{HELP_INBOX}/childFolders", graph_error(403, "ErrorAccessDenied"))
        personal.email_delta_sync_point.data_store_provider.sync_points.clear()  # what a full sync does first

        await run_full_sync(personal, self.db)

        # The subfolder may still be there, so the sweep keeps it and its mail as stored. Not the Inbox's own
        # mail: it was read, so mail gone from it is still removed.
        assert "help-vip" in self.db.kept_record_groups
        assert self.db.records["v1"].id in self.db.kept_records
        assert self.db.records["h1"].id not in self.db.kept_records

    async def test_a_refusal_after_the_first_delta_page_keeps_the_mail_and_marks_the_run_incomplete(
        self, personal, personal_api,
    ) -> None:
        serve_me_delta(personal_api, {None: page([], delta_link=me_delta_url("D1"))})
        personal_api.on("GET", HELP_FOLDERS, page([folder(HELP_INBOX, "Inbox")]))
        next_page = f"{delta_url('H1', HELP, HELP_INBOX)}&$skiptoken=2"

        def answer(request: httpx.Request) -> object:
            if "$skiptoken" in str(request.url):
                return graph_error(403, "ErrorAccessDenied")
            return httpx.Response(200, json=page([message("h1", "Printer down")], next_link=next_page))

        personal_api.on("GET", delta_path(HELP, HELP_INBOX), answer)
        pick_shared_mailboxes(personal, HELP)

        await personal.run_sync()

        assert personal.full_sync_coverage().complete is False

    async def test_an_earlier_failure_keeps_the_run_incomplete_when_a_shared_mailbox_is_refused(self, personal, personal_api) -> None:
        serve_me_delta(personal_api, {None: page([], delta_link=me_delta_url("D1"))})
        self.serve_help(personal_api, message("h1", "Printer down"))
        personal_api.on("GET", "/v1.0/users/sales@contoso.com/mailFolders", graph_error(503, "ServiceUnavailable"))
        # Picked in address order: sales fails for another reason first, then the helpdesk is refused.
        pick_shared_mailboxes(personal, "sales@contoso.com", "zz-gone@contoso.com", HELP)

        await personal.run_sync()

        assert "h1" in self.db.records
        assert personal.full_sync_coverage().complete is False
        # One notification: the failure that is retried is counted, the refused address is named.
        (note,) = await behaviour.notes(personal)
        assert note["message"].startswith("Skipped after errors: shared mailboxes 1. They are retried on the next sync. ")
        assert "synced: zz-gone@contoso.com." in note["message"]
        assert "sales@contoso.com" not in note["message"]

    async def test_a_shared_deleted_items_the_user_may_not_open_does_not_fail_the_mailbox(self, personal, personal_api) -> None:
        serve_me_delta(personal_api, {None: page([], delta_link=me_delta_url("D1"))})
        self.serve_help(personal_api, message("h1", "Printer down"))
        personal_api.on("GET", f"{HELP_FOLDERS}/deleteditems", graph_error(403, "ErrorAccessDenied"))
        pick_shared_mailboxes(personal, HELP)

        await personal.run_sync()

        assert "h1" in self.db.records
        assert personal.full_sync_coverage().complete is True
