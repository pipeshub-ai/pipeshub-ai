"""Opening a Box file, and reindexing, against a fake Box API with the real SDK.

A user opening a file gets either the file or a plain-language reason with a
next step; these tests pin which reason each Box failure turns into.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from box_behaviour_fakes import (
    FakeBoxApi,
    FakeBoxRecordsDb,
    FakeCheckpointStore,
    ready_connector,
)
from fastapi import HTTPException

from app.connectors.sources.box.connector import BULK_CAP_RETRY_AFTER, OTHER_READERS
from app.connectors.sources.box.events import NO_DRIVE
from app.sources.client.box.box import BoxResponse

if TYPE_CHECKING:
    from app.connectors.sources.box.connector import BoxConnector

ALICE, ALICE_EMAIL = "u-alice", "alice@acme.test"


async def synced(api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore) -> BoxConnector:
    api.add_user(ALICE, ALICE_EMAIL, "Alice")
    db.active_emails.add(ALICE_EMAIL)
    api.add_file("file-1", "plan.pdf", ALICE)
    connector = await ready_connector(db, checkpoints)
    await connector.run_sync()
    return connector


async def open_error(connector: BoxConnector, db: FakeBoxRecordsDb) -> HTTPException:
    with pytest.raises(HTTPException) as err:
        await connector.get_signed_url(db.records["file-1"])
    return err.value


class TestOpeningAFile:
    async def test_the_download_link_is_fetched_as_the_files_owner(self, box_api, db, checkpoints) -> None:
        connector = await synced(box_api, db, checkpoints)

        url = await connector.get_signed_url(db.records["file-1"])

        assert url == "https://dl.boxcloud.test/d/file-1"
        assert box_api.calls("GET", "/2.0/files/file-1/content")[0].as_user == ALICE

    async def test_a_deleted_file_says_it_no_longer_exists(self, box_api, db, checkpoints, sdk_sleeps) -> None:
        connector = await synced(box_api, db, checkpoints)
        del box_api.items["file-1"]

        error = await open_error(connector, db)

        assert error.status_code == 404
        assert "no longer exists" in error.detail and "deleted or moved" in error.detail
        assert sdk_sleeps == []

    async def test_a_forbidden_file_says_access_was_denied(self, box_api, db, checkpoints) -> None:
        connector = await synced(box_api, db, checkpoints)
        box_api.fail("GET", "/2.0/files/file-1/content", 403)

        error = await open_error(connector, db)

        assert error.status_code == 403
        assert "denied" in error.detail and "permission" in error.detail

    async def test_a_lasting_rate_limit_asks_to_try_again_shortly(self, box_api, db, checkpoints, sdk_sleeps) -> None:
        connector = await synced(box_api, db, checkpoints)
        box_api.fail("GET", "/2.0/files/file-1/content", 429, times=10, headers={"Retry-After": "30"})

        error = await open_error(connector, db)

        assert sdk_sleeps == [30.0] * 4
        assert error.status_code == 429
        assert "try again shortly" in error.detail

    async def test_a_lasting_rate_limit_passes_on_how_long_to_wait(self, box_api, db, checkpoints) -> None:
        connector = await synced(box_api, db, checkpoints)
        box_api.fail("GET", "/2.0/files/file-1/content", 429, times=10, headers={"Retry-After": "30"})

        error = await open_error(connector, db)

        assert error.headers["Retry-After"] == "30"

    async def test_a_box_outage_asks_to_try_again_later(self, box_api, db, checkpoints) -> None:
        connector = await synced(box_api, db, checkpoints)
        box_api.fail("GET", "/2.0/files/file-1/content", 503, times=10)

        error = await open_error(connector, db)

        assert error.status_code == 502
        assert "try again later" in error.detail

    async def test_a_failed_download_is_logged_without_the_access_token(self, box_api, db, checkpoints, caplog) -> None:
        connector = await synced(box_api, db, checkpoints)
        box_api.fail("GET", "/2.0/files/file-1/content", 503, times=10)

        with caplog.at_level(logging.DEBUG, logger="test.box"):
            await open_error(connector, db)

        assert "Error getting temporary download URL" in caplog.text
        assert "tok-1" not in caplog.text

    async def test_revoked_app_credentials_ask_for_a_reconnect(self, box_api, db, checkpoints) -> None:
        connector = await synced(box_api, db, checkpoints)
        box_api.expire("tok-1")
        box_api.fail("POST", "/oauth2/token", 401, times=10)

        error = await open_error(connector, db)

        assert error.status_code == 409
        assert "Reconnect" in error.detail

    async def test_a_file_shared_with_a_colleague_can_still_be_opened(self, box_api, db, checkpoints) -> None:
        connector = await synced(box_api, db, checkpoints)
        box_api.add_user("u-bob", "bob@acme.test", "Bob")
        db.active_emails.add("bob@acme.test")
        collab_id = box_api.collaborate("file-1", "u-bob")
        box_api.add_event(
            "COLLABORATION_INVITE",
            {"type": "collaboration", "id": collab_id, "item": {"type": "file", "id": "file-1"},
             "accessible_by": {"type": "user", "id": "u-bob", "login": "bob@acme.test"}},
            created_by={"type": "user", "id": ALICE, "login": ALICE_EMAIL},
            additional_details={"collab_id": collab_id},
        )
        await connector.run_sync()

        assert await connector.get_signed_url(db.records["file-1"]) == "https://dl.boxcloud.test/d/file-1"

    async def test_a_connector_that_never_initialised_says_it_is_not_connected(self, box_api, db, checkpoints) -> None:
        connector = await synced(box_api, db, checkpoints)
        await connector.cleanup()

        with pytest.raises(HTTPException) as err:
            await connector.stream_record(db.records["file-1"])

        assert err.value.status_code == 409
        assert "not connected" in err.value.detail and "settings" in err.value.detail


class TestBoxTenAnswers:
    """Download answers as boxsdk 10 reads them: header case, the redirect host, not-ready waits."""

    @pytest.mark.parametrize("header", ["Location", "location"])
    async def test_the_download_link_on_box_s_redirect_host_is_passed_on(self, box_api, db, checkpoints, header) -> None:
        connector = await synced(box_api, db, checkpoints)
        url = "https://public.boxcloud.com/d/1/b1!abc/download"
        box_api.fail("GET", "/2.0/files/file-1/content", 302, times=1, headers={header: url})

        assert await connector.get_signed_url(db.records["file-1"]) == url
        assert box_api.calls("GET", "/2.0/files/file-1/content")[-1].as_user == ALICE

    async def test_a_file_not_ready_yet_is_waited_for(self, box_api, db, checkpoints, sdk_sleeps) -> None:
        connector = await synced(box_api, db, checkpoints)
        box_api.fail("GET", "/2.0/files/file-1/content", 202, times=2, headers={"retry-after": "2"})
        before = len(sdk_sleeps)

        url = await connector.get_signed_url(db.records["file-1"])

        assert url.endswith("/d/file-1") and sdk_sleeps[before:] == [2.0, 2.0]

    @pytest.mark.parametrize("retry_after", ["nan", "inf", "-1", "soon"])
    async def test_a_file_not_ready_with_a_retry_after_that_is_no_wait_gets_the_backoff(
        self, box_api, db, checkpoints, sdk_sleeps, retry_after
    ) -> None:
        connector = await synced(box_api, db, checkpoints)
        box_api.fail("GET", "/2.0/files/file-1/content", 202, times=2, headers={"Retry-After": retry_after})
        before = len(sdk_sleeps)

        url = await connector.get_signed_url(db.records["file-1"])

        waits = sdk_sleeps[before:]
        assert url.endswith("/d/file-1")
        # The backoff after the first and the second try: 2 s and 4 s, each give or take half.
        assert len(waits) == 2 and 1 <= waits[0] <= 3 and 2 <= waits[1] <= 6

    async def test_a_file_not_ready_for_longer_than_a_minute_is_not_waited_for(self, box_api, db, checkpoints, sdk_sleeps) -> None:
        connector = await synced(box_api, db, checkpoints)
        box_api.fail("GET", "/2.0/files/file-1/content", 202, times=1, headers={"Retry-After": "120"})
        before = len(sdk_sleeps)

        await open_error(connector, db)

        assert sdk_sleeps[before:] == []
        assert len(box_api.calls("GET", "/2.0/files/file-1/content")) == 1

    async def test_a_rate_limit_longer_than_a_minute_is_answered_at_once(self, box_api, db, checkpoints, sdk_sleeps) -> None:
        connector = await synced(box_api, db, checkpoints)
        box_api.fail("GET", "/2.0/files/file-1/content", 429, times=10, headers={"Retry-After": "100"})
        before = len(sdk_sleeps)

        error = await open_error(connector, db)

        assert (error.status_code, error.headers["Retry-After"]) == (429, "100")
        assert sdk_sleeps[before:] == [] and len(box_api.calls("GET", "/2.0/files/file-1/content")) == 1

    async def test_a_deactivated_owner_s_file_is_asked_for_once(self, box_api, db, checkpoints) -> None:
        connector = await synced(box_api, db, checkpoints)
        box_api.deactivate(ALICE)
        before = len(box_api.requests)

        error = await open_error(connector, db)

        # One more tells her trouble from the app's own.
        assert [(r.path, r.as_user) for r in box_api.requests[before:]] == [("/2.0/files/file-1/content", ALICE), ("/2.0/users/me", None)]
        # The connection is fine and the file is there; only its owner cannot be acted as, and nobody else has it.
        assert error.status_code == 409
        assert "switched off" in error.detail and "Reconnect" not in error.detail and "no longer exists" not in error.detail


CANNOT_BE_ASKED = ["switched off before the first sync", "switched off later", "a partner", "whom Box refuses for now"]
WAYS = ["the folder is his", "the folder is a group's", "the file is his"]
CONTENT = "/2.0/files/f-2/content"


async def shared(
    api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore, owner: str = CANNOT_BE_ASKED[0], way: str = WAYS[0],
) -> BoxConnector:
    """alice's folder holds f-2, which bob can open, and she cannot be asked. Box keeps what she shared open to others. eve has nothing of hers."""
    api.resolves_groups = True
    api.add_user(ALICE, ALICE_EMAIL, "Alice")
    for name in ("bob", "eve"):
        api.add_user(f"u-{name}", f"{name}@acme.test", name.title())
        db.active_emails.add(f"{name}@acme.test")
    api.add_group("g-1", "Team", ("u-bob",) if way == WAYS[1] else ())
    api.add_folder("d-1", "Shared", ALICE)
    api.add_file("f-2", "plan.txt", ALICE, parent="d-1")
    api.collaborate("f-2" if way == WAYS[2] else "d-1", *(("g-1",) if way == WAYS[1] else ("u-bob",)), kind="group" if way == WAYS[1] else "user")
    if owner == "a partner":
        api.external_users.add(ALICE)
        api.refuse_as_user.add(ALICE)
    elif owner == CANNOT_BE_ASKED[0]:
        api.set_status(ALICE, "inactive", keep_available=True)
    connector = await ready_connector(db, checkpoints)
    await connector.run_sync()
    if owner == "switched off later":
        api.set_status(ALICE, "inactive", keep_available=True)
        await connector.run_sync()
    elif owner == "whom Box refuses for now":
        api.refuse_content("terms_of_service_required", 400, as_user=ALICE)
    assert "f-2" in db.readable("bob@acme.test") and "f-2" not in db.readable("eve@acme.test")
    return connector


def fetched_as(api: FakeBoxApi, since: int = 0) -> list[str | None]:
    return [r.as_user for r in api.requests[since:] if r.path == CONTENT]


class TestAFileWhoseOwnerCannotBeAsked:
    """It is fetched as somebody who may open it: for a preview, a download and for indexing alike."""

    @pytest.mark.parametrize("way", WAYS)
    @pytest.mark.parametrize("owner", CANNOT_BE_ASKED)
    async def test_it_is_fetched_as_a_colleague_who_has_it(self, box_api, db, checkpoints, owner, way) -> None:
        connector = await shared(box_api, db, checkpoints, owner, way)
        since = len(box_api.requests)

        url = await connector.get_signed_url(db.records["f-2"])

        assert url == "https://dl.boxcloud.test/d/f-2"
        # The first question is as ever: the owner, or without one the app's own account.
        assert [(r.path, r.as_user) for r in box_api.requests[since:]] == [(CONTENT, db.records["f-2"].external_record_group_id), (CONTENT, "u-bob")]

    async def test_a_process_that_has_made_no_sync_asks_box_who_is_in_the_group(self, box_api, db, checkpoints) -> None:
        await shared(box_api, db, checkpoints, way="the folder is a group's")
        connector = await ready_connector(db, checkpoints)
        since = len(box_api.requests)

        assert await connector.get_signed_url(db.records["f-2"])

        # Beside it only a token, and the app's own id, once a process.
        asked = [r.path for r in box_api.requests[since:] if r.path.startswith("/2.0/") and r.path != "/2.0/users/me"]
        assert asked == [CONTENT, "/2.0/groups/g-1/memberships", CONTENT] and fetched_as(box_api, since) == [None, "u-bob"]

    @pytest.mark.parametrize(("answer", "status"), [(503, 502), (403, 403), (404, 403)], ids=["an outage", "a right the app lacks", "it is gone"])
    async def test_a_process_that_cannot_learn_who_is_in_the_group(self, box_api, db, checkpoints, answer, status) -> None:
        """After an outage the file is asked for again later (502). Otherwise the group has nobody to offer."""
        await shared(box_api, db, checkpoints, way="the folder is a group's")
        connector = await ready_connector(db, checkpoints)
        box_api.fail("GET", "/2.0/groups/g-1/memberships", answer, times=100)

        with pytest.raises(HTTPException) as err:
            await connector.get_signed_url(db.records["f-2"])

        assert err.value.status_code == status and ("switched off" in err.value.detail) == (status == 403)

    async def test_at_the_monthly_cap_the_group_is_read_later(self, box_api, db, checkpoints) -> None:
        await shared(box_api, db, checkpoints, way="the folder is a group's")
        connector = await ready_connector(db, checkpoints)
        held = BoxResponse(success=False, error="the cap is reached", code="budget_exhausted")
        connector.data_source.groups_get_group_memberships = AsyncMock(return_value=held)

        with pytest.raises(HTTPException) as err:
            await connector.get_signed_url(db.records["f-2"])

        assert (err.value.status_code, err.value.headers["Retry-After"]) == (429, str(BULK_CAP_RETRY_AFTER))

    async def test_a_store_that_cannot_say_who_has_it_settles_nothing(self, box_api, db, checkpoints, monkeypatch) -> None:
        """Taken as nobody, the file would be given up."""
        connector = await shared(box_api, db, checkpoints)

        async def unreadable(*_: object, raise_on_error: bool = False) -> list[object]:
            if raise_on_error:
                raise RuntimeError("database unavailable")
            return []

        monkeypatch.setattr(db, "get_users_with_permission_to_node", unreadable)

        with pytest.raises(HTTPException) as err:
            await connector.get_signed_url(db.records["f-2"])

        assert err.value.status_code == 500

    async def test_who_may_only_preview_it_is_passed_over(self, box_api, db, checkpoints) -> None:
        connector = await shared(box_api, db, checkpoints)
        box_api.add_user("u-cat", "cat@acme.test", "Cat")
        db.active_emails.add("cat@acme.test")
        box_api.collaborate("d-1", "u-cat")
        checkpoints.sync_points.clear()
        await connector.run_sync()
        first = (await db.get_users_with_permission_to_node(db.records["f-2"].id, "records"))[0].source_user_id
        box_api.fail("GET", CONTENT, 403, times=100, as_user=first, code="access_denied_insufficient_permissions")

        assert await connector.get_signed_url(db.records["f-2"])

        assert fetched_as(box_api)[-2:] == [first, ({"u-bob", "u-cat"} - {first}).pop()]

    async def test_a_moment_s_refusal_of_the_owner_settles_nothing(self, box_api, db, checkpoints) -> None:
        """So reads a new token that Box drops, too. Indexing tries a 409 again, a 403 never. bob may only preview the file."""
        connector = await shared(box_api, db, checkpoints, "whom Box refuses for now")
        box_api.allow_content()
        box_api.fail("GET", CONTENT, 401, as_user=ALICE)
        box_api.fail("GET", CONTENT, 403, times=100, as_user="u-bob", code="access_denied_insufficient_permissions")

        with pytest.raises(HTTPException) as err:
            await connector.get_signed_url(db.records["f-2"])

        assert err.value.status_code == 409 and await connector.get_signed_url(db.records["f-2"])

    async def test_a_reader_stored_without_a_box_id_is_passed_over(self, box_api, db, checkpoints) -> None:
        connector = await shared(box_api, db, checkpoints)
        box_api.add_user("u-cat", "cat@acme.test", "Cat")
        db.active_emails.add("cat@acme.test")
        box_api.collaborate("d-1", "u-cat")
        checkpoints.sync_points.clear()
        await connector.run_sync()
        first, second = await db.get_users_with_permission_to_node(db.records["f-2"].id, "records")
        first.source_user_id = ""
        since = len(box_api.requests)

        assert await connector.get_signed_url(db.records["f-2"])

        assert fetched_as(box_api, since) == [None, second.source_user_id]

    @pytest.mark.parametrize("way", WAYS)
    async def test_nobody_is_asked_whom_the_graph_does_not_give_it_to(self, box_api, db, checkpoints, way) -> None:
        """bob has lost it in Box, and PipesHub has not heard of it yet. eve could never open it, and is not tried."""
        connector = await shared(box_api, db, checkpoints, way=way)
        box_api.collaborations["d-1"], box_api.collaborations["f-2"] = [], []
        since = len(box_api.requests)

        with pytest.raises(HTTPException) as err:
            await connector.get_signed_url(db.records["f-2"])

        assert [(r.path, r.as_user) for r in box_api.requests[since:]] == [(CONTENT, None), (CONTENT, "u-bob")]
        assert err.value.status_code == 403 and "switched off" in err.value.detail and "no longer exists" not in err.value.detail

    @pytest.mark.parametrize("named", [True, False], ids=["bob has it as well", "the graph names nobody"])
    @pytest.mark.parametrize("whose", ["the folder is the app's own", "the app is a guest in it"])
    async def test_what_the_app_s_own_account_can_open_is_fetched_as_it(self, box_api, db, checkpoints, whose, named) -> None:
        """As until now, whoever else has the file. Box leaves that account out of its user list, so nothing is stored in a drive of its."""
        app = box_api.service_account
        for user, email in ((app, "app@box.test"), (ALICE, ALICE_EMAIL), ("u-bob", "bob@acme.test")):
            box_api.add_user(user, email, user)
        db.active_emails.add("bob@acme.test")
        box_api.external_users |= {app, ALICE}
        box_api.refuse_as_user.add(ALICE)
        box_api.add_folder("d-1", "Shared", app if whose == "the folder is the app's own" else ALICE)
        box_api.add_file("f-2", "plan.txt", app if whose == "the folder is the app's own" else ALICE, parent="d-1")
        for guest in (app, "u-bob") if whose == "the app is a guest in it" else ("u-bob",):
            box_api.collaborate("d-1", guest)
        connector = await ready_connector(db, checkpoints)
        await connector.run_sync()
        if not named:
            for permissions in db.permissions.values():
                permissions.clear()
        assert not db.records["f-2"].external_record_group_id
        box_api.fail("GET", CONTENT, 403, times=100, as_user="u-bob", code="access_denied_insufficient_permissions")
        since = len(box_api.requests)

        assert await connector.get_signed_url(db.records["f-2"])

        assert [(r.path, r.as_user) for r in box_api.requests[since:]] == [(CONTENT, None)]

    async def test_a_file_the_app_s_own_account_does_not_see_is_not_called_gone(self, box_api, db, checkpoints) -> None:
        connector = await shared(box_api, db, checkpoints)
        for permissions in db.permissions.values():
            permissions.clear()

        with pytest.raises(HTTPException) as err:
            await connector.get_signed_url(db.records["f-2"])

        assert fetched_as(box_api) == [None]
        assert err.value.status_code == 403 and "switched off" in err.value.detail and "no longer exists" not in err.value.detail

    @pytest.mark.parametrize(("status", "says"), [(404, "no longer exists"), (403, "denied")])
    async def test_what_its_owner_says_counts(self, box_api, db, checkpoints, status, says) -> None:
        """alice can be asked, so nobody else is, whatever she is told."""
        connector = await shared(box_api, db, checkpoints, "whom Box refuses for now")
        box_api.allow_content()
        box_api.fail("GET", CONTENT, status, times=100, as_user=ALICE)
        since = len(box_api.requests)

        with pytest.raises(HTTPException) as err:
            await connector.get_signed_url(db.records["f-2"])

        assert err.value.status_code == status and says in err.value.detail and fetched_as(box_api, since) == [ALICE]

    @pytest.mark.parametrize(("answer", "code", "status"), [(503, "", 502), (403, "insufficient_scope", 403), (429, "rate_limit_exceeded", 429), (429, "", 429)], ids=["an outage", "a right the app lacks", "a limit", "a limit without a code"])
    async def test_what_is_wrong_for_everybody_is_no_reason_to_ask_the_next(self, box_api, db, checkpoints, answer, code, status) -> None:
        connector = await shared(box_api, db, checkpoints, "whom Box refuses for now")
        box_api.fail("GET", CONTENT, answer, times=100, as_user="u-bob", **({"code": code} if code else {}))
        since = len(box_api.requests)

        with pytest.raises(HTTPException) as err:
            await connector.get_signed_url(db.records["f-2"])

        assert err.value.status_code == status and "switched off" not in err.value.detail
        assert set(fetched_as(box_api, since)) == {ALICE, "u-bob"}

    @pytest.mark.parametrize("way", WAYS[:2])
    async def test_a_few_are_asked_once_each_and_not_everybody(self, box_api, db, checkpoints, way) -> None:
        """Twenty more have the folder, by shares of their own or as members of the group. There bob has it by both."""
        connector = await shared(box_api, db, checkpoints, way=way)
        for user in [f"u-{n:02}" for n in range(20)]:
            box_api.add_user(user, f"{user}@acme.test", user)
            db.active_emails.add(f"{user}@acme.test")
            if way == WAYS[1]:
                box_api.memberships["g-1"].append(user)
            else:
                box_api.collaborate("d-1", user)
        if way == WAYS[1]:
            box_api.collaborate("d-1", "u-bob")
        checkpoints.sync_points.clear()
        await connector.run_sync()
        box_api.fail("GET", CONTENT, 403, times=1000)
        since = len(box_api.requests)

        with pytest.raises(HTTPException):
            await connector.get_signed_url(db.records["f-2"])

        first, *others = fetched_as(box_api, since)
        assert first is None and len(others) == OTHER_READERS == len(set(others) - {None})

    @pytest.mark.parametrize("drive", [NO_DRIVE, ""], ids=["none for a moment", "not named"])
    async def test_a_drive_that_stands_for_none_is_nobody_s(self, box_api, db, checkpoints, drive) -> None:
        """So a file is stored while it is taken out of a drive, or after a move that names no owner: with the grants on itself."""
        connector = await shared(box_api, db, checkpoints, way="the file is his")
        db.records["f-2"].external_record_group_id = drive
        since = len(box_api.requests)

        assert await connector.get_signed_url(db.records["f-2"])
        await connector.reindex_records([db.records["f-2"]])

        assert [(r.path, r.as_user) for r in box_api.requests[since:]] == [(CONTENT, None), (CONTENT, "u-bob")]
        assert [r.external_record_id for r in db.reindexed] == ["f-2"]

    @pytest.mark.parametrize("owner", CANNOT_BE_ASKED)
    async def test_it_can_be_indexed_again(self, box_api, db, checkpoints, owner) -> None:
        """An admin asks for it once more, after a failure, say. What is stored is published; the fetch finds whom to ask."""
        connector = await shared(box_api, db, checkpoints, owner)

        await connector.reindex_records([db.records["f-2"]])

        assert [r.external_record_id for r in db.reindexed] == ["f-2"]


class TestReindex:
    async def test_changed_files_are_rewritten_and_deleted_ones_are_skipped(self, box_api, db, checkpoints) -> None:
        connector = await synced(box_api, db, checkpoints)
        box_api.add_file("file-2", "gone.pdf", ALICE)
        checkpoints.sync_points.clear()
        await connector.run_sync()
        records = [db.records["file-1"], db.records["file-2"]]
        box_api.items["file-1"]["modified_at"] = "2024-06-01T00:00:00Z"
        del box_api.items["file-2"]
        batches_before = len(db.record_batches)

        await connector.reindex_records(records)

        assert [r.external_record_id for r in db.record_batches[batches_before]] == ["file-1"]
        assert db.reindexed == []
        assert {r.as_user for r in box_api.calls("GET", "/2.0/files/file-1")} == {ALICE}
