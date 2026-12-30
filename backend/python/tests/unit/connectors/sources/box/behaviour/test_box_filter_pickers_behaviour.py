"""The Box folder and owner pickers (``BoxConnector.get_filter_options``, ``box/pickers.py``).

The real connector, ``BoxDataSource`` and Box SDK run over ``FakeBoxApi``; the graph is ``FakeBoxRecordsDb``. Ann (7)
owns Finance / 2026 (101 / 102); Bo (8) owns Legal (201). Ann set up the connector.
"""

from __future__ import annotations

import asyncio
import copy
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from box_behaviour_fakes import (
    CONNECTOR_ID,
    SERVICE_ACCOUNT_ID,
    FakeBoxApi,
    FakeBoxRecordsDb,
    FakeCheckpointStore,
    FakeConfigService,
    ccg_config,
    ready_connector,
)

from app.config.configuration_service import NO_CHANGE
from app.config.constants.arangodb import Connectors
from app.connectors.core.registry.filters import FilterCollection, SyncFilterKey
from app.connectors.sources.box import connector as box_connector_module
from app.connectors.sources.box import pickers
from app.connectors.sources.box.pickers import (
    NOT_A_FOLDER_LINK,
    NOT_FOUND,
    QUERY_REFUSED,
    TYPE_MORE,
    PickerCallFailed,
)
from app.connectors.sources.box.scope import BoxScope
from app.models.entities import AppUser, Record, RecordType

if TYPE_CHECKING:
    from app.connectors.sources.box.connector import BoxConnector

pytestmark = pytest.mark.asyncio

FOLDERS = SyncFilterKey.FOLDER_IDS.value
OWNERS = SyncFilterKey.OWNER_IDS.value


def _user(box_id: str, login: str, name: str) -> AppUser:
    return AppUser(app_name=Connectors.BOX, connector_id=CONNECTOR_ID, source_user_id=box_id, email=login, full_name=name)


@pytest.fixture
def world(box_api: FakeBoxApi, db: FakeBoxRecordsDb) -> FakeBoxApi:
    box_api.add_user("7", "ann@acme.test", "Ann Lee")
    box_api.add_user("8", "bo@acme.test", "Bo Kim")
    box_api.add_folder("101", "Finance", owner="7")
    box_api.add_folder("102", "2026", owner="7", parent="101")
    box_api.add_folder("201", "Legal", owner="8")
    for user in (_user("7", "ann@acme.test", "Ann Lee"), _user("8", "Bo@Acme.test", "Bo Kim"), _user("9", "cy@acme.test", "")):
        db.app_users[user.email.lower()] = user
    db.creator = SimpleNamespace(email="ann@acme.test")
    return box_api


async def _connector(db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore) -> BoxConnector:
    return await ready_connector(db, checkpoints)


def _box_reads(api: FakeBoxApi) -> list[tuple[str, str | None]]:
    return [(r.path, r.as_user) for r in api.requests if r.path != "/oauth2/token" and r.path != "/2.0/users/me"]


def _options(response: object) -> list[tuple[str, str]]:
    return [(o.id, o.label) for o in response.options]  # type: ignore[attr-defined]


# ---- owners -----------------------------------------------------------------------------------------------------------


async def test_owner_options_are_the_enterprises_users_read_from_box_now(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    connector = await _connector(db, checkpoints)
    world.add_user("10", "dee@acme.test", "Dee Park")  # joined Box after the last sync: no record of her
    before = len(_box_reads(world))

    everyone = await connector.get_filter_options(OWNERS, search=None)
    by_name = await connector.get_filter_options(OWNERS, search="  bo ")
    by_login = await connector.get_filter_options(OWNERS, search="ANN@acme")

    assert _options(everyone) == [
        ("7", "Ann Lee (ann@acme.test)"), ("8", "Bo Kim (bo@acme.test)"), ("10", "Dee Park (dee@acme.test)"),
    ]
    assert _options(by_name) == [("8", "Bo Kim (bo@acme.test)")]
    assert _options(by_login) == [("7", "Ann Lee (ann@acme.test)")]
    assert _box_reads(world)[before:] == [("/2.0/users", None)] * 3
    assert [r.query.get("filter_term") for r in world.calls("GET", "/2.0/users")][-2:] == ["bo", "ANN@acme"]


async def test_owner_options_raise_when_box_cannot_answer(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    connector = await _connector(db, checkpoints)
    world.fail("GET", "/2.0/users", 500, times=10)

    with pytest.raises(PickerCallFailed):
        await connector.get_filter_options(OWNERS)


async def test_saved_owners_are_labelled_as_box_names_them_now(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    connector = await _connector(db, checkpoints)
    db.app_users.clear()

    labels = await connector.get_filter_option_labels(OWNERS, ["8", "404", "ann@acme.test", "gone@acme.test"])

    assert [(o.id, o.label) for o in labels] == [
        ("8", "Bo Kim (bo@acme.test)"), ("ann@acme.test", "Ann Lee (ann@acme.test)"),
    ]


# ---- folders: typed ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("typed", ["102", " https://app.box.com/folder/102 ", "acme.app.box.com/folder/102?s=x"])
async def test_a_typed_folder_id_or_link_is_the_one_option_labelled_with_its_path_and_owner(
    typed: str, world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    db.records["102"] = Record(
        id="rec-102", org_id="org-1", record_name="2026", record_type=RecordType.FILE, external_record_id="102",
        external_record_group_id="7", version=0, origin="CONNECTOR", connector_name=Connectors.BOX,
        connector_id=CONNECTOR_ID, mime_type="application/vnd.folder",
    )
    connector = await _connector(db, checkpoints)

    got = await connector.get_filter_options(FOLDERS, search=typed)

    assert _options(got) == [("102", "Finance / 2026 — ann@acme.test")] and not got.has_more
    # Read as its owner, whom the synced record names: the service account cannot see Ann's folder.
    assert ("/2.0/folders/102", "7") in _box_reads(world)


async def test_a_typed_id_with_no_record_is_read_as_the_service_account(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    world.add_folder("301", "Shared drive", owner="svc-1")
    connector = await _connector(db, checkpoints)

    got = await connector.get_filter_options(FOLDERS, search="301")

    assert _options(got) == [("301", "Shared drive — svc-1@box.test")]


async def test_an_owner_path_is_walked_as_that_owner(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    connector = await _connector(db, checkpoints)

    got = await connector.get_filter_options(FOLDERS, search="ANN@acme.test:/finance/ 2026 /")

    assert _options(got) == [("102", "Finance / 2026 — ann@acme.test")]
    reads = _box_reads(world)
    assert ("/2.0/folders/0/items", "7") in reads and ("/2.0/folders/101/items", "7") in reads


async def test_an_owner_path_takes_the_owners_own_folder_over_one_shared_with_them_by_that_name(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    """Bo's Finance, shared with Ann, is in Ann's All Files too, and listed first: Ann's path names her own."""
    world.add_folder("301", "Finance", owner="8")
    world.collaborate("301", "7")
    world.items["101"] = world.items.pop("101")
    world.items["102"] = world.items.pop("102")
    connector = await _connector(db, checkpoints)

    got = await connector.get_filter_options(FOLDERS, search="ann@acme.test:/Finance/2026")
    shared = await connector.get_filter_options(FOLDERS, search="ann@acme.test:/Legal")

    assert _options(got) == [("102", "Finance / 2026 — ann@acme.test")]
    assert shared.options == [], "Bo's Legal is not shared with Ann"


async def test_a_folder_picked_by_its_owners_path_is_found_by_a_run_that_never_met_it(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    """Bo's Legal is stored nowhere and no walk met it, so a run with Folders In [Legal] cannot find it alone. The
    picker read it as Bo by Bo's path: the run reads it as Bo too, and finds it, as Bo signed in to PipesHub (a full
    sync walks him)."""
    db.active_emails.add("bo@acme.test")
    connector = await _connector(db, checkpoints)
    scope = BoxScope.from_filters(
        FilterCollection.from_dict({"folder_ids": {"operator": "in", "type": "list", "value": ["201"]}})
    )
    assert (await connector._locate_chosen_folders(scope)).folders.missing == {"201"}

    await connector.get_filter_options(FOLDERS, search="bo@acme.test:/Legal")
    located = await connector._locate_chosen_folders(scope)

    assert not located.folders.missing
    assert ("/2.0/folders/201", "8") in _box_reads(world)


async def test_owner_hints_saved_at_the_same_time_are_both_kept(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two folders picked at once: each read-merge-write waits for the other, so neither drops the other's hint."""
    connector = await _connector(db, checkpoints)
    store = connector.config_service
    read = store.get_config

    async def slow_read(*args: object, **kwargs: object) -> object:
        value = await read(*args, **kwargs)
        await asyncio.sleep(0)  # yield: the other save reads before this one writes, unless they are serialized
        return value

    monkeypatch.setattr(store, "get_config", slow_read)

    await asyncio.gather(connector.remember_picked_owner("201", "8"), connector.remember_picked_owner("101", "7"))

    assert await connector._read_chosen_owner_hints({"101", "201"}) == {"101": "7", "201": "8"}


class _CompareAndSetConfig(FakeConfigService):
    """``update_config`` as the store does it: the value is written only if it is still the one read, else read again.
    Another process may write between the read and the write."""

    async def update_config(self, path: str, mutate: object, *, default: object = None, **_: object) -> bool:
        store = self._store_of(path)
        while True:
            read = copy.deepcopy(store.get(path, default))
            await asyncio.sleep(0)
            value = mutate(copy.deepcopy(read))  # type: ignore[operator]
            if value is NO_CHANGE:
                return True
            if store.get(path, default) == read:
                store[path] = value
                return True


async def test_owner_hints_saved_by_two_processes_at_once_are_both_kept(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    """Two processes (each with its own lock) save a hint at once: each change is made to the hints as stored."""
    shared = _CompareAndSetConfig(CONNECTOR_ID, ccg_config(), checkpoints.kv)
    first = await ready_connector(db, checkpoints, config_service=shared)
    second = await ready_connector(db, checkpoints, config_service=shared)

    await asyncio.gather(first.remember_picked_owner("201", "8"), second.remember_picked_owner("101", "7"))

    assert await first._read_chosen_owner_hints({"101", "201"}) == {"101": "7", "201": "8"}


async def test_a_run_keeps_an_owner_hint_a_picker_saved_while_it_ran(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run looks for Legal and cannot find it; meanwhile the picker reads Legal as Bo and saves Bo as its owner. The
    run's save of what it learned keeps that hint, for the next run to read Legal as Bo."""
    connector = await _connector(db, checkpoints)
    scope = BoxScope.from_filters(
        FilterCollection.from_dict({"folder_ids": {"operator": "in", "type": "list", "value": ["201"]}})
    )

    async def not_found_while_the_picker_saves(folder_id: str, *_: object, **__: object) -> None:
        await connector.get_filter_options(FOLDERS, search="bo@acme.test:/Legal")

    monkeypatch.setattr(connector, "_chosen_folder_place", not_found_while_the_picker_saves)

    located = await connector._locate_chosen_folders(scope)

    assert located.folders.missing == {"201"}
    assert await connector._read_chosen_owner_hints({"201"}) == {"201": "8"}


async def test_a_run_does_not_write_its_owner_over_one_a_picker_saved_while_it_ran(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The run reads Legal as Ann; meanwhile the picker saves Bo as its owner. The run's save keeps Bo's hint, which is
    newer than what the run read when it began."""
    connector = await _connector(db, checkpoints)
    scope = BoxScope.from_filters(
        FilterCollection.from_dict({"folder_ids": {"operator": "in", "type": "list", "value": ["201"]}})
    )

    async def found_as_ann_while_the_picker_saves_bo(folder_id: str, *_: object, **__: object) -> None:
        connector._chosen_owner_hints[folder_id] = connector._chosen_folder_owners[folder_id] = "7"
        await connector.remember_picked_owner(folder_id, "8")

    monkeypatch.setattr(connector, "_chosen_folder_place", found_as_ann_while_the_picker_saves_bo)

    await connector._locate_chosen_folders(scope)

    assert await connector._read_chosen_owner_hints({"201"}) == {"201": "8"}


async def test_a_folder_shared_with_the_owner_is_found_at_their_path_and_labelled_with_its_owner(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    world.collaborate("201", "7")
    connector = await _connector(db, checkpoints)

    got = await connector.get_filter_options(FOLDERS, search="ann@acme.test:/Legal")

    assert _options(got) == [("201", "Legal — bo@acme.test")]


async def test_a_path_through_a_folder_not_listed_to_its_end_says_so_rather_than_no_match(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pickers, "_LISTING_PAGE", 1)
    monkeypatch.setattr(pickers, "_MAX_LISTING_PAGES", 1)
    world.add_folder("103", "Archive", owner="7", parent="101")
    world.items["102"] = world.items.pop("102")
    connector = await _connector(db, checkpoints)

    cut = await connector.get_filter_options(FOLDERS, search="ann@acme.test:/Finance/2026")
    ended = await connector.get_filter_options(FOLDERS, search="ann@acme.test:/Nothing")

    assert cut.success and cut.options == [] and cut.message == pickers.PATH_CUT
    assert ended.options == [] and ended.message != pickers.PATH_CUT


@pytest.mark.parametrize("typed", ["[Draft", "app.box.com]/folder/1"])
async def test_text_that_is_no_link_is_searched_as_a_name(
    typed: str, world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    connector = await _connector(db, checkpoints)

    got = await connector.get_filter_options(FOLDERS, search=typed)

    assert got.success
    assert {r.query["query"] for r in world.calls("GET", "/2.0/search")} == {typed}


async def test_a_broken_web_address_is_not_searched_as_a_name(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    connector = await _connector(db, checkpoints)

    got = await connector.get_filter_options(FOLDERS, search="http://[")

    assert got.success and got.options == [] and got.message == NOT_A_FOLDER_LINK
    assert world.calls("GET", "/2.0/search") == []


@pytest.mark.parametrize("typed", ["app.box.com/folder/999", "ann@acme.test:/Finance/2025",
                                   "nobody@acme.test:/Finance", "ann@acme.test:/"])
async def test_what_names_no_folder_answers_no_option(
    typed: str, world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    connector = await _connector(db, checkpoints)

    got = await connector.get_filter_options(FOLDERS, search=typed)

    assert got.success and got.options == [] and not got.has_more


async def test_a_trashed_folder_is_not_offered(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    world.trash("201")
    connector = await _connector(db, checkpoints)

    assert (await connector.get_filter_options(FOLDERS, search="201")).options == []
    assert (await connector.get_filter_options(FOLDERS, search="legal")).options == []


# ---- folders: search --------------------------------------------------------------------------------------------------


async def test_a_name_is_searched_across_the_enterprise(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    world.add_file("501", "Finance report.pdf", owner="7", parent="101")
    connector = await _connector(db, checkpoints)

    got = await connector.get_filter_options(FOLDERS, search="fin")

    assert _options(got) == [("101", "Finance — ann@acme.test")]
    search = world.calls("GET", "/2.0/search")
    assert [(r.query["scope"], r.query["type"], r.as_user) for r in search] == [("enterprise_content", "folder", None)]


async def test_enterprise_search_needs_no_read_of_the_synced_users(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    connector = await _connector(db, checkpoints)
    db.failing.add("get_all_app_users")

    got = await connector.get_filter_options(FOLDERS, search="fin")

    assert _options(got) == [("101", "Finance — ann@acme.test")]


async def test_search_pages_by_offset(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    for n in range(5):
        world.add_folder(f"60{n}", f"Team {n}", owner="8")
    connector = await _connector(db, checkpoints)

    pages = [await connector.get_filter_options(FOLDERS, page=p, limit=2, search="team") for p in (1, 2, 3)]

    assert [[o.id for o in p.options] for p in pages] == [["600", "601"], ["602", "603"], ["604"]]
    assert [p.has_more for p in pages] == [True, True, False]
    assert [r.query["offset"] for r in world.calls("GET", "/2.0/search")] == ["0", "2", "4"]


async def test_no_page_is_offered_past_the_offset_box_searches_to(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Box answers a search at an offset of at most 10,000 (2 here): the page that reaches it offers no next one and
    says to narrow the search, and a page past it asks Box nothing."""
    monkeypatch.setattr(pickers, "_MAX_SEARCH_OFFSET", 2)
    for n in range(5):
        world.add_folder(f"60{n}", f"Team {n}", owner="8")
    connector = await _connector(db, checkpoints)

    pages = [await connector.get_filter_options(FOLDERS, page=p, limit=2, search="team") for p in (1, 2, 3)]

    assert [[o.id for o in p.options] for p in pages] == [["600", "601"], ["602", "603"], []]
    assert [p.has_more for p in pages] == [True, False, False]
    assert pages[1].message == pages[2].message == pickers.SEARCH_CUT
    assert [r.query["offset"] for r in world.calls("GET", "/2.0/search")] == ["0", "2"]


async def test_a_search_paged_in_the_enterprise_is_not_continued_in_another_scope(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    """Page 1 came from the enterprise search; Box refuses it for page 2. Page 2 says to search again rather than
    list another scope's results from offset 2; the search from page 1 then runs as each user."""
    for n in range(5):
        world.add_folder(f"60{n}", f"Team {n}", owner="7")
    connector = await _connector(db, checkpoints)
    first = await connector.get_filter_options(FOLDERS, page=1, limit=2, search="team")
    world.enterprise_search = False

    second = await connector.get_filter_options(FOLDERS, page=2, limit=2, search="team")
    again = await connector.get_filter_options(FOLDERS, page=1, limit=2, search="team")

    assert first.has_more and [o.id for o in first.options] == ["600", "601"]
    assert second.options == [] and not second.has_more and second.message == pickers.SCOPE_CHANGED
    assert [o.id for o in again.options] == ["600", "601"]
    asked = [(r.query["scope"], r.query["offset"]) for r in world.calls("GET", "/2.0/search")]
    assert asked[:2] == [("enterprise_content", "0"), ("enterprise_content", "2")]
    assert set(asked[2:]) == {("user_content", "0")}


async def test_an_enterprise_search_that_answers_again_pages_in_the_enterprise(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    """The enterprise search was refused over an hour ago; page 1 asks it again and it answers. Page 2 is asked of the
    enterprise too, not of the admin at page 2's offset."""
    for n in range(5):
        world.add_folder(f"60{n}", f"Team {n}", owner="7")
    connector = await _connector(db, checkpoints)
    connector._pickers = pickers.BoxFilterPickers(connector)
    connector._pickers._enterprise_refused_at = time.monotonic() - 2 * pickers._SCOPE_RETRY_SECONDS

    first = await connector.get_filter_options(FOLDERS, page=1, limit=2, search="team")
    second = await connector.get_filter_options(FOLDERS, page=2, limit=2, search="team")

    assert [o.id for o in first.options] == ["600", "601"] and [o.id for o in second.options] == ["602", "603"]
    scopes = [r.query["scope"] for r in world.calls("GET", "/2.0/search")]
    assert scopes == ["enterprise_content", "enterprise_content"]


async def test_a_box_failure_is_raised_with_its_status_not_read_as_no_folders(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    connector = await _connector(db, checkpoints)
    world.fail("GET", "/2.0/search", 500, times=10)

    with pytest.raises(PickerCallFailed) as raised:
        await connector.get_filter_options(FOLDERS, search="finance")

    assert raised.value.status == 500


async def test_every_picker_call_is_interactive_and_none_is_bulk(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    connector = await _connector(db, checkpoints)
    before = dict(connector.governor.snapshot()["by_class"])

    await connector.get_filter_options(FOLDERS, search="102")
    await connector.get_filter_options(FOLDERS, search="ann@acme.test:/Finance/2026")
    await connector.get_filter_options(FOLDERS, search="finance")

    after = connector.governor.snapshot()["by_class"]
    grown = {cls: after.get(cls, 0) - before.get(cls, 0) for cls in after}
    assert grown.get("interactive", 0) >= 5
    assert {cls: n for cls, n in grown.items() if cls != "interactive" and n} == {}


async def test_a_400_about_the_request_alone_does_not_turn_enterprise_search_off(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    """Box answers 400 for a bad request too (text it cannot search for): that says nothing about the scope."""
    connector = await _connector(db, checkpoints)
    world.fail("GET", "/2.0/search", 400, query={"scope": "enterprise_content"}, code="bad_request")
    refused = await connector.get_filter_options(FOLDERS, search="finance")
    assert refused.options == [] and refused.message == QUERY_REFUSED

    later = await connector.get_filter_options(FOLDERS, search="legal")

    assert [o.id for o in later.options] == ["201"]
    assert world.calls("GET", "/2.0/search")[-1].query["scope"] == "enterprise_content"


@pytest.mark.parametrize("status", [429, 500, 503])
async def test_the_admins_search_failing_raises_not_no_folders(
    status: int, world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    world.enterprise_search = False
    connector = await _connector(db, checkpoints)
    world.fail("GET", "/2.0/search", status, times=50, as_user="7")

    with pytest.raises(PickerCallFailed) as raised:
        await connector.get_filter_options(FOLDERS, search="finance")

    assert raised.value.status == status


@pytest.mark.parametrize("status", [429, 500, 503])
async def test_a_failed_label_read_fails_the_lookup_not_reports_the_value_missing(
    status: int, world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    world.add_folder("301", "Shared 2026", owner="svc-1")
    connector = await _connector(db, checkpoints)
    world.fail("GET", "/2.0/folders/301", status, times=50)

    with pytest.raises(PickerCallFailed) as raised:
        await connector.get_filter_option_labels(FOLDERS, ["301"])
    with pytest.raises(PickerCallFailed):
        await connector.get_filter_options(FOLDERS, search="app.box.com/folder/301")

    assert raised.value.status == status


async def test_every_label_lookup_and_people_call_is_interactive(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    connector = await _connector(db, checkpoints)
    before = dict(connector.governor.snapshot()["by_class"])

    await connector.get_filter_option_labels(FOLDERS, ["101", "102", "999", "app.box.com/folder/201"])
    await connector.get_filter_option_labels(OWNERS, ["7", "bo@acme.test"])
    await connector.get_filter_options(OWNERS, search="ann")

    after = connector.governor.snapshot()["by_class"]
    grown = {cls: after.get(cls, 0) - before.get(cls, 0) for cls in after}
    assert grown.get("interactive", 0) >= 4
    assert {cls: n for cls, n in grown.items() if cls != "interactive" and n} == {}


# ---- folders: read as every user --------------------------------------------------------------------------------------


def _searched_as(world: FakeBoxApi) -> list[tuple[str, str | None]]:
    return sorted(((r.query["scope"], r.as_user) for r in world.calls("GET", "/2.0/search")), key=str)


async def test_no_text_lists_the_folders_at_the_top_of_every_users_all_files(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    connector = await _connector(db, checkpoints)
    before = len(_box_reads(world))

    got = await connector.get_filter_options(FOLDERS, search="  ")

    assert _options(got) == [("101", "Finance — ann@acme.test"), ("201", "Legal — bo@acme.test")]
    assert got.message is None and not got.has_more
    listed_as = {user for path, user in _box_reads(world)[before:] if path == "/2.0/folders/0/items"}
    assert listed_as == {"7", "8", None}


async def test_no_text_lists_everyone_even_when_the_admin_has_no_box_account(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    db.creator = SimpleNamespace(email="someone-else@acme.test")
    connector = await _connector(db, checkpoints)

    got = await connector.get_filter_options(FOLDERS, search="")

    assert _options(got) == [("101", "Finance — ann@acme.test"), ("201", "Legal — bo@acme.test")]


async def test_no_text_with_no_folder_anywhere_asks_for_some(
    box_api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    box_api.add_user("7", "ann@acme.test", "Ann Lee")
    connector = await _connector(db, checkpoints)

    got = await connector.get_filter_options(FOLDERS, search="")

    assert got.options == [] and got.message == TYPE_MORE


async def test_without_the_enterprise_search_another_users_folder_is_found_by_name(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    world.enterprise_search = False
    connector = await _connector(db, checkpoints)
    db.app_users.clear()

    got = await connector.get_filter_options(FOLDERS, search="legal")

    # Bo's folder: Ann, who set up the connector, cannot see it; read as Bo, it is there.
    assert _options(got) == [("201", "Legal — bo@acme.test")]
    assert ("user_content", "8") in _searched_as(world)


async def test_a_refused_enterprise_search_is_remembered_and_every_user_is_searched(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    world.enterprise_search = False
    connector = await _connector(db, checkpoints)

    first = await connector.get_filter_options(FOLDERS, search="2026")
    again = await connector.get_filter_options(FOLDERS, search="legal")

    assert _options(first) == [("102", "Finance / 2026 — ann@acme.test")]
    assert _options(again) == [("201", "Legal — bo@acme.test")]
    assert _searched_as(world) == sorted(
        [("enterprise_content", None)] + [("user_content", u) for u in ("7", "8", None)] * 2, key=str,
    )


async def test_a_400_that_names_the_scope_turns_enterprise_search_off(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    connector = await _connector(db, checkpoints)
    world.fail("GET", "/2.0/search", 400, query={"scope": "enterprise_content"}, code="invalid_scope")
    await connector.get_filter_options(FOLDERS, search="finance")

    await connector.get_filter_options(FOLDERS, search="legal")

    scopes = [r.query["scope"] for r in world.calls("GET", "/2.0/search")]
    assert scopes.count("enterprise_content") == 1 and scopes[0] == "enterprise_content"


@pytest.mark.parametrize("enterprise", ["hidden", "empty"])
async def test_an_enterprise_search_that_shows_nothing_is_run_as_every_user(
    enterprise: str, world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    world.enterprise_search_hidden = enterprise == "hidden"
    world.enterprise_search_empty = enterprise == "empty"
    connector = await _connector(db, checkpoints)

    got = await connector.get_filter_options(FOLDERS, search="2026")

    assert _options(got) == [("102", "Finance / 2026 — ann@acme.test")]
    assert _searched_as(world) == sorted(
        [("enterprise_content", None)] + [("user_content", u) for u in ("7", "8", None)], key=str,
    )


async def test_the_service_accounts_own_folders_are_searched_too(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    world.enterprise_search = False
    world.add_folder("301", "Shared 2026", owner="svc-1")
    connector = await _connector(db, checkpoints)

    got = await connector.get_filter_options(FOLDERS, search="2026")

    assert _options(got) == [("102", "Finance / 2026 — ann@acme.test"), ("301", "Shared 2026 — svc-1@box.test")]


async def test_a_number_that_is_no_folder_id_is_searched_as_a_name(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    connector = await _connector(db, checkpoints)

    assert _options(await connector.get_filter_options(FOLDERS, search="2026")) == [
        ("102", "Finance / 2026 — ann@acme.test"),
    ]
    assert (await connector.get_filter_options(FOLDERS, search="999")).options == []
    assert {r.query["query"] for r in world.calls("GET", "/2.0/search")} == {"2026", "999"}


# ---- paging: a cursor through every user ------------------------------------------------------------------------------


async def _all_pages(connector: BoxConnector, key: str, search: str | None, limit: int) -> list[list[str]]:
    """Every page the browser would load by scrolling: the first, then one per cursor until there is no more."""
    pages = []
    got = await connector.get_filter_options(key, search=search, limit=limit)
    pages.append([o.id for o in got.options])
    while got.has_more:
        assert got.cursor
        got = await connector.get_filter_options(key, search=search, limit=limit, cursor=got.cursor)
        pages.append([o.id for o in got.options])
        assert len(pages) < 200
    return pages


async def test_owner_options_page_by_boxs_marker_without_overlap(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    for n in range(10, 23):
        world.add_user(str(n), f"user{n}@acme.test", f"User {n}")
    connector = await _connector(db, checkpoints)

    pages = await _all_pages(connector, OWNERS, None, 4)

    everyone = [o for page in pages for o in page]
    assert len(everyone) == len(set(everyone)) == 15
    assert all(len(page) == 4 for page in pages[:-1])
    paged = [r.query for r in world.calls("GET", "/2.0/users") if r.query.get("fields") == "id,name,login"]
    # Pages after the first follow Box's marker, not an offset (Box refuses offsets past 10,000).
    assert all(q.get("usemarker", "").lower() == "true" and "offset" not in q for q in paged)
    assert len([q for q in paged if q.get("marker")]) == len(pages) - 1


async def test_scrolling_with_nothing_typed_reaches_every_users_folders_once(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    for n in range(10, 40):
        world.add_user(str(n), f"user{n}@acme.test", f"User {n}")
        for k in range(3):
            world.add_folder(str(n * 100 + k), f"Folder {k} of {n}", owner=str(n))
        world.add_file(str(n * 100 + 99), "notes.txt", owner=str(n))
    world.add_folder("9000", "Team share", owner="10")
    for n in range(11, 40):
        world.collaborate("9000", str(n))  # in 30 users' All Files: offered once, by its owner
    connector = await _connector(db, checkpoints)

    pages = await _all_pages(connector, FOLDERS, "", 7)

    seen = [o for page in pages for o in page]
    expected = {"101", "201", "9000", *(str(n * 100 + k) for n in range(10, 40) for k in range(3))}
    assert set(seen) == expected and len(seen) == len(expected)
    assert all(len(page) == 7 for page in pages[:-1])


async def test_one_users_many_folders_page_on_inside_that_user(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.connectors.sources.box.pickers as pickers

    monkeypatch.setattr(pickers, "_SEARCH_PAGE", 3)  # Box answers this user's search in several parts
    world.enterprise_search = False
    for k in range(10):
        world.add_folder(str(500 + k), f"Report {k}", owner="8")
    connector = await _connector(db, checkpoints)

    pages = await _all_pages(connector, FOLDERS, "report", 4)

    seen = [o for page in pages for o in page]
    assert sorted(seen) == sorted(str(500 + k) for k in range(10))
    offsets = [r.query.get("offset") for r in world.calls("GET", "/2.0/search") if r.as_user == "8"]
    assert {"0", "3", "6", "9"} <= set(offsets)


async def test_a_page_reads_a_bounded_number_of_users_and_hands_back_a_cursor(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.connectors.sources.box.pickers as pickers

    monkeypatch.setattr(pickers, "_READERS_PER_PAGE", 8)
    world.enterprise_search = False
    for n in range(10, 40):
        world.add_user(str(n), f"user{n}@acme.test", f"User {n}")
    world.add_folder("7777", "Needle", owner="39")  # the last user's: no one before has a match
    connector = await _connector(db, checkpoints)

    first = await connector.get_filter_options(FOLDERS, search="needle", limit=20)

    assert first.options == [] and first.has_more and first.cursor and first.message is None
    pages = await _all_pages(connector, FOLDERS, "needle", 20)
    assert [o for page in pages for o in page] == ["7777"]


async def test_a_cursor_from_another_search_starts_over(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    world.enterprise_search = False
    connector = await _connector(db, checkpoints)
    other = (await connector.get_filter_options(FOLDERS, search="", limit=1)).cursor
    assert other

    got = await connector.get_filter_options(FOLDERS, search="legal", limit=20, cursor=other)
    junk = await connector.get_filter_options(FOLDERS, search="legal", limit=20, cursor="not-a-cursor")

    assert _options(got) == _options(junk) == [("201", "Legal — bo@acme.test")]


async def test_a_folder_owned_outside_the_enterprise_is_offered(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    world.add_user("x1", "guest@partner.test", "Guest")
    world.add_folder("8888", "Partner share", owner="x1")
    world.collaborate("8888", "7")
    world.external_users.add("x1")  # not one of the enterprise's users, so no reader owns it
    connector = await _connector(db, checkpoints)

    got = await connector.get_filter_options(FOLDERS, search="", limit=50)

    assert "8888" in [o.id for o in got.options]


async def test_the_owner_each_listed_folder_is_offered_from_is_kept_for_the_sync(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    """The browser offers a folder from the user who owns it: that owner is kept, so a sync that does not find a chosen
    folder reads it as them alone. One owned by an outside user, offered by a reader who does not own it, is not."""
    world.add_user("x1", "guest@partner.test", "Guest")
    world.add_folder("8888", "Partner share", owner="x1")
    world.collaborate("8888", "7")
    world.external_users.add("x1")
    connector = await _connector(db, checkpoints)

    got = await connector.get_filter_options(FOLDERS, search="", limit=50)

    assert {"101", "201", "8888"} <= {o.id for o in got.options}
    assert await connector._read_browsed_owners() == {"101": "7", "201": "8"}


async def test_the_owner_of_each_folder_a_search_offers_is_kept_for_the_sync(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    connector = await _connector(db, checkpoints)

    got = await connector.get_filter_options(FOLDERS, search="fin")

    assert _options(got) == [("101", "Finance — ann@acme.test")]
    assert await connector._read_browsed_owners() == {"101": "7"}


@pytest.mark.parametrize("enterprise_search", [True, False], ids=["enterprise_search", "each_user_read"])
async def test_a_folder_the_service_account_owns_is_offered_but_its_owner_is_not_kept(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore, enterprise_search: bool,
) -> None:
    """No walk reads the service account's own content, so a folder it owns is offered, but kept as its owner a sync
    would tell it as waiting for that account to sign in to PipesHub, which it never does. It is not kept: a sync that
    does not find the folder tells it as not found."""
    world.add_folder("900", "App files", owner=SERVICE_ACCOUNT_ID)
    world.enterprise_search = enterprise_search
    connector = await _connector(db, checkpoints)

    got = await connector.get_filter_options(FOLDERS, search="App files", limit=50)

    assert "900" in [o.id for o in got.options]
    assert "900" not in await connector._read_browsed_owners()


async def test_while_the_service_account_is_unknown_no_owner_is_kept(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Box does not say who the service account is: an owner offered may be it, so the listing keeps none (only a
    shortcut), and still answers."""
    world.add_folder("900", "App files", owner=SERVICE_ACCOUNT_ID)
    connector = await _connector(db, checkpoints)
    monkeypatch.setattr(connector.data_source, "service_account_id", AsyncMock(return_value=None))

    got = await connector.get_filter_options(FOLDERS, search="App files", limit=50)

    assert "900" in [o.id for o in got.options]
    assert await connector._read_browsed_owners() == {}


async def test_a_folder_offered_again_is_kept_as_the_most_recent(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The kept owners are bounded, the least recently offered dropped first: a folder offered again with the same owner
    is the most recent, so a folder offered after it drops one offered less recently, never it."""
    monkeypatch.setattr(box_connector_module, "_MAX_BROWSED_OWNERS", 3)
    connector = await _connector(db, checkpoints)
    for folder_id in ("a", "b", "c", "a", "d"):
        await connector.remember_browsed_owners({folder_id: "7"})

    assert list(await connector._read_browsed_owners()) == ["c", "a", "d"]


async def test_a_listing_whose_owners_cannot_be_kept_still_answers(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    connector = await _connector(db, checkpoints)

    async def refused(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("graph unavailable")

    monkeypatch.setattr(connector.box_cursor_sync_point, "update_sync_point", refused)

    got = await connector.get_filter_options(FOLDERS, search="")

    assert _options(got) == [("101", "Finance — ann@acme.test"), ("201", "Legal — bo@acme.test")]


async def test_a_page_that_stops_inside_one_users_search_resumes_there(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    world.enterprise_search = False
    for k in range(5):
        world.add_folder(str(600 + k), f"Budget {k}", owner="7")
    connector = await _connector(db, checkpoints)

    pages = await _all_pages(connector, FOLDERS, "budget", 2)

    # Box answers Ann's search at once; the next page resumes inside it, asking Box from an offset it accepts.
    assert pages == [["600", "601"], ["602", "603"], ["604"]]
    assert {r.query.get("offset") for r in world.calls("GET", "/2.0/search") if r.as_user == "7"} == {"0"}


async def test_an_owner_search_pages_by_offset_because_boxs_marker_repeats_under_a_filter(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    for n in range(10, 15):
        world.add_user(str(n), f"dee{n}@acme.test", f"Dee {n}")
    connector = await _connector(db, checkpoints)

    pages = await _all_pages(connector, OWNERS, "dee", 2)

    assert pages == [["10", "11"], ["12", "13"], ["14"]]
    searched = [r.query for r in world.calls("GET", "/2.0/users") if r.query.get("filter_term") == "dee"]
    assert all("usemarker" not in q for q in searched)


async def test_a_cursor_for_one_owner_search_does_not_page_another(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    connector = await _connector(db, checkpoints)
    other = (await connector.get_filter_options(OWNERS, search=None, limit=1)).cursor
    assert other

    got = await connector.get_filter_options(OWNERS, search="bo", limit=5, cursor=other)

    assert _options(got) == [("8", "Bo Kim (bo@acme.test)")]


# Box's marker pages give no total: a full last page cannot be told from a middle one, so it is followed by one
# empty page; a short page is the last.
@pytest.mark.parametrize(("limit", "sizes"), [(1, [1, 1, 1, 0]), (2, [2, 1]), (3, [3, 0]), (20, [3])])
async def test_the_owner_list_ends_on_its_last_page_although_box_names_a_marker_there(
    limit: int, sizes: list[int], world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    world.add_user("10", "dee@acme.test", "Dee Park")
    connector = await _connector(db, checkpoints)

    pages = await _all_pages(connector, OWNERS, None, limit)

    assert [len(page) for page in pages] == sizes
    assert sorted(o for page in pages for o in page) == ["10", "7", "8"]


async def test_a_private_folder_of_a_user_no_sync_has_met_is_found_by_id_and_labelled(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    world.add_user("10", "vee@acme.test", "Vee Gupta")
    world.add_folder("4400", "vee-personal", owner="10")
    world.add_folder("4401", "ssrf", owner="10", parent="4400")
    connector = await _connector(db, checkpoints)

    typed = await connector.get_filter_options(FOLDERS, search="https://app.box.com/folder/4401")
    labels = await connector.get_filter_option_labels(FOLDERS, ["4401", "999999"])

    # No record and no walk name Vee, and neither Ann (the admin) nor the service account can see her folder.
    assert _options(typed) == [("4401", "vee-personal / ssrf — vee@acme.test")]
    assert [(o.id, o.label) for o in labels] == [("4401", "vee-personal / ssrf — vee@acme.test")]
    assert ("/2.0/folders/4401", "10") in _box_reads(world)


# ---- what the search box takes ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("pasted", ["https://app.box.com/s/opn123", "app.box.com/s/opn123?x=1", " https://acme.app.box.com/s/opn123 "])
async def test_a_shared_link_anyone_may_open_is_the_one_option(
    pasted: str, world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    world.shared_links["https://app.box.com/s/opn123"] = ("201", "open")
    world.shared_links["https://acme.app.box.com/s/opn123"] = ("201", "open")
    connector = await _connector(db, checkpoints)

    got = await connector.get_filter_options(FOLDERS, search=pasted)

    assert _options(got) == [("201", "Legal — bo@acme.test")] and got.message is None
    assert world.calls("GET", "/2.0/search") == []


async def test_a_shared_link_for_collaborators_only_is_opened_as_a_user_who_has_the_folder(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    world.shared_links["https://app.box.com/s/bo-only"] = ("201", "collaborators")
    connector = await _connector(db, checkpoints)

    got = await connector.get_filter_options(FOLDERS, search="https://app.box.com/s/bo-only")

    assert _options(got) == [("201", "Legal — bo@acme.test")]
    assert ("/2.0/shared_items", "8") in _box_reads(world)


async def test_a_shared_link_no_one_can_open_says_so(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    connector = await _connector(db, checkpoints)

    got = await connector.get_filter_options(FOLDERS, search="https://app.box.com/s/gone")

    assert got.options == [] and got.message == NOT_FOUND and not got.has_more


async def test_a_link_to_anything_else_is_not_searched_word_by_word(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    connector = await _connector(db, checkpoints)

    got = await connector.get_filter_options(FOLDERS, search="https://example.com/finance/2026")

    assert got.options == [] and got.message == NOT_A_FOLDER_LINK
    assert world.calls("GET", "/2.0/search") == []


async def test_capital_and_or_not_are_searched_as_words_not_box_operators(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    world.enterprise_search = False
    world.add_folder("301", "Not Legal", owner="8")
    connector = await _connector(db, checkpoints)

    got = await connector.get_filter_options(FOLDERS, search="NOT Legal")

    assert _options(got) == [("301", "Not Legal — bo@acme.test")]
    assert {r.query["query"] for r in world.calls("GET", "/2.0/search")} == {"not Legal"}


async def test_a_search_box_refuses_says_so_instead_of_failing(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    world.enterprise_search = False
    world.fail("GET", "/2.0/search", 400, times=20, code="bad_request")
    connector = await _connector(db, checkpoints)

    got = await connector.get_filter_options(FOLDERS, search="finance")

    assert got.success and got.options == [] and got.message == QUERY_REFUSED


async def test_a_folder_whose_owner_cannot_be_read_as_is_offered_by_those_who_have_it(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    world.add_user("12", "gone@acme.test", "Gone User")
    world.listed_as["12"] = "inactive"  # not read as: the sync does not walk them either
    world.add_folder("1200", "Handover", owner="12")
    world.collaborate("1200", "7")
    world.collaborate("1200", "8")
    connector = await _connector(db, checkpoints)

    listed = [o for page in await _all_pages(connector, FOLDERS, "", 50) for o in page]
    searched = [o for page in await _all_pages(connector, FOLDERS, "handover", 50) for o in page]

    assert "1200" in listed and "1200" in searched


async def test_a_search_that_matches_nothing_carries_no_hint(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    world.enterprise_search = False
    connector = await _connector(db, checkpoints)

    got = await connector.get_filter_options(FOLDERS, search="zzzz-nothing")

    # The picker says "no results" for a search; the hint to type is for an empty listing.
    assert got.options == [] and got.message is None and not got.has_more

