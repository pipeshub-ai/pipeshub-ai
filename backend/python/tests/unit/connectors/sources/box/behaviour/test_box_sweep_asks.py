"""How long the sweep spares a record whose ask fails with an error that is not final.

A record no walk reaches is asked about again by the sweep. When the ask fails with an error that is not final (a
5xx, a 429 after its retries), the full sync in progress keeps it. ``SPARE_RUNS`` bounds that: a record is spared by at most
``SPARE_RUNS`` (3) consecutive complete platform full syncs; at the fourth its failed ask no longer spares it and the
unlink takes it, as on base. An answered ask (shown, or a final answer) ends the count, and a complete platform full sync
drops the count of every record it did not ask about. At most ``ASKS_CAP`` records are counted; a first failure past that
is not spared (fail closed). The counts live in the ``sweep_asks`` sync point, which a full sync's preparation keeps
(``keepOnFullSync``) and deleting the connector removes.
"""

from __future__ import annotations

import json
import logging

import pytest
from box_behaviour_fakes import (
    CONNECTOR_ID,
    FakeBoxApi,
    FakeBoxRecordsDb,
    FakeCheckpointStore,
    ready_connector,
)
from box_walk_worlds import add, mail, platform_full_sync, runner_graph

from app.config.constants.arangodb import AppStatus
from app.connectors.core.sync import sync_runner
from app.connectors.core.sync.sync_runner import run_sync_task
from app.connectors.sources.box import connector as box_connector
from app.connectors.sources.box import state as box_state
from app.connectors.sources.box.state import ASKS_CAP, SweepAsks

FAULT = "/2.0/files/file-f"


@pytest.fixture(autouse=True)
def no_full_sync_retry_owed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sync_runner, "_INCOMPLETE_FULL_SYNC_RETRYING", set())


@pytest.fixture(autouse=True)
def runs_an_hour_apart(monkeypatch: pytest.MonkeyPatch, governor_clock) -> None:
    """Scheduled runs are an hour apart (Box's default). On the governor's test clock they would all fall inside one
    breaker window, and runs full of 503s for one file would open the identity's breaker, which real runs never do."""
    run = platform_full_sync

    async def spaced(*args, **kwargs) -> bool:
        governor_clock.now += 3600
        return await run(*args, **kwargs)

    monkeypatch.setitem(globals(), "platform_full_sync", spaced)


def team(api: FakeBoxApi, db: FakeBoxRecordsDb, *files: str) -> None:
    """ann's Team (shared with bob) holds ``files`` and g.txt."""
    api.reports_has_collaborations = True
    add(api, db, "u-ann")
    add(api, db, "u-bob")
    api.add_folder("fold-t", "Team", "u-ann")
    for file_id in (*files, "file-g"):
        api.add_file(file_id, f"{file_id}.txt", "u-ann", parent="fold-t")
    api.collaborate("fold-t", "u-bob")


def counts(checkpoints: FakeCheckpointStore) -> dict[str, int]:
    docs = [v for k, v in checkpoints.sync_points.items() if k.endswith("/sweep_asks")]
    assert len(docs) <= 1
    return SweepAsks.from_doc(docs[0] if docs else None).failures


def bob_reads(db: FakeBoxRecordsDb, file_id: str = "file-f") -> bool:
    return file_id in db.readable(mail("u-bob"))


async def deleted_for_good(api: FakeBoxApi, db: FakeBoxRecordsDb, checkpoints: FakeCheckpointStore, *files: str):  # noqa: ANN201
    """``files`` are deleted in Box with no event, and every GET of them answers 503, to every identity, for good."""
    team(api, db, *files)
    connector = await ready_connector(db, checkpoints)
    await connector.run_sync()
    for file_id in files:
        api.items.pop(file_id)
        api.fail("GET", f"/2.0/files/{file_id}", 503, times=100_000)
    return connector


class TestTheBound:
    async def test_a_record_whose_ask_always_fails_is_spared_three_times_and_unlinked_at_the_fourth(
        self, box_api, db, checkpoints,
    ) -> None:
        """Run one platform full sync further, as ``SPARE_RUNS`` sets. f.txt is deleted for good with no
        event, and Box answers every GET of it with a 503. Three complete platform full syncs spare it, each counting
        one more failure; the fourth does not, and its unlink takes it. g.txt stays."""
        connector = await deleted_for_good(box_api, db, checkpoints, "file-f")
        for run in (1, 2, 3):
            await platform_full_sync(connector, checkpoints, db)
            assert connector.full_sync_coverage().complete
            assert bob_reads(db) and counts(checkpoints) == {"file-f": run}, run

        await platform_full_sync(connector, checkpoints, db)

        assert connector.full_sync_coverage().complete
        assert not bob_reads(db) and db.records["file-f"] and not db.live("file-f")
        assert bob_reads(db, "file-g")
        assert counts(checkpoints) == {"file-f": 4}
        await platform_full_sync(connector, checkpoints, db)          # no longer linked, so no longer asked: pruned
        assert counts(checkpoints) == {}

    async def test_only_complete_platform_full_syncs_count(self, box_api, db, checkpoints) -> None:
        """A connector full sync and a platform full sync left incomplete spare f.txt too (nothing is unlinked in them,
        or nothing at all), but neither counts: the count is of consecutive complete platform full syncs."""
        connector = await deleted_for_good(box_api, db, checkpoints, "file-f")
        box_api.add_folder("fold-dan", "Dan's", "u-ann")
        await platform_full_sync(connector, checkpoints, db)
        assert counts(checkpoints) == {"file-f": 1}
        checkpoints.sync_points.clear()
        await connector.run_sync()                                    # a connector full sync
        assert counts(checkpoints) == {"file-f": 1}
        box_api.fail("GET", "/2.0/folders/fold-dan/items", 503, times=100_000)
        await platform_full_sync(connector, checkpoints, db)          # incomplete
        assert not connector.full_sync_coverage().complete and counts(checkpoints) == {"file-f": 1}
        assert bob_reads(db)

    async def test_an_answered_ask_ends_the_count(self, box_api, db, checkpoints) -> None:
        """f.txt's ask fails in two complete platform full syncs (count 2). Then Box has it again in Team, so the walk
        writes it and the next complete platform full sync drops its count. When it is deleted again with the 503
        back, it is spared three more times, from none."""
        connector = await deleted_for_good(box_api, db, checkpoints, "file-f")
        for _ in range(2):
            await platform_full_sync(connector, checkpoints, db)
        assert counts(checkpoints) == {"file-f": 2}
        box_api.faults.clear()
        box_api.add_file("file-f", "file-f.txt", "u-ann", parent="fold-t")
        await platform_full_sync(connector, checkpoints, db)
        assert counts(checkpoints) == {} and bob_reads(db)
        box_api.items.pop("file-f")
        box_api.fail("GET", FAULT, 503, times=100_000)

        for run in (1, 2, 3):
            await platform_full_sync(connector, checkpoints, db)
            assert bob_reads(db) and counts(checkpoints) == {"file-f": run}
        await platform_full_sync(connector, checkpoints, db)
        assert not bob_reads(db)

    async def test_a_final_answer_ends_the_count_in_any_run(self, box_api, db, checkpoints) -> None:
        """f.txt's ask fails in one complete platform full sync (count 1). The 503 ends, and a connector full sync's
        sweep asks again: ann and bob answer 404, a final answer, so its count goes in that run."""
        connector = await deleted_for_good(box_api, db, checkpoints, "file-f")
        await platform_full_sync(connector, checkpoints, db)
        assert counts(checkpoints) == {"file-f": 1}
        box_api.faults.clear()
        checkpoints.sync_points.clear()

        await connector.run_sync()

        assert counts(checkpoints) == {}

    async def test_the_counts_survive_a_restart_and_the_preparation_of_every_full_sync(self, box_api, db, checkpoints) -> None:
        """Each platform full sync's preparation deletes the connector's sync points, but not ``sweep_asks``
        (``keepOnFullSync``); a new connector instance (a restart) reads the same counts."""
        connector = await deleted_for_good(box_api, db, checkpoints, "file-f")
        for run in (1, 2, 3):
            await platform_full_sync(connector, checkpoints, db)
            assert counts(checkpoints) == {"file-f": run}
            connector = await ready_connector(db, checkpoints)        # the process restarts between runs
        await platform_full_sync(connector, checkpoints, db)
        assert not bob_reads(db)


async def platform_full_sync_whose_prep_failed(connector, db: FakeBoxRecordsDb) -> None:
    """A platform full sync whose preparation could not delete the sync points (``sync_points_reset=False``, as the
    event service passes it): the cursor stays, so the connector runs incrementally, and the platform unlinks nothing."""
    await run_sync_task(
        connector, CONNECTOR_ID, runner_graph(db), logging.getLogger("test.box.runner"),
        start_status=AppStatus.FULL_SYNCING.value, sync_points_reset=False,
    )


class TestRunsThatDoNotSweep:
    async def test_a_platform_full_sync_whose_preparation_failed_neither_counts_nor_drops(self, box_api, db, checkpoints) -> None:
        """Two complete platform full syncs count f.txt to 2. The next platform full sync's
        preparation fails, so it runs incrementally: no sweep runs, and it must not read the last full run's coverage
        as its own. The count stays 2, and the 2nd complete platform full sync after it takes f.txt."""
        connector = await deleted_for_good(box_api, db, checkpoints, "file-f")
        for _ in range(2):
            await platform_full_sync(connector, checkpoints, db)
        assert counts(checkpoints) == {"file-f": 2}

        await platform_full_sync_whose_prep_failed(connector, db)

        assert counts(checkpoints) == {"file-f": 2} and not connector.full_sync_coverage().complete
        await platform_full_sync(connector, checkpoints, db)
        assert bob_reads(db) and counts(checkpoints) == {"file-f": 3}
        await platform_full_sync(connector, checkpoints, db)
        assert not bob_reads(db)

    async def test_a_preparation_that_fails_every_third_run_does_not_spare_a_record_for_good(
        self, box_api, db, checkpoints,
    ) -> None:
        """Every third platform full sync's preparation fails. f.txt is still unlinked at the 4th complete
        platform full sync, the 6th run."""
        connector = await deleted_for_good(box_api, db, checkpoints, "file-f")
        complete = 0
        for run in range(1, 10):
            if run % 3 == 0:
                await platform_full_sync_whose_prep_failed(connector, db)
            else:
                await platform_full_sync(connector, checkpoints, db)
                complete += 1
            if not bob_reads(db):
                break
        assert (run, complete) == (5, 4) and not bob_reads(db), (run, complete, counts(checkpoints))


class TestTheCountsRead:
    async def test_a_failed_read_of_the_counts_makes_the_run_incomplete(self, box_api, db, checkpoints, monkeypatch) -> None:
        """The counts cannot be read in one platform full sync: that run is incomplete, so nothing is
        unlinked and f.txt and g.txt stay; the runs after it count on (an incomplete one, resuming the walk, counts
        nothing), and f.txt goes at the 4th complete one."""
        real = box_state.WalkState.read_asks
        failed = []

        async def read_once_failing(self) -> SweepAsks:
            if not failed:
                failed.append(True)
                raise RuntimeError("store unavailable")
            return await real(self)

        connector = await deleted_for_good(box_api, db, checkpoints, "file-f")
        await platform_full_sync(connector, checkpoints, db)
        monkeypatch.setattr(box_state.WalkState, "read_asks", read_once_failing)

        await platform_full_sync(connector, checkpoints, db)

        assert not connector.full_sync_coverage().complete
        assert bob_reads(db) and bob_reads(db, "file-g") and counts(checkpoints) == {"file-f": 1}
        complete = 1
        while bob_reads(db) and complete < 6:
            await platform_full_sync(connector, checkpoints, db)
            complete += int(connector.full_sync_coverage().complete)
        assert complete == 4 and not bob_reads(db) and bob_reads(db, "file-g"), (complete, counts(checkpoints))


class TestTheCap:
    async def test_a_first_failure_past_the_cap_is_not_spared(self, box_api, db, checkpoints, monkeypatch, caplog) -> None:
        """With room for one count, f.txt and h.txt both fail their asks for the first time: the first in order is
        counted and spared; the other is not spared (fail closed, as base), the unlink takes it, and a warning says
        how many records were not spared."""
        monkeypatch.setattr(box_connector, "ASKS_CAP", 1)
        connector = await deleted_for_good(box_api, db, checkpoints, "file-f", "file-h")

        with caplog.at_level(logging.WARNING):
            await platform_full_sync(connector, checkpoints, db)

        assert connector.full_sync_coverage().complete
        assert bob_reads(db, "file-f") and not bob_reads(db, "file-h")
        assert counts(checkpoints) == {"file-f": 1}
        full = [r for r in caplog.records if r.getMessage() == "box.sweep.asks_full"]
        assert full and full[0].records_not_spared == 1 and full[0].cap == 1

    def test_the_document_at_the_cap_stays_under_512_kb(self) -> None:
        """``ASKS_CAP`` counts of ids of 64 characters (Box ids are numbers of up to 20 digits) at the highest count a
        record can reach before it is pruned."""
        doc = SweepAsks({f"{n:064d}": 4 for n in range(ASKS_CAP)}).as_doc()
        size = len(json.dumps(doc).encode())
        assert size < 512 * 1024, size
        assert ASKS_CAP == 5000
