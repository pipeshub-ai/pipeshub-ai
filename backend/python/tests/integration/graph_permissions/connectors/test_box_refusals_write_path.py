"""An account Box will not let the app act as, in a full sync written by the real processor and unlinked by the platform's
own rule (``test_box_walk_write_path.BoxWorld.platform_full_sync``).

The rest of Box is read, so the full sync is complete and its unlink runs. What only that account reads is kept for it
alone (``BoxConnector._keep_for_refused_accounts``): its drive and its grant on it, its own content, and what others share
with it; every other grant on that goes, and what left a folder others read stops inheriting from it. The cases of
``test_box_refusals_behaviour.py`` on the stores, where a drive the run did not note loses its links, inheritance is
written with a record, and a record written again without its owner loses that link.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.config.constants.arangodb import CollectionNames, Connectors
from app.connectors.sources.box import governor
from app.sources.client.box import box as box_client

from ..write_path_support import ORG, TS, _seed_app, _suffix
from .test_box_walk_write_path import (  # noqa: F401
    BoxWorld,
    FakeBoxApi,
    VirtualClock,
    move_across_owners,
    no_full_sync_retry_owed,
)

pytestmark = pytest.mark.integration

EVERYONE = ["ann", "bob", "cid", "dan"]


@pytest.fixture
async def box(backend: Any, monkeypatch: pytest.MonkeyPatch) -> BoxWorld:  # noqa: ANN401
    api = FakeBoxApi()
    monkeypatch.setattr(box_client, "HTTPAdapter", lambda **_pool: api)
    clock = VirtualClock()
    monkeypatch.setattr(governor, "default_clock", lambda: clock)
    connector_id = f"box-{_suffix()}"
    await _seed_app(backend, connector_id, name="Box", app_type=Connectors.BOX.value, app_group="Box")
    return BoxWorld(backend, api, connector_id, clock)


def refuse(api: FakeBoxApi, how: str) -> None:
    if how == "401":
        api.refuse_as_user.add("u-dan")
    else:
        api.refuse_content("terms_of_service_required", 400, as_user="u-dan")


def unshare(api: FakeBoxApi, item_id: str, name: str) -> None:
    api.collaborations[item_id] = [c for c in api.collaborations[item_id] if c["accessible_by"]["id"] != f"u-{name}"]


async def company(box: BoxWorld) -> list[str]:
    """ann's Docs (bob reads it) holds plan.txt. dan's Shared (bob reads it) holds a.txt and Inner, which holds b.txt;
    dan's Private holds c.txt. A partner's Deal, shared with dan and bob, holds d.txt."""
    api = box.api
    api.reports_has_collaborations = True
    for name in EVERYONE:
        await box.account(name)
    api.add_user("x-pat", "pat@partner.test", "Pat")
    api.external_users.add("x-pat")
    api.refuse_as_user.add("x-pat")
    for folder, name, owner, parent in (
        ("docs", "Docs", "u-ann", "0"), ("shared", "Shared", "u-dan", "0"), ("inner", "Inner", "u-dan", "shared"),
        ("private", "Private", "u-dan", "0"), ("deal", "Deal", "x-pat", "0"),
    ):
        api.add_folder(folder, name, owner, parent=parent)
    for file, owner, parent in (
        ("plan", "u-ann", "docs"), ("a", "u-dan", "shared"), ("b", "u-dan", "inner"), ("c", "u-dan", "private"), ("d", "x-pat", "deal"),
    ):
        api.add_file(file, f"{file}.txt", owner, parent=parent)
    for item in ("docs", "shared", "deal"):
        api.collaborate(item, "u-bob")
    api.collaborate("deal", "u-dan")
    return ["docs", "plan", "shared", "a", "inner", "b", "private", "c", "deal", "d"]


async def owners(box: BoxWorld, external_id: str) -> set[str]:
    """The emails of the stored owners of a record."""
    provider, record_id = box.backend.provider, await box.record_id(external_id)
    found = set()
    for edge in await provider.get_edges_from_node(
        f"{CollectionNames.RECORDS.value}/{record_id}", CollectionNames.ENTITY_RELATIONS.value,
    ) or []:
        if edge.get("edgeType") != "OWNED_BY":
            continue
        collection, _, key = (edge.get("_to") or "").partition("/")
        collection, key = edge.get("to_collection") or collection, edge.get("to_id") or key
        found.add((await provider.get_document(key, collection) or {}).get("email"))
    return found


@pytest.mark.parametrize("how", ["401", "terms to accept"])
async def test_a_refused_account_keeps_what_it_reads_and_nobody_else_keeps_more_than_box_shows(box: BoxWorld, how: str) -> None:
    """While Box refuses dan, with no event for any of it: ann ends bob's share of Docs, dan moves a.txt and Inner out of
    Shared to the top, and the partner ends bob's share of Deal. The full sync is complete: bob loses all of that, and dan
    loses nothing."""
    everything = await company(box)
    connector = await box.connector()
    assert (await box.complete_full_sync(connector))[-1] and await box.differences(EVERYONE, everything) == {}
    stored = await box.record_ids(everything)
    api = box.api
    refuse(api, how)
    unshare(api, "docs", "bob")
    unshare(api, "deal", "bob")
    api.items["a"]["parent"] = api.items["inner"]["parent"] = "0"

    assert (await box.complete_full_sync(connector))[-1]

    assert await box.differences(EVERYONE, everything) == {}
    assert await box.record_ids(everything) == stored
    # The hide step finds an account's content by its stored owner, so writing a record again must not lose that.
    assert await owners(box, "a") == {box.emails["dan"]} == await owners(box, "c")


async def test_a_refused_account_that_then_leaves_is_hidden_and_withdrawn(box: BoxWorld) -> None:
    everything = await company(box)
    connector = await box.connector()
    await box.complete_full_sync(connector)
    refuse(box.api, "terms to accept")
    box.api.items["a"]["parent"] = "0"
    await box.complete_full_sync(connector)
    box.api.set_status("u-dan", "inactive")

    await box.sync(connector)

    assert await box.reads("dan", everything) == set()
    assert await box.reads("bob", ["shared", "a", "inner", "b", "c"]) == set()


async def test_once_box_allows_it_the_account_is_read_again(box: BoxWorld) -> None:
    everything = await company(box)
    connector = await box.connector()
    await box.complete_full_sync(connector)
    api = box.api
    refuse(api, "terms to accept")
    api.items["a"]["parent"] = "0"
    await box.complete_full_sync(connector)
    api.add_file("e", "e.txt", "u-dan", parent="private")
    api.collaborate("private", "u-cid")
    await box.complete_full_sync(connector)
    api.allow_content()

    for _ in range(4):
        await box.sync(connector)

    assert await box.differences(EVERYONE, [*everything, "e"]) == {}


@pytest.mark.parametrize("cat", ["usable", "a 401 As-User", "terms to accept"])
async def test_an_account_box_refuses_does_not_keep_an_over_share_that_has_nothing_to_do_with_it(box: BoxWorld, cat: str) -> None:
    """report.txt moves into the folder of an owner whose content Box hides, while the event position is lost, so only a
    full sync's unlink ends what ann and bob read. cat, who has no part in it, is let in by Box, or refused."""
    api = box.api
    api.reports_has_collaborations = True
    for name in ("ann", "bob", "cat"):
        await box.account(name)
    await box.account("gil", member=False)
    api.set_status("u-gil", "inactive")
    api.add_folder("docs", "Docs", "u-ann")
    api.add_file("report", "report.txt", "u-ann", parent="docs")
    api.collaborate("docs", "u-bob")
    api.add_folder("gils", "Gil's", "u-gil")
    api.add_file("cats", "cats.txt", "u-cat")
    connector = await box.connector()
    await box.sync(connector)
    move_across_owners(api, "report", "gils")
    if cat == "a 401 As-User":
        api.refuse_as_user.add("u-cat")
    elif cat != "usable":
        api.refuse_content("terms_of_service_required", 400, as_user="u-cat")
    await box.sync(connector, walk=True)
    assert "report" in await box.reads("ann", ["report"]), "a walk ended it already: the case shows nothing"

    assert await box.complete_full_sync(connector) == [True]

    assert await box.differences(["ann", "bob", "cat"], ["docs", "report", "cats"]) == {}


@pytest.mark.parametrize("closed", ["inner", "deep"], ids=["the folder", "a folder in it"])
async def test_a_folder_closed_to_the_app_goes_to_another_owner_with_what_is_stored_in_it(box: BoxWorld, closed: str) -> None:
    """Inner moves from dan's Shared, which bob reads, into a folder of cid's. A company policy has closed it to the app since the
    first sync, or Deep in it: Box shows it and does not list it. All that is stored in it changes hands in that run."""
    api = box.api
    everything = [*await company(box), "deep", "e", "cids"]
    api.add_folder("deep", "Deep", "u-dan", parent="inner")
    api.add_file("e", "e.txt", "u-dan", parent="deep")
    api.add_folder("cids", "Cid's", "u-cid")
    connector = await box.connector()
    await box.sync(connector)
    assert {"inner", "b", "deep", "e"} <= await box.reads("bob", everything)
    api.fail("GET", f"/2.0/folders/{closed}/items", 403, times=1000, code="forbidden_by_policy")
    move_across_owners(api, "inner", "cids")
    api.add_event("MOVE", {
        "item_type": "folder", "item_id": "inner", "item_name": "Inner", "parent": {"type": "folder", "id": "cids"},
        "owned_by": {"type": "user", "id": "u-cid", "login": box.emails["cid"]},
    }, created_by={"type": "user", "id": "u-dan", "login": box.emails["dan"]})

    await box.sync(connector)

    assert await box.differences(EVERYONE, everything) == {}
    assert await owners(box, "e") == {box.emails["cid"]}


@pytest.mark.parametrize("owner,shut", [
    ("a partner", "terms"), ("someone who left", "inner"), ("someone Box refuses", "inner"), ("someone Box refuses", "shared"),
])
async def test_a_full_sync_keeps_what_people_still_open_in_a_closed_folder(box: BoxWorld, owner: str, shut: str) -> None:
    """Inner in dan's Shared, Shared itself, or Terms in a partner's Deal, is closed to the app: Box shows it and does not list it, and
    answers for each file in it. bob reads Shared and Deal. old.txt, in it, is deleted before an admin's full sync."""
    api = box.api
    everything = [*await company(box), "terms", "e", "old"]
    api.add_folder("terms", "Terms", "x-pat", parent="deal")
    api.add_file("e", "e.txt", "x-pat", parent="terms")
    api.add_file("old", "old.txt", api.items[shut]["owner"], parent=shut)
    connector = await box.connector()
    await box.sync(connector)
    if owner == "someone who left":
        api.set_status("u-dan", "inactive", keep_available=True)
        await box.sync(connector)
    elif owner == "someone Box refuses":
        refuse(api, "terms to accept")
    api.fail("GET", f"/2.0/folders/{shut}/items", 403, times=1000, code="forbidden_by_policy")
    api.trash("old")

    for _ in range(2):
        assert await box.platform_full_sync(connector)
        # What only dan could say is kept for dan alone.
        assert await box.differences(["ann", "bob", "cid"], everything) == {}
        await box.sync(connector)
        assert await box.differences(["ann", "bob", "cid"], everything) == {}
    assert {"e" if owner == "a partner" else "b"} <= await box.reads("bob", everything)


@pytest.mark.parametrize("goes", ["f.txt", "Kit, with k.txt in it"])
@pytest.mark.parametrize("owner", ["a partner", "someone who left", "someone Box refuses"])
async def test_what_goes_from_an_open_folder_into_a_closed_one_keeps_its_readers(box: BoxWorld, owner: str, goes: str) -> None:
    """bob reads a partner's Deal, or dan's Shared. Open, in it, holds f.txt and Kit, and one of them goes into Shut, in it too, which is
    closed to the app, in the hour before an admin's full sync."""
    api = box.api
    everything = [*await company(box), "open", "shut", "kit", "f", "k"]
    share = "deal" if owner == "a partner" else "shared"
    who = api.items[share]["owner"]
    for folder, above in (("open", share), ("shut", share), ("kit", "open")):
        api.add_folder(folder, folder.title(), who, parent=above)
    api.add_file("f", "f.txt", who, parent="open")
    api.add_file("k", "k.txt", who, parent="kit")
    connector = await box.connector()
    await box.sync(connector)
    if owner == "someone who left":
        api.set_status("u-dan", "inactive", keep_available=True)
        await box.sync(connector)
    elif owner == "someone Box refuses":
        refuse(api, "terms to accept")
    api.fail("GET", "/2.0/folders/shut/items", 403, times=1000, code="forbidden_by_policy")
    api.items["f" if goes == "f.txt" else "kit"]["parent"] = "shut"

    for _ in range(2):
        assert await box.platform_full_sync(connector)
        assert await box.differences(["ann", "bob", "cid"], everything) == {} and {"f", "k"} <= await box.reads("bob", everything)
        await box.sync(connector)
        assert await box.differences(["ann", "bob", "cid"], everything) == {}


@pytest.mark.parametrize("drafts", ["is deleted", "stays, and ann has a share on it"])
@pytest.mark.parametrize("goes", ["up into it", "into Final, in it"])
@pytest.mark.parametrize("owner", ["a partner", "someone who left"])
async def test_what_moves_inside_a_closed_folder_is_where_its_readers_see_it(box: BoxWorld, owner: str, goes: str, drafts: str) -> None:
    """Terms in a partner's Deal, or Inner in dan's Shared, is closed to the app, and bob reads it. It holds Drafts and Final. f.txt
    leaves Drafts in the hour before an admin's full sync, and Drafts is deleted, or ann opens it by a share that no list shows."""
    api = box.api
    everything = [*await company(box), "terms", "drafts", "final", "f"]
    api.add_folder("terms", "Terms", "x-pat", parent="deal")
    closed = "terms" if owner == "a partner" else "inner"
    who = api.items[closed]["owner"]
    api.add_folder("drafts", "Drafts", who, parent=closed)
    api.add_folder("final", "Final", who, parent=closed)
    api.add_file("f", "f.txt", who, parent="drafts")
    if drafts.startswith("stays"):
        api.collaborate("drafts", "u-ann", access_only=True)
    connector = await box.connector()
    await box.sync(connector)
    if owner == "someone who left":
        api.set_status("u-dan", "inactive", keep_available=True)
        await box.sync(connector)
    api.fail("GET", f"/2.0/folders/{closed}/items", 403, times=1000, code="forbidden_by_policy")
    api.items["f"]["parent"] = closed if goes == "up into it" else "final"
    if drafts == "is deleted":
        api.trash("drafts")

    for _ in range(2):
        assert await box.platform_full_sync(connector)
        assert await box.differences(["ann", "bob", "cid"], everything) == {} and "f" in await box.reads("bob", everything)
        await box.sync(connector)
        assert await box.differences(["ann", "bob", "cid"], everything) == {}


ANNS = ["800", "900", "1000", "1200", "1300", "901", "1001", "1201", "1301"]
NEW = ["1002", "1400", "1401"]


async def anns_team(box: BoxWorld, owner: str, *, read: bool, **chosen: Any) -> tuple[Any, Any]:  # noqa: ANN401
    """ann's Top holds Dept, that Team, and that Part; her Private lies beside Top. hal works in Team. Neither uses PipesHub, so the store holds no more of Dept than
    a stand-in for the folder that Team is in, and nothing of Top. ``read``: bob has Team. The connector under this folder filter, after two syncs, and what
    keeps the app from asking ann."""
    api = box.api
    api.reports_has_collaborations = True
    for name in ("bob", "eve"):
        await box.account(name)
    for name in ("ann", "gil", "hal"):
        await box.account(name, member=False)
    for folder, name, parent in (("800", "Top", "0"), ("900", "Dept", "800"), ("1000", "Team", "900"), ("1200", "Part", "1000"), ("1300", "Private", "0")):
        api.add_folder(folder, name, "u-ann", parent=parent)
    for file, parent in (("901", "900"), ("1001", "1000"), ("1201", "1200"), ("1301", "1300")):
        api.add_file(file, f"{file}.txt", "u-ann", parent=parent)
    api.collaborate("1000", "u-hal", role="editor")
    api.collaborate("1000", "u-gil")
    if read:
        api.collaborate("1000", "u-bob")
    if owner == "a partner":
        api.external_users.add("u-ann")
        api.refuse_as_user.add("u-ann")
    connector = await box.connector()
    connector.config_service.config["filters"] = {"sync": {"values": {"folder_ids": {"type": "list", **chosen}}}, "indexing": {"values": {}}}
    assert (await box.complete_full_sync(connector))[-1]
    await box.sync(connector)
    return connector, {
        "a partner": lambda: None,
        "someone who left": lambda: api.set_status("u-ann", "inactive", keep_available=True),
        "someone Box refuses": lambda: api.refuse_content("terms_of_service_required", 400, as_user="u-ann"),
    }[owner]


def puts(api: FakeBoxApi, item_id: str, folder: str, *, kind: str = "file") -> None:
    """hal puts something new into a folder of ann's."""
    (api.add_folder if kind == "folder" else api.add_file)(item_id, f"new {item_id}", "u-ann", parent=folder)
    source = {"item_type": kind, "item_id": item_id, "item_name": f"new {item_id}", "owned_by": {"type": "user", "id": "u-ann", "login": api.users["u-ann"]["login"]},
              "parent": {"type": "folder", "id": folder}}
    api.add_event("UPLOAD", source, created_by={"type": "user", "id": "u-hal", "login": api.users["u-hal"]["login"]})


async def starts_to_use_pipeshub(box: BoxWorld, name: str) -> None:
    """The person whom a sync stored for the address becomes an active member, as the event of a new user does it."""
    provider = box.backend.provider
    stored = await provider.get_user_by_email(box.emails[name], org_id=ORG, raise_on_error=True)
    member = {"_key": stored.id, "userId": stored.id, "email": box.emails[name], "orgId": ORG, "fullName": name, "isActive": True, "updatedAtTimestamp": TS}
    await provider.batch_upsert_nodes([member], collection=CollectionNames.USERS.value)
    await provider.batch_create_edges(
        [{"from_id": stored.id, "from_collection": CollectionNames.USERS.value, "to_id": ORG, "to_collection": CollectionNames.ORGS.value,
          "entityType": "ORGANIZATION", "createdAtTimestamp": TS, "updatedAtTimestamp": TS}],
        collection=CollectionNames.BELONGS_TO.value,
    )
    box.members[name] = stored.id


@pytest.mark.parametrize("owner", ["a partner", "someone who left", "someone Box refuses"])
async def test_what_is_new_lies_where_its_folder_is_stored_when_its_owner_cannot_be_asked(box: BoxWorld, owner: str) -> None:
    """Private is left out. hal puts a file into Team, and a folder with a file in it: bob reads them after the next sync, and a full sync changes nothing."""
    connector, happens = await anns_team(box, owner, read=True, operator="not_in", value=["1300"])
    assert await box.differences(["bob"], ANNS) == {}
    happens()
    puts(box.api, "1002", "1000")
    puts(box.api, "1400", "1000", kind="folder")
    puts(box.api, "1401", "1400")

    await box.sync(connector)

    assert await box.differences(["bob"], [*ANNS, *NEW]) == {}
    await box.complete_full_sync(connector)
    assert await box.differences(["bob"], [*ANNS, *NEW]) == {} and "1301" not in await box.record_ids(ANNS)


@pytest.mark.parametrize("owner", ["someone who left", "someone Box refuses"])
async def test_a_stand_in_for_the_folder_above_does_not_say_what_lies_above_it(box: BoxWorld, owner: str) -> None:
    """Top is chosen, and nothing that is stored says that Team lies in it. Whoever left never will: the file is dropped, as in a full sync. Whom Box refuses
    says it later: the file waits for them."""
    connector, happens = await anns_team(box, owner, read=True, operator="in", value=["800"])
    assert await box.reads("bob", ANNS) == {"1000", "1001", "1200", "1201"}
    happens()
    puts(box.api, "1002", "1000")
    for _ in range(2):
        await box.sync(connector)
    assert await box.record_ids(NEW) == {} and await box.reads("bob", ANNS) == {"1000", "1001", "1200", "1201"}
    box.api.allow_content()

    await box.sync(connector)

    assert await box.reads("bob", NEW) == ({"1002"} if owner == "someone Box refuses" else set())


@pytest.mark.parametrize("way", ["a share", "gil starts to use PipesHub"])
@pytest.mark.parametrize(("operator", "named"), [("not_in", "1300"), ("in", "900")], ids=["Private is left out", "Dept is chosen"])
async def test_who_gets_a_folder_while_box_refuses_its_owner(box: BoxWorld, operator: str, named: str, way: str) -> None:
    """Nobody had Team, which lies in Dept, or Inner, which lies in Private. "Not in" takes both in, and Inner goes with the next full sync. "In" waits for ann, who does not use PipesHub:
    then Team is there with all that is in it, and nothing of Inner. (Of the folders above Team the store holds stand-ins, as after every full sync.)"""
    connector, happens = await anns_team(box, "someone Box refuses", read=False, operator=operator, value=[named])
    api = box.api
    api.add_folder("1310", "Inner", "u-ann", parent="1300")
    api.add_file("1311", "inner.txt", "u-ann", parent="1310")
    who = "eve" if way == "a share" else "gil"
    happens()
    for folder in ("1000", "1310"):
        if who == "eve" or folder == "1310":
            api.collaborate(folder, f"u-{who}")
        if who == "eve":
            source = {"folder_id": folder, "folder_name": folder, "user_id": "u-eve", "user_name": "Eve", "owned_by": {"type": "user", "id": "u-ann"}}
            api.add_event("COLLABORATION_ACCEPT", source, created_by={"type": "user", "id": "u-hal"}, additional_details={"role": "Viewer"})
    if who == "gil":
        await starts_to_use_pipeshub(box, "gil")

    for _ in range(2):
        await box.sync(connector)

    everything, team = ["901", "1000", "1001", "1200", "1201", "1300", "1301", "1310", "1311"], {"1000", "1001", "1200", "1201"}
    taken_in = team | {"1310", "1311"} if operator == "not_in" else set()
    assert await box.reads(who, everything) == set(await box.record_ids(everything)) == taken_in
    api.allow_content()
    for _ in range(5):
        await box.sync(connector)
    assert await box.reads(who, everything) == set(await box.record_ids(everything)) == taken_in | team
    assert (await box.complete_full_sync(connector))[-1]
    assert await box.reads(who, everything) == set(await box.record_ids(everything)) == team


@pytest.mark.parametrize("left_out", [[], ["1300"]], ids=["no filter", "Private is left out"])
async def test_a_full_sync_while_box_refuses_an_owner_stores_nothing_that_only_they_see(box: BoxWorld, left_out: list[str]) -> None:
    """ann does not use PipesHub, so her account is not read once Box allows it: the store goes on holding what bob sees of hers, and no more."""
    connector, happens = await anns_team(box, "someone Box refuses", read=True, operator="not_in", value=left_out)
    before = set(await box.record_ids(ANNS))
    happens()
    assert (await box.complete_full_sync(connector))[-1]
    box.api.allow_content()

    for _ in range(5):
        await box.sync(connector)

    assert set(await box.record_ids(ANNS)) == before and not before & {"901", "1300", "1301"}
    assert await box.differences(["bob"], ANNS) == {}


async def test_whose_the_filters_folder_is_outlives_a_full_sync(box: BoxWorld) -> None:
    """Cat's folder is left out by an ID that was typed in, so only a walk can tell whose it is. A full sync drops what earlier runs kept, but not that: what ann, whom Box refuses,
    has shared since is there in the same sync, as no folder of the filter is hers."""
    await box.account("cat")
    box.api.add_folder("1700", "Cat's", "u-cat")
    connector, happens = await anns_team(box, "someone Box refuses", read=True, operator="not_in", value=["1700"])
    happens()
    box.api.add_folder("700", "New", "u-ann")
    box.api.add_file("701", "new.txt", "u-ann", parent="700")
    box.api.collaborate("700", "u-bob")

    assert (await box.complete_full_sync(connector))[-1]

    assert await box.differences(["bob"], [*ANNS, "700", "701"]) == {} and await box.record_ids(["1700"]) == {}


async def test_a_filter_set_while_box_refuses_an_owner_applies_once_they_can_be_asked(box: BoxWorld) -> None:
    """eve has Inner, which lies in ann's Private, and nothing that is stored says so. Private is left out now. bob goes on reading Team all the while."""
    api = box.api
    connector, happens = await anns_team(box, "someone Box refuses", read=True, operator="not_in", value=[])
    api.add_folder("1310", "Inner", "u-ann", parent="1300")
    api.add_file("1311", "inner.txt", "u-ann", parent="1310")
    api.collaborate("1310", "u-eve")
    assert (await box.complete_full_sync(connector))[-1]
    assert await box.reads("eve", ["1310", "1311"]) == {"1310", "1311"}
    happens()
    connector.config_service.config["filters"] = {"sync": {"values": {"folder_ids": {"type": "list", "operator": "not_in", "value": ["1300"]}}}, "indexing": {"values": {}}}
    team = {"1000", "1001", "1200", "1201"}
    for _ in range(2):
        await box.sync(connector)
        assert await box.reads("bob", ANNS) == team
    api.allow_content()

    for _ in range(5):
        await box.sync(connector)
        assert await box.reads("bob", ANNS) == team

    assert await box.reads("eve", ["1310", "1311"]) == set() and await box.record_ids(["1310", "1311"]) == {}


@pytest.mark.parametrize("first", ["u-ann", "u-cat"], ids=["ann first", "cat first"])
async def test_nothing_goes_when_two_owners_come_back_one_after_the_other(box: BoxWorld, first: str) -> None:
    """Box refuses ann and cat when a filter is set that names a folder of each. The walk that follows finds nobody to ask where Team lies and puts it at the top. The filter applies once
    both can be asked, and bob goes on reading all the while."""
    api = box.api
    await box.account("cat")
    api.add_folder("1700", "Cat's", "u-cat")
    api.add_file("1701", "1701.txt", "u-cat", parent="1700")
    connector, happens = await anns_team(box, "someone Box refuses", read=True, operator="in", value=["1000", "1700"])
    api.collaborate("1700", "u-bob")
    assert (await box.complete_full_sync(connector))[-1]
    team, all_of_it = {"1000", "1001", "1200", "1201"}, [*ANNS, "1700", "1701"]
    assert await box.reads("bob", all_of_it) == team | {"1700", "1701"}

    happens()
    api.refuse_content("terms_of_service_required", 400, as_user="u-cat")
    connector.config_service.config["filters"] = {"sync": {"values": {"folder_ids": {"type": "list", "operator": "in", "value": ["900", "1700"]}}}, "indexing": {"values": {}}}
    await box.sync(connector)
    for back in (first, "u-cat" if first == "u-ann" else "u-ann"):
        for _ in range(2):
            await box.sync(connector)
            assert await box.reads("bob", all_of_it) == team | {"1700", "1701"}
        api._content_refused.pop(back)

    for _ in range(12):
        await box.sync(connector)
        assert await box.reads("bob", all_of_it) == team | {"1700", "1701"}
    assert (await box.complete_full_sync(connector))[-1]
    assert await box.reads("bob", all_of_it) == team | {"1700", "1701"}


@pytest.mark.parametrize("way", ["a share two folders up", "a group's share two folders up", "a share on the file"])
@pytest.mark.parametrize("owner", ["a partner", "someone who left before", "someone who left", "someone Box refuses"])
async def test_a_file_whose_owner_cannot_be_asked_is_fetched_as_who_reads_it(box: BoxWorld, owner: str, way: str) -> None:
    """ann's Top holds Mid, that Low, and that the plan. bob reads it by a grant of his own or of his group, and Box is
    asked as him, for a person and for indexing. cat has something else of ann's and is not tried for this one."""
    api = box.api
    api.resolves_groups = True
    for name in ("bob", "cat"):
        await box.account(name)
    await box.account("ann", member=False)
    api.add_group("g-1", "Team", ("u-bob",))
    for folder, name, parent in (("800", "Top", "0"), ("900", "Mid", "800"), ("1000", "Low", "900"), ("1100", "Cat's", "0")):
        api.add_folder(folder, name, "u-ann", parent=parent)
    for file, parent in (("1001", "1000"), ("1101", "1100")):
        api.add_file(file, f"{file}.txt", "u-ann", parent=parent)
    api.collaborate("1100", "u-cat")
    api.collaborate("1001" if way == "a share on the file" else "800", "g-1" if "group" in way else "u-bob", kind="group" if "group" in way else "user")
    if owner == "a partner":
        api.external_users.add("u-ann")
        api.refuse_as_user.add("u-ann")
    elif owner == "someone who left before":
        api.set_status("u-ann", "inactive", keep_available=True)
    await box.sync(await box.connector())
    if owner == "someone who left":
        api.set_status("u-ann", "inactive", keep_available=True)
        await box.sync(await box.connector())
    elif owner == "someone Box refuses":
        api.refuse_content("terms_of_service_required", 400, as_user="u-ann")
    assert (await box.reads("bob", ["1001", "1101"]), await box.reads("cat", ["1001", "1101"])) == ({"1001"}, {"1101"})

    # The process that fetches need not be the one that made the sync.
    connector = await box.connector()
    processor, since = connector.data_entities_processor, len(api.requests)
    record = await processor.get_file_record_by_id(await box.record_id("1001"))
    assert await connector.get_signed_url(record)
    asked = [r.as_user for r in api.requests[since:] if r.path == "/2.0/files/1001/content"]
    assert asked == [record.external_record_group_id, "u-bob"]

    await connector.reindex_records([record])
    assert processor.messaging_producer.event_types() == ["reindexRecord"]
