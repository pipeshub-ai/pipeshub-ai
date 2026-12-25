"""Links between records of different connectors come out the same in every order and overlap of their saves.

Each world runs every interleaving of its actors' steps (or a seeded sample past ``MAX_ENUMERATED_ORDERS``) in both
isolation modes, through the real link code (``record_refs``, ``link_phase1``, ``link_phase2``, ``link_jobs``) over the
store double of ``link_world``. After every run the stored address-matched links equal the links the final records
give (``all_present``), one per (holder, target, relation), and nothing is left owed. When no step failed or crashed,
that holds before the reconciler runs too.
"""

from __future__ import annotations

import contextlib
import faulthandler

import pytest

from app.config.constants.arangodb import Connectors
from app.connectors.core.base.data_processor.link_phase2 import (
    LinkPhase2InTransaction,
    LinkRunner,
    LinkWork,
    collecting_link_work,
)
from app.models.entities import RecordType
from tests.unit.connectors.core.links.link_world import (
    MUTATIONS,
    ORG,
    READ_COMMITTED,
    SNAPSHOT,
    Crash,
    Spec,
    World,
    explore,
    run_world,
)

pytestmark = pytest.mark.timeout(900)

MODES = [READ_COMMITTED, SNAPSHOT]


@pytest.fixture(autouse=True)
def _no_stack_dump() -> None:
    """The slowest worlds can pass unit-test.yml's 300 s stack dump, which crashed a running worker; the limit above ends a hang."""
    faulthandler.cancel_dump_traceback_later()


SITE = "https://acme.atlassian.net"
WIKI = f"{SITE}/wiki/spaces/ENG/pages/4242/Release+plan"
WIKI_PASTED = f"{SITE}/wiki/spaces/ENG/pages/4242/Old+title?focusedCommentId=1"
ISSUE_A = f"{SITE}/browse/PA-1"
ISSUE_B = f"{SITE}/browse/PB-2"
OTHER_SITE = "https://beta.atlassian.net"


def _page(rid: str = "page-b", url: str = WIKI, **kw: object) -> Spec:
    return Spec(rid, url, connector=Connectors.CONFLUENCE, record_type=RecordType.CONFLUENCE_PAGE, **kw)


def _issue(rid: str, url: str, mentions: list[str] | None = None, **kw: object) -> Spec:
    return Spec(rid, url, list(mentions or []), **kw)


async def _all_orders(mode: str, actors, *, setup=None, mutations=frozenset()) -> int:
    async def one(choices: list[int]) -> list[tuple[int, int]]:
        return await run_world(mode, choices, actors, setup=setup, mutations=mutations)

    runs, _seed = await explore(one)
    return runs


# ---------------------------------------------------------------------------------------------------------------------
# Every order of small worlds: one link, two holders naming each other, a ticket and its attachment at one address, an edit racing a target, a rename


@pytest.mark.parametrize("mode", MODES)
async def test_an_issue_pasting_a_page_address_joins_in_every_order(mode: str) -> None:
    runs = await _all_orders(mode, lambda w: {
        "issue": lambda: w.save(_issue("issue-a", ISSUE_A, [WIKI_PASTED])),
        "page": lambda: w.save(_page()),
    })
    assert runs > 20


@pytest.mark.parametrize("mode", MODES)
async def test_two_issues_naming_each_other_by_key_and_by_address(mode: str) -> None:
    await _all_orders(mode, lambda w: {
        "a": lambda: w.save(_issue("issue-a", ISSUE_A, ["PB-2"])),
        "b": lambda: w.save(_issue("issue-b", ISSUE_B, [ISSUE_A])),
    })


@pytest.mark.parametrize("mode", MODES)
async def test_the_ticket_not_its_attachment_at_one_address(mode: str) -> None:
    await _all_orders(mode, lambda w: {
        "holder": lambda: w.save(_page("page-h", mentions=[ISSUE_B])),
        "ticket": lambda: w.save(_issue("ticket-b", ISSUE_B)),
        "attachment": lambda: w.save(_issue("att-b", ISSUE_B, record_type=RecordType.FILE, dependent=True)),
    })


@pytest.mark.parametrize("mode", MODES)
async def test_an_edit_removing_the_reference_races_the_target_being_saved_deleted_and_saved_again(mode: str) -> None:
    async def setup(w: World) -> None:
        await w.save(_issue("issue-a", ISSUE_A, [WIKI]))

    async def target(w: World) -> None:
        await w.save(_page())
        await w.hard_delete("page-b")
        await w.save(_page())

    await _all_orders(mode, lambda w: {
        "edit": lambda: w.save(_issue("issue-a", ISSUE_A, [])),
        "target": lambda: target(w),
    }, setup=setup)


@pytest.mark.parametrize("mode", MODES)
async def test_a_rename_moves_the_target_while_two_holders_name_the_old_and_the_new_address(mode: str) -> None:
    old = f"{SITE}/wiki/spaces/OLD/pages/7"
    new = f"{SITE}/wiki/spaces/NEW/pages/8"

    async def setup(w: World) -> None:
        await w.save(_page("page-b", old))

    await _all_orders(mode, lambda w: {
        "rename": lambda: w.save(_page("page-b", new)),
        "old": lambda: w.save(_issue("issue-a", ISSUE_A, [old])),
        "new": lambda: w.save(_issue("issue-c", f"{SITE}/browse/PC-3", [new])),
    }, setup=setup)


# ---------------------------------------------------------------------------------------------------------------------
# Changes over time and crashes


@pytest.mark.parametrize("mode", MODES)
async def test_a_crash_after_a_key_is_removed_is_repaired_by_the_key_lane(mode: str) -> None:
    old = f"{SITE}/wiki/spaces/OLD/pages/7"

    async def setup(w: World) -> None:
        await w.save(_page("page-b", old))
        await w.save(_issue("issue-a", ISSUE_A, [old]))

    await _all_orders(mode, lambda w: {
        "rename": lambda: w.save(_page("page-b", f"{SITE}/wiki/spaces/NEW/pages/8"), crash=True),
        "holder": lambda: w.save(_issue("issue-c", f"{SITE}/browse/PC-3", [old])),
    }, setup=setup)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("delete", ["soft_delete", "hard_delete"])
async def test_a_crash_after_a_target_is_deleted_lets_the_second_best_take_over(mode: str, delete: str) -> None:
    async def setup(w: World) -> None:
        await w.save(_issue("ticket-b", ISSUE_B))
        await w.save(_issue("att-b", ISSUE_B, record_type=RecordType.FILE, dependent=True))
        await w.save(_page("page-h", mentions=[ISSUE_B]))

    await _all_orders(mode, lambda w: {
        "delete": lambda: getattr(w, delete)("ticket-b", crash=True),
        "other": lambda: w.save(_page("page-i", f"{SITE}/wiki/spaces/ENG/pages/5", mentions=[ISSUE_B])),
    }, setup=setup)


@pytest.mark.parametrize("mode", MODES)
async def test_a_target_soft_deleted_then_restored_loses_and_regains_its_referrers(mode: str) -> None:
    async def setup(w: World) -> None:
        await w.save(_page())

    async def trash_and_back(w: World) -> None:
        await w.soft_delete("page-b")
        await w.restore("page-b")

    await _all_orders(mode, lambda w: {
        "holder": lambda: w.save(_issue("issue-a", ISSUE_A, [WIKI])),
        "trash": lambda: trash_and_back(w),
    }, setup=setup)


@pytest.mark.parametrize("mode", MODES)
async def test_a_placeholder_that_becomes_a_real_record_joins_in_every_order(mode: str) -> None:
    async def setup(w: World) -> None:
        await w.save(_page(placeholder=True, reads_links=False))

    await _all_orders(mode, lambda w: {
        "holder": lambda: w.save(_issue("issue-a", ISSUE_A, [WIKI])),
        "promote": lambda: w.save(_page()),
    }, setup=setup)


@pytest.mark.parametrize("mode", MODES)
async def test_a_holder_whose_own_address_moves_repicks_its_own_site_for_a_bare_key(mode: str) -> None:
    async def setup(w: World) -> None:
        await w.save(_issue("b-here", ISSUE_B))
        await w.save(_issue("b-there", f"{OTHER_SITE}/browse/PB-2"))
        await w.save(_issue("issue-a", ISSUE_A, ["PB-2"]))

    await _all_orders(mode, lambda w: {
        "move": lambda: w.save(_issue("issue-a", f"{OTHER_SITE}/browse/PA-1", ["PB-2"])),
    }, setup=setup)


@pytest.mark.parametrize("mode", MODES)
async def test_a_ticket_and_five_attachments_at_one_address_give_the_ticket(mode: str) -> None:
    # Three attachments are stored first and two race the ticket and the holder: every order of five racing saves is
    # past what the harness enumerates, and the race is the same.
    async def stored(w: World) -> None:
        for n in range(3):
            await w.save(_issue(f"att-{n}", ISSUE_B, record_type=RecordType.FILE, dependent=True))

    async def attachments(w: World) -> None:
        for n in range(3, 5):
            await w.save(_issue(f"att-{n}", ISSUE_B, record_type=RecordType.FILE, dependent=True))

    await _all_orders(mode, lambda w: {
        "holder": lambda: w.save(_page("page-h", mentions=[ISSUE_B])),
        "ticket": lambda: w.save(_issue("ticket-b", ISSUE_B)),
        "attachments": lambda: attachments(w),
    }, setup=stored)


@pytest.mark.parametrize("mode", MODES)
async def test_a_materialise_that_removes_the_state_races_a_save_that_recreates_it(mode: str) -> None:
    async def setup(w: World) -> None:
        await w.save(_page())
        await w.save(_issue("issue-a", ISSUE_A, [WIKI]))
        # The reference is dropped and the save stops before its phase 2: the state object is owed, with no reference.
        with contextlib.suppress(Crash):
            await w.save(_issue("issue-a", ISSUE_A, []), crash=True)

    async def lane(w: World) -> None:
        from app.connectors.core.base.data_processor.link_jobs import LinkReconciler

        await LinkReconciler(w.double, w.runner.logger, clock_ms=lambda: 10**15).holder_lane(grace_ms=0)

    await _all_orders(mode, lambda w: {
        "lane": lambda: lane(w),
        "add": lambda: w.save(_issue("issue-a", ISSUE_A, [WIKI])),
    }, setup=setup)


@pytest.mark.parametrize("mode", MODES)
async def test_a_probe_triggered_materialise_writes_no_field_of_the_referrer(mode: str) -> None:
    async def setup(w: World) -> None:
        await w.save(_issue("issue-a", ISSUE_A, [WIKI]))

    def check(w: World) -> None:
        World.assert_all_present(w)
        assert w.double.record("issue-a")["attrRev"] == revs["issue-a"]

    revs: dict[str, int] = {}

    async def one(choices: list[int]) -> list[tuple[int, int]]:
        async def remember(w: World) -> None:
            await setup(w)
            revs["issue-a"] = w.double.record("issue-a")["attrRev"]

        return await run_world(mode, choices, lambda w: {"page": lambda: w.save(_page())}, setup=remember, check=check)

    await explore(one)


# ---------------------------------------------------------------------------------------------------------------------
# Records written before link keys


@pytest.mark.parametrize("mode", MODES)
async def test_the_upgrade_world_keeps_every_edge_the_old_code_wrote_until_the_holder_drops_it(mode: str) -> None:
    from tests.unit.connectors.core.links.link_world import _LINKS, _RECORDS

    async def legacy(w: World) -> None:
        # As the old code left them: the records, an address-matched edge, no reference and no digest.
        async with w.double.unit() as unit:
            for rid, url in (("issue-a", ISSUE_A), ("page-b", WIKI)):
                await unit.put(_RECORDS, rid, {"id": rid, "webUrl": url, "recordType": "TICKET", "isDeleted": False})
            await unit.put(_LINKS, "issue-a|page-b|LINKED_TO", {
                "from": "issue-a", "to": "page-b", "relation": "LINKED_TO", "matchedBy": "url"})
        w.specs["issue-a"] = _issue("issue-a", ISSUE_A, [WIKI], reads_links=False)
        w.specs["page-b"] = _page(reads_links=False)

    def kept(w: World) -> None:
        assert ("issue-a", "page-b", "LINKED_TO") in w.double.links()
        assert w.double.owed() == ([], [])

    # The backfill keys both records; every lane, and a probe of every key, leave the edge.
    async def lanes(w: World) -> None:
        await w.backfill()
        for key in w.double.all_keys():
            await w.runner.probe(ORG, key, max_pages=None, deadline=None, trigger="key")

    await run_world(mode, [], lambda w: {"lanes": lambda: lanes(w)}, setup=legacy, check=kept)

    # The holder's first save that reads its links owns the edge: dropped with the reference.
    async def dropped(choices: list[int]) -> list[tuple[int, int]]:
        return await run_world(mode, choices, lambda w: {
            "edit": lambda: w.save(_issue("issue-a", ISSUE_A, [])),
            "page": lambda: w.save(_page()),
        }, setup=legacy)

    await explore(dropped)


# ---------------------------------------------------------------------------------------------------------------------
# The runner's guard


async def test_phase_two_refuses_to_run_inside_an_open_transaction() -> None:
    world = World(READ_COMMITTED, [])
    runner = LinkRunner(world.double, world.runner.logger)
    with collecting_link_work(), pytest.raises(LinkPhase2InTransaction):
        await runner.run(LinkWork(holders={(ORG, "h"): "t"}), trigger="save")


async def test_phase_two_refuses_inside_a_store_transaction(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.connectors.core.base.data_store import graph_data_store

    world = World(READ_COMMITTED, [])
    runner = LinkRunner(world.double, world.runner.logger)
    token = graph_data_store._OPEN_TRANSACTION.set(True)
    try:
        with pytest.raises(LinkPhase2InTransaction):
            await runner.run(LinkWork(holders={(ORG, "h"): "t"}), trigger="save")
    finally:
        graph_data_store._OPEN_TRANSACTION.reset(token)


@pytest.mark.parametrize("mode", MODES)
async def test_a_probe_racing_a_soft_delete_that_crashes_leaves_its_token_for_the_lanes(mode: str) -> None:
    async def setup(w: World) -> None:
        await w.save(_page())
        await w.save(_issue("issue-a", ISSUE_A, [WIKI]))

    runs = await _all_orders(mode, lambda w: {
        "probe": lambda: w.runner.probe(ORG, _key_of(WIKI), max_pages=None, deadline=None, trigger="key"),
        "trash": lambda: w.soft_delete("page-b", crash=True),
    }, setup=setup)
    assert runs > 1


# ---------------------------------------------------------------------------------------------------------------------
# Mutations: each protocol error fails at least one world


_MUTATION_WORLDS = {
    "phase2_before_commit": "w1",
    "probe_added_keys_only": "w5",
    "materialise_without_lock": "late_target",
    "unconditional_clear": "crash_trash",
    "capped_read_unordered": "attachments",
    "soft_delete_without_token": "trash",
    "phase2_writes_record": "probe_rev",
}


@pytest.mark.parametrize("mutation", sorted(MUTATIONS))
async def test_the_harness_catches(mutation: str) -> None:
    world = _MUTATION_WORLDS[mutation]
    mutations = frozenset({mutation})
    old = f"{SITE}/wiki/spaces/OLD/pages/7"

    async def none(_w: World) -> None:
        return None

    cases = {
        "w1": (none, lambda w: {
            "issue": lambda: w.save(_issue("issue-a", ISSUE_A, [WIKI])),
            "page": lambda: w.save(_page()),
        }),
        "w5": (lambda w: _seq(w, w.save(_page("page-b", old)), w.save(_issue("issue-a", ISSUE_A, [old]))), lambda w: {
            "rename": lambda: w.save(_page("page-b", f"{SITE}/wiki/spaces/NEW/pages/8")),
        }),
        "race": (lambda w: _seq(w, w.save(_page()), w.save(_issue("issue-a", ISSUE_A, [WIKI]))), lambda w: {
            "edit": lambda: w.save(_issue("issue-a", ISSUE_A, [])),
            "probe": lambda: w.runner.probe(ORG, _key_of(WIKI), max_pages=None, deadline=None, trigger="key"),
        }),
        # The page's probe reads the issue's old reference while an edit drops it: only the holder's lock orders them.
        "late_target": (lambda w: _seq(w, w.save(_issue("issue-a", ISSUE_A, [WIKI]))), lambda w: {
            "edit": lambda: w.save(_issue("issue-a", ISSUE_A, [])),
            "page": lambda: w.save(_page()),
        }),
        # A soft delete that crashes after commit leaves its key's token for the lanes: a probe that read the key
        # before must not clear it.
        "crash_trash": (lambda w: _seq(w, w.save(_page()), w.save(_issue("issue-a", ISSUE_A, [WIKI]))), lambda w: {
            "probe": lambda: w.runner.probe(ORG, _key_of(WIKI), max_pages=None, deadline=None, trigger="key"),
            "trash": lambda: w.soft_delete("page-b", crash=True),
        }),
        "attachments": (lambda w: _seq(w, w.save(_issue("att-0", ISSUE_B, record_type=RecordType.FILE, dependent=True))), lambda w: {
            "ticket": lambda: w.save(_issue("ticket-b", ISSUE_B)),
            "holder": lambda: w.save(_page("page-h", mentions=[ISSUE_B])),
        }),
        "trash": (lambda w: _seq(w, w.save(_page()), w.save(_issue("issue-a", ISSUE_A, [WIKI]))), lambda w: {
            "trash": lambda: w.soft_delete("page-b"),
        }),
    }
    if world == "probe_rev":
        with pytest.raises(AssertionError):
            await _probe_rev(mutations)
        return
    setup, actors = cases[world]
    caught = False
    for mode in MODES:
        try:
            await _all_orders(mode, actors, setup=setup, mutations=mutations)
        except AssertionError:
            caught = True
    assert caught, f"no world failed with {mutation}"


async def _seq(_w: World, *steps) -> None:
    for step in steps:
        await step


def _key_of(url: str) -> str:
    from app.connectors.core.base.data_processor.record_refs import references_of
    from app.models.entities import RelatedExternalRecord

    return references_of(ORG, [RelatedExternalRecord(external_record_id=url, record_type=RecordType.WEBPAGE, weburl=url)])[0].key


async def _probe_rev(mutations: frozenset[str]) -> None:
    revs: dict[str, int] = {}

    async def setup(w: World) -> None:
        await w.save(_issue("issue-a", ISSUE_A, [WIKI]))
        revs["a"] = w.double.record("issue-a")["attrRev"]

    def check(w: World) -> None:
        World.assert_all_present(w)
        assert w.double.record("issue-a")["attrRev"] == revs["a"]

    await run_world(READ_COMMITTED, [], lambda w: {"page": lambda: w.save(_page())}, setup=setup, check=check,
                    mutations=mutations)
