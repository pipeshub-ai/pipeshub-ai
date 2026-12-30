"""Box moves that put an item out of the app's reach, on each store through the real processor and access check: a
whole tree, the order of the strip, a crash, a write that always fails, an owner who changes or leaves after the detach,
a move back out, an item whose new folder moves on before or after a run, and an owner who comes back to what moved on
without them. Each test asserts what Box shows."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import CollectionNames, Connectors
from app.connectors.sources.box import events as box_events
from app.connectors.sources.box import governor
from app.sources.client.box import box as box_client

from ..write_path_support import _seed_app, _suffix
from .test_box_events_write_path import moved_event
from .test_box_walk_write_path import (  # noqa: F401  (no_full_sync_retry_owed is an autouse fixture)
    BoxWorld,
    FakeBoxApi,
    VirtualClock,
    move_across_owners,
    no_full_sync_retry_owed,
)

if TYPE_CHECKING:
    from app.connectors.sources.box.connector import BoxConnector

pytestmark = pytest.mark.integration

EVERYONE = ["ann", "bob", "cat", "dee", "erin", "frank"]


@pytest.fixture
async def box(backend: Any, monkeypatch: pytest.MonkeyPatch) -> BoxWorld:  # noqa: ANN401
    api = FakeBoxApi()
    monkeypatch.setattr(box_client, "HTTPAdapter", lambda **_pool: api)
    clock = VirtualClock()
    monkeypatch.setattr(governor, "default_clock", lambda: clock)
    connector_id = f"box-{_suffix()}"
    await _seed_app(backend, connector_id, name="Box", app_type=Connectors.BOX.value, app_group="Box")
    return BoxWorld(backend, api, connector_id, clock)


def status(api: FakeBoxApi, user_id: str, value: str, *, keep: bool = False) -> None:
    """The status changes in Box, which logs EDIT_USER for it."""
    api.set_status(user_id, value, keep_available=keep)
    user = api.users[user_id]
    api.add_event("EDIT_USER", {"type": "user", "id": user_id, "login": user["login"], "name": user["name"]})


def subtree(api: FakeBoxApi, item_id: str) -> list[str]:
    below, grew = [item_id], True
    while grew:
        more = [i for i, it in api.items.items() if it["parent"] in below and i not in below]
        below += more
        grew = bool(more)
    return below


async def world(box: BoxWorld, *, dee: str = "inactive", keep: bool = False, levels: int = 1,
                extra: tuple[str, ...] = ()) -> list[str]:
    """ann's Q4 (bob and erin read it) holds report.pdf and Drafts, which holds ``levels`` nested folders and a.txt at
    the bottom; frank collaborates on a.txt alone. dee's Board (cat edits it) holds Contracts. dee is inactive (content
    kept available or not), or active. The ids of Drafts and what is under it, top first."""
    api = box.api
    for name in (*EVERYONE, *extra):
        await box.account(name)
    if dee != "active":
        api.set_status("u-dee", dee, keep_available=keep)
    api.add_folder("fold-q", "Q4", "u-ann")
    api.collaborate("fold-q", "u-bob")
    api.collaborate("fold-q", "u-erin")
    api.add_file("file-r", "report.pdf", "u-ann", parent="fold-q")
    api.add_folder("fold-sub", "Drafts", "u-ann", parent="fold-q")
    parent, chain = "fold-sub", ["fold-sub"]
    for n in range(levels):
        api.add_folder(f"fold-n{n}", f"Level {n}", "u-ann", parent=parent)
        parent = f"fold-n{n}"
        chain.append(parent)
    api.add_file("file-s1", "a.txt", "u-ann", parent=parent)
    api.collaborate("file-s1", "u-frank")
    api.add_folder("fold-board", "Board", "u-dee")
    api.add_folder("fold-contracts", "Contracts", "u-dee", parent="fold-board")
    api.collaborate("fold-board", "u-cat", role="editor")
    return [*chain, "file-s1"]


def items(sub: list[str], *more: str) -> list[str]:
    return ["fold-q", "file-r", *sub, "fold-board", "fold-contracts", *more]


def codes(connector: Any) -> list[str]:  # noqa: ANN401
    return [i.code for i in connector.last_action_items or []]


class Crash(BaseException):
    """The process stops (a pod killed, a deploy): no ``except Exception`` catches it."""


# ---- a whole tree -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("keep", [False, True], ids=["hidden", "kept"])
async def test_a_folder_tree_moved_into_an_inactive_owners_folder_leaves_nothing_readable_in_any_run(
    box: BoxWorld, monkeypatch: pytest.MonkeyPatch, keep: bool,
) -> None:
    """Drafts > 4 levels > a.txt, frank on a.txt. Drafts moves into dee's Board. Hidden, Box shows a.txt to nobody; kept,
    to frank only. In that run and every run after it, nobody may read more than that, however deep."""
    sub = await world(box, keep=keep, levels=4)
    connector = await box.connector()
    await box.sync(connector)
    assert await box.reads("frank", ["file-s1"]) == {"file-s1"}
    move_across_owners(box.api, "fold-sub", "fold-board")
    moved_event(box.api, "fold-sub", "u-ann")
    seen = []
    for _ in range(3):
        await box.sync(connector)
        seen.append(await box.extra(EVERYONE, items(sub)))
    assert all(not e for e in seen)


@pytest.mark.parametrize("keep", [False, True], ids=["hidden", "kept"])
async def test_a_folder_tree_moved_into_a_stored_inactive_drive_leaves_nothing_to_the_old_drive(
    box: BoxWorld, monkeypatch: pytest.MonkeyPatch, keep: bool,
) -> None:
    """As above, with dee's drive stored: dee is active at the full sync and made inactive after it. Nothing under Drafts
    may stay with ann's drive once Drafts is written into dee's."""
    sub = await world(box, dee="active", levels=4)
    connector = await box.connector()
    await box.sync(connector)
    box.api.set_status("u-dee", "inactive", keep_available=keep)
    await box.sync(connector)
    move_across_owners(box.api, "fold-sub", "fold-board")
    moved_event(box.api, "fold-sub", "u-ann")
    seen = []
    for _ in range(3):
        await box.sync(connector)
        seen.append(await box.extra(EVERYONE, items(sub)))
    assert all(not e for e in seen)


# ---- the strip comes first ------------------------------------------------------------------------------------


async def test_a_hidden_detach_refused_after_the_folders_own_write_leaves_no_grant_that_run(
    box: BoxWorld, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """dee's content is hidden. Drafts (Level 0 > a.txt, frank on a.txt) moves into his Board, and the graph refuses the
    first write after Drafts itself is written. Box shows a.txt to nobody: at the end of that run nobody may read it, nor
    after the next run: the grants go before any write."""
    sub = await world(box)
    connector = await box.connector()
    await box.sync(connector)
    move_across_owners(box.api, "fold-sub", "fold-board")
    moved_event(box.api, "fold-sub", "u-ann")
    processor = connector.data_entities_processor
    real, state = processor.on_new_records, {"folder": False, "refused": False}

    async def refuse_after_the_folder(batch: list[Any], *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        ids = {r.external_record_id for r, _ in batch}
        if state["folder"] and not state["refused"] and ids & {"fold-n0", "file-s1"}:
            state["refused"] = True
            raise RuntimeError("store unavailable")
        await real(batch, *args, **kwargs)
        state["folder"] = state["folder"] or any(
            r.external_record_id == "fold-sub" and r.external_record_group_id == "u-dee" for r, _ in batch)

    monkeypatch.setattr(processor, "on_new_records", refuse_after_the_folder)
    await box.sync(connector)
    assert state["refused"]
    at_failure = await box.extra(EVERYONE, items(sub))
    monkeypatch.setattr(processor, "on_new_records", real)
    await box.sync(connector)
    after = await box.extra(EVERYONE, items(sub))
    assert at_failure == {}
    assert after == {}


# ---- a crash, a restart, a write that always fails -----------------------------------------------------------


@pytest.mark.parametrize("where", ["first write after the strip", "the folder's own write"])
async def test_a_crash_inside_a_hidden_detach_is_finished_by_a_new_process(
    box: BoxWorld, monkeypatch: pytest.MonkeyPatch, where: str,
) -> None:
    """dee's content is hidden. Drafts moves into his Board; the process stops inside the detach, after its grants were
    taken. A new process (a new connector on the same stores and settings) finishes it: nobody reads any of Drafts,
    nothing is lost."""
    sub = await world(box)
    connector = await box.connector()
    await box.sync(connector)
    ids = await box.record_ids(sub)
    move_across_owners(box.api, "fold-sub", "fold-board")
    moved_event(box.api, "fold-sub", "u-ann")
    processor = connector.data_entities_processor
    real_write, real_strip = processor.on_new_records, processor.remove_grants_from_records
    state = {"stripped": False, "crashed": False}

    async def strip(record_ids: list[str], connector_id: str, **kwargs: Any) -> int:  # noqa: ANN401
        out = await real_strip(record_ids, connector_id, **kwargs)
        state["stripped"] = True
        return out

    async def crash(batch: list[Any], *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        got = {r.external_record_id for r, _ in batch}
        hit = bool(got & set(sub)) if where.startswith("first") else "fold-sub" in got
        if state["stripped"] and not state["crashed"] and hit:
            state["crashed"] = True
            raise Crash()
        await real_write(batch, *args, **kwargs)

    monkeypatch.setattr(processor, "remove_grants_from_records", strip)
    monkeypatch.setattr(processor, "on_new_records", crash)
    with pytest.raises(Crash):
        await box.sync(connector)

    restarted = await box.connector()
    await box.sync(restarted)
    await box.sync(restarted)

    assert await box.extra(EVERYONE, items(sub)) == {}
    assert await box.record_ids(sub) == ids


async def test_a_hidden_detach_whose_folder_write_always_fails_is_told_and_loses_nothing(
    box: BoxWorld, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The graph refuses every write of Drafts. Its move narrows access, so the mark is never dropped: after
    ``MAX_MARK_ATTEMPTS`` runs the card says changes could not be applied, and no record is deleted. Once the store
    takes writes again, nobody reads more than Box shows and the card goes."""
    sub = await world(box)
    connector = await box.connector()
    await box.sync(connector)
    ids = await box.record_ids(sub)
    move_across_owners(box.api, "fold-sub", "fold-board")
    moved_event(box.api, "fold-sub", "u-ann")
    processor = connector.data_entities_processor
    real = processor.on_new_records

    async def refuse_drafts(batch: list[Any], *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        if any(r.external_record_id == "fold-sub" for r, _ in batch):
            raise RuntimeError("store unavailable")
        await real(batch, *args, **kwargs)

    monkeypatch.setattr(processor, "on_new_records", refuse_drafts)
    seen = []
    for _ in range(box_events.MAX_MARK_ATTEMPTS + 1):
        await box.sync(connector)
        seen.append(box_events.UNAPPLIED_ITEM in codes(connector))
    assert seen[-1] and not seen[0]
    assert await box.record_ids(sub) == ids
    monkeypatch.setattr(processor, "on_new_records", real)
    await box.sync(connector)
    assert await box.extra(EVERYONE, items(sub)) == {}
    assert box_events.UNAPPLIED_ITEM not in codes(connector)


# ---- the owner link under later changes ----------------------------------------------------------------------


async def test_two_moves_before_the_run_take_the_later_owner(box: BoxWorld) -> None:
    """dee is inactive, his content kept. Drafts moves twice before the next run: into his Board, then (cat edits Board)
    on into cat's own folder. Box gives it to cat; PipesHub must show exactly that, and store cat as its owner."""
    sub = await world(box, keep=True)
    box.api.add_folder("fold-cat", "Cat's", "u-cat")
    connector = await box.connector()
    await box.sync(connector)
    move_across_owners(box.api, "fold-sub", "fold-board")
    moved_event(box.api, "fold-sub", "u-ann")
    move_across_owners(box.api, "fold-sub", "fold-cat")
    moved_event(box.api, "fold-sub", "u-cat")

    await box.sync(connector)
    await box.sync(connector)

    assert await box.differences(EVERYONE, items(sub, "fold-cat")) == {}


async def test_two_hidden_owners_in_turn_and_each_one_returning(box: BoxWorld) -> None:
    """dee and gil are inactive, content hidden. Drafts moves into dee's Board (one run), then into gil's folder (one
    run). dee returns: cat reads Board again and none of Drafts. gil returns: gil reads Drafts, frank a.txt."""
    sub = await world(box, extra=("gil",))
    box.api.set_status("u-gil", "inactive")
    box.api.add_folder("fold-gil", "Gil's", "u-gil")
    names = [*EVERYONE, "gil"]
    connector = await box.connector()
    await box.sync(connector)
    move_across_owners(box.api, "fold-sub", "fold-board")
    moved_event(box.api, "fold-sub", "u-ann")
    await box.sync(connector)
    steps = [await box.extra(names, items(sub, "fold-gil"))]
    move_across_owners(box.api, "fold-sub", "fold-gil")
    moved_event(box.api, "fold-sub", "u-ann")
    await box.sync(connector)
    steps.append(await box.extra(names, items(sub, "fold-gil")))
    status(box.api, "u-dee", "active")
    await box.sync(connector)
    await box.sync(connector)
    steps.append(await box.extra(names, items(sub, "fold-gil")))
    status(box.api, "u-gil", "active")
    await box.sync(connector)
    await box.sync(connector)
    steps.append(await box.differences(names, items(sub, "fold-gil")))
    assert steps[0] == steps[1] == steps[2] == {}
    assert not {n: d for n, d in steps[3].items() if d["extra"]}
    assert not set(sub) & await box.reads("cat", sub)


async def test_a_move_into_a_folder_whose_owner_changes_afterwards(box: BoxWorld) -> None:
    """Drafts is moved into kept dee's Board and detached (stored as dee's). Then Board is handed to hal (Box logs a role
    change on Board and re-owns all of it). Box: hal and cat read Drafts, frank a.txt. Then dee's content is hidden:
    nothing of hal's goes. Then hal is made inactive, hidden: nobody reads any of it."""
    sub = await world(box, keep=True, extra=("hal",))
    names = [*EVERYONE, "hal"]
    connector = await box.connector()
    await box.sync(connector)
    move_across_owners(box.api, "fold-sub", "fold-board")
    moved_event(box.api, "fold-sub", "u-ann")
    await box.sync(connector)
    await box.sync(connector)
    for i in subtree(box.api, "fold-board"):
        box.api.items[i]["owner"] = "u-hal"
    hal = box.api.users["u-hal"]
    box.api.add_event(
        "COLLABORATION_ROLE_CHANGE",
        {"folder_id": "fold-board", "folder_name": "Board",
         "owned_by": {"type": "user", "id": "u-hal", "login": hal["login"]}, "user_id": "u-hal", "user_name": hal["name"]},
        additional_details={"collab_id": "c-hal", "role": "Owner"},
    )
    await box.sync(connector)
    await box.sync(connector)
    handed = await box.differences(names, items(sub))
    box.api.set_status("u-dee", "inactive", keep_available=False)
    await box.sync(connector)
    dee_hidden = await box.differences(names, items(sub))
    status(box.api, "u-hal", "inactive")
    await box.sync(connector)
    await box.sync(connector)
    hal_hidden = await box.extra(names, items(sub))
    assert not {n: d for n, d in handed.items() if d["extra"]}
    assert not {n: d for n, d in dee_hidden.items() if d["extra"]}
    assert hal_hidden == {}
    assert "file-s1" not in dee_hidden.get("frank", {}).get("missing", set())


@pytest.mark.parametrize("how", ["deleted, content handed to zed", "now an external user"])
async def test_the_new_owner_leaving_after_the_detach_gives_nobody_more_than_box_shows(box: BoxWorld, how: str) -> None:
    """Drafts is detached into dee's Board (kept, or hidden for the second case). Then dee leaves: deleted with his
    content handed to zed (an admin), or now an external user (the account goes on outside, active, so Box shows
    his content to its collaborators again). The owner link to dee is now stale: nobody may read more than Box shows."""
    gone = how.startswith("now")
    sub = await world(box, keep=not gone, extra=("zed",))
    names = [*EVERYONE, "zed"]
    connector = await box.connector()
    await box.sync(connector)
    move_across_owners(box.api, "fold-sub", "fold-board")
    moved_event(box.api, "fold-sub", "u-ann")
    await box.sync(connector)
    await box.sync(connector)
    dee = box.api.users["u-dee"]
    if gone:
        box.api.set_status("u-dee", "active")
        box.api.external_users.add("u-dee")
        box.api.refuse_as_user.add("u-dee")
    else:
        for i in subtree(box.api, "fold-board"):
            box.api.items[i]["owner"] = "u-zed"
        box.api.delete_user("u-dee")
    box.api.add_event("DELETE_USER" if not gone else "EDIT_USER",
                      {"type": "user", "id": "u-dee", "login": dee["login"], "name": dee["name"]})
    await box.sync(connector)
    await box.sync(connector)
    after = await box.differences([n for n in names if n != "dee"], items(sub))
    assert not {n: d for n, d in after.items() if d["extra"]}
    await box.complete_full_sync(connector)
    full = await box.differences([n for n in names if n != "dee"], items(sub))
    assert not {n: d for n, d in full.items() if d["extra"]}


@pytest.mark.parametrize("hidden", [False, True], ids=["outside owner", "hidden owner"])
async def test_a_folder_moved_back_out_gives_box_s_readers_back_with_no_extra_reader_at_any_write(
    box: BoxWorld, monkeypatch: pytest.MonkeyPatch, hidden: bool,
) -> None:
    """Drafts is moved into a folder whose owner the app cannot act as: an external user (ann edits its
    folder) or hidden dee. ann then moves it back into Q4: Box shows Drafts to ann, bob and erin again and a.txt to
    frank. After each write of that run nobody may read more than Box shows; at the end nobody less."""
    sub = await world(box)
    target, more = "fold-board", ()
    if not hidden:
        await box.account("ext", member=False)
        box.api.external_users.add("u-ext")
        box.api.refuse_as_user.add("u-ext")
        box.api.add_folder("fold-ext", "Partner", "u-ext")
        box.api.collaborate("fold-ext", "u-ann", role="editor")
        target, more = "fold-ext", ("fold-ext",)
    connector = await box.connector()
    await box.sync(connector)
    move_across_owners(box.api, "fold-sub", target)
    moved_event(box.api, "fold-sub", "u-ann")
    await box.sync(connector)
    await box.sync(connector)
    away = await box.extra(EVERYONE, items(sub, *more))
    move_across_owners(box.api, "fold-sub", "fold-q")
    moved_event(box.api, "fold-sub", "u-ann")
    processor = connector.data_entities_processor
    real, windows = processor.on_new_records, []

    async def checked(batch: list[Any], *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        out = await real(batch, *args, **kwargs)
        windows.append(await box.extra(EVERYONE, items(sub, *more)))
        return out

    monkeypatch.setattr(processor, "on_new_records", checked)
    await box.sync(connector)
    await box.sync(connector)
    end = await box.differences(EVERYONE, items(sub, *more))
    assert away == {}
    assert all(w == {} for w in windows)
    assert end == {}


# ---- an item whose new folder moves on ---------------------------------------------------------------


@pytest.mark.parametrize("gil", ["inactive", "active"], ids=["gil hidden", "gil active"])
async def test_a_detached_file_whose_folder_moves_on_is_not_given_back_to_its_first_owner(
    box: BoxWorld, gil: str,
) -> None:
    """dee is active at the full sync (dee's drive is stored), then made inactive, content hidden. a.txt moves into
    Contracts: Box hides it from everyone, and the run detaches it. Then Contracts moves into gil's
    folder: Box re-owns Contracts and a.txt to gil. Then dee is made active again. Box: a.txt is gil's, so with gil
    inactive nobody reads it (dee neither); with gil active, gil reads it, and frank through his own collaboration."""
    ids = [*items(await world(box, dee="active", extra=("gil",))), "fold-gil"]
    if gil == "inactive":
        box.api.set_status("u-gil", "inactive")
    box.api.add_folder("fold-gil", "Gil's", "u-gil")
    names = [*EVERYONE, "gil"]
    connector = await box.connector()
    await box.sync(connector)
    status(box.api, "u-dee", "inactive")
    await box.sync(connector)
    move_across_owners(box.api, "file-s1", "fold-contracts")
    moved_event(box.api, "file-s1", "u-ann")
    await box.sync(connector)
    steps = [await box.extra(names, ids)]

    move_across_owners(box.api, "fold-contracts", "fold-gil")
    moved_event(box.api, "fold-contracts", "u-cat")
    await box.sync(connector)
    steps.append(await box.extra(names, ids))
    status(box.api, "u-dee", "active")
    await box.sync(connector)
    await box.sync(connector)
    steps.append(await box.extra(names, ids))
    await box.complete_full_sync(connector)
    steps.append(await box.extra(names, ids))

    assert steps == [{}, {}, {}, {}]


@pytest.mark.parametrize("case", ["hidden", "kept", "hidden, a run between the moves"])
async def test_a_file_moved_into_a_folder_that_moves_on_into_an_inactive_owners_folder_keeps_no_old_reader(
    box: BoxWorld, case: str,
) -> None:
    """dee is inactive (content hidden, or kept available). a.txt moves into cat's own folder Cat's, and Cat's then moves
    into dee's Board, both before the next run (or with a run between). Box logs a.txt's MOVE owned by cat, whose
    folder it went into, and Cat's MOVE owned by dee. Box: hidden, nobody reads a.txt; kept, cat (who edits Board) and
    frank (his own collaboration) read it, and ann, bob and erin do not."""
    ids = [*items(await world(box, keep=case == "kept")), "fold-cat"]
    box.api.add_folder("fold-cat", "Cat's", "u-cat")
    connector = await box.connector()
    await box.sync(connector)
    move_across_owners(box.api, "file-s1", "fold-cat")
    moved_event(box.api, "file-s1", "u-ann")
    if case.endswith("between the moves"):
        await box.sync(connector)
    move_across_owners(box.api, "fold-cat", "fold-board")
    moved_event(box.api, "fold-cat", "u-cat")

    await box.sync(connector)
    first = await box.extra(EVERYONE, ids)
    await box.sync(connector)
    second = await box.extra(EVERYONE, ids)
    await box.complete_full_sync(connector)
    third = await box.extra(EVERYONE, ids)

    assert first == second == third == {}


@pytest.mark.parametrize("keep", [True, False], ids=["kept", "hidden"])
async def test_a_file_with_no_collaboration_of_its_own_moved_via_a_folder_that_moves_on_keeps_no_old_reader(
    box: BoxWorld, keep: bool,
) -> None:
    """dee is inactive (content kept available, or hidden). report.pdf, which has no collaboration of its own (bob and
    erin read it through Q4), moves into bob's own folder Bob's, and Bob's then moves into dee's Board, both before the
    next run. Box logs report.pdf's MOVE owned by bob and Bob's MOVE owned by dee. Box: kept, cat (who edits Board) reads
    Bob's and report.pdf, and nobody else does; hidden, nobody reads either."""
    ids = [*items(await world(box, keep=keep)), "fold-bob"]
    box.api.add_folder("fold-bob", "Bob's", "u-bob")
    connector = await box.connector()
    await box.sync(connector)
    move_across_owners(box.api, "file-r", "fold-bob")
    moved_event(box.api, "file-r", "u-ann")
    move_across_owners(box.api, "fold-bob", "fold-board")
    moved_event(box.api, "fold-bob", "u-bob")

    await box.sync(connector)
    first = await box.extra(EVERYONE, ids)
    await box.sync(connector)
    second = await box.extra(EVERYONE, ids)
    await box.complete_full_sync(connector)
    third = await box.extra(EVERYONE, ids)

    assert first == second == third == {}


# ---- an item that goes on moving where the app cannot follow ------------------------------------------------

LEFT, REFUSED = "left after the sync, kept", "refused As-User"
BY_ID = pytest.mark.parametrize("ids", [("100", "200"), ("200", "100")], ids=["the folder's id first", "the item's id first"])


async def synced(box: BoxWorld, dee: str = "") -> BoxConnector:
    """The first sync, then dee in the state named, if he was not from the start."""
    connector = await box.connector()
    await box.sync(connector)
    if dee == LEFT:
        status(box.api, "u-dee", "inactive", keep=True)
        await box.sync(connector)
    elif dee == REFUSED:
        box.api.refuse_as_user.add("u-dee")
    return connector


async def extra_after(box: BoxWorld, connector: BoxConnector, who: list[str], what: list[str], runs: int = 2) -> list[dict]:
    """Who reads what Box does not show them, after each of these hourly runs."""
    out = []
    for _ in range(runs):
        await box.sync(connector)
        out.append(await box.extra(who, what))
    return out


@pytest.mark.parametrize("target", ["the top of his files", "a new folder of his"])
@pytest.mark.parametrize("what", ["file", "folder"])
@pytest.mark.parametrize("dee", ["kept from the start", "his own move, then he leaves", LEFT, REFUSED])
async def test_what_leaves_a_shared_folder_of_an_owner_who_cannot_be_asked_leaves_its_readers(
    box: BoxWorld, target: str, what: str, dee: str,
) -> None:
    """dee's Board (cat edits it) holds Contracts, with minutes.txt, and plan.txt. One of them leaves Board, inside dee's own
    files: cat reads it no more."""
    api = box.api
    await world(box, dee="active")
    api.add_file("file-k", "minutes.txt", "u-dee", parent="fold-contracts")
    api.add_file("file-p", "plan.txt", "u-dee", parent="fold-board")
    if dee.startswith("kept"):
        api.set_status("u-dee", "inactive", keep_available=True)
    connector = await synced(box, dee)
    everything = items([], "file-k", "file-p", "fold-new")
    assert await box.reads("cat", everything) >= {"fold-contracts", "file-k", "file-p"}
    moving = "file-p" if what == "file" else "fold-contracts"
    if target == "the top of his files":
        api.items[moving]["parent"] = "0"
    else:
        api.add_folder("fold-new", "Archive", "u-dee")
        move_across_owners(api, moving, "fold-new")
    moved_event(api, moving, "u-dee" if dee.startswith("his own") else "u-ann")
    if dee.startswith("his own"):
        status(api, "u-dee", "inactive", keep=True)

    assert await extra_after(box, connector, EVERYONE, everything) == [{}, {}]


@pytest.mark.parametrize("ids", [("fold-1", "fold-2"), ("fold-2", "fold-1")], ids=["outer first", "inner first"])
@pytest.mark.parametrize("dee", ["kept from the start", LEFT])
async def test_a_folder_and_the_one_it_was_in_change_places(box: BoxWorld, ids: tuple[str, str], dee: str) -> None:
    """dee's Outer (cat reads it) holds Inner, with x.txt. Inner goes to the top and Outer into it: cat reads Outer alone, and
    no store holds each of the two under the other."""
    outer, inner = ids
    api = box.api
    await world(box, dee="inactive" if dee.startswith("kept") else "active", keep=True)
    api.add_folder(outer, "Outer", "u-dee")
    api.add_folder(inner, "Inner", "u-dee", parent=outer)
    api.add_file("file-x", "x.txt", "u-dee", parent=inner)
    api.collaborate(outer, "u-cat", role="editor")
    connector = await synced(box, dee)
    tree = [outer, inner, "file-x"]
    assert await box.reads("cat", tree) == set(tree)
    api.items[inner]["parent"] = "0"
    moved_event(api, inner, "u-ann")
    move_across_owners(api, outer, inner)
    moved_event(api, outer, "u-ann")

    assert await extra_after(box, connector, EVERYONE, tree) == [{}, {}]
    stored = {i: await box.backend.provider.get_record_by_external_id(box.connector_id, i) for i in (outer, inner)}
    assert (stored[inner].parent_external_record_id, stored[outer].parent_external_record_id) == (None, inner)


@BY_ID
@pytest.mark.parametrize("dee", ["kept from the start", LEFT, REFUSED])
async def test_a_file_that_left_a_moved_folder_is_not_shown_to_the_folders_new_readers(
    box: BoxWorld, ids: tuple[str, str], dee: str,
) -> None:
    """ann's Mine, which nobody else reads, moves into dee's Board, which cat reads; then own.txt leaves it for the top of
    dee's files. cat reads Mine, and never own.txt."""
    folder, file = ids
    api = box.api
    await world(box, dee="inactive" if dee.startswith("kept") else "active", keep=True)
    api.add_folder(folder, "Mine", "u-ann")
    api.add_file(file, "own.txt", "u-ann", parent=folder)
    connector = await synced(box, dee)
    move_across_owners(api, folder, "fold-board")
    moved_event(api, folder, "u-ann")
    api.items[file]["parent"] = "0"
    moved_event(api, file, "u-ann")

    assert await extra_after(box, connector, EVERYONE, [folder, file]) == [{}, {}]


@pytest.mark.parametrize("owner", ["kept from the start", LEFT, REFUSED, "outside"])
async def test_what_is_under_a_moved_folder_leaves_with_it_though_its_own_collaborator_still_reads_it(
    box: BoxWorld, owner: str,
) -> None:
    """frank collaborates on ann's Drafts itself. It moves into a folder of an owner the app cannot act as: frank reads all of
    it, and ann, bob and erin nothing."""
    api = box.api
    kept = owner.startswith("kept")
    sub = await world(box, dee="inactive" if kept else "active", keep=kept, levels=2)
    api.collaborate("fold-sub", "u-frank")
    target, mover = "fold-board", "u-ann"
    if owner == "outside":
        api.add_user("u-xavier", "xavier@partner.test", "Xavier")
        api.external_users.add("u-xavier")
        api.refuse_as_user.add("u-xavier")
        api.collaborate("fold-q", "u-xavier", role="editor")
        api.add_folder("fold-x", "Mine", "u-xavier")
        target, mover = "fold-x", "u-xavier"
    connector = await synced(box, owner)
    assert await box.reads("frank", sub) == set(sub)
    move_across_owners(api, "fold-sub", target)
    moved_event(api, "fold-sub", mover)

    assert await extra_after(box, connector, EVERYONE, items(sub)) == [{}, {}]
    assert await box.reads("frank", sub) == set(sub)


@BY_ID
@pytest.mark.parametrize("dee", [LEFT, REFUSED])
@pytest.mark.parametrize("between", ["a run between", "one run"])
async def test_a_file_its_own_collaborator_reads_goes_on_with_its_new_folder(
    box: BoxWorld, between: str, ids: tuple[str, str], dee: str,
) -> None:
    """plan.txt, in ann's Q4 and shared with frank himself, moves into dee's Shelf (cat reads it), and Shelf into hidden gil's
    folder. After the first move cat and frank read it; after the second, nobody does."""
    shelf, plan = ids
    api = box.api
    await world(box, dee="active", extra=("gil",))
    api.set_status("u-gil", "inactive")
    api.add_folder("fold-gil", "Gil's", "u-gil")
    api.add_folder(shelf, "Shelf", "u-dee")
    api.collaborate(shelf, "u-cat")
    api.add_file(plan, "plan.txt", "u-ann", parent="fold-q")
    api.collaborate(plan, "u-frank")
    connector = await synced(box, dee)
    who = [*EVERYONE, "gil"]
    move_across_owners(api, plan, shelf)
    moved_event(api, plan, "u-ann")
    if between == "a run between":
        assert await extra_after(box, connector, who, [plan, shelf], 1) == [{}]
        assert await box.reads("cat", [plan]) == await box.reads("frank", [plan]) == {plan}
    move_across_owners(api, shelf, "fold-gil")
    moved_event(api, shelf, "u-ann")

    assert await extra_after(box, connector, who, [plan, shelf]) == [{}, {}]
    await box.complete_full_sync(connector)
    assert await box.extra(who, [plan, shelf]) == {}


@pytest.mark.parametrize("own", ["u-frank", "u-bob"], ids=["its own collaborator is asked last", "its own collaborator is asked first"])
@pytest.mark.parametrize("through", ["herself", "a group"])
@pytest.mark.parametrize("dee", [LEFT, REFUSED])
async def test_who_reads_both_folders_keeps_a_file_shared_with_someone_else_too(
    box: BoxWorld, through: str, dee: str, own: str,
) -> None:
    """cat reads ann's Q4 and dee's Shelf. plan.txt, shared with someone else himself, moves from one to the other: she reads
    it before and after."""
    shelf, plan = "100", "200"
    api = box.api
    await world(box, dee="active")
    api.add_folder(shelf, "Shelf", "u-dee")
    if through == "a group":
        api.resolves_groups = True
        api.add_group("g-1", "Team", ("u-cat",))
    for folder in (shelf, "fold-q"):
        if through == "a group":
            api.collaborate(folder, "g-1", kind="group")
        else:
            api.collaborate(folder, "u-cat")
    api.add_file(plan, "plan.txt", "u-ann", parent="fold-q")
    api.collaborate(plan, own)
    connector = await synced(box, dee)
    move_across_owners(api, plan, shelf)
    moved_event(api, plan, "u-ann")

    assert await extra_after(box, connector, EVERYONE, [plan, shelf]) == [{}, {}]
    assert await box.reads("cat", [plan]) == {plan}


@pytest.mark.parametrize("ids", [("fold-1", "fold-2"), ("fold-2", "fold-1")], ids=["the moved folder first", "its new folder first"])
@pytest.mark.parametrize("last", ["gil, active", "dee, kept"])
async def test_what_is_in_a_folder_moved_twice_keeps_its_own_collaborator(box: BoxWorld, ids: tuple[str, str], last: str) -> None:
    """frank collaborates on own.txt in ann's Mine. Mine moves into hal's In, and In on into gil's folder or kept dee's Board,
    before one run: he reads own.txt all along."""
    mine, inner = ids
    api = box.api
    await world(box, keep=True, extra=("gil", "hal"))
    api.add_folder(mine, "Mine", "u-ann", parent="fold-q")
    api.add_file("file-a", "own.txt", "u-ann", parent=mine)
    api.collaborate("file-a", "u-frank")
    api.add_folder(inner, "In", "u-hal")
    api.add_folder("fold-gil", "Gil's", "u-gil")
    tree = [mine, inner, "file-a", "fold-gil", "fold-board"]
    connector = await synced(box)
    move_across_owners(api, mine, inner)
    moved_event(api, mine, "u-ann")
    move_across_owners(api, inner, "fold-gil" if last.startswith("gil") else "fold-board")
    moved_event(api, inner, "u-hal")

    assert await extra_after(box, connector, [*EVERYONE, "gil", "hal"], tree) == [{}, {}]
    assert await box.reads("frank", ["file-a"]) == {"file-a"}


async def test_the_eleventh_collaborator_of_a_file_that_moved_on_keeps_it(box: BoxWorld) -> None:
    """zed, eleventh by Box id, collaborates on report.pdf himself. It moves into hal's folder, and that one into kept dee's
    Contracts, before one run."""
    api = box.api
    crowd = [f"c{n}" for n in range(10)]
    await world(box, keep=True, extra=(*crowd, "zed", "hal"))
    for name in crowd:
        api.collaborate("fold-q", f"u-{name}")
        api.collaborate("file-r", f"u-{name}")
    api.collaborate("file-r", "u-zed")
    api.add_folder("fold-hal", "Hal's", "u-hal")
    connector = await synced(box)
    api.collaborations["file-r"] = [c for c in api.collaborations["file-r"] if c["accessible_by"]["id"] == "u-zed"]
    move_across_owners(api, "file-r", "fold-hal")
    moved_event(api, "file-r", "u-ann")
    move_across_owners(api, "fold-hal", "fold-contracts")
    moved_event(api, "fold-hal", "u-hal")

    assert await extra_after(box, connector, [*EVERYONE, *crowd, "zed", "hal"], ["file-r", "fold-hal"]) == [{}, {}]
    assert await box.reads("zed", ["file-r"]) == {"file-r"}


async def test_a_file_that_comes_back_through_a_new_folder_keeps_the_old_folders_readers(box: BoxWorld) -> None:
    """report.pdf leaves ann's Q4 for cat's new folder X, X moves into Q4, and ann leaves, all before one run: bob reads it
    through Q4 before and after."""
    api = box.api
    await world(box)
    connector = await synced(box)
    api.add_folder("fold-x", "X", "u-cat")
    move_across_owners(api, "file-r", "fold-x")
    moved_event(api, "file-r", "u-ann")
    move_across_owners(api, "fold-x", "fold-q")
    moved_event(api, "fold-x", "u-cat")
    status(api, "u-ann", "inactive", keep=True)

    assert await extra_after(box, connector, EVERYONE, ["file-r", "fold-x"]) == [{}, {}]
    assert await box.reads("bob", ["file-r"]) == {"file-r"}


# ---- two processes, and one that stops ------------------------------------------------------------------------


async def test_two_processes_at_once_leave_nobody_with_more_than_box_shows(box: BoxWorld) -> None:
    api = box.api
    sub = await world(box, levels=2)
    first = await synced(box)
    second = await box.connector()
    move_across_owners(api, "fold-sub", "fold-board")
    moved_event(api, "fold-sub", "u-ann")

    await asyncio.gather(box.sync(first), box.sync(second), return_exceptions=True)
    await box.sync(second)

    assert await box.extra(EVERYONE, items(sub)) == {}


def stops_at(monkeypatch: pytest.MonkeyPatch, connector: BoxConnector, names: tuple[str, ...], nth: int) -> list[str]:
    """The process stops at the ``nth`` of these writes; the writes it began."""
    processor, writes = connector.data_entities_processor, []

    def stopping(name: str) -> Any:  # noqa: ANN401
        real = getattr(processor, name)

        async def write(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            writes.append(name)
            if len(writes) == nth:
                raise Crash(name)
            return await real(*args, **kwargs)

        return write

    for name in names:
        monkeypatch.setattr(processor, name, stopping(name))
    return writes


@pytest.mark.parametrize("at", [1, 2, 3, 4, 5, 6])
@pytest.mark.parametrize("folder", ["stored", "new"])
async def test_a_process_that_stops_while_a_moved_on_folder_is_settled_is_finished_by_the_next(
    box: BoxWorld, monkeypatch: pytest.MonkeyPatch, at: int, folder: str,
) -> None:
    """Drafts (frank on a.txt) moves into cat's folder, stored or made after the sync, and that one into hidden dee's Board."""
    api = box.api
    sub = await world(box, levels=1)
    if folder == "stored":
        api.add_folder("fold-cat", "Cat's", "u-cat")
    connector = await synced(box)
    if folder == "new":
        api.add_folder("fold-cat", "Cat's", "u-cat")
    move_across_owners(api, "fold-sub", "fold-cat")
    moved_event(api, "fold-sub", "u-ann")
    move_across_owners(api, "fold-cat", "fold-board")
    moved_event(api, "fold-cat", "u-cat")
    stops_at(monkeypatch, connector, ("on_new_records", "remove_grants_from_records"), at)
    with suppress(Crash):
        await box.sync(connector)

    assert await extra_after(box, await box.connector(), EVERYONE, items(sub, "fold-cat")) == [{}, {}]


# ---- an owner who comes back ------------------------------------------------------------------------------------


async def out_of_pipeshub(box: BoxWorld, name: str) -> None:
    await box.backend.provider.update_node(box.members[name], CollectionNames.USERS.value, {"isActive": False})


@pytest.mark.parametrize("case", ["not active in PipesHub", "a run that walks", "neither"])
@pytest.mark.parametrize("keep", [False, True], ids=["hidden", "kept"])
async def test_what_moved_on_unseen_while_its_owner_was_away_is_given_back_to_nobody(box: BoxWorld, case: str, keep: bool) -> None:
    """notes.txt (dee's, in Board, cat reads it) moves into hidden gil's folder while dee is away, its event lost. dee returns:
    nobody reads it, then or after a full sync, and all that did not move is read again."""
    api = box.api
    await world(box, dee="active", extra=("gil",))
    everyone = [n for n in (*EVERYONE, "gil") if n != "dee" or case != "not active in PipesHub"]
    if case == "not active in PipesHub":
        await out_of_pipeshub(box, "dee")
    api.set_status("u-gil", "inactive")
    api.add_folder("fold-gil", "Gil's", "u-gil")
    api.add_file("file-n", "notes.txt", "u-dee", parent="fold-board")
    what = ["file-n", "fold-board", "fold-contracts", "fold-gil"]
    connector = await synced(box)
    assert "file-n" in await box.reads("cat", ["file-n"])
    status(api, "u-dee", "inactive", keep=keep)
    await box.sync(connector)
    move_across_owners(api, "file-n", "fold-gil")
    status(api, "u-dee", "active")

    await box.sync(connector, walk=case == "a run that walks")

    assert await box.extra(everyone, what) == {}
    assert await extra_after(box, connector, everyone, what, 1) == [{}]
    assert await box.missing(everyone, what) == {}
    await box.complete_full_sync(connector)
    assert await box.differences(everyone, what) == {}


@pytest.mark.parametrize("pipeshub", ["active", "inactive"])
async def test_nor_is_what_moved_on_with_every_event_read(box: BoxWorld, pipeshub: str) -> None:
    """notes.txt moves out of Board into New, made by dee after the sync, and New into hidden gil's, while dee is hidden."""
    api = box.api
    await world(box, dee="active", extra=("gil",))
    if pipeshub == "inactive":
        await out_of_pipeshub(box, "dee")
    api.set_status("u-gil", "inactive")
    api.add_folder("fold-gil", "Gil's", "u-gil")
    api.add_file("file-n", "notes.txt", "u-dee", parent="fold-board")
    everyone = [n for n in (*EVERYONE, "gil") if n != "dee" or pipeshub == "active"]
    what = ["file-n", "fold-board", "fold-contracts", "fold-gil", "fold-new"]
    connector = await synced(box)
    status(api, "u-dee", "inactive")
    await box.sync(connector)
    api.add_folder("fold-new", "New", "u-dee")
    move_across_owners(api, "file-n", "fold-new")
    moved_event(api, "file-n", "u-ann")
    move_across_owners(api, "fold-new", "fold-gil")
    moved_event(api, "fold-new", "u-ann")
    assert await extra_after(box, connector, everyone, what, 1) == [{}]
    status(api, "u-dee", "active")

    assert await extra_after(box, connector, everyone, what) == [{}, {}]


@pytest.mark.parametrize("fault", ["503", "a group whose members are not read"])
async def test_a_reader_box_does_not_answer_for_is_asked_again_by_the_next_run(box: BoxWorld, fault: str) -> None:
    """plan.txt (dee's, in Board, and frank's own share, or a group's he is in) moves into hidden gil's folder while dee is
    away, kept, its event lost. dee returns in a run in which Box fails that ask: dee and cat lose it then, frank when Box
    answers."""
    api = box.api
    api.resolves_groups = True
    await world(box, dee="active", extra=("gil",))
    api.set_status("u-gil", "inactive")
    api.add_folder("fold-gil", "Gil's", "u-gil")
    api.add_file("file-p", "plan.txt", "u-dee", parent="fold-board")
    if fault == "503":
        api.collaborate("file-p", "u-frank")
    else:
        api.add_group("g-1", "Team", ("u-frank",))
        api.collaborate("file-p", "g-1", kind="group")
    connector = await synced(box, LEFT)
    move_across_owners(api, "file-p", "fold-gil")
    status(api, "u-dee", "active")
    if fault == "503":
        api.fail("GET", "/2.0/files/file-p", 503, times=200, as_user="u-frank")
    else:
        api.fail("GET", "/2.0/groups/g-1/memberships", 503, times=200)

    await box.sync(connector)

    assert set(await box.extra([*EVERYONE, "gil"], ["file-p"])) <= {"frank"}
    api.faults.clear()
    assert await extra_after(box, connector, [*EVERYONE, "gil"], ["file-p"]) == [{}, {}]


@pytest.mark.parametrize("at", [1, 2, 3, 4])
async def test_a_process_that_stops_before_a_returning_owners_drive_is_his_again_gives_him_nothing_that_moved_on(
    box: BoxWorld, monkeypatch: pytest.MonkeyPatch, at: int,
) -> None:
    """a.txt moved into hidden dee's Contracts, by a move that names no folder, and Contracts into hidden gil's folder. dee
    returns, and the process stops at one of the first writes for him: he reads none of it, then or after the next runs."""
    api = box.api
    sub = await world(box, dee="active", extra=("gil",))
    api.set_status("u-gil", "inactive")
    api.add_folder("fold-gil", "Gil's", "u-gil")
    everyone = [*EVERYONE, "gil"]
    connector = await synced(box)
    status(api, "u-dee", "inactive")
    await box.sync(connector)
    move_across_owners(api, "file-s1", "fold-contracts")
    moved_event(api, "file-s1", "u-ann")
    api.events[-1]["source"].pop("parent")
    await box.sync(connector)
    move_across_owners(api, "fold-contracts", "fold-gil")
    moved_event(api, "fold-contracts", "u-cat")
    await box.sync(connector)
    status(api, "u-dee", "active")
    stops_at(monkeypatch, connector, ("on_new_records", "on_new_record_groups"), at)
    with suppress(Crash):
        await box.sync(connector)

    assert await box.extra(everyone, items(sub, "fold-gil")) == {}
    assert await extra_after(box, await box.connector(), everyone, items(sub, "fold-gil"), 3) == [{}, {}, {}]


# ---- what a search scoped to one place shows ------------------------------------------------------------------


async def test_a_file_moved_into_a_hidden_folder_leaves_its_readers_shared_with_me(box: BoxWorld) -> None:
    api = box.api
    sub = await world(box, levels=0)
    connector = await synced(box)
    assert await box.reads("frank", ["file-s1"]) == {"file-s1"}
    move_across_owners(api, "file-s1", "fold-contracts")
    moved_event(api, "file-s1", "u-ann")

    assert await extra_after(box, connector, EVERYONE, items(sub), 1) == [{}]


@pytest.mark.parametrize("keep", [False, True], ids=["hidden", "kept"])
async def test_a_shared_file_goes_with_its_folder_that_is_not_stored(box: BoxWorld, keep: bool) -> None:
    """gil, a Box account outside PipesHub, keeps g.txt in his folder P and shares g.txt alone with frank, so P is stored at
    most as a stand-in. P moves into inactive dee's Board: hidden, nobody reads g.txt."""
    api = box.api
    await world(box, keep=keep)
    await box.account("gil", member=False)
    api.add_folder("fold-p", "P", "u-gil")
    api.add_file("file-g", "g.txt", "u-gil", parent="fold-p")
    api.collaborate("file-g", "u-frank")
    connector = await synced(box)
    assert await box.reads("frank", ["file-g"]) == {"file-g"}
    move_across_owners(api, "fold-p", "fold-board")
    moved_event(api, "fold-p", "u-gil")

    assert await extra_after(box, connector, EVERYONE, ["file-g", "fold-p"]) == [{}, {}]


@pytest.mark.parametrize("dee", ["kept from the start", LEFT, REFUSED])
@pytest.mark.parametrize("what", ["file-r", "fold-sub", "file-top", "fold-top"])
async def test_what_moves_into_a_folder_nobody_who_had_it_reads_goes_to_that_folders_readers(box: BoxWorld, what: str, dee: str) -> None:
    """Something of ann's, in Q4 (bob and erin read it) or at the top of her files, moves into Contracts in dee's Board, which
    only cat reads: she reads it there, and nobody else does."""
    api = box.api
    sub = await world(box, dee="active" if dee in (LEFT, REFUSED) else "inactive", keep=True)
    api.add_file("file-top", "top.pdf", "u-ann")
    api.add_folder("fold-top", "Top", "u-ann")
    api.add_file("file-t", "t.txt", "u-ann", parent="fold-top")
    who, everything = ["ann", "bob", "cat", "erin", "frank"], items(sub, "file-top", "fold-top", "file-t")
    connector = await synced(box, dee)
    move_across_owners(api, what, "fold-contracts")
    moved_event(api, what, "u-ann")

    for _ in range(2):
        await box.sync(connector)
        assert await box.differences(who, everything) == {}


@pytest.mark.parametrize("met", ["its event", "a run that walks", "a full sync"])
@pytest.mark.parametrize("what", ["file-top", "fold-top"])
async def test_what_leaves_the_top_of_someones_files_leaves_them_though_its_new_owner_was_never_synced(
    box: BoxWorld, what: str, met: str,
) -> None:
    """cat, who edits Board, moves top.pdf, or Top with t.txt in it, there from ann's files. dee had left before the first sync,
    so no drive of dee's is stored, and what is written of it names none."""
    api = box.api
    sub = await world(box, keep=True)
    api.add_file("file-top", "top.pdf", "u-ann")
    api.add_folder("fold-top", "Top", "u-ann")
    api.add_file("file-t", "t.txt", "u-ann", parent="fold-top")
    everything = items(sub, "file-top", "fold-top", "file-t")
    connector = await synced(box)
    assert what in await box.reads("ann", [what])
    move_across_owners(api, what, "fold-board")
    if met == "its event":
        moved_event(api, what, "u-cat")
        await box.sync(connector)
    elif met == "a run that walks":
        await box.sync(connector, walk=True)
    else:
        await box.complete_full_sync(connector)

    assert await box.differences(EVERYONE, everything) == {}


# ---- whom a record names --------------------------------------------------------------------------------------


async def named(box: BoxWorld, external_id: str) -> dict[str, set[str]]:
    """The emails of the people the store names on a record, by role."""
    provider, record_id = box.backend.provider, await box.record_id(external_id)
    people: dict[str, set[str]] = {}
    for edge in await provider.get_edges_from_node(
        f"{CollectionNames.RECORDS.value}/{record_id}", CollectionNames.ENTITY_RELATIONS.value,
    ) or []:
        collection, _, key = (edge.get("_to") or "").partition("/")
        collection, key = edge.get("to_collection") or collection, edge.get("to_id") or key
        people.setdefault(edge["edgeType"], set()).add((await provider.get_document(key, collection) or {}).get("email"))
    return people


def written_by(box: BoxWorld, external_id: str, author: str, editor: str) -> None:
    for role, name in (("created_by", author), ("modified_by", editor)):
        box.api.items[external_id][role] = {"type": "user", "id": f"u-{name}", "name": name, "login": box.emails[name]}


@pytest.mark.parametrize("dee", ["hidden", "kept", "active, and Box does not list Drafts"])
async def test_what_moves_to_another_owner_names_them_and_keeps_its_author(box: BoxWorld, dee: str) -> None:
    """cat wrote a.txt, erin changed it last, and it is shared with frank. Its folder Drafts moves from ann's Q4 into dee's
    Board: all of it names dee as its owner, so that what is done to dee's content finds it, and a.txt still names the others."""
    api, emails = box.api, box.emails
    await world(box, dee="active" if dee.startswith("active") else "inactive", keep=dee == "kept")
    written_by(box, "file-s1", "cat", "erin")
    connector = await synced(box)
    others = {"AUTHORED_BY": {emails["cat"]}, "LAST_MODIFIED_BY": {emails["erin"]}, "SHARED_WITH": {emails["frank"]}}
    assert await named(box, "file-s1") == {"OWNED_BY": {emails["ann"]}, **others}
    if dee.startswith("active"):
        api.fail("GET", "/2.0/folders/fold-sub/items", 403, times=1000, code="forbidden_by_policy")
    move_across_owners(api, "fold-sub", "fold-board")
    moved_event(api, "fold-sub", "u-ann")

    await box.sync(connector)

    assert await named(box, "file-s1") == {"OWNED_BY": {emails["dee"]}, **others}
    assert [(await named(box, i)).get("OWNED_BY") for i in ("fold-sub", "fold-n0")] == [{emails["dee"]}] * 2


@pytest.mark.parametrize("case", ["it moved on", "its owner comes back"])
async def test_what_is_somewhere_the_app_cannot_read_still_names_whom_it_named(box: BoxWorld, case: str) -> None:
    """notes.txt (dee's, by cat, changed last by erin) is in hidden gil's folder now, by way of a new folder, or unseen while
    dee was away. Nobody reads it, and where it is stored it names the same people."""
    api = box.api
    await world(box, dee="active", extra=("gil",))
    api.set_status("u-gil", "inactive")
    api.add_folder("fold-gil", "Gil's", "u-gil")
    api.add_file("file-n", "notes.txt", "u-dee", parent="fold-board")
    written_by(box, "file-n", "cat", "erin")
    connector = await synced(box)
    before = await named(box, "file-n")
    assert before == {"OWNED_BY": {box.emails["dee"]}, "AUTHORED_BY": {box.emails["cat"]}, "LAST_MODIFIED_BY": {box.emails["erin"]}}
    if case == "it moved on":
        api.add_folder("fold-new", "New", "u-cat")
        move_across_owners(api, "file-n", "fold-new")
        moved_event(api, "file-n", "u-dee")
        move_across_owners(api, "fold-new", "fold-gil")
        moved_event(api, "fold-new", "u-cat")
    else:
        status(api, "u-dee", "inactive", keep=True)
        await box.sync(connector)
        move_across_owners(api, "file-n", "fold-gil")
        status(api, "u-dee", "active")

    assert await extra_after(box, connector, [*EVERYONE, "gil"], ["file-n"], 1) == [{}]
    assert await named(box, "file-n") == before


# ---- a full sync, and what it leaves -------------------------------------------------------------------------


def logged(api: FakeBoxApi, event_type: str, item_id: str, by: str, **source: str) -> None:
    """Box logs a change of an item, or, with ``folder_id`` and ``user_id``, of who works in it."""
    item = api.items[item_id]
    owner = {"type": "user", "id": item["owner"], "login": api.users[item["owner"]]["login"]}
    api.add_event(event_type, {
        "item_type": item["type"], "item_id": item_id, "item_name": item["name"], "owned_by": owner,
        "parent": {"type": "folder", "id": item["parent"] or "0"}, **source,
    }, created_by={"type": "user", "id": by})


@pytest.mark.parametrize("case", ["moved on, while Box refuses frank", "in refused erin's folder, and deleted"])
async def test_a_completed_full_sync_settles_a_change_that_waits(box: BoxWorld, case: str) -> None:
    """report.pdf, shared with cat and frank, moves into cat's new folder, and that one into hidden dee's Board. Or it moves into
    erin's folder, which cat reads, and is deleted there before an admin's full sync. Box refuses frank, or erin, for whom alone it
    is kept then."""
    api, moved_on = box.api, case.startswith("moved on")
    await world(box)
    if moved_on:
        for name in ("cat", "frank"):
            api.collaborate("file-r", f"u-{name}")
    else:
        api.add_folder("fold-new", "New", "u-erin")
        api.collaborate("fold-new", "u-cat")
    connector = await synced(box)
    api.refuse_as_user.add("u-frank" if moved_on else "u-erin")
    if moved_on:
        api.add_folder("fold-new", "New", "u-cat")
    move_across_owners(api, "file-r", "fold-new")
    moved_event(api, "file-r", "u-ann")
    if moved_on:
        move_across_owners(api, "fold-new", "fold-board")
        moved_event(api, "fold-new", "u-cat")
    await box.sync(connector)
    if not moved_on:
        api.trash("file-r")
    assert set(await box.extra(EVERYONE, ["file-r"])) == {"cat", "frank" if moved_on else "erin"}

    assert await box.platform_full_sync(connector)

    after = [await box.extra(EVERYONE, ["file-r"]), *await extra_after(box, connector, EVERYONE, ["file-r"], 3)]
    assert after == [{} if moved_on else {"erin": {"file-r"}}] * 4


@pytest.mark.parametrize("then", ["is renamed", "goes to cat", "is closed, and goes to cat", "goes to kept dee", "goes to refused erin"])
async def test_what_a_full_sync_unlinked_does_not_come_back_with_its_folder(box: BoxWorld, then: str) -> None:
    """gone.txt, in Drafts, is deleted in the hour before a full sync, which drops that event. Then Drafts changes. A folder that
    changes drives has the store give all it finds under it a place in the tree again."""
    api = box.api
    sub = await world(box, dee="active")
    api.add_file("file-gone", "gone.txt", "u-ann", parent="fold-sub")
    api.add_folder("fold-cat", "Cat's", "u-cat")
    api.collaborate("fold-cat", "u-frank")
    api.add_folder("fold-erin", "Erin's", "u-erin")
    api.collaborate("fold-erin", "u-cat")
    connector = await synced(box, LEFT)
    everything = items(sub, "file-gone", "fold-cat", "fold-erin")
    api.trash("file-gone")
    assert await box.platform_full_sync(connector) and await box.extra(EVERYONE, everything) == {}
    if then == "is renamed":
        api.items["fold-sub"]["name"] = "Drafts, old"
        logged(api, "RENAME", "fold-sub", "u-ann")
    else:
        if "closed" in then:
            api.fail("GET", "/2.0/folders/fold-sub/items", 403, times=1000, code="forbidden_by_policy")
        if "erin" in then:
            api.refuse_as_user.add("u-erin")
        move_across_owners(api, "fold-sub", "fold-board" if "dee" in then else "fold-erin" if "erin" in then else "fold-cat")
        moved_event(api, "fold-sub", "u-ann")

    assert await extra_after(box, connector, EVERYONE, everything, 3) == [{}, {}, {}]
    assert "file-s1" in await box.reads("bob" if then == "is renamed" else "cat", everything)


@pytest.mark.parametrize("then", ["shares it with cat", "takes erin off it", "renames it"])
@pytest.mark.parametrize("owner", ["of another company", "gone before the first sync"])
async def test_a_folder_someone_took_over_keeps_its_content_when_a_colleague_renames_it(box: BoxWorld, owner: str, then: str) -> None:
    """erin and frank work in ann's Shared. Someone whose drive was never synced moves it into a folder nobody in PipesHub sees,
    changes it an hour later, and then frank renames it."""
    api = box.api
    for name in EVERYONE:
        await box.account(name)
    who = "u-dee"
    if owner == "of another company":
        await box.account("pat", member=False)
        who = "u-pat"
        api.external_users.add(who)
        api.refuse_as_user.add(who)
    else:
        api.set_status(who, "inactive", keep_available=True)
    api.add_folder("fold-s", "Shared", "u-ann")
    api.add_folder("fold-n", "Notes", "u-ann", parent="fold-s")
    api.add_file("file-n", "n.txt", "u-ann", parent="fold-n")
    for name in ("erin", "frank"):
        api.collaborate("fold-s", f"u-{name}", role="editor")
    api.add_folder("fold-own", "Their own", who)
    everything = ["fold-s", "fold-n", "file-n"]
    connector = await synced(box)
    move_across_owners(api, "fold-s", "fold-own")
    moved_event(api, "fold-s", who)
    await box.sync(connector)
    assert await box.differences(EVERYONE, everything) == {}

    if then == "shares it with cat":
        api.collaborate("fold-s", "u-cat")
        logged(api, "COLLABORATION_ACCEPT", "fold-s", who, folder_id="fold-s", user_id="u-cat")
    elif then == "takes erin off it":
        api.collaborations["fold-s"] = [c for c in api.collaborations["fold-s"] if c["accessible_by"]["id"] != "u-erin"]
        logged(api, "COLLABORATION_REMOVE", "fold-s", who, folder_id="fold-s", user_id="u-erin")
    else:
        logged(api, "RENAME", "fold-s", who)
    await box.sync(connector)
    api.items["fold-s"]["name"] = "Shared, 2"
    logged(api, "RENAME", "fold-s", "u-frank")

    for _ in range(2):
        await box.sync(connector)
        assert await box.differences(EVERYONE, everything) == {}
    # Named, and not made: PipesHub has no drive of an owner who was never synced.
    assert await connector.data_entities_processor.get_record_group_by_external_id(box.connector_id, who) is None


@pytest.mark.parametrize("new", ["frank, who is gone too", "bob, who is there"])
async def test_a_folder_an_admin_makes_somebody_elses_keeps_what_is_in_it(box: BoxWorld, new: str) -> None:
    """dee is gone, and her content is kept. cat reads Deal of hers. An admin makes it another's, staged here as a change of role without a move."""
    api, who = box.api, "u-frank" if new.startswith("frank") else "u-bob"
    for name in EVERYONE:
        await box.account(name)
    for folder, name, parent in (("fold-d", "Deal", "0"), ("fold-x", "Annex", "fold-d")):
        api.add_folder(folder, name, "u-dee", parent=parent)
    api.add_file("file-t", "terms.txt", "u-dee", parent="fold-d")
    api.add_file("file-x", "x.txt", "u-dee", parent="fold-x")
    api.collaborate("fold-d", "u-cat", role="editor")
    everything = ["fold-d", "fold-x", "file-t", "file-x"]
    connector = await synced(box)
    for name in ("u-dee", *(["u-frank"] if who == "u-frank" else [])):
        status(api, name, "inactive", keep=True)
    await box.sync(connector)
    assert await box.reads("cat", everything) == set(everything)
    for item in everything:
        api.items[item]["owner"] = who
    logged(api, "COLLABORATION_ROLE_CHANGE", "fold-d", "u-ann", folder_id="fold-d", user_id=who)

    for _ in range(2):
        await box.sync(connector)
        assert await box.differences(EVERYONE, everything) == {}


@pytest.mark.parametrize("change", ["erin renames it", "bob accepts a share of it", "its owner had moved it out, which Box did not log"])
@pytest.mark.parametrize("item", ["file-t", "fold-x"])
@pytest.mark.parametrize("owner", ["of another company", "gone, and kept"])
async def test_a_change_by_somebody_who_sees_no_folder_leaves_it_where_who_reads_the_folder_sees_it(
    box: BoxWorld, owner: str, item: str, change: str,
) -> None:
    """cat and frank read Deal, whose owner the app cannot act as. erin works on terms.txt and on Annex, in it, each by a share of its own,
    and sees no folder above them. After a change of one of them cat and frank find it as they do in Box, and what it holds."""
    api = box.api
    for name in EVERYONE:
        await box.account(name)
    who = "u-dee"
    if owner == "of another company":
        await box.account("pat", member=False)
        who = "u-pat"
        api.external_users.add(who)
        api.refuse_as_user.add(who)
    for folder, name, parent in (("fold-d", "Deal", "0"), ("fold-x", "Annex", "fold-d"), ("fold-p", "Private", "0")):
        api.add_folder(folder, name, who, parent=parent)
    api.add_file("file-t", "terms.txt", who, parent="fold-d")
    api.add_file("file-x", "x.txt", who, parent="fold-x")
    for folder, name in (("fold-d", "cat"), ("fold-d", "frank"), ("file-t", "erin"), ("fold-x", "erin")):
        api.collaborate(folder, f"u-{name}", role="editor")
    everything = ["fold-d", "fold-x", "file-t", "file-x"]
    connector = await synced(box)
    if owner == "gone, and kept":
        status(api, who, "inactive", keep=True)
        await box.sync(connector)
    assert await box.differences(EVERYONE, everything) == {}

    if change.startswith("bob"):
        api.collaborate(item, "u-bob")
        kind = api.items[item]["type"]
        logged(api, "COLLABORATION_ACCEPT", item, "u-bob", **{f"{kind}_id": item, "user_id": "u-bob"})
    else:
        if change.startswith("its owner"):
            api.items[item]["parent"] = "fold-p"
        api.items[item]["name"] += ", 2"
        logged(api, "RENAME", item, "u-erin")

    for _ in range(2):
        await box.sync(connector)
        assert await box.differences(EVERYONE, everything) == {}


@pytest.mark.parametrize("back", [False, True], ids=["to B", "to B and back"])
async def test_a_folder_box_keeps_from_the_app_altogether_is_where_its_move_put_it(box: BoxWorld, back: bool) -> None:
    """A policy answers 403 for Drafts, for what it holds and for who works in it, frank among them. People still open it. ann moves
    it from her Q4 to her B: bob reads both, erin only Q4."""
    api = box.api
    sub = await world(box)
    api.collaborate("fold-sub", "u-frank", role="editor")
    api.add_folder("fold-b", "B", "u-ann")
    api.collaborate("fold-b", "u-bob")
    connector = await synced(box)
    for tail in ("", "/items", "/collaborations"):
        api.fail("GET", f"/2.0/folders/fold-sub{tail}", 403, times=100_000, code="forbidden_by_policy")
    for folder in ("fold-b", "fold-q") if back else ("fold-b",):
        move_across_owners(api, "fold-sub", folder)
        moved_event(api, "fold-sub", "u-ann")

    for _ in range(2):
        await box.sync(connector)
        assert await box.differences(EVERYONE, items(sub, "fold-b")) == {}
    assert await box.platform_full_sync(connector)
    assert await box.differences(EVERYONE, items(sub, "fold-b")) == {}
