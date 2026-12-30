"""Box Personal's registration, start-up, connection test, file streaming and folder picker."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from box_personal_fakes import CONFIG_PATH, World
from fastapi import HTTPException

from app.config.constants.arangodb import Connectors
from app.connectors.core.base.connector.connector_service import ConnectorInitError
from app.connectors.core.base.data_processor.source_accounts import NOT_SOURCE_ACCOUNTS
from app.connectors.core.constants import CONNECTOR_EMAIL_IDENTITY_INFO
from app.connectors.core.factory.connector_factory import ConnectorFactory
from app.connectors.core.registry.connector_builder import ConnectorScope
from app.connectors.sources.box.pickers import (
    NOT_A_FOLDER_LINK,
    NOT_FOUND,
    PickerCallFailed,
)
from app.connectors.sources.box_personal.connector import BoxPersonalConnector
from app.models.entities import FileRecord
from app.sources.client.box.box import BoxResponse, BoxRESTClientWithStoredToken
from app.sources.external.box.box import BoxDataSource
from app.utils.api_call import ApiCallError


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World(monkeypatch)
    await w.sign_in()
    return w


# ---- registration ----


def test_it_registers_as_a_personal_oauth_connector() -> None:
    metadata = BoxPersonalConnector._connector_metadata
    auth = metadata["config"]["auth"]
    oauth = auth["oauthConfigs"]["OAUTH"]

    assert metadata["name"] == "Box Personal"
    assert metadata["connectorScopes"] == [ConnectorScope.PERSONAL.value]
    assert oauth["authorizeUrl"] == "https://account.box.com/api/oauth2/authorize"
    assert oauth["tokenUrl"] == "https://api.box.com/oauth2/token"
    # Box refuses every download to root_readonly, so nothing could be indexed or opened with it.
    assert oauth["scopes"] == ["root_readwrite"]
    assert auth["schemas"]["OAUTH"]["redirectUri"] == "connectors/oauth/callback/Box%20Personal"
    assert [f["name"] for f in auth["schemas"]["OAUTH"]["fields"]] == ["clientId", "clientSecret"]
    docs = [link["url"] for link in metadata["config"]["documentationLinks"]]
    assert "https://docs.pipeshub.com/connectors/box/box_personal" in docs
    sync_fields = {f["name"] for f in metadata["config"]["filters"]["sync"]["schema"]["fields"]}
    assert {"folder_ids", "modified", "created", "file_extensions"} <= sync_fields


def test_the_setup_page_does_not_ask_for_a_matching_email() -> None:
    # Another Box login syncs in full (test_a_login_that_is_not_the_creators_syncs_in_full_and_is_not_linked), so the note the team
    # connectors show, that different emails can mean missing content, would send people to fix nothing.
    info = BoxPersonalConnector._connector_metadata["connectorInfo"]
    assert "Only you" in info
    assert "can differ" in info
    assert info != CONNECTOR_EMAIL_IDENTITY_INFO


def test_it_is_in_the_factory_and_never_a_source_account() -> None:
    assert issubclass(ConnectorFactory._connector_registry["boxpersonal"], BoxPersonalConnector)
    assert Connectors.BOX_PERSONAL.value == "BOX PERSONAL"
    assert Connectors.BOX_PERSONAL in NOT_SOURCE_ACCOUNTS


# ---- init ----


def _linked(world: World, app: dict | None) -> None:
    world.connector._fetch_oauth_config_by_id = AsyncMock(return_value=app)


async def test_init_without_a_linked_oauth_app_says_to_link_one(world: World) -> None:
    await world.config.set_config(CONFIG_PATH, {"auth": {}, "credentials": {"access_token": "access-1"}})
    world.connector.data_source = None

    with pytest.raises(ConnectorInitError, match="not linked to an OAuth app"):
        await world.connector.init()

    assert world.connector.data_source is None


async def test_init_with_a_linked_oauth_app_builds_a_stored_token_client(world: World) -> None:
    world.connector.data_source = None
    _linked(world, {"config": {"clientId": "cid", "clientSecret": "csec"}})

    assert await world.connector.init() is True
    try:
        world.connector._fetch_oauth_config_by_id.assert_awaited_once_with(
            oauth_config_id="app-1", connector_type="BOX PERSONAL", auth_config={"oauthConfigId": "app-1"},
        )
        assert isinstance(world.connector.data_source, BoxDataSource)
        holder = world.connector.box_client.get_client()
        assert isinstance(holder, BoxRESTClientWithStoredToken)
        assert holder.get_access_token() == "access-1"
        world.connector.tokens._install("access-2")
        assert holder.get_access_token() == "access-2"
    finally:
        await world.connector.cleanup()
    assert world.connector.data_source is None


async def test_init_with_an_oauth_app_that_is_gone_does_not_start(world: World) -> None:
    _linked(world, None)

    assert await world.connector.init() is False


async def test_init_with_an_app_missing_its_secret_says_so(world: World) -> None:
    _linked(world, {"config": {"clientId": "cid"}})

    with pytest.raises(ConnectorInitError, match="no client ID or secret"):
        await world.connector.init()


async def test_init_before_sign_in_says_to_sign_in(world: World) -> None:
    await world.config.set_config(CONFIG_PATH, {"auth": {"oauthConfigId": "app-1"}, "credentials": {}})
    _linked(world, {"config": {"clientId": "cid", "clientSecret": "csec"}})

    with pytest.raises(ConnectorInitError, match="not signed in to Box"):
        await world.connector.init()


# ---- connection test ----


async def test_the_connection_test_passes_when_box_answers(world: World) -> None:
    assert await world.connector.test_connection_and_access() is True


async def test_a_box_outage_is_not_reported_as_bad_credentials(world: World) -> None:
    async def down(**_: object) -> BoxResponse:
        return BoxResponse(success=False, error="down", status=503)

    world.box.users_get_user_me = down

    with pytest.raises(ApiCallError) as raised:
        await world.connector.test_connection_and_access()
    assert raised.value.status_code == 503


async def test_a_revoked_sign_in_fails_the_connection_test(world: World) -> None:
    world.box.accepted_tokens = set()
    world.refresher.revoked = True

    with pytest.raises(ConnectorInitError, match="Sign in to Box again"):
        await world.connector.test_connection_and_access()


# ---- streaming ----


def _record(world: World, external_id: str = "f1") -> FileRecord:
    world.box.add(external_id, "file", "a.pdf")
    return FileRecord(
        id="r1", org_id="org-1", record_name="a.pdf", external_record_id=external_id, version=0,
        connector_name=Connectors.BOX_PERSONAL, connector_id="bp-1", mime_type="application/pdf",
        is_file=True, record_type="FILE", origin="CONNECTOR",
    )


async def test_a_download_link_is_fetched_with_the_stored_token(world: World) -> None:
    assert await world.connector.get_signed_url(_record(world)) == "https://dl.example.test/f1"


async def test_a_download_refused_with_a_401_renews_once_and_asks_again(world: World) -> None:
    record = _record(world)
    world.box.accepted_tokens = set()

    assert await world.connector.get_signed_url(record) == "https://dl.example.test/f1"

    assert world.refresher.calls == ["refresh-1"]
    assert len(world.box.called("downloads_get_download_file_url")) == 2


async def test_a_download_after_the_sign_in_was_revoked_asks_to_reconnect_not_a_missing_file(world: World) -> None:
    record = _record(world)
    world.box.accepted_tokens = set()
    world.refresher.revoked = True

    with pytest.raises(HTTPException) as raised:
        await world.connector.get_signed_url(record)

    # The platform's answer for a source that refused the connector's credentials.
    assert raised.value.status_code == 409
    assert "Reconnect" in raised.value.detail


async def test_a_file_box_no_longer_has_streams_as_not_found(world: World) -> None:
    record = _record(world)
    world.box.download_status = 404

    with pytest.raises(HTTPException) as raised:
        await world.connector.get_signed_url(record)

    assert raised.value.status_code == 404
    assert world.refresher.calls == []


async def test_streaming_before_init_says_the_connector_is_not_ready(world: World) -> None:
    world.connector.data_source = None

    with pytest.raises(HTTPException) as raised:
        await world.connector.get_signed_url(_record(world))

    assert raised.value.status_code == 409


# ---- the folder picker ----


async def test_the_picker_lists_top_folders_with_no_search(world: World) -> None:
    world.box.add("11", "folder", "Projects")
    world.box.add("f1", "file", "a.pdf")
    world.box.add("12", "folder", "Inner", parent="11")

    answer = await world.connector.get_filter_options("folder_ids")

    assert [(o.id, o.label) for o in answer.options] == [("11", "Projects — owner@example.com")]
    assert answer.has_more is False


async def test_the_picker_searches_folders_by_name(world: World) -> None:
    world.box.add("11", "folder", "Projects")
    world.box.add("12", "folder", "Project notes", parent="11")
    world.box.add("13", "folder", "Other")

    answer = await world.connector.get_filter_options("folder_ids", search="project")

    assert [o.id for o in answer.options] == ["11", "12"]
    assert world.box.called("search_search_for_content")[0][1]["type"] == "folder"


async def test_the_picker_reads_a_pasted_folder_link(world: World) -> None:
    world.box.add("11", "folder", "Projects")
    world.box.add("12", "folder", "Inner", parent="11")

    answer = await world.connector.get_filter_options("folder_ids", search="https://app.box.com/folder/12")

    assert [(o.id, o.label) for o in answer.options] == [("12", "Projects / Inner — owner@example.com")]
    assert world.box.called("search_search_for_content") == []


async def test_the_picker_reads_a_pasted_shared_link(world: World) -> None:
    world.box.add("12", "folder", "Inner")
    world.box.shared_links["https://app.box.com/s/abc123"] = "12"

    answer = await world.connector.get_filter_options("folder_ids", search="app.box.com/s/abc123")

    assert [o.id for o in answer.options] == ["12"]


async def test_a_shared_folder_outside_all_files_is_not_offered(world: World) -> None:
    """It opens through its link only. Chosen, every sync would say it was not found."""
    world.box.shared_links["https://app.box.com/s/abc123"] = "777"

    answer = await world.connector.get_filter_options("folder_ids", search="https://app.box.com/s/abc123")

    assert (answer.options, answer.message) == ([], NOT_FOUND)


@pytest.mark.parametrize(("link", "message"), [
    ("https://app.box.com/file/55", NOT_A_FOLDER_LINK), ("https://example.com/folder/12", NOT_A_FOLDER_LINK),
    ("https://app.box.com/s/unknown", NOT_FOUND), ("https://app.box.com/folder/404404", NOT_FOUND),
])
async def test_a_link_that_names_no_folder_offers_nothing_and_says_why(world: World, link: str, message: str) -> None:
    world.box.add("12", "folder", "app box com file")

    answer = await world.connector.get_filter_options("folder_ids", search=link)

    assert (answer.success, answer.options, answer.message) == (True, [], message)
    assert world.box.called("search_search_for_content") == []


async def test_a_picker_call_box_fails_is_reported_with_its_status(world: World) -> None:
    async def limited(*_: object, **__: object) -> BoxResponse:
        return BoxResponse(success=False, error="slow down", status=429, retry_after=5)

    world.box.folders_get_folder_items = limited

    with pytest.raises(PickerCallFailed) as raised:
        await world.connector.get_filter_options("folder_ids")

    assert (raised.value.status, raised.value.retry_after_seconds) == (429, 5)


async def test_saved_folders_are_labelled_by_their_path(world: World) -> None:
    world.box.add("11", "folder", "Projects")
    world.box.add("12", "folder", "Inner", parent="11")

    labels = await world.connector.get_filter_option_labels("folder_ids", ["12", "https://app.box.com/folder/11"])

    assert [(o.id, o.label) for o in labels] == [
        ("12", "Projects / Inner — owner@example.com"), ("11", "Projects — owner@example.com"),
    ]


# ---- reindex ----


async def test_reindex_writes_a_changed_file_and_queues_an_unchanged_one(world: World) -> None:
    world.box.add("f1", "file", "a.pdf", sha1="s1")
    world.box.add("f2", "file", "b.pdf", sha1="s1")
    await world.sync()
    world.store.writes.clear()
    world.box.items["f2"]["sha1"] = "s2"

    await world.connector.reindex_records([world.store.records["f1"], world.store.records["f2"]])

    assert world.store.writes == ["f2"]
    assert world.store.reindexed == ["f1"]


async def test_reindex_removes_a_file_box_no_longer_has(world: World) -> None:
    world.box.add("f1", "file", "a.pdf")
    await world.sync()
    del world.box.items["f1"]

    await world.connector.reindex_records([world.store.records["f1"]])

    assert "f1" not in world.store.records
    assert world.store.reindexed == []
