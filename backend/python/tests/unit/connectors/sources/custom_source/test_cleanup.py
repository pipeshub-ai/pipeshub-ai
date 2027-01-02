from __future__ import annotations

import asyncio
import contextlib
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Never
from unittest.mock import AsyncMock, patch

import pytest

from app.connectors.sources.custom_source import cleanup
from app.connectors.sources.custom_source.cleanup import CustomSourceCleanupTask
from app.connectors.sources.custom_source.content import GRACE_MS
from app.connectors.sources.custom_source.model import Body, LedgerRow
from app.connectors.sources.localKB.push.service import STORAGE_PATH
from app.services.janitor.state import (
    ATTEMPTS_CAP,
    MAX_ATTEMPTS,
    AttemptLedger,
    TaskState,
)
from app.services.janitor.task import JanitorContext
from app.services.storage_documents import KB_UPLOADS_PREFIX
from tests.unit.connectors.sources.custom_source.test_content import (
    checked,
    keep,
    uploaded,
)
from tests.unit.connectors.sources.custom_source.upload_fakes import (
    DAY,
    MINUTE,
    Killed,
    World,
    context,
    entry,
    owner,
)


async def sweep(
    world: World, *, dry_run: bool = False, orgs: list[str] | None = None, state: TaskState | None = None,
) -> list:
    """Every batch of one pass. ``state`` is what the task keeps from one pass to the next."""
    state = state or TaskState()
    task = CustomSourceCleanupTask(world.content, world.rows, world.graph)

    class Provider:
        async def get_all_orgs(self, **_) -> list:
            return [{"_key": o} for o in orgs or ["o1", "o2"]]

    # The doors have their own tests over real stores; this world has no people to open them for.
    doors = SimpleNamespace(settle_page=AsyncMock(return_value=(0, None)))
    results, cursor = [], {}
    while True:
        ctx = JanitorContext(
            app_container=None, graph_provider=Provider(), config_service=None, raw_config_service=None,
            settings=None, task=SimpleNamespace(dry_run=dry_run), cursor=cursor, attempts=AttemptLedger(state, now_ms=world.now),
            now_ms=world.now, logger=logging.getLogger("test"),
        )
        with patch("app.connectors.sources.custom_source.cleanup.doors_for", return_value=doors):
            result = await task.run_batch(ctx)
        results.append(result)
        if not result.more:
            return results
        cursor = result.cursor


async def test_only_a_few_full_syncs_are_taken_up_again_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    sessions = [
        SimpleNamespace(session_id=f"s-{n}", connector_id=f"c-{n}", state="completed", counts={"step": "sweeping"})
        for n in range(6)
    ]
    running, go_on = [], asyncio.Event()

    async def slow(_writer: object, _ctx: object, session_id: str) -> None:
        running.append(session_id)
        await go_on.wait()

    monkeypatch.setattr(cleanup.sweep, "run", slow)
    rows = SimpleNamespace(page_expired_sessions=AsyncMock(return_value=SimpleNamespace(rows=sessions, next=None)))
    task = CustomSourceCleanupTask(SimpleNamespace(), rows, None, writer=SimpleNamespace())
    ctx = SimpleNamespace(now_ms=1, dry_run=False, logger=logging.getLogger("test"))
    for _ in range(2):
        await task._sessions(ctx, "o1", None)
        await asyncio.sleep(0)
    assert running == ["s-0", "s-1", "s-2", "s-3"]
    go_on.set()
    await asyncio.gather(*task._sweeps.values())
    rows.page_expired_sessions.return_value = SimpleNamespace(rows=sessions[4:], next=None)  # the others are done
    await task._sessions(ctx, "o1", None)  # the next run takes the rest
    await asyncio.gather(*task._sweeps.values())
    assert {"s-4", "s-5"} <= set(running)


async def test_a_file_no_item_took_goes_after_its_day_and_not_before() -> None:
    world = World()
    await checked(world)
    world.now += DAY - MINUTE
    await sweep(world)
    assert world.states() == ["ready"] and world.storage.files() == 1

    world.now += 2 * MINUTE
    await sweep(world)
    assert world.states() == [] and world.storage.files() == 0


async def test_kept_files_are_left_alone() -> None:
    world = World()
    ready = await checked(world)
    await keep(world, ready.upload_id)
    world.now += 30 * DAY
    await sweep(world)
    assert world.states() == ["kept", "kept"] and world.storage.files() == 1


async def test_a_dry_run_changes_nothing() -> None:
    world = World()
    await checked(world)
    world.now += 2 * DAY
    await sweep(world, dry_run=True)
    assert world.states() == ["ready"] and world.storage.files() == 1


async def test_an_aborted_upload_is_deleted_again_after_its_link_ends() -> None:
    """A send, or a copy, that arrives after the abort has deleted."""
    world = World()
    waiting = await uploaded(world)
    await world.content.abort(context(), [waiting.upload_id])
    # the link still writes, and storage finishes a copy asked for before the abort
    world.storage.sent[waiting.url] = b"hello"
    [row] = world.rows.uploads.values()
    world.storage.copies[(*waiting.url, f"checked-{row.created_at}")] = "late"

    world.now += 15 * MINUTE
    await sweep(world)
    assert world.states() == ["removing"] and world.storage.files() == 2

    world.now += GRACE_MS + MINUTE
    await sweep(world)
    assert world.states() == [] and world.storage.files() == 0


async def test_a_late_retry_wins_over_clean_up() -> None:
    world = World()
    waiting = await uploaded(world)
    world.now += DAY + MINUTE
    due = world.rows.page_unfinished_uploads

    async def listed_then_retried(*args) -> list:
        rows = await due(*args)
        if rows:
            world.rows.page_unfinished_uploads = due
            assert (await uploaded(world)).upload_id == waiting.upload_id
        return rows

    world.rows.page_unfinished_uploads = listed_then_retried
    await sweep(world)
    # it has a new link by then, so it stays
    assert world.states() == ["waiting"]
    world.now += 2 * DAY
    await sweep(world)
    assert world.states() == [] and world.storage.files() == 0


@pytest.mark.parametrize("step", ["put", "finish", "before_move", "before_delete", "after_delete"])
async def test_a_kill_after_any_step_leaves_no_lost_and_no_forgotten_file(step) -> None:
    world = World()
    body = Body("text", "text/plain", "hello")
    if step in ("put", "finish"):
        world.storage.fail = step
    elif step == "before_move":
        real = world.rows.move_upload

        async def dies(*args, **kwargs) -> Never:
            raise Killed

        world.rows.move_upload = dies
    with contextlib.suppress(Killed):
        await world.content.store_inline(context(), owner("a"), body)
    if step == "before_move":
        world.rows.move_upload = real
    world.now += 2 * DAY
    if step in ("before_delete", "after_delete"):
        real_delete = world.content.delete_files

        async def dies_around(*args) -> Never:
            if step == "after_delete":
                await real_delete(*args)
            raise Killed

        world.content.delete_files = dies_around
        with pytest.raises(Killed):
            await sweep(world)
        world.content.delete_files = real_delete
    # every file there is has its row
    assert len(world.rows.uploads) == 1
    await sweep(world)
    assert world.states() == [] and world.storage.files() == 0


async def test_a_file_that_cannot_be_deleted_waits_and_does_not_hold_up_the_rest() -> None:
    world = World()
    await checked(world, external_id="a")
    await checked(world, external_id="b")
    world.now += 2 * DAY
    world.storage.busy = [503]

    [first, *_] = await sweep(world)

    assert (first.failed, first.deleted) == (1, 1)
    assert world.states() == ["removing"]
    [again, *_] = await sweep(world)
    assert again.processed == 0
    world.now += 61 * MINUTE
    await sweep(world)
    assert world.states() == [] and world.storage.files() == 0


async def test_a_file_on_a_storage_no_longer_in_use_is_tried_a_few_times_then_left_and_said_to_be(caplog) -> None:
    world, state = World(), TaskState()
    await checked(world)
    world.now += 2 * DAY
    world.storage.elsewhere = True

    for _ in range(MAX_ATTEMPTS - 1):
        [first, *_] = await sweep(world, state=state)
        assert (first.failed, first.deleted, first.skipped) == (1, 0, 0) and world.states() == ["removing"]
        world.now += 61 * MINUTE
    assert "files_left" not in caplog.text
    [last, *_] = await sweep(world, state=state)

    assert (last.failed, last.deleted, last.skipped) == (0, 0, 1)
    assert world.states() == [] and not state.attempts
    [line] = [r.getMessage() for r in caplog.records if "files_left" in r.getMessage()]
    assert "source=s1 count=1 reason=storage_changed uploads=" in line
    assert line.rsplit("=", 1)[1] not in ("", "invalid"), line
    world.now += 61 * MINUTE
    assert (await sweep(world, state=state))[0].processed == 0


async def test_a_file_is_deleted_after_all_when_its_storage_is_in_use_again() -> None:
    world, state = World(), TaskState()
    await checked(world)
    world.now += 2 * DAY
    world.storage.elsewhere = True
    await sweep(world, state=state)
    world.storage.elsewhere = False
    world.now += 61 * MINUTE

    assert (await sweep(world, state=state))[0].deleted == 1
    assert world.storage.files() == 0 and not state.attempts


async def test_a_full_list_of_tries_does_not_keep_files_for_ever() -> None:
    world, state = World(), TaskState()
    await checked(world)
    world.now += 2 * DAY
    world.storage.elsewhere = True
    state.attempts.update({f"other-{n}": {"n": 1, "first": world.now} for n in range(ATTEMPTS_CAP)})

    [only, *_] = await sweep(world, state=state)

    assert only.skipped == 1 and world.states() == []


async def test_each_orgs_uploads_are_deleted_with_its_own_token() -> None:
    world = World()
    await world.content.start(context(), [entry()])
    await world.content.start(context("o2", "s9"), [entry()])
    world.now += 2 * DAY
    seen = []
    real = world.storage.delete

    async def delete(org_id, **body) -> None:
        seen.append((org_id, body["connectorId"]))
        await real(org_id, **body)

    world.storage.delete = delete
    await sweep(world)
    assert sorted(set(seen)) == [("o1", "s1"), ("o2", "s9")] and world.states() == []


def ledger(row_id: str, entity: str, state: str, expires_at: int, org: str = "o1") -> LedgerRow:
    return LedgerRow(org, "s1", row_id, entity, row_id, state=state, expires_at=expires_at)


async def test_expired_rows_go_unless_something_still_names_them() -> None:
    world = World()
    graph = world.graph
    rows = [
        ledger("named", "group", "deleted", world.now - 5),
        ledger("unnamed", "group", "deleted", world.now - 4),
        ledger("tombstone", "item", "deleted", world.now - 3),
        ledger("parent", "container", "undefined", world.now - 2),
        ledger("alone", "item", "undefined", world.now - 1),
        ledger("later", "item", "deleted", world.now + DAY),
    ]
    for row in rows:
        world.rows.ledger[row.org_id, row.id] = row
    for collection, node in (("groups", "named"), ("groups", "unnamed"), ("recordGroups", "parent"),
                             ("records", "alone")):
        graph.nodes[collection, node] = {"_key": node, "orgId": "o1", "connectorId": "s1"}
    graph.edges = [
        ("groups/named", "records/r", "permission"),
        ("records/child", "recordGroups/parent", "belongsTo"),
    ]

    await sweep(world)

    assert {i for _, i in world.rows.ledger} == {"named", "parent", "later"}
    assert world.rows.ledger["o1", "named"].expires_at > world.now
    assert set(graph.nodes) == {("groups", "named"), ("recordGroups", "parent")}


async def test_a_node_of_another_source_is_never_removed() -> None:
    world = World()
    world.rows.ledger["o1", "x"] = ledger("x", "item", "deleted", world.now - 1)
    world.graph.nodes["records", "x"] = {"_key": "x", "orgId": "o2", "connectorId": "s9"}
    assert sum(batch.failed for batch in await sweep(world)) == 1
    assert ("records", "x") in world.graph.nodes and ("o1", "x") in world.rows.ledger


def test_the_other_clean_up_jobs_do_not_look_where_these_files_are() -> None:
    service = Path(__file__).parents[6] / "nodejs/apps/src/modules/storage/services/ingest-uploads.service.ts"
    assert "`ingest/${connectorId}/${uploadId}`" in service.read_text()
    for theirs in (STORAGE_PATH, KB_UPLOADS_PREFIX):
        assert not f"{theirs.rstrip('/')}/".startswith("PipesHub/ingest/")
        assert not "PipesHub/ingest/".startswith(f"{theirs.rstrip('/')}/")


def test_the_janitor_runs_it() -> None:
    from unittest.mock import MagicMock

    from app.services.janitor import registry

    assert "customSourceCleanup" in [t.name for t in registry.default_tasks(MagicMock(), None)]


async def test_a_file_released_while_its_link_still_writes_is_deleted_again_later() -> None:
    world = World()
    ready = await checked(world)
    await keep(world, ready.upload_id)
    [row] = [r for r in world.rows.uploads.values() if r.upload_id == ready.upload_id]
    async with world.graph.transaction() as tx:
        await world.content.release(tx, "o1", "s1", row.document_id)
    world.now += GRACE_MS + MINUTE
    await sweep(world)
    assert world.states() == ["removing", "removing"], "the file, and what was sent for it"
    world.now += 15 * MINUTE
    await sweep(world)
    assert world.states() == [] and world.storage.files() == 0


async def test_a_link_given_just_before_the_last_day_ends_is_waited_for() -> None:
    world = World()
    await uploaded(world)
    created = world.now
    for world.now in (created + DAY - 1, created + 2 * DAY - 1, created + 3 * DAY - MINUTE):
        waiting = await uploaded(world)

    world.now = created + 3 * DAY + MINUTE
    await sweep(world)
    assert world.states() == ["removing"]
    world.storage.sent[waiting.url] = b"hello"  # the link still writes

    world.now += 20 * MINUTE
    await sweep(world)
    assert world.states() == [] and world.storage.files() == 0


def test_the_run_reads_storage_from_the_services_settings_not_from_where_data_retention_is_read() -> None:
    settings, raw = object(), object()
    ctx = SimpleNamespace(config_service=settings, raw_config_service=raw, graph_provider=object(), logger=logging.getLogger("test"))
    cleanup = "app.connectors.sources.custom_source.cleanup."
    with patch(cleanup + "UploadStorage") as storage, patch(cleanup + "Content") as content, patch(cleanup + "ingest_rows_for"):
        CustomSourceCleanupTask()._built(ctx)
    assert storage.call_args.args[0] is raw
    assert content.call_args.args[3] is raw
