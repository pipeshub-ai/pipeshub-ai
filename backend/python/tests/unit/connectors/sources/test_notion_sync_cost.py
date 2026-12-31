"""Notion connector: what one sync costs. Comments are re-read once per run however many people are
connected, the slice follows the time since the last run, and each person's pass leaves one log line."""

import asyncio
import math
import random
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.connectors.core.base.user_access import METHOD_CONNECTOR
from app.connectors.sources.notion.connector import (
    _COMMENTS_FORBIDDEN,
    NotionConnector,
    _DatabaseUnavailable,
)
from app.connectors.sources.notion.per_user import acting_as, active_connection
from tests.unit.connectors.sources.test_notion_per_user_access import (
    _MOD,
    _connection,
    _connector,
    _record,
    _run_setup,
)

_MINUTE = 60 * 1000
_DAY = 24 * 60 * _MINUTE
_NOW = 10**12


def _objects(*ids: str) -> dict[str, dict[str, Any]]:
    return {i: {"id": i} for i in ids}


class _SyncPoint:
    def __init__(self, value: dict | None = None) -> None:
        self.values: dict[str, dict] = {}
        self.initial = value

    async def read_sync_point(self, key: str) -> dict | None:
        return self.values.get(key, self.initial)

    async def update_sync_point(self, key: str, value: dict) -> None:
        # As the stores do: a write merges into the point, so a key left out keeps its old value.
        self.values[key] = {**(self.values.get(key) or self.initial or {}), **value}

    @property
    def point(self) -> dict:
        (value,) = self.values.values()
        return value


def _reading(connector: NotionConnector, fail: set[tuple[str | None, str]] = frozenset()) -> list[tuple[str | None, str]]:
    """Fake page reads, noting who each page was read as. ``fail``: (person, page) pairs that cannot be read."""
    reads: list[tuple[str | None, str]] = []

    async def read(obj: dict, _type: str, *, recheck_comments: bool = False) -> list | None:
        who = active_connection()
        key = (who.user_id if who else None, obj["id"])
        reads.append(key)
        return [] if key in fail else None

    connector._records_for_search_object = AsyncMock(side_effect=read)
    return reads


def _bare(sync_point: dict | None = None, *, comments_status: int = 200) -> NotionConnector:
    connector = _connector()
    connector.pages_sync_point = _SyncPoint(sync_point)
    connector._save_content_records = AsyncMock()
    datasource = MagicMock()
    datasource.retrieve_comments = AsyncMock(return_value=SimpleNamespace(status_code=comments_status))
    datasource.retrieve_bot_user = AsyncMock(return_value=SimpleNamespace(status_code=200, success=True, data=None))
    connector._get_fresh_datasource = AsyncMock(return_value=datasource)
    return connector


def _per_user_run(views: dict[str, list[str]], stored: list[str], *, connections: list | None = None,
                  comments_status: int = 200) -> tuple:
    """A whole per-user run with the real pass, reconcile and re-check; ``views``: what each person lists."""
    connections = connections or [_connection(u, email=f"{u}@acme.com", token=f"tok-{u}") for u in views]
    users = {c.user_id: SimpleNamespace(id=f"node-{c.user_id}", email=c.email, full_name=c.user_id) for c in connections}
    connector, *patches = _run_setup(connections, users, {})
    del connector._run_user_pass
    bare = _bare(comments_status=comments_status)
    connector.pages_sync_point, connector._get_fresh_datasource = bare.pages_sync_point, bare._get_fresh_datasource
    connector._save_content_records = AsyncMock()
    for name in ("_sync_objects_by_type", "_refresh_touched_data_sources", "_sweep_placeholder_records"):
        setattr(connector, name, AsyncMock())

    async def listed(object_type: str) -> dict | None:
        if object_type != "page":
            return {}
        view = views[active_connection().user_id]
        return None if view is None else _objects(*view)

    connector._list_visible_objects = AsyncMock(side_effect=listed)
    records = [_record(i) for i in stored]
    processor = connector.data_entities_processor
    processor.get_records_by_record_type.side_effect = lambda _c, rt: [r for r in records if r.record_type == rt]
    processor.get_user_granted_records.return_value = [
        {"id": r.id, "externalRecordId": r.external_record_id} for r in records
    ]
    processor.get_all_app_users.return_value = []
    connector._fetch_placeholder_object = AsyncMock(return_value=("in_scope", {}))
    return connector, patches


async def _run(connector: NotionConnector, patches: list) -> list[dict]:
    """Run it; the fields of each person's log line."""
    p1, p2, p3 = patches
    with p1, p2, p3, patch(f"{_MOD}.log_event") as log:
        await connector._run_per_user_sync()
    return [c.kwargs for c in log.call_args_list if c.args[1] == "notion.user_pass.end"]


@pytest.mark.asyncio
async def test_one_recheck_per_page_however_many_people_are_connected() -> None:
    stored = [f"p{i:02d}" for i in range(40)]
    connector, patches = _per_user_run(dict.fromkeys(("u1", "u2", "u3"), stored), stored)
    reads = _reading(connector)
    await _run(connector, patches)
    assert [page for _, page in reads] == stored[:15]
    assert connector.pages_sync_point.point == {"after": "p14", "at": connector.pages_sync_point.point["at"], "retry": []}


@pytest.mark.asyncio
@pytest.mark.parametrize(("stored", "since", "pages"), [
    (10_000, 15 * _MINUTE, 105), (10_000, 30 * _MINUTE, 209), (10_000, 60 * _MINUTE, 417),
    (3_000, 96 * _MINUTE, 200), (10_000, 96 * _MINUTE, 500), (10_000, 24 * 60 * _MINUTE, 500),
    (10_000, None, 417), (10_000, -5 * _MINUTE, 15), (74, 30 * _MINUTE, 15),
])
async def test_recheck_slice_follows_the_time_since_the_last_run(stored: int, since: int | None, pages: int) -> None:
    connector = _bare({} if since is None else {"after": "", "at": _NOW - since})
    reads = _reading(connector)
    ids = [f"p{i:06d}" for i in range(stored)]
    with patch(f"{_MOD}.get_epoch_timestamp_in_ms", return_value=_NOW):
        await connector._recheck_page_comments(_objects(*ids), set(ids))
    assert len(reads) == pages
    assert connector.pages_sync_point.point["at"] == _NOW


@pytest.mark.asyncio
async def test_runs_longer_than_an_hour_still_cover_every_page_in_a_day() -> None:
    connector = _bare({"after": "", "at": _NOW})
    reads = _reading(connector)
    ids = [f"p{i:05d}" for i in range(3_000)]
    for run in range(1, 16):  # 15 runs of 96 minutes are 24 hours
        connector._forget_last_run()
        with patch(f"{_MOD}.get_epoch_timestamp_in_ms", return_value=_NOW + run * 96 * _MINUTE):
            await connector._recheck_page_comments(_objects(*ids), set(ids))
    assert {page for _, page in reads} == set(ids)


@pytest.mark.asyncio
async def test_a_page_saved_by_the_walk_is_not_rechecked_again_this_run() -> None:
    connector = _bare()
    del connector._save_content_records
    connector.data_entities_processor.get_record_by_external_id.return_value = None
    connector._walked_pages = {"p1"}
    with patch(f"{_MOD}.save_synced_records", new=AsyncMock()), patch(f"{_MOD}.carry_stored_version", return_value=False), \
            patch(f"{_MOD}.synced", side_effect=lambda r, p, e: (r, p)):
        await connector._save_content_records([(_record("p1"), [])])
    connector._walked_pages = set()  # the next person's walk starts again
    reads = _reading(connector)
    await connector._recheck_page_comments(_objects("p1", "p2"), {"p1", "p2"})
    assert [page for _, page in reads] == ["p2"]


@pytest.mark.asyncio
async def test_recheck_reads_a_page_only_as_someone_who_lists_it() -> None:
    connector, patches = _per_user_run({"u1": ["a"], "u2": ["a", "b"]}, ["a", "b"])
    reads = _reading(connector)
    await _run(connector, patches)
    assert reads == [("u1", "a"), ("u2", "b")]


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "reads_as_u1"), [(403, False), (429, True), (500, True)])
async def test_a_token_without_comments_does_not_recheck(status: int, reads_as_u1: bool) -> None:
    connector = _bare(comments_status=status)
    reads = _reading(connector)
    with acting_as(_connection("u1")):
        await connector._recheck_page_comments(_objects("a"), {"a"})
    assert bool(reads) is reads_as_u1
    if not reads_as_u1:
        connector._get_fresh_datasource.return_value.retrieve_comments.return_value = SimpleNamespace(status_code=200)
        with acting_as(_connection("u2")):
            await connector._recheck_page_comments(_objects("a"), {"a"})
        assert reads == [("u2", "a")]


@pytest.mark.asyncio
async def test_workspace_mode_sends_no_comment_access_probe() -> None:
    connector = _bare(comments_status=403)
    reads = _reading(connector)
    await connector._recheck_page_comments(_objects("a"), {"a"})
    assert reads == [(None, "a")]
    connector._get_fresh_datasource.return_value.retrieve_comments.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_recheck_is_tried_twice_and_kept_for_the_next_run() -> None:
    connector = _bare()
    reads = _reading(connector, fail={("u1", "a"), ("u1", "b"), ("u2", "b"), ("u3", "b")})
    for person in ("u1", "u2", "u3"):
        with acting_as(_connection(person)):
            await connector._recheck_page_comments(_objects("a", "b"), {"a", "b"})
    assert reads == [("u1", "a"), ("u1", "b"), ("u2", "a"), ("u2", "b")]
    assert connector.pages_sync_point.point["retry"] == ["b"]


@pytest.mark.asyncio
async def test_a_save_that_raises_leaves_the_pages_to_be_read_again() -> None:
    connector = _bare()
    connector._records_for_search_object = AsyncMock(return_value=[(_record("a"), [])])
    connector._save_content_records = AsyncMock(side_effect=[RuntimeError("store down"), None])
    with pytest.raises(RuntimeError):
        await connector._recheck_page_comments(_objects("a"), {"a"})
    assert connector._comments_saved == set() and connector.pages_sync_point.values == {}
    await connector._recheck_page_comments(_objects("a"), {"a"})
    assert connector._records_for_search_object.await_count == 2 and connector._comments_saved == {"a"}


@pytest.mark.asyncio
@pytest.mark.parametrize(("second_view", "kept"), [(["b"], []), (None, ["x"])])
async def test_a_page_nobody_lists_is_kept_only_while_a_view_is_missing(second_view: list | None, kept: list | None) -> None:
    connector, patches = _per_user_run({"u1": ["a"], "u2": second_view}, ["a", "b", "x"])
    _reading(connector)
    await _run(connector, patches)
    assert connector.pages_sync_point.point["retry"] == (["b", "x"] if kept else [])


@pytest.mark.asyncio
async def test_workspace_reconcile_drops_a_stored_page_search_does_not_list() -> None:
    connector = _bare()
    reads = _reading(connector)
    records = [_record("a"), _record("x")]
    connector.data_entities_processor.get_records_by_record_type.side_effect = (
        lambda _c, rt: [r for r in records if r.record_type == rt]
    )
    connector._list_visible_objects = AsyncMock(side_effect=lambda kind: _objects("a") if kind == "page" else {})
    connector._stored_pages_to_save_again = MagicMock(return_value=[])
    connector._fetch_placeholder_object = AsyncMock(return_value=("in_scope", {}))
    connector._note_stored_files_kept = AsyncMock()
    await connector._reconcile_with_source()
    assert reads == [(None, "a")]
    assert connector.pages_sync_point.point["retry"] == []


@pytest.mark.asyncio
async def test_a_refused_attempt_does_not_use_up_the_tries() -> None:
    connector = _bare()
    seen: list[int] = []

    async def once(_connection: object, _user: object) -> bool | None:
        seen.append(connector._recheck_tries["a"])
        connector._recheck_tries["a"] += 1
        return None if len(seen) == 1 else True

    connector._run_user_pass_once = AsyncMock(side_effect=once)
    connector._refresh_user_token = AsyncMock(return_value=True)
    assert await connector._run_user_pass(_connection(), SimpleNamespace(id="node")) is True
    assert seen == [0, 0]


@pytest.mark.asyncio
async def test_each_person_leaves_one_line_of_counts_and_ids() -> None:
    connections = [
        _connection("u1", email="ann@acme.com"),
        _connection("u2", email="bob@acme.com", method=METHOD_CONNECTOR),
        _connection("u3", email="cyn@acme.com", status="revoked"),
    ]
    connector, patches = _per_user_run({"u1": ["a"]}, ["a", "gone"], connections=connections)
    _reading(connector)
    connector._connect_through_connector_sign_in = AsyncMock(return_value=False)
    connector._still_connected = AsyncMock(return_value=True)
    connector._fetch_placeholder_object = AsyncMock(return_value=("gone", None))
    lines = {line["target_user_id"]: line for line in await _run(connector, patches)}

    assert set(lines) == {"u1", "u2", "u3"}
    assert lines["u1"] == {
        "connector_id": "notion-1", "target_user_id": "u1", "complete": True, "skipped": None,
        "listed_pages": 1, "listed_data_sources": 0, "granted_before": 2, "listed_new": 0,
        "removed": 1, "removed_ids": "gone", "failed": 0, "failed_ids": None, "comment_probes": 1,
        "duration_ms": lines["u1"]["duration_ms"],
    }
    assert (lines["u2"]["complete"], lines["u2"]["skipped"]) == (False, "sign_in_unverified")
    assert (lines["u3"]["complete"], lines["u3"]["skipped"]) == (False, "not_connected")
    assert "@" not in str(lines)


@pytest.mark.asyncio
async def test_a_walk_save_that_raises_does_not_count_the_page_as_read() -> None:
    connector = _bare()
    del connector._save_content_records
    connector.data_entities_processor.get_record_by_external_id.return_value = None
    connector._walked_pages = {"p1"}
    with patch(f"{_MOD}.save_synced_records", new=AsyncMock(side_effect=RuntimeError("store down"))), \
            patch(f"{_MOD}.carry_stored_version", return_value=False), \
            patch(f"{_MOD}.synced", side_effect=lambda r, p, e: (r, p)), pytest.raises(RuntimeError):
        await connector._save_content_records([(_record("p1"), [])])
    reads = _reading(connector)
    await connector._recheck_page_comments(_objects("p1"), {"p1"})
    assert [page for _, page in reads] == ["p1"]


# ---- runs that are cut short -------------------------------------------------------------------------

async def _cut_short_run(connector: NotionConnector, ids: list[str], day: int) -> list[str]:
    """One run that stops after a call that lists none of the plan; returns the plan."""
    connector._forget_last_run()
    with patch(f"{_MOD}.get_epoch_timestamp_in_ms", return_value=day * _DAY):
        await connector._recheck_page_comments({}, set(ids))
    return list(connector._recheck.plan)


@pytest.mark.asyncio
async def test_two_cut_short_runs_in_a_row_lose_no_page() -> None:
    ids = [f"p{i:05d}" for i in range(10_000)]
    connector = _bare({"after": "", "at": 0})
    _reading(connector)
    plans = [await _cut_short_run(connector, ids, day) for day in (1, 2, 3)]
    assert [len(plan) for plan in plans] == [500, 500, 500]
    assert set(plans[0]) <= set(connector.pages_sync_point.point["retry"])
    assert connector.pages_sync_point.point["after"] == plans[0][-1]


@pytest.mark.asyncio
async def test_a_run_after_a_cut_short_one_reads_no_more_than_the_max() -> None:
    ids = [f"p{i:05d}" for i in range(10_000)]
    connector = _bare({"after": "", "at": 0})
    _reading(connector)
    left = await _cut_short_run(connector, ids, 1)
    connector._forget_last_run()
    reads = _reading(connector)
    with patch(f"{_MOD}.get_epoch_timestamp_in_ms", return_value=2 * _DAY):
        await connector._recheck_page_comments(_objects(*ids), set(ids))
    assert [page for _, page in reads] == left


@pytest.mark.asyncio
async def test_a_cancelled_run_leaves_the_unread_pages_to_the_next() -> None:
    stored = [f"p{i:02d}" for i in range(30)]
    views = {"u1": stored[::2], "u2": stored[1::2]}
    point = _SyncPoint({"after": "", "at": 0})
    reads: list[str] = []
    cut = [True]

    async def read(obj: dict, _type: str, *, recheck_comments: bool = False) -> None:
        if cut[0] and active_connection().user_id == "u2":
            raise asyncio.CancelledError
        reads.append(obj["id"])

    for run in (1, 2):
        connector, patches = _per_user_run(views, stored)
        connector.pages_sync_point = point
        connector._records_for_search_object = AsyncMock(side_effect=read)
        if run == 1:
            with pytest.raises(asyncio.CancelledError):
                await _run(connector, patches)
            assert set(point.point["retry"]) == set(views["u2"])
            cut[0] = False
            reads.clear()
        else:
            await _run(connector, patches)
    assert set(views["u2"]) <= set(reads)


# ---- what the next run is handed ---------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_failed_page_is_not_pushed_out_by_pages_nobody_reached() -> None:
    ids = [f"p{i:03d}" for i in range(500)]
    connector = _bare({"after": "", "at": 0})
    _reading(connector, fail={(None, ids[-1])})
    with patch(f"{_MOD}.get_epoch_timestamp_in_ms", return_value=_DAY):
        await connector._recheck_page_comments(_objects(ids[-1]), set(ids))
    await connector._finish_comment_recheck(every_view_listed=False)
    assert connector.pages_sync_point.point["retry"] == [ids[-1], *ids[:-1]]


@pytest.mark.asyncio
async def test_pages_that_keep_failing_still_leave_the_next_run_room_to_move_on() -> None:
    ids = [f"p{i:05d}" for i in range(2_000)]
    connector = _bare({"after": "", "at": 0})
    reads = _reading(connector, fail={(None, page) for page in ids})
    cursors = []
    for day in (1, 2):
        connector._forget_last_run()
        reads.clear()
        with patch(f"{_MOD}.get_epoch_timestamp_in_ms", return_value=day * _DAY):
            await connector._recheck_page_comments(_objects(*ids), set(ids))
        await connector._finish_comment_recheck(every_view_listed=True)
        assert len(reads) == 500
        cursors.append(connector.pages_sync_point.point["after"])
    assert cursors == [ids[499], ids[749]]


@pytest.mark.asyncio
async def test_pages_that_fail_every_run_at_most_double_a_rotation() -> None:
    ids = [f"p{i:05d}" for i in range(2_000)]  # four daily runs without failures
    connector = _bare({"after": "", "at": 0})
    reads = _reading(connector, fail={(None, page) for page in ids[:485]})
    for day in range(1, 9):
        connector._forget_last_run()
        with patch(f"{_MOD}.get_epoch_timestamp_in_ms", return_value=day * _DAY):
            await connector._recheck_page_comments(_objects(*ids), set(ids))
        await connector._finish_comment_recheck(every_view_listed=True)
    assert {page for _, page in reads} == set(ids)


@pytest.mark.asyncio
async def test_a_page_no_pass_reaches_is_carried_once() -> None:
    connector = _bare({"after": "", "at": 0, "retry": ["a"]})
    _reading(connector)
    await connector._recheck_page_comments({}, {"a", "b"})
    await connector._finish_comment_recheck(every_view_listed=False)
    assert connector.pages_sync_point.point["retry"] == ["b"]


# ---- random worlds, a refused attempt, long rotations, the log line ----------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("seed", range(9100, 9150))
async def test_pages_are_read_and_saved_only_as_someone_who_lists_them(seed: int) -> None:
    r = random.Random(seed)
    stored = [f"p{i:03d}" for i in range(r.randint(1, 60))]
    users = [f"u{k}" for k in range(r.randint(1, 5))]
    views = {u: (None if r.random() < 0.15 else [p for p in stored if r.random() < 0.5]) for u in users}
    no_comments = {u for u in users if r.random() < 0.2}
    fail = {(u, p) for u in users for p in stored if r.random() < 0.1}
    connector, patches = _per_user_run(views, stored)

    async def comments(**_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(status_code=403 if active_connection().user_id in no_comments else 200)

    connector._get_fresh_datasource.return_value.retrieve_comments = AsyncMock(side_effect=comments)
    reads: list[tuple[str, str]] = []
    saves: list[tuple[str, str]] = []

    async def read(obj: dict, _type: str, *, recheck_comments: bool = False) -> list:
        who = active_connection().user_id
        reads.append((who, obj["id"]))
        return [] if (who, obj["id"]) in fail else [(_record(obj["id"]), [])]

    async def save(batch: list) -> None:
        saves.extend((active_connection().user_id, record.external_record_id) for record, _ in batch)

    connector._records_for_search_object = AsyncMock(side_effect=read)
    connector._save_content_records = AsyncMock(side_effect=save)
    lines = await _run(connector, patches)

    assert all(p in (views[u] or ()) and u not in no_comments for u, p in reads)
    assert all(p in (views[u] or ()) and (u, p) not in fail for u, p in saves)
    tried = [p for _, p in reads]
    assert all(tried.count(p) <= 2 for p in set(tried))
    saved = [p for _, p in saves]
    assert len(saved) == len(set(saved))
    for page in connector._recheck.plan if connector._recheck else []:
        able = [u for u in users if page in (views[u] or ()) and u not in no_comments]
        if any((u, page) not in fail for u in able[:2]):
            assert page in saved
    assert sorted(line["target_user_id"] for line in lines) == sorted(users)


@pytest.mark.asyncio
async def test_a_refusal_in_the_middle_of_the_recheck_is_retried() -> None:
    connector, patches = _per_user_run({"u1": ["a", "b"], "u2": ["a", "b"]}, ["a", "b"])
    connector._refresh_user_token = AsyncMock(return_value=True)
    reads: list[tuple[str, str]] = []

    async def read(obj: dict, _type: str, *, recheck_comments: bool = False) -> list | None:
        key = (active_connection().user_id, obj["id"])
        reads.append(key)
        if reads.count(("u1", "b")) == 1 and key == ("u1", "b"):
            raise RuntimeError("HTTP 401 unauthorized")
        return [] if obj["id"] == "a" else None

    connector._records_for_search_object = AsyncMock(side_effect=read)
    await _run(connector, patches)
    assert reads == [("u1", "a"), ("u1", "b"), ("u1", "a"), ("u1", "b"), ("u2", "a")]
    assert connector.pages_sync_point.point["retry"] == ["a"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("stored", "every"), [
    (10, _MINUTE), (10, 15 * _MINUTE), (10, 60 * _MINUTE), (10, _DAY), (10, 7 * _DAY), (2_000, _DAY),
])
async def test_the_rotation_reaches_every_page(stored: int, every: int) -> None:
    ids = [f"p{i:06d}" for i in range(stored)]
    connector = _bare({"after": "", "at": 0})
    reads = _reading(connector)
    per_run = min(500, max(15, math.ceil(stored * min(every, _DAY) / _DAY)))
    for run in range(1, math.ceil(stored / per_run) + 1):
        connector._forget_last_run()
        with patch(f"{_MOD}.get_epoch_timestamp_in_ms", return_value=run * every):
            await connector._recheck_page_comments(_objects(*ids), set(ids))
    assert {page for _, page in reads} == set(ids)


@pytest.mark.asyncio
async def test_the_pass_line_carries_only_counts_and_ids() -> None:
    connections = [_connection("u1", email="ann@acme.com"), _connection("u2", email="bob@acme.com")]
    connector, patches = _per_user_run({"u1": ["a"], "u2": ["a", "b"]}, ["a", "b", "gone"], connections=connections)
    _reading(connector, fail={("u2", "b")})
    lines = await _run(connector, patches)
    allowed = {"connector_id", "target_user_id", "complete", "skipped", "duration_ms", "listed_pages",
               "listed_data_sources", "granted_before", "listed_new", "removed", "removed_ids", "failed",
               "failed_ids", "comment_probes"}
    assert [line["target_user_id"] for line in lines] == ["u1", "u2"]
    for line in lines:
        assert set(line) <= allowed
        assert not any(personal in str(line) for personal in ("@", "ann", "bob", "node-u"))


@pytest.mark.asyncio
@pytest.mark.parametrize(("u2_exists", "status", "skipped"), [(True, "revoked", "update_failed"), (False, "active", "user_removed")])
async def test_a_person_left_out_before_the_passes_still_has_a_line(u2_exists: bool, status: str, skipped: str) -> None:
    connections = [_connection("u1"), _connection("u2", email="bob@acme.com", status=status)]
    connector, patches = _per_user_run({"u1": ["a"]}, ["a"], connections=connections)
    _reading(connector)
    if not u2_exists:
        lookup = connector.data_entities_processor.get_user_by_user_id.side_effect
        connector.data_entities_processor.get_user_by_user_id.side_effect = (
            lambda uid, **kw: None if uid == "u2" else lookup(uid, **kw)
        )
    connector._forget_user = AsyncMock()
    connector.data_entities_processor.withdraw_user_from_connector.side_effect = RuntimeError("graph down")
    lines = {line["target_user_id"]: line for line in await _run(connector, patches)}
    assert set(lines) == {"u1", "u2"}
    assert (lines["u2"]["complete"], lines["u2"]["skipped"]) == (False, skipped)


@pytest.mark.asyncio
async def test_a_page_read_after_all_leaves_the_stored_retry_list() -> None:
    connector = _bare({"after": "", "at": 0, "retry": ["a"]})
    _reading(connector)
    await connector._recheck_page_comments(_objects("a"), {"a"})
    assert connector.pages_sync_point.point["retry"] == []


# ---- a reader who may not see comments ----------------------------------------------------------------

def _comments_answer(status: int, code: str | None = None) -> SimpleNamespace:
    body = {"object": "error", "code": code} if code else {"results": []}
    return SimpleNamespace(success=status == 200, status_code=status, error=None,
                           data=SimpleNamespace(json=lambda: body))


async def _walk_one_page(connector: NotionConnector, answer: SimpleNamespace) -> None:
    """Read p1's comments for real, then save it the way a walk does."""
    datasource = await connector._get_fresh_datasource()
    datasource.retrieve_comments.return_value = answer
    connector._fetch_attachment_blocks_and_block_ids_recursive = AsyncMock(return_value=([], []))
    await connector._fetch_page_attachments_and_comments("p1")
    connector._walked_pages = {"p1"}
    with patch(f"{_MOD}.save_synced_records", new=AsyncMock()), \
            patch(f"{_MOD}.carry_stored_version", return_value=False), \
            patch(f"{_MOD}.synced", side_effect=lambda r, p, e: (r, p)):
        await connector._save_content_records([(_record("p1"), [])])


@pytest.mark.asyncio
@pytest.mark.parametrize("refusal", [
    _comments_answer(403), _comments_answer(200, "restricted_resource"),
], ids=["status", "error_body"])
async def test_a_walk_by_someone_who_may_not_see_comments_leaves_the_page_to_recheck(refusal: SimpleNamespace) -> None:
    connector = _bare()
    del connector._save_content_records
    connector.data_entities_processor.get_record_by_external_id.return_value = None
    await _walk_one_page(connector, _comments_answer(200))
    assert connector._comments_saved == {"p1"}
    await _walk_one_page(connector, refusal)  # saved over the first one, without comments
    assert connector._comments_saved == set()
    await _walk_one_page(connector, _comments_answer(200))
    assert connector._comments_saved == {"p1"}


@pytest.mark.asyncio
async def test_a_recheck_refused_the_comments_does_not_count_the_page_as_read() -> None:
    connector = _bare()

    async def refused(obj: dict, _type: str, *, recheck_comments: bool = False) -> None:
        connector._comments_refused.add(obj["id"])

    connector._records_for_search_object = AsyncMock(side_effect=refused)
    await connector._recheck_page_comments(_objects("a"), {"a"})
    assert connector._comments_saved == set()
    assert connector.pages_sync_point.point["retry"] == ["a"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("views", "told"), [
    ({"u1": ["a"]}, True),
    ({"u1": ["a"], "u2": ["a"]}, False),  # u2 may read the comments u1 may not
    ({"u1": ["a", "b"], "u2": ["a"]}, True),
], ids=["nobody_else", "read_by_another", "one_page_left"])
async def test_a_run_says_once_that_comments_nobody_could_read_were_refused(views: dict, told: bool) -> None:
    connector, (p1, p2, p3) = _per_user_run(views, ["a", "b"])
    _reading(connector)

    async def comments(**_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(status_code=403 if active_connection().user_id == "u1" else 200)

    connector._get_fresh_datasource.return_value.retrieve_comments = AsyncMock(side_effect=comments)
    connector.drop_authenticator_link_if_listed = AsyncMock()
    connector._load_access_mode = AsyncMock(return_value=True)
    connector._per_user = True
    # Per-user mode reads a page confirmed by id again, so its answer needs the id.
    connector._fetch_placeholder_object = AsyncMock(side_effect=lambda r: ("in_scope", {"id": r.external_record_id}))
    connector.notify = AsyncMock()
    with p1, p2, p3:
        await connector._run_sync_once()

    assert connector.notify.await_count == int(told)
    assert connector.full_sync_coverage().read_failed is told
    if told:
        assert "ask them to reconnect their Notion account" in connector.notify.await_args.kwargs["message"]
        assert connector.last_sync_summary == {"skipped": _COMMENTS_FORBIDDEN}, "one page, counted once"


# ---- a pass that is interrupted ------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("broken", ["_run_user_pass", "_update_connection"])
@pytest.mark.parametrize("error", [asyncio.CancelledError, RuntimeError])
async def test_an_interrupted_pass_still_leaves_its_line(broken: str, error: type[BaseException]) -> None:
    connector, (p1, p2, p3) = _per_user_run({"u1": ["a"]}, ["a"])
    _reading(connector)
    with p1, p2, p3, patch(f"{_MOD}.log_event") as log, \
            patch.object(connector, broken, new=AsyncMock(side_effect=error)), pytest.raises(error):
        await connector._run_per_user_sync()
    lines = [c.kwargs for c in log.call_args_list if c.args[1] == "notion.user_pass.end"]
    assert [(line["target_user_id"], line["complete"]) for line in lines] == [("u1", False)]


@pytest.mark.asyncio
@pytest.mark.parametrize("transform", [{"side_effect": _DatabaseUnavailable("down")}, {"return_value": None}],
                         ids=["parent_unread", "no_record"])
async def test_a_page_that_cannot_be_made_a_record_is_counted_as_failed_for_the_pass(transform: dict) -> None:
    connector = _bare()
    connector._transform_to_webpage_record = AsyncMock(**transform)
    assert await connector._records_for_search_object({"id": "p1", "object": "page"}, "page") == []
    assert connector._failed_this_pass == {"p1"}
