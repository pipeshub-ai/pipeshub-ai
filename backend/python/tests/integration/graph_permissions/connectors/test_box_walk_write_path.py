"""The Box connector's walk and its sweep, written by the real processor into both graphs and read by the real access
check; Box is the behaviour tests' fake API (``tests/unit/connectors/sources/box/behaviour/box_behaviour_fakes.py``).

A folder moved into another account's folder answers its old owner 404. The sweep asks again about what the walk did
not reach, every read before any write, and only rescues: a record Box shows to someone it asks is written as Box shows
it, parents first; one whose ask failed is kept by the full sync in progress; any other is left as it is, for the
platform's unlink after the next complete full sync, which takes its edges and keeps its node. A platform full sync
here is what ``run_sync_task`` does around ``run_sync``: the sync points deleted, the processor noting what the run
writes, then ``_unlink_what_full_sync_missed`` against the real provider. These are the fakes' cases of
``test_box_walk_moves.py`` on the stores, where inheritance is written when a record is written and the access check
is the real one.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest

from app.config.constants.arangodb import CollectionNames, Connectors
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.connectors.core.sync import sync_runner
from app.connectors.sources.box import governor
from app.models.entities import RecordType
from app.sources.client.box import box as box_client

from ..processor_harness import build_processor
from ..write_path_support import ORG, TS, _seed_app, _suffix

if TYPE_CHECKING:
    from app.connectors.sources.box.connector import BoxConnector

pytestmark = pytest.mark.integration

_BEHAVIOUR = Path(__file__).resolve().parents[3] / "unit" / "connectors" / "sources" / "box" / "behaviour"
if str(_BEHAVIOUR) not in sys.path:
    sys.path.insert(0, str(_BEHAVIOUR))

from box_behaviour_fakes import FakeBoxApi, FakeConfigService, VirtualClock, ccg_config  # noqa: E402
from box_walk_worlds import box_reads  # noqa: E402

LOG = logging.getLogger("box-write-path")


@pytest.fixture(autouse=True)
def no_full_sync_retry_owed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sync_runner, "_INCOMPLETE_FULL_SYNC_RETRYING", set())


async def _seed_member(backend: Any, email: str) -> str:  # noqa: ANN401
    """An active member of the org with a name, as the user list a sync reads finds one."""
    user_id = f"user-{_suffix()}"
    await backend.provider.batch_upsert_nodes(
        [{"_key": user_id, "userId": user_id, "email": email, "orgId": ORG, "fullName": email.split("@")[0],
          "isActive": True, "createdAtTimestamp": TS, "updatedAtTimestamp": TS}],
        collection=CollectionNames.USERS.value,
    )
    await backend.provider.batch_create_edges(
        [{"from_id": user_id, "from_collection": CollectionNames.USERS.value, "to_id": ORG,
          "to_collection": CollectionNames.ORGS.value, "entityType": "ORGANIZATION",
          "createdAtTimestamp": TS, "updatedAtTimestamp": TS}],
        collection=CollectionNames.BELONGS_TO.value,
    )
    return user_id


class Enterprise:
    """A Box enterprise in the fake API, a connector writing it into ``backend`` through the real processor, and the
    org's members by name."""

    def __init__(self, backend: Any, api: FakeBoxApi, connector_id: str, clock: VirtualClock) -> None:  # noqa: ANN401
        self.backend, self.api, self.connector_id = backend, api, connector_id
        # The governor's clock. Runs are an hour apart, as scheduled ones are: on this clock they would otherwise share
        # one breaker window, and runs full of 503s for one file would open the identity's breaker.
        self.clock = clock
        self.emails: dict[str, str] = {}
        self.members: dict[str, str] = {}
        self.kv: dict[str, Any] = {}

    async def account(self, name: str, *, member: bool = True) -> None:
        email = f"{name}-{_suffix()}@acme.test"
        self.emails[name] = email
        self.api.add_user(f"u-{name}", email, name.title())
        if member:
            self.members[name] = await _seed_member(self.backend, email)

    async def connector(self) -> BoxConnector:
        from app.connectors.sources.box.connector import BoxConnector

        processor, _ = build_processor(self.backend.provider, ORG)
        connector = BoxConnector(
            LOG, processor, GraphDataStore(LOG, self.backend.provider),
            FakeConfigService(self.connector_id, ccg_config(), self.kv), self.connector_id, "team", "creator",
        )
        connector.notify = AsyncMock()
        assert await connector.init()
        return connector

    async def sync(self, connector: BoxConnector, *, walk: bool = False) -> None:
        """One run; ``walk``: the event-stream position deleted first, so the run walks (a gap, say)."""
        self.clock.now += 3600
        if walk:
            await self.backend.provider.delete_sync_points_by_connector_id(connector_id=self.connector_id)
        with patch("app.connectors.core.base.data_processor.data_source_entities_processor.is_soft_delete_enabled",
                   AsyncMock(return_value=False)):
            await connector.run_sync()

    async def platform_full_sync(self, connector: BoxConnector) -> bool:
        """A full sync as the platform runs one, with its unlink against the real provider; whether it was complete."""
        self.clock.now += 3600
        processor = connector.data_entities_processor
        await self.backend.provider.delete_sync_points_by_connector_id(connector_id=self.connector_id)
        seen = processor.begin_full_sync_run(self.connector_id)
        try:
            with patch("app.connectors.core.base.data_processor.data_source_entities_processor.is_soft_delete_enabled",
                       AsyncMock(return_value=False)):
                await connector.run_sync()
            complete = connector.full_sync_coverage().complete
            await sync_runner._unlink_what_full_sync_missed(connector, self.connector_id, self.backend.provider, LOG, seen)
        finally:
            processor.end_full_sync_run(self.connector_id, seen)
        return complete

    async def complete_full_sync(self, connector: BoxConnector, most: int = 2) -> list[bool]:
        """Platform full syncs until one is complete (at most ``most``); whether each was."""
        runs: list[bool] = []
        for _ in range(most):
            runs.append(await self.platform_full_sync(connector))
            if runs[-1]:
                break
        return runs

    async def record_id(self, external_id: str) -> str | None:
        record = await self.backend.provider.get_record_by_external_id(self.connector_id, external_id)
        return record.id if record is not None else None

    async def record_ids(self, external_ids: list[str]) -> dict[str, str]:
        return {e: rid for e in external_ids if (rid := await self.record_id(e))}

    async def reads(self, name: str, external_ids: list[str]) -> set[str]:
        """Which of these records the member reads, by the real access check."""
        ids = await self.record_ids(external_ids)
        if not ids:
            return set()
        granted = set((await self.backend.provider.check_access(self.members[name], ORG, node_ids=list(ids.values()))).node_ids)
        return {e for e, rid in ids.items() if rid in granted}

    async def differences(self, names: list[str], external_ids: list[str]) -> dict[str, dict[str, set[str]]]:
        """Per member, what the access check gives beyond what Box shows (extra) and short of it (missing)."""
        out: dict[str, dict[str, set[str]]] = {}
        for name in names:
            have, want = await self.reads(name, external_ids), box_reads(self.api, f"u-{name}") & set(external_ids)
            if have != want:
                out[name] = {"extra": have - want, "missing": want - have}
        return out

    async def extra(self, names: list[str], external_ids: list[str]) -> dict[str, set[str]]:
        return {n: d["extra"] for n, d in (await self.differences(names, external_ids)).items() if d["extra"]}

    async def missing(self, names: list[str], external_ids: list[str]) -> dict[str, set[str]]:
        return {n: d["missing"] for n, d in (await self.differences(names, external_ids)).items() if d["missing"]}


BoxWorld = Enterprise


@pytest.fixture
async def box(backend: Any, monkeypatch: pytest.MonkeyPatch) -> Enterprise:  # noqa: ANN401
    api = FakeBoxApi()
    monkeypatch.setattr(box_client, "HTTPAdapter", lambda **_pool: api)

    # The governor's waits move its clock on at once: Box's pauses and pacing cost these tests no time.
    clock = VirtualClock()
    monkeypatch.setattr(governor, "default_clock", lambda: clock)
    connector_id = f"box-{_suffix()}"
    await _seed_app(backend, connector_id, name="Box", app_type=Connectors.BOX.value, app_group="Box")
    return Enterprise(backend, api, connector_id, clock)


def move_across_owners(api: FakeBoxApi, item_id: str, folder_id: str) -> None:
    """Box re-owns a subtree moved into another account's folder."""
    below, grew = {item_id}, True
    while grew:
        more = {i for i, it in api.items.items() if it["parent"] in below} - below
        below |= more
        grew = bool(more)
    for i in below:
        api.items[i]["owner"] = api.items[folder_id]["owner"]
    api.items[item_id]["parent"] = folder_id


async def team_of(box: Enterprise, names: list[str], *files: str) -> None:
    """ann's Team, shared with each of ``names``, holding ``files``."""
    api = box.api
    api.reports_has_collaborations = True
    await box.account("ann")
    for name in names:
        await box.account(name)
    api.add_folder("fold-t", "Team", "u-ann")
    for f in files:
        api.add_file(f, f"{f}.txt", "u-ann", parent="fold-t")
    for name in names:
        api.collaborate("fold-t", f"u-{name}")


async def test_a_folder_moved_to_another_owner_keeps_what_a_member_still_reads(box: Enterprise) -> None:
    """ann's Outer (shared with bob) holds Box, which holds Team (shared with dee), which holds doc.txt. Box moves into
    cat's folder (cat: a Box account outside the org), so Box re-owns it and ann and bob lose it; dee still reads Team.
    The walk after the move keeps Team and doc.txt for dee, and neither ann nor bob reads Box."""
    api = box.api
    api.reports_has_collaborations = True
    for name in ("ann", "bob", "dee"):
        await box.account(name)
    await box.account("cat", member=False)
    api.add_folder("fold-o", "Outer", "u-ann")
    api.add_folder("fold-b", "Box", "u-ann", parent="fold-o")
    api.add_folder("fold-t", "Team", "u-ann", parent="fold-b")
    api.add_file("doc", "doc.txt", "u-ann", parent="fold-t")
    api.collaborate("fold-o", "u-bob")
    api.collaborate("fold-t", "u-dee")
    api.add_folder("fold-c", "Cat's", "u-cat")
    connector = await box.connector()
    await box.sync(connector)
    everything = ["fold-o", "fold-b", "fold-t", "doc"]
    assert await box.reads("dee", everything) == {"fold-t", "doc"}
    assert await box.reads("bob", everything) == set(everything)
    move_across_owners(api, "fold-b", "fold-c")

    await box.sync(connector, walk=True)

    assert await box.reads("dee", everything) == {"fold-t", "doc"}
    assert await box.reads("bob", everything) == {"fold-o"}
    assert await box.reads("ann", everything) == {"fold-o"}
    assert await box.record_id("fold-b") is not None


async def test_a_folder_moved_to_an_owner_the_app_cannot_act_as_is_left_to_the_unlink(box: Enterprise) -> None:
    """The same move into the folder of an account outside the enterprise: Box answers ann and bob 404 for Box and
    nobody in the org sees it, so the sweep leaves it as it is, and they read it until the platform full sync unlinks
    it (its node stays). Team and doc.txt, which the walk wrote this run, stay for dee alone."""
    api = box.api
    api.reports_has_collaborations = True
    for name in ("ann", "bob", "dee"):
        await box.account(name)
    api.add_folder("fold-o", "Outer", "u-ann")
    api.add_folder("fold-b", "Box", "u-ann", parent="fold-o")
    api.add_folder("fold-t", "Team", "u-ann", parent="fold-b")
    api.add_file("doc", "doc.txt", "u-ann", parent="fold-t")
    api.collaborate("fold-o", "u-bob")
    api.collaborate("fold-t", "u-dee")
    api.add_folder("fold-x", "Ext's", "u-ext")
    connector = await box.connector()
    await box.sync(connector)
    everything = ["fold-o", "fold-b", "fold-t", "doc"]
    stored = await box.record_ids(everything)
    move_across_owners(api, "fold-b", "fold-x")

    await box.sync(connector, walk=True)

    assert await box.record_ids(everything) == stored
    assert await box.extra(["ann", "bob", "dee"], everything) == {"ann": {"fold-b"}, "bob": {"fold-b"}}
    assert await box.reads("dee", everything) == {"fold-t", "doc"}
    assert await box.complete_full_sync(connector) == [True]
    assert await box.record_ids(everything) == stored
    assert await box.differences(["ann", "bob", "dee"], everything) == {}


async def test_nothing_unlinked_is_read_from_box_again(box: Enterprise) -> None:
    """f.txt (in Team, shared with bob) is deleted with no event. The walk leaves it as it is; the platform
    full sync unlinks it, keeping its node, and nobody reads it. No later run asks Box about it: the sweep asks only
    about records stored with their owner's edges. g.txt, deleted later the same way, is unlinked by the next platform
    full sync in turn."""
    await team_of(box, ["bob"], "file-f", "file-g", "file-h")
    connector = await box.connector()
    await box.sync(connector)
    box.api.items.pop("file-f")
    await box.sync(connector, walk=True)
    assert await box.reads("bob", ["file-f"]) == {"file-f"}

    assert await box.complete_full_sync(connector) == [True]

    assert await box.record_id("file-f") is not None
    assert await box.reads("ann", ["file-f"]) == set() and await box.reads("bob", ["file-f"]) == set()
    before = len(box.api.requests)
    await box.sync(connector)
    await box.sync(connector)
    await box.sync(connector, walk=True)
    assert [r.as_user for r in box.api.requests[before:] if r.path == "/2.0/files/file-f"] == []
    box.api.items.pop("file-g")
    assert await box.complete_full_sync(connector) == [True]
    assert await box.reads("bob", ["file-f", "file-g", "file-h"]) == {"file-h"}


async def test_files_deleted_with_no_event_are_unlinked_and_linked_again_when_box_shows_them(box: Enterprise) -> None:
    """Twelve files of Team (shared with bob) are deleted in Box with no event. The walk changes nothing, as on base; the
    platform full sync unlinks them, keeping their nodes, and neither ann nor bob reads them. When Box shows them again,
    the next walk links them again, under the same records, and both read them through Team."""
    api = box.api
    for name in ("ann", "bob"):
        await box.account(name)
    api.add_folder("fold-t", "Team", "u-ann")
    files = [f"f-{n:02d}" for n in range(12)]
    for item_id in files:
        api.add_file(item_id, f"{item_id}.txt", "u-ann", parent="fold-t")
    api.add_file("f-own", "own.txt", "u-ann")
    api.collaborate("fold-t", "u-bob")
    connector = await box.connector()
    await box.sync(connector)
    stored = await box.record_ids(files)
    kept = {i: api.items.pop(i) for i in files}

    await box.sync(connector, walk=True)

    assert await box.record_ids(files) == stored and await box.reads("bob", files) == set(files)
    connector.notify.assert_not_awaited()
    assert await box.complete_full_sync(connector) == [True]
    assert await box.record_ids(files) == stored
    assert await box.reads("ann", [*files, "f-own"]) == {"f-own"}
    assert await box.reads("bob", [*files, "fold-t"]) == {"fold-t"}
    api.items.update(kept)

    await box.sync(connector, walk=True)

    assert await box.record_ids(files) == stored
    assert await box.reads("ann", files) == set(files) and await box.reads("bob", files) == set(files)


async def test_nested_folders_nobody_sees_are_unlinked_and_their_survivor_is_read_by_its_reader(box: Enterprise) -> None:
    """Ann's Outer (shared with bob) > G1 > G2 > {f.txt, s.txt (shared with dee)}; G1 moves into the
    folder of an account outside the enterprise. G1, G2 and f.txt are left as they are until the platform full sync
    unlinks them; s.txt, which the walk wrote through dee's root, is at the top, read only by dee."""
    api = box.api
    api.reports_has_collaborations = True
    for name in ("ann", "bob", "dee"):
        await box.account(name)
    api.add_folder("fold-o", "Outer", "u-ann")
    api.add_folder("g1", "G1", "u-ann", parent="fold-o")
    api.add_folder("g2", "G2", "u-ann", parent="g1")
    api.add_file("f", "f.txt", "u-ann", parent="g2")
    api.add_file("s", "s.txt", "u-ann", parent="g2")
    api.collaborate("fold-o", "u-bob")
    api.collaborate("s", "u-dee")
    api.add_folder("fold-x", "Ext's", "u-ext")
    connector = await box.connector()
    await box.sync(connector)
    ids = ["fold-o", "g1", "g2", "f", "s"]
    stored = await box.record_ids(ids)
    move_across_owners(api, "g1", "fold-x")

    await box.sync(connector, walk=True)

    assert await box.record_ids(ids) == stored
    assert (await box.backend.provider.get_record_by_external_id(box.connector_id, "s")).parent_external_record_id is None
    assert await box.reads("dee", ids) == {"s"} and "s" not in await box.reads("bob", ids)
    assert await box.complete_full_sync(connector) == [True]
    assert await box.record_ids(ids) == stored
    assert await box.differences(["ann", "bob", "dee"], ids) == {}


def tree(api: FakeBoxApi, sub_folders: int, *, access_only: bool = False) -> list[str]:
    """ann's Outer (shared with bob) > Box > Team (shared with dee) > ``sub_folders`` folders, doc.txt in the last.
    Cat's: the folder of a Box account outside the org. ``access_only``: dee's share does not put Team at her root."""
    api.reports_has_collaborations = True
    api.add_folder("fold-o", "Outer", "u-ann")
    api.add_folder("fold-b", "Box", "u-ann", parent="fold-o")
    api.add_folder("fold-t", "Team", "u-ann", parent="fold-b")
    for n in range(sub_folders):
        api.add_folder(f"sub-{n:03d}", f"Sub {n}", "u-ann", parent="fold-t")
    api.add_file("doc", "doc.txt", "u-ann", parent=f"sub-{sub_folders - 1:03d}" if sub_folders else "fold-t")
    api.collaborate("fold-o", "u-bob")
    api.collaborate("fold-t", "u-dee", access_only=access_only)
    api.add_folder("fold-c", "Cat's", "u-cat")
    return ["fold-o", "fold-b", "fold-t", "doc"] + [f"sub-{n:03d}" for n in range(sub_folders)]


@pytest.mark.parametrize("away", ["hidden", "kept available"])
async def test_a_returning_owner_whose_tree_moved_while_away_keeps_every_record(box: Enterprise, away: str) -> None:
    """Ann is deactivated; while she is away her Box folder (Team inside, shared with
    dee) moves into cat's folder; dee sees Team at her root. ann comes back, and the incremental run restores her and
    asks by the sweep's rule about what her root walk did not reach, every read before any write, written parents
    first. Kept available (120 sub-folders), dee reads the whole tree at once, and nobody Box. Hidden, the hide step took
    dee's grants with ann's, so nobody the sweep asks sees the tree: it stays stored, read by nobody, until the next walk.
    Through the platform full sync and its unlink, every record of the tree keeps its id and nobody reads more than Box
    shows."""
    api = box.api
    for name in ("ann", "bob", "dee"):
        await box.account(name)
    await box.account("cat", member=False)
    ids = tree(api, 2 if away == "hidden" else 120)
    the_tree = set(ids) - {"fold-o", "fold-b"}
    connector = await box.connector()
    await box.sync(connector)
    stored = await box.record_ids(ids)
    api.set_status("u-ann", "inactive", keep_available=(away == "kept available"))
    await box.sync(connector)
    move_across_owners(api, "fold-b", "fold-c")
    api.set_status("u-ann", "active")

    await box.sync(connector)

    assert await box.record_ids(ids) == stored
    assert await box.missing(["ann", "bob", "dee"], ids) == ({"dee": the_tree} if away == "hidden" else {})
    assert await box.extra(["ann", "bob", "dee"], ids) == {}
    assert await box.complete_full_sync(connector) == [True]
    assert await box.differences(["ann", "bob", "dee"], ids) == {}
    assert await box.record_ids(ids) == stored


async def test_a_returning_owner_whose_group_shared_tree_moved_keeps_what_the_groups_member_reads(box: Enterprise) -> None:
    """Ann's Team is shared with a Box group dee is in; ann is away (kept available) while Box
    moves into cat's folder, and comes back. The sweep asks the members of the groups holding a grant, so dee keeps
    Team and doc.txt, under the same records, through the platform full sync that unlinks Box."""
    api = box.api
    api.resolves_groups = True
    api.reports_has_collaborations = True
    for name in ("ann", "bob", "dee"):
        await box.account(name)
    await box.account("cat", member=False)
    api.add_group("g-team", "Team readers", ("u-dee",))
    api.add_folder("fold-o", "Outer", "u-ann")
    api.add_folder("fold-b", "Box", "u-ann", parent="fold-o")
    api.add_folder("fold-t", "Team", "u-ann", parent="fold-b")
    api.add_file("doc", "doc.txt", "u-ann", parent="fold-t")
    api.collaborate("fold-o", "u-bob")
    api.collaborate("fold-t", "g-team", kind="group")
    api.add_folder("fold-c", "Cat's", "u-cat")
    connector = await box.connector()
    await box.sync(connector)
    ids = ["fold-o", "fold-b", "fold-t", "doc"]
    assert {"fold-t", "doc"} <= await box.reads("dee", ids)
    stored = await box.record_ids(ids)
    api.set_status("u-ann", "inactive", keep_available=True)
    await box.sync(connector)
    move_across_owners(api, "fold-b", "fold-c")
    api.set_status("u-ann", "active")

    await box.sync(connector)

    assert await box.record_ids(ids) == stored
    assert await box.missing(["ann", "bob", "dee"], ids) == {}
    assert await box.complete_full_sync(connector) == [True]
    assert await box.differences(["ann", "bob", "dee"], ids) == {} and await box.record_ids(ids) == stored


@pytest.mark.parametrize("size", [2, 120], ids=["batch of 1", "120 folders"])
async def test_an_access_only_tree_moved_across_owners_keeps_what_its_reader_reads(box: Enterprise, size: int) -> None:
    """Dee's access-only share of Team: no root shows it, so the sweep asks about the moved
    tree, and dee sees it: it is written into cat's drive, parents first. The platform full sync keeps every record of
    the tree and unlinks Box alone."""
    api = box.api
    for name in ("ann", "bob", "dee"):
        await box.account(name)
    await box.account("cat", member=False)
    ids = tree(api, size, access_only=True)
    connector = await box.connector()
    if size == 2:
        connector.batch_size = 1
    await box.sync(connector)
    stored = await box.record_ids(ids)
    assert "doc" in await box.reads("dee", ids)
    move_across_owners(api, "fold-b", "fold-c")

    assert await box.complete_full_sync(connector) == [True]

    assert await box.record_ids(ids) == stored
    assert await box.differences(["ann", "bob", "dee"], ids) == {}


@pytest.mark.parametrize("how", ["a root failed", "resumed"])
async def test_an_item_kept_under_a_folder_that_left_with_it_is_not_read_through_it(box: Enterprise, how: str) -> None:
    """G1 (in Outer, shared with bob) moves into the folder of an account outside the
    enterprise; s.txt in it is shared with dee. The walk reaches s.txt through dee's root and cannot read its owner; no
    listing of the run has it in G1, so s.txt goes to the top and neither ann nor bob reads it, whether a root failed
    or a resumed walk skips Outer. G1, left as it is, is unlinked by the next complete platform full sync."""
    api = box.api
    api.reports_has_collaborations = True
    for name in ("ann", "bob", "dee"):
        await box.account(name)
    api.add_folder("fold-o", "Outer", "u-ann")
    api.add_folder("g1", "G1", "u-ann", parent="fold-o")
    api.add_file("s", "s.txt", "u-ann", parent="g1")
    api.collaborate("fold-o", "u-bob")
    api.collaborate("s", "u-dee")
    api.add_folder("fold-e", "Dee's", "u-dee")
    api.add_folder("fold-e2", "Inner", "u-dee", parent="fold-e")
    api.collaborate("fold-e", "u-bob")
    api.add_folder("fold-x", "Ext's", "u-ext")
    connector = await box.connector()
    await box.sync(connector)
    if how == "a root failed":
        move_across_owners(api, "g1", "fold-x")
        api.fail("GET", "/2.0/folders/fold-e2/items", 500, times=50)
        await box.sync(connector, walk=True)
        assert "s" not in await box.reads("bob", ["s"]) | await box.reads("ann", ["s"])
        api.faults.clear()
        await box.sync(connector)                               # the walk is owed: it resumes and settles
    else:
        budget_left = {"on": True}
        connector._walk_budget = lambda: budget_left["on"]
        api.flip("/2.0/folders/fold-e/collaborations", "u-dee", lambda: budget_left.update(on=False))
        await box.sync(connector, walk=True)
        move_across_owners(api, "g1", "fold-x")
        budget_left["on"] = True
        await box.sync(connector)

    ids = ["fold-o", "g1", "s", "fold-e", "fold-e2"]
    assert "s" in await box.reads("dee", ids)
    assert "s" not in await box.reads("bob", ids) | await box.reads("ann", ids)
    assert await box.complete_full_sync(connector) == [True]
    assert await box.differences(["ann", "bob", "dee"], ids) == {}


@pytest.mark.parametrize("owner", ["outside the enterprise", "deactivated, kept available"])
async def test_an_item_is_not_kept_under_a_folder_whose_listing_failed(box: Enterprise, owner: str) -> None:
    """Team (shared with bob) holds z.txt, also shared with dee; their owner is one the app cannot
    act as. With no event, z.txt moves into its owner's Private folder; the walk's listing of Team as bob fails, and
    the walk's next run settles. bob must not read z.txt; dee must."""
    api = box.api
    api.reports_has_collaborations = True
    await box.account("bob")
    await box.account("dee")
    if owner == "outside the enterprise":
        who = "u-ext"
    else:
        await box.account("ann")
        who = "u-ann"
    api.add_folder("fold-t", "Team", who)
    api.add_file("z-file", "z.txt", who, parent="fold-t")
    api.add_folder("fold-p", "Private", who)
    api.collaborate("fold-t", "u-bob")
    api.collaborate("z-file", "u-dee")
    connector = await box.connector()
    await box.sync(connector)
    assert await box.reads("bob", ["z-file", "fold-t"]) == {"z-file", "fold-t"}
    if who == "u-ann":
        api.set_status("u-ann", "inactive", keep_available=True)
        await box.sync(connector)
    api.items["z-file"]["parent"] = "fold-p"
    api.fail("GET", "/2.0/folders/fold-t/items", 500, times=50, as_user="u-bob")

    await box.sync(connector, walk=True)
    api.faults.clear()
    await box.sync(connector)
    await box.sync(connector)

    assert {n: await box.reads(n, ["z-file"]) for n in ("bob", "dee")} == {"bob": set(), "dee": {"z-file"}}


@pytest.mark.parametrize("fault", ["429 to the owner", "503 to every identity"])
async def test_a_failed_ask_keeps_its_record_for_that_full_sync_and_the_next_one_takes_it(box: Enterprise, fault: str) -> None:
    """f.txt (in Team, shared with bob) is deleted in Box with no event. A platform full sync's
    ask about it fails (a 429 that does not clear, or a 503): that full sync is complete, its unlink runs and keeps
    f.txt, which bob reads as before, and takes nothing else. Once Box answers, the next platform full sync finds
    nobody who sees f.txt and unlinks it."""
    await team_of(box, ["bob"], "file-f", "file-g")
    connector = await box.connector()
    await box.sync(connector)
    stored = await box.record_id("file-f")
    box.api.items.pop("file-f")
    if fault == "429 to the owner":
        box.api.fail("GET", "/2.0/files/file-f", 429, times=50, headers={"Retry-After": "1"}, as_user="u-ann")
    else:
        box.api.fail("GET", "/2.0/files/file-f", 503, times=50)

    assert await box.platform_full_sync(connector) is True

    assert await box.record_id("file-f") == stored
    assert await box.reads("bob", ["file-f", "file-g"]) == {"file-f", "file-g"}
    box.api.faults.clear()
    assert await box.complete_full_sync(connector) == [True]
    assert await box.reads("bob", ["file-f", "file-g"]) == {"file-g"}
    assert await box.reads("ann", ["file-f", "file-g"]) == {"file-g"}


@pytest.mark.parametrize("how", ["eleven members", "a group of eleven"])
async def test_a_file_gone_from_a_folder_shared_with_eleven_is_read_by_nobody_after_a_complete_full_sync(
    box: Enterprise, how: str,
) -> None:
    """Team is shared with eleven members, directly or through one Box group; f.txt
    in it is deleted for good with no event. After the next complete platform full sync nobody reads it, as on base."""
    people = [f"p{n:02d}" for n in range(11)]
    api = box.api
    api.reports_has_collaborations = True
    api.resolves_groups = True
    await box.account("ann")
    for name in people:
        await box.account(name)
    api.add_folder("fold-t", "Team", "u-ann")
    api.add_file("file-f", "f.txt", "u-ann", parent="fold-t")
    api.add_file("file-g", "g.txt", "u-ann", parent="fold-t")
    if how == "eleven members":
        for name in people:
            api.collaborate("fold-t", f"u-{name}")
    else:
        api.add_group("g-team", "Team", tuple(f"u-{name}" for name in people))
        api.collaborate("fold-t", "g-team", kind="group")
    connector = await box.connector()
    await box.sync(connector)
    assert await box.reads("p00", ["file-f"]) == {"file-f"}
    api.items.pop("file-f")

    assert await box.complete_full_sync(connector) == [True]

    assert [n for n in ["ann", *people] if await box.reads(n, ["file-f"])] == []
    assert await box.reads("p10", ["file-f", "file-g"]) == {"file-g"}


# ---- the sweep's two rules through the real processor, access check and unlink --------------------------------------

async def parent_of(box: Enterprise, external_id: str) -> str | None:
    record = await box.backend.provider.get_record_by_external_id(box.connector_id, external_id)
    return record.parent_external_record_id if record is not None else "<not stored>"


async def platform_full_sync_whose_prep_failed(box: Enterprise, connector: BoxConnector) -> None:
    """A platform full sync whose preparation could not delete the sync points: the cursor stays, so the connector runs
    incrementally, and the platform skips its unlink after it."""
    processor = connector.data_entities_processor
    seen = processor.begin_full_sync_run(box.connector_id)
    try:
        with patch("app.connectors.core.base.data_processor.data_source_entities_processor.is_soft_delete_enabled",
                   AsyncMock(return_value=False)):
            await connector.run_sync()
    finally:
        processor.end_full_sync_run(box.connector_id, seen)


@pytest.mark.parametrize("run", ["platform full, complete", "platform full, cut short", "platform full, preparation failed",
                                 "connector walk", "incremental"])
async def test_a_record_moved_while_its_owner_was_away_is_not_read_at_its_old_place(box: Enterprise, run: str) -> None:
    """zed (a Box account outside PipesHub) owns Team (shared with bob), holding plan.txt, and Mine. zed is deactivated
    (its content kept available); while away, with no event, plan.txt moves from Team to Mine; zed comes back. A
    complete platform full sync leaves it to the unlink, which takes it; any other run writes it in Mine. bob never
    reads it through Team."""
    api = box.api
    api.reports_has_collaborations = True
    await box.account("ann")
    await box.account("bob")
    await box.account("zed", member=False)
    api.add_folder("fold-team", "Team", "u-zed")
    api.collaborate("fold-team", "u-bob")
    api.add_folder("fold-own", "Mine", "u-zed")
    api.add_file("file-plan", "plan.txt", "u-zed", parent="fold-team")
    api.add_folder("fold-ann", "Ann's", "u-ann")
    connector = await box.connector()
    await box.sync(connector)
    ids = ["fold-team", "fold-own", "file-plan", "fold-ann"]
    assert "file-plan" in await box.reads("bob", ids)
    api.set_status("u-zed", "inactive", keep_available=True)
    await box.sync(connector)
    api.items["file-plan"]["parent"] = "fold-own"
    api.set_status("u-zed", "active")

    if run == "platform full, preparation failed":
        # No unlink follows, so the run must not read the last full run's coverage as its own.
        await platform_full_sync_whose_prep_failed(box, connector)
    elif run.startswith("platform full"):
        if run.endswith("cut short"):
            api.fail("GET", "/2.0/folders/fold-ann/items", 503, times=100_000)
        complete = await box.platform_full_sync(connector)
        assert complete is run.endswith("complete")
    elif run == "connector walk":
        await box.sync(connector, walk=True)
    else:
        await box.sync(connector)

    assert "file-plan" not in await box.reads("bob", ids)
    if run != "platform full, complete":
        assert await parent_of(box, "file-plan") == "fold-own"


@pytest.mark.parametrize("run", ["platform full", "connector walk"])
async def test_what_arrived_under_a_folder_the_reread_cannot_vouch_for_goes_to_the_top(box: Enterprise, run: str) -> None:
    """zed (outside PipesHub) owns Bob's (shared with bob) holding Nested (shared with ann), holding old.txt. zed is
    deactivated (kept available); while away, with no event, bob's share is removed and new.txt is added to Nested; zed
    comes back, and the re-read of Bob's as zed keeps failing. new.txt goes to the top: bob does not read it."""
    api = box.api
    api.reports_has_collaborations = True
    await box.account("ann")
    await box.account("bob")
    await box.account("zed", member=False)
    api.add_folder("fold-bob", "Bob's", "u-zed")
    api.collaborate("fold-bob", "u-bob")
    api.add_folder("fold-nest", "Nested", "u-zed", parent="fold-bob")
    api.collaborate("fold-nest", "u-ann")
    api.add_file("file-old", "old.txt", "u-zed", parent="fold-nest")
    connector = await box.connector()
    await box.sync(connector)
    ids = ["fold-bob", "fold-nest", "file-old", "file-new"]
    assert "file-old" in await box.reads("bob", ids)
    api.set_status("u-zed", "inactive", keep_available=True)
    await box.sync(connector)
    api.collaborations["fold-bob"] = []
    api.add_file("file-new", "new.txt", "u-zed", parent="fold-nest")
    api.set_status("u-zed", "active")
    api.fail("GET", "/2.0/folders/fold-bob", 503, times=100_000, as_user="u-zed")

    if run == "platform full":
        await box.platform_full_sync(connector)
    else:
        await box.sync(connector, walk=True)

    assert "file-new" not in await box.reads("bob", ids)
    assert await parent_of(box, "file-new") is None


@pytest.mark.parametrize("depth", [0, 1, 2])
async def test_a_failed_sweep_ask_folders_up_vouches_for_nothing_under_them(box: Enterprise, depth: int) -> None:
    """Through a complete platform full sync: zed (outside PipesHub) owns Bob's (shared with bob); ``depth``
    folders lie between Bob's and Nested (shared with ann). bob's share is removed with no event and new.txt added to
    Nested; the sweep's ask about Bob's fails as zed. new.txt goes to the top: bob does not read it."""
    api = box.api
    api.reports_has_collaborations = True
    await box.account("ann")
    await box.account("bob")
    await box.account("zed", member=False)
    api.add_folder("fold-bob", "Bob's", "u-zed")
    api.collaborate("fold-bob", "u-bob")
    above = "fold-bob"
    for n in range(depth):
        api.add_folder(f"fold-x{n}", f"X{n}", "u-zed", parent=above)
        above = f"fold-x{n}"
    api.add_folder("fold-nest", "Nested", "u-zed", parent=above)
    api.collaborate("fold-nest", "u-ann")
    api.add_file("file-old", "old.txt", "u-zed", parent="fold-nest")
    connector = await box.connector()
    await box.sync(connector)
    ids = ["fold-bob", *[f"fold-x{n}" for n in range(depth)], "fold-nest", "file-old", "file-new"]
    assert "file-old" in await box.reads("bob", ids)
    api.collaborations["fold-bob"] = []
    api.add_file("file-new", "new.txt", "u-zed", parent="fold-nest")
    api.fail("GET", "/2.0/folders/fold-bob", 503, times=100_000, as_user="u-zed")

    assert await box.platform_full_sync(connector) is True

    assert "file-new" not in await box.reads("bob", ids)
    assert await parent_of(box, "file-new") is None


# ---- The sweep's sparing bound, kept in a sync point the full-sync prep keeps and connector deletion removes ----

async def sweep_asks(box: Enterprise) -> dict[str, int] | None:
    from app.connectors.sources.box.state import SweepAsks

    doc = await box.backend.provider.get_sync_point(f"{ORG}/{box.connector_id}/records/sweep_asks", CollectionNames.SYNC_POINTS.value)
    return None if doc is None else SweepAsks.from_doc(doc).failures


async def test_a_record_whose_ask_always_fails_is_unlinked_at_the_fourth_complete_platform_full_sync(box: Enterprise) -> None:
    """ann's Team (shared with bob) holds f.txt and g.txt. f.txt is deleted for good with no event, and every GET of it
    answers 503. Each platform full sync's preparation deletes the connector's sync points but keeps ``sweep_asks``, so
    three complete ones spare f.txt, counting 1, 2, 3, and the fourth's unlink takes it. g.txt stays."""
    api = box.api
    api.reports_has_collaborations = True
    await box.account("ann")
    await box.account("bob")
    api.add_folder("fold-t", "Team", "u-ann")
    api.add_file("file-f", "f.txt", "u-ann", parent="fold-t")
    api.add_file("file-g", "g.txt", "u-ann", parent="fold-t")
    api.collaborate("fold-t", "u-bob")
    connector = await box.connector()
    await box.sync(connector)
    api.items.pop("file-f")
    api.fail("GET", "/2.0/files/file-f", 503, times=100_000)
    ids = ["file-f", "file-g"]

    for run in (1, 2, 3):
        assert await box.platform_full_sync(connector) is True
        assert await box.reads("bob", ids) == {"file-f", "file-g"}, run
        assert await sweep_asks(box) == {"file-f": run}
        connector = await box.connector()                            # a restart between runs reads the same counts

    assert await box.platform_full_sync(connector) is True
    assert await box.reads("bob", ids) == {"file-g"}


async def test_deleting_the_connector_removes_its_sweep_counts(box: Enterprise) -> None:
    """The ``sweep_asks`` sync point names its connector like every other, so deleting the connector instance removes
    it, though a full sync's preparation keeps it."""
    api = box.api
    api.reports_has_collaborations = True
    await box.account("ann")
    await box.account("bob")
    api.add_folder("fold-t", "Team", "u-ann")
    api.add_file("file-f", "f.txt", "u-ann", parent="fold-t")
    api.collaborate("fold-t", "u-bob")
    connector = await box.connector()
    await box.sync(connector)
    api.items.pop("file-f")
    api.fail("GET", "/2.0/files/file-f", 503, times=100_000)
    assert await box.platform_full_sync(connector) is True
    assert await sweep_asks(box) == {"file-f": 1}

    result = await box.backend.provider.delete_connector_instance(box.connector_id, ORG)

    assert result.get("success") is True, result
    assert await sweep_asks(box) is None


async def test_a_platform_full_sync_whose_preparation_failed_keeps_the_sweep_counts(box: Enterprise) -> None:
    """Two complete platform full syncs count f.txt to 2. The next platform full sync's preparation
    fails: the sync points stay, so the connector runs incrementally, and the platform skips its unlink. Its counts
    stay 2, and the 2nd complete platform full sync after it takes f.txt."""
    api = box.api
    api.reports_has_collaborations = True
    await box.account("ann")
    await box.account("bob")
    api.add_folder("fold-t", "Team", "u-ann")
    api.add_file("file-f", "f.txt", "u-ann", parent="fold-t")
    api.add_file("file-g", "g.txt", "u-ann", parent="fold-t")
    api.collaborate("fold-t", "u-bob")
    connector = await box.connector()
    await box.sync(connector)
    api.items.pop("file-f")
    api.fail("GET", "/2.0/files/file-f", 503, times=100_000)
    for _ in range(2):
        assert await box.platform_full_sync(connector) is True
    assert await sweep_asks(box) == {"file-f": 2}
    processor = connector.data_entities_processor
    seen = processor.begin_full_sync_run(box.connector_id)
    try:
        with patch("app.connectors.core.base.data_processor.data_source_entities_processor.is_soft_delete_enabled",
                   AsyncMock(return_value=False)):
            await connector.run_sync()                                # no delete of the sync points, no unlink after
    finally:
        processor.end_full_sync_run(box.connector_id, seen)

    assert await sweep_asks(box) == {"file-f": 2}
    assert await box.platform_full_sync(connector) is True
    assert await box.reads("bob", ["file-f", "file-g"]) == {"file-f", "file-g"}
    assert await box.platform_full_sync(connector) is True
    assert await box.reads("bob", ["file-f", "file-g"]) == {"file-g"}


async def test_a_record_set_aside_in_a_platform_full_sync_whose_preparation_failed_is_written(box: Enterprise) -> None:
    """On the stores. zed, a PipesHub user at first (its walk stores Up and Dest), owns Team (shared
    with bob) holding plan.txt, shared with ann and carol (outside PipesHub). zed leaves PipesHub and Box (content kept
    available). While away, with no event, Box moves plan.txt into Up/Dest and removes ann's share; zed comes back to
    Box only, and its read of Dest keeps failing. The next run is a platform full sync whose preparation failed. The
    re-read sets plan.txt aside, and as no unlink follows, the end-of-run step writes it at its stored place with its own
    list: ann, whose share Box removed, does not read it."""
    api = box.api
    api.reports_has_collaborations = True
    await box.account("ann")
    await box.account("bob")
    await box.account("zed")
    await box.account("carol", member=False)
    api.add_folder("fold-team", "Team", "u-zed")
    api.collaborate("fold-team", "u-bob")
    api.add_folder("fold-up", "Up", "u-zed")
    api.add_folder("fold-dest", "Dest", "u-zed", parent="fold-up")
    api.add_file("file-plan", "plan.txt", "u-zed", parent="fold-team")
    api.collaborate("file-plan", "u-ann")
    api.collaborate("file-plan", "u-carol")
    connector = await box.connector()
    await box.sync(connector)
    assert await box.platform_full_sync(connector) is True
    assert "file-plan" in await box.reads("ann", ["file-plan"])
    await box.backend.provider.update_node(box.members["zed"], CollectionNames.USERS.value, {"isActive": False})
    api.set_status("u-zed", "inactive", keep_available=True)
    await box.sync(connector)
    api.items["file-plan"]["parent"] = "fold-dest"
    api.collaborations["file-plan"] = [c for c in api.collaborations["file-plan"] if c["accessible_by"]["id"] != "u-ann"]
    api.set_status("u-zed", "active")
    api.fail("GET", "/2.0/folders/fold-dest", 503, times=100_000, as_user="u-zed")

    await platform_full_sync_whose_prep_failed(box, connector)

    assert "file-plan" not in await box.reads("ann", ["file-plan"])
    assert await parent_of(box, "file-plan") == "fold-team"


@pytest.mark.parametrize("run", ["a run that lists again", "a full sync"])
@pytest.mark.parametrize("since", ["nothing", "they went to cat"])
async def test_what_an_earlier_version_left_in_a_drive_leaves_it(box: BoxWorld, since: str, run: str) -> None:
    """ann put top.pdf and Top, with t.txt in it, from the top of her files into a partner's P, which cat works in too. An earlier
    version met that when it listed Box again, and wrote them as in no drive: a write that names none leaves none. So once ann
    has left P she went on reading them, whatever ran, and also once they had moved on into cat's own folder."""
    api = box.api
    for name in ("ann", "cat"):
        await box.account(name)
    await box.account("pat", member=False)
    api.external_users.add("u-pat")
    api.refuse_as_user.add("u-pat")
    api.add_folder("fold-p", "P", "u-pat")
    api.collaborate("fold-p", "u-cat", role="editor")
    api.add_folder("fold-cat", "Cat's", "u-cat")
    api.add_file("file-top", "top.pdf", "u-ann")
    api.add_folder("fold-top", "Top", "u-ann")
    api.add_file("file-t", "t.txt", "u-ann", parent="fold-top")
    connector = await box.connector()
    await box.sync(connector)
    processor, moved = connector.data_entities_processor, ["fold-top", "file-top", "file-t"]
    for folder, drive in (("fold-p", None), ("fold-cat", "u-cat"))[:1 if since == "nothing" else 2]:
        for item in ("fold-top", "file-top"):
            move_across_owners(api, item, folder)
        for item in moved:
            record = await processor.get_file_record_by_id(await box.record_id(item))
            # As the connector writes it: it does not know the stored group, by whose id the processor would take the link away.
            record.external_record_group_id, record.record_group_type, record.record_group_id = drive, None, None
            record.parent_external_record_id, record.parent_record_type = api.items[item]["parent"], RecordType.FILE
            record.adds_permissions = True
            await processor.on_new_records([(record, [])])
    await box.sync(connector)
    before = await box.differences(["ann", "cat"], ["fold-p", "fold-cat", *moved])
    assert set(before) == {"ann"} and {"fold-top", "file-top"} <= before["ann"]["extra"]

    if run == "a full sync":
        assert await box.platform_full_sync(connector)
    else:
        await box.sync(connector, walk=True)

    assert await box.differences(["ann", "cat"], ["fold-p", "fold-cat", *moved]) == {}
    assert await processor.get_records_owned_by(box.connector_id, [], ["u-ann"]) == []
