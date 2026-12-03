"""The Box folder and owner pickers (``BoxConnector.get_filter_options``, ``box/pickers.py``).

The real connector, ``BoxDataSource`` and Box SDK run over ``FakeBoxApi``; the graph is ``FakeBoxRecordsDb``. Ann (7)
owns Finance / 2026 (101 / 102); Bo (8) owns Legal (201). Ann set up the connector.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from box_behaviour_fakes import (
    CONNECTOR_ID,
    FakeBoxApi,
    FakeBoxRecordsDb,
    FakeCheckpointStore,
    ready_connector,
)

from app.config.constants.arangodb import Connectors
from app.connectors.core.registry.filters import FilterCollection, SyncFilterKey
from app.connectors.sources.box import pickers
from app.connectors.sources.box.pickers import TYPE_MORE, PickerCallFailed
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


async def test_owner_options_are_the_synced_users_matched_on_name_login_or_id_with_no_box_call(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    connector = await _connector(db, checkpoints)
    before = len(_box_reads(world))

    everyone = await connector.get_filter_options(OWNERS, search=None)
    by_name = await connector.get_filter_options(OWNERS, search="  kim ")
    by_login = await connector.get_filter_options(OWNERS, search="ANN@acme")
    by_id = await connector.get_filter_options(OWNERS, search="9")

    assert _options(everyone) == [("7", "Ann Lee (ann@acme.test)"), ("8", "Bo Kim (Bo@Acme.test)"), ("9", "cy@acme.test")]
    assert _options(by_name) == [("8", "Bo Kim (Bo@Acme.test)")]
    assert _options(by_login) == [("7", "Ann Lee (ann@acme.test)")]
    assert _options(by_id) == [("9", "cy@acme.test")]
    assert len(_box_reads(world)) == before


async def test_owner_options_page_without_overlap(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    connector = await _connector(db, checkpoints)

    first = await connector.get_filter_options(OWNERS, page=1, limit=2)
    second = await connector.get_filter_options(OWNERS, page=2, limit=2)

    assert [o.id for o in first.options] == ["7", "8"] and first.has_more
    assert [o.id for o in second.options] == ["9"] and not second.has_more


async def test_owner_options_raise_when_the_graph_cannot_answer(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    connector = await _connector(db, checkpoints)
    db.failing.add("get_all_app_users")

    with pytest.raises(RuntimeError, match="database unavailable"):
        await connector.get_filter_options(OWNERS)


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
    picker read it as Bo by Bo's path: the run reads it as Bo too, and finds it."""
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


@pytest.mark.parametrize("typed", ["[Draft", "http://[", "app.box.com]/folder/1"])
async def test_text_that_is_no_link_is_searched_as_a_name(
    typed: str, world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    connector = await _connector(db, checkpoints)

    got = await connector.get_filter_options(FOLDERS, search=typed)

    assert got.success
    assert [r.query["query"] for r in world.calls("GET", "/2.0/search")] == [typed]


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


async def test_no_text_asks_for_some_and_calls_nothing(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    connector = await _connector(db, checkpoints)
    before = len(_box_reads(world))

    got = await connector.get_filter_options(FOLDERS, search="  ")

    assert got.options == [] and got.message == TYPE_MORE
    assert len(_box_reads(world)) == before


async def test_a_number_that_is_no_folder_id_is_searched_as_a_name(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    connector = await _connector(db, checkpoints)

    assert _options(await connector.get_filter_options(FOLDERS, search="2026")) == [
        ("102", "Finance / 2026 — ann@acme.test"),
    ]
    assert (await connector.get_filter_options(FOLDERS, search="999")).options == []
    assert [r.query["query"] for r in world.calls("GET", "/2.0/search")] == ["2026", "999"]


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


async def test_search_refused_for_the_enterprise_searches_as_the_connectors_admin(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    world.enterprise_search = False
    connector = await _connector(db, checkpoints)

    first = await connector.get_filter_options(FOLDERS, search="2026")
    again = await connector.get_filter_options(FOLDERS, search="legal")

    assert _options(first) == [("102", "Finance / 2026 — ann@acme.test")]
    assert again.options == []  # Bo's folder: Ann cannot see it, nor can the service account
    asked = [(r.query["scope"], r.as_user) for r in world.calls("GET", "/2.0/search")]
    # The refusal is remembered: the second search does not ask for the enterprise again. An answer with no hits is
    # an answer: the service account is asked only when the admin's search cannot be made.
    assert asked == [("enterprise_content", None), ("user_content", "7"), ("user_content", "7")]


async def test_enterprise_search_needs_no_read_of_the_synced_users(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    connector = await _connector(db, checkpoints)
    db.failing.add("get_all_app_users")

    got = await connector.get_filter_options(FOLDERS, search="fin")

    assert _options(got) == [("101", "Finance — ann@acme.test")]


async def test_with_no_admin_account_search_falls_back_to_the_service_account(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    world.enterprise_search = False
    world.add_folder("301", "Shared 2026", owner="svc-1")
    db.creator = SimpleNamespace(email="someone-else@acme.test")
    connector = await _connector(db, checkpoints)

    got = await connector.get_filter_options(FOLDERS, search="2026")

    assert _options(got) == [("301", "Shared 2026 — svc-1@box.test")]
    assert [(r.query["scope"], r.as_user) for r in world.calls("GET", "/2.0/search")] == [
        ("enterprise_content", None), ("user_content", None),
    ]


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
    list the admin's results from offset 2; the search from page 1 then runs as the admin."""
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
    assert asked == [("enterprise_content", "0"), ("enterprise_content", "2"), ("user_content", "0")]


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
    """Box answers 400 for a bad request too (an offset past what it pages to): that says nothing about the scope."""
    connector = await _connector(db, checkpoints)
    world.fail("GET", "/2.0/search", 400, query={"scope": "enterprise_content"}, code="bad_request")
    with pytest.raises(PickerCallFailed) as raised:
        await connector.get_filter_options(FOLDERS, search="finance")
    assert raised.value.status == 400

    later = await connector.get_filter_options(FOLDERS, search="legal")

    assert [o.id for o in later.options] == ["201"]
    assert world.calls("GET", "/2.0/search")[-1].query["scope"] == "enterprise_content"


async def test_a_400_that_names_the_scope_turns_enterprise_search_off(
    world: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore,
) -> None:
    connector = await _connector(db, checkpoints)
    world.fail("GET", "/2.0/search", 400, query={"scope": "enterprise_content"}, code="invalid_scope")
    await connector.get_filter_options(FOLDERS, search="finance")

    await connector.get_filter_options(FOLDERS, search="legal")

    assert [r.query["scope"] for r in world.calls("GET", "/2.0/search")] == [
        "enterprise_content", "user_content", "user_content",
    ]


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
