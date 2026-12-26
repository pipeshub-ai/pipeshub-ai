"""A licence key entered: every limited connector gets the full sync that lifts its limit, without anyone pressing sync.

That the full sync, once it runs with a licence, lifts the limit is covered in
tests/unit/connectors/core/test_permission_sync_gate.py (``test_the_limit_stays_after_a_licensed_incremental_sync_and_
lifts_after_the_licensed_full_sync``); the queued sync runs full because the start path merges ``pendingFullSync``.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import CollectionNames
from app.connectors.core.base.data_processor.permission_sync_gate import (
    LicenceNotCheckedError,
)
from app.connectors.core.constants import ConnectorStateKeys
from app.connectors.core.sync import licence_lift
from app.connectors.core.sync.licence_lift import (
    limit_gated_connectors,
    queue_limited_full_syncs,
    watch_licence,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

_LOG = logging.getLogger("test.licence_lift")
FULL = ConnectorStateKeys.PENDING_FULL_SYNC
RESYNC = ConnectorStateKeys.PENDING_RESYNC


def _app(key: str, *, limit: str | None = "CREATOR", type_: str = "JIRA", status: str = "IDLE",
         active: bool = True) -> dict:
    return {"_key": key, "type": type_, "scope": "team", "accessLimit": limit, "status": status,
            ConnectorStateKeys.IS_ACTIVE: active, ConnectorStateKeys.IS_AUTHENTICATED: True}


def _graph(apps: list[dict]) -> AsyncMock:
    gp = AsyncMock()
    gp.get_all_orgs = AsyncMock(return_value=[{"_key": "org-1"}])
    gp.get_org_apps = AsyncMock(return_value=apps)
    gp.update_node_fields_if_match = AsyncMock(return_value=True)
    return gp


def _writes(gp: AsyncMock) -> dict[str, dict]:
    return {c.args[0]: c.args[2] for c in gp.update_node_fields_if_match.await_args_list}


@pytest.fixture
def drain() -> Iterator[AsyncMock]:
    with patch.object(licence_lift, "drain_queued_syncs", new=AsyncMock(return_value=[])) as mock:
        yield mock


@pytest.mark.asyncio
async def test_each_limited_idle_connector_is_queued_for_one_full_sync_and_a_running_one_is_left_alone(
    drain: AsyncMock,
) -> None:
    gp = _graph([
        _app("idle"),
        _app("off", active=False),
        _app("running", status="FULL_SYNCING"),
        _app("queued", status="QUEUED"),
        _app("going", status="DELETING"),
        _app("open", limit=None),
        _app("bucket", type_="S3"),
    ])

    assert await queue_limited_full_syncs(gp, _LOG) is False, "a running or queued sync may end still limited: watched"

    writes = _writes(gp)
    assert set(writes) == {"idle", "off", "queued"}
    assert writes["idle"][FULL] and writes["idle"][RESYNC] and writes["idle"]["status"] == "QUEUED"
    assert writes["off"] == {FULL: True}, "not started; enabling it later runs a full sync"
    assert writes["queued"] == {FULL: True}, "already queued: not queued twice"
    assert all(c.args[1] == CollectionNames.APPS.value for c in gp.update_node_fields_if_match.await_args_list)
    assert {c.args[0]: c.args[3] for c in gp.update_node_fields_if_match.await_args_list}["idle"] == {"status": "IDLE"}, \
        "written only over the status it was judged on"
    drain.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_full_sync_already_running_is_not_flagged_for_another_on_a_later_pass(drain: AsyncMock) -> None:
    # The first pass queued it; the retry pass finds its licensed full sync running. Flagged, it ran a second full sync after the lift.
    tries: dict[str, int] = {}
    assert await queue_limited_full_syncs(_graph([_app("a")]), _LOG, tries) is False
    gp = _graph([_app("a", status="FULL_SYNCING")])
    assert await queue_limited_full_syncs(gp, _LOG, tries) is False
    gp.update_node_fields_if_match.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_connector_whose_full_sync_ended_still_limited_is_queued_again_up_to_the_cap(drain: AsyncMock) -> None:
    # The full sync failed (IDLE with pendingFullSync), or read nothing and did not lift: nothing else starts a MANUAL connector.
    tries: dict[str, int] = {}
    for n in range(licence_lift.MAX_QUEUED_FULL_SYNCS):
        gp = _graph([{**_app("a"), FULL: n > 0}])
        assert await queue_limited_full_syncs(gp, _LOG, tries) is False
        assert _writes(gp)["a"]["status"] == "QUEUED"
    gp = _graph([{**_app("a"), FULL: True}])
    assert await queue_limited_full_syncs(gp, _LOG, tries) is True, "left to its schedule or a person: nothing to watch"
    gp.update_node_fields_if_match.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_limited_connector_still_queued_is_drained_again_on_a_later_check(drain: AsyncMock) -> None:
    # The earlier drain may have published nothing (no dispatcher, a lost claim, a refused submit); no finishing sync drains it.
    gp = _graph([{**_app("a", status="QUEUED"), FULL: True}])
    assert await queue_limited_full_syncs(gp, _LOG) is False
    gp.update_node_fields_if_match.assert_not_awaited()
    drain.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_disabled_connector_already_owing_a_full_sync_is_not_written_again(drain: AsyncMock) -> None:
    gp = _graph([{**_app("off", active=False), FULL: True}])
    assert await queue_limited_full_syncs(gp, _LOG) is True
    gp.update_node_fields_if_match.assert_not_awaited()


@pytest.mark.asyncio
async def test_with_no_limited_connector_nothing_is_written_or_drained(drain: AsyncMock) -> None:
    gp = _graph([_app("open", limit=None), _app("bucket", type_="S3")])
    assert await queue_limited_full_syncs(gp, _LOG) is True
    gp.update_node_fields_if_match.assert_not_awaited()
    drain.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_failed_queue_write_asks_for_another_pass(drain: AsyncMock) -> None:
    gp = _graph([_app("a", active=False), _app("b", active=False)])
    gp.update_node_fields_if_match = AsyncMock(side_effect=[ConnectionError("down"), True])
    assert await queue_limited_full_syncs(gp, _LOG) is False
    assert gp.update_node_fields_if_match.await_count == 2, "one failure does not stop the others"


@pytest.mark.asyncio
async def test_a_sync_that_starts_between_the_read_and_the_write_keeps_its_status(drain: AsyncMock) -> None:
    """The write is refused because the status moved: the connector is not counted as queued, and the next pass judges it."""
    gp = _graph([_app("idle")])
    gp.update_node_fields_if_match = AsyncMock(return_value=False)
    tries: dict[str, int] = {}
    assert await queue_limited_full_syncs(gp, _LOG, tries) is False, "watched: its new status is read on the next pass"
    assert tries == {}, "no full sync was queued by this pass"


async def _run_watch(licensed: list[bool | Exception], queue: AsyncMock, lapse: AsyncMock | None = None) -> None:
    """Drive watch_licence through one check per answer in ``licensed``."""
    sleeps = 0

    async def sleep(_s: float) -> None:
        nonlocal sleeps
        sleeps += 1
        if sleeps >= len(licensed):
            raise asyncio.CancelledError

    with patch.object(licence_lift, "permission_sync_licensed", new=AsyncMock(side_effect=licensed)), \
            patch.object(licence_lift, "queue_limited_full_syncs", new=queue), \
            patch.object(licence_lift, "limit_gated_connectors", new=lapse or AsyncMock(return_value=True)), \
            patch.object(licence_lift.asyncio, "sleep", new=sleep), pytest.raises(asyncio.CancelledError):
        await watch_licence(MagicMock(), MagicMock(), _LOG, data_store=MagicMock())


@pytest.mark.asyncio
async def test_once_a_pass_leaves_nothing_to_watch_later_checks_do_nothing() -> None:
    queue = AsyncMock(return_value=True)
    await _run_watch([False, False, True, True, True], queue)
    queue.assert_awaited_once()


@pytest.mark.asyncio
async def test_the_first_check_after_a_start_queues_a_licence_entered_while_down() -> None:
    queue = AsyncMock(return_value=True)
    await _run_watch([True, True], queue)
    queue.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_failed_pass_is_run_again_on_the_next_check() -> None:
    queue = AsyncMock(side_effect=[False, RuntimeError("org list down"), True])
    await _run_watch([True, True, True, True], queue)
    assert queue.await_count == 3


@pytest.mark.asyncio
async def test_checks_go_on_while_a_limited_connector_is_watched_and_share_its_counts() -> None:
    seen: list[int] = []

    async def queue(_gp: object, _log: object, tries: dict[str, int]) -> bool:
        tries["a"] = tries.get("a", 0) + 1
        seen.append(tries["a"])
        return len(seen) == 3

    await _run_watch([True, True, True, True, True], AsyncMock(side_effect=queue))
    assert seen == [1, 2, 3], "re-run while watched, with the counts kept; not after"


@pytest.mark.asyncio
async def test_a_lapse_resets_the_counts() -> None:
    seen: list[int] = []

    async def queue(_gp: object, _log: object, tries: dict[str, int]) -> bool:
        tries["a"] = tries.get("a", 0) + 1
        seen.append(tries["a"])
        return True

    await _run_watch([True, False, True], AsyncMock(side_effect=queue))
    assert seen == [1, 1]


@pytest.mark.asyncio
async def test_a_licence_that_lapses_and_returns_queues_again() -> None:
    queue = AsyncMock(return_value=True)
    await _run_watch([True, False, True], queue)
    assert queue.await_count == 2


@pytest.mark.asyncio
async def test_a_failed_licence_read_is_retried_not_taken_for_licensed() -> None:
    queue = AsyncMock(return_value=True)
    with patch.object(licence_lift, "permission_sync_licensed",
                      new=AsyncMock(side_effect=[ConnectionError("store down"), True])), \
            patch.object(licence_lift, "queue_limited_full_syncs", new=queue):
        sleeps = 0

        async def sleep(_s: float) -> None:
            nonlocal sleeps
            sleeps += 1
            if sleeps >= 2:
                raise asyncio.CancelledError

        with patch.object(licence_lift.asyncio, "sleep", new=sleep), pytest.raises(asyncio.CancelledError):
            await watch_licence(MagicMock(), MagicMock(), _LOG)
    queue.assert_awaited_once()


# --- What the Node licence notices read (``publish_connector_states``) ---

def _config() -> AsyncMock:
    config = AsyncMock()

    async def update_config(key: str, mutate: Any, **kwargs: Any) -> bool:  # noqa: ANN401
        # Through set_config, so a test sees the states written, refused or failing.
        return await config.set_config(key, mutate(None), **kwargs)

    config.update_config = update_config
    return config


def _named(key: str, **kw: object) -> dict:
    return {**_app(key, **kw), "name": f"Conn {key}", "createdBy": "u-1", "orgId": "org-1"}


@pytest.mark.asyncio
async def test_published_states_list_gated_connectors_only_with_limit_and_status() -> None:
    apps = [
        _named("a"),                                   # limited, and comes back by itself once licensed
        _named("b", limit=None, status="SYNCING"),     # copies access, not limited
        _named("s3", type_="S3", limit=None),          # storage: never listed
        {**_named("p"), "scope": "personal"},          # personal: never listed
        _named("gone", status="DELETING"),
    ]
    gp, config = _graph(apps), _config()
    published = await licence_lift.publish_connector_states(config, gp, _LOG, None)
    assert published == {"connectors": [
        {"id": "a", "orgId": "org-1", "name": "Conn a", "type": "JIRA", "createdBy": "u-1", "accessLimit": "CREATOR",
         "status": "IDLE", "restores": True},
        {"id": "b", "orgId": "org-1", "name": "Conn b", "type": "JIRA", "createdBy": "u-1", "accessLimit": None,
         "status": "SYNCING", "restores": True},
    ]}
    config.set_config.assert_awaited_once_with(licence_lift.LICENCE_CONNECTORS_KEY, published)


@pytest.mark.parametrize(("fields", "restores"), [
    ({}, True),
    ({"isAuthenticated": None}, True),                 # a type that keeps no sign-in state
    ({"isActive": False}, False),                      # switched off: it never syncs
    ({"isAuthenticated": False}, False),               # signed out: it cannot sync
    ({"accessLimitKept": None}, True),
    ({"accessLimitKept": True}, False),                # its last full sync left it limited
    ({"failedSyncsInARow": 2}, True),
    ({"failedSyncsInARow": 3}, False),                 # its syncs keep failing
])
def test_only_a_connector_a_sync_can_lift_is_published_as_coming_back(fields: dict, restores: bool) -> None:
    app = {**_named("a"), "isActive": True, "isAuthenticated": True, **fields}
    assert licence_lift.connector_states({"org-1": [app]})["connectors"][0]["restores"] is restores


@pytest.mark.asyncio
async def test_unchanged_states_are_not_written_again() -> None:
    gp, config = _graph([_named("a")]), _config()
    first = await licence_lift.publish_connector_states(config, gp, _LOG, None)
    assert await licence_lift.publish_connector_states(config, gp, _LOG, first) == first
    config.set_config.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_failed_store_write_forgets_the_last_states_so_the_next_pass_writes_again() -> None:
    gp, config = _graph([_named("a")]), _config()
    config.set_config = AsyncMock(side_effect=[False, True])
    assert await licence_lift.publish_connector_states(config, gp, _LOG, {"connectors": []}) is None
    published = await licence_lift.publish_connector_states(config, gp, _LOG, None)
    assert published is not None
    assert config.set_config.await_count == 2


@pytest.mark.asyncio
async def test_a_store_write_that_raised_forgets_the_last_states() -> None:
    gp, config = _graph([_named("a")]), _config()
    config.set_config = AsyncMock(side_effect=ConnectionError("store down"))
    assert await licence_lift.publish_connector_states(config, gp, _LOG, {"connectors": []}) is None


@pytest.mark.asyncio
async def test_after_a_failed_write_the_graph_going_back_to_the_last_states_is_written_again() -> None:
    # The failed write may have landed: the store can hold the new states while the graph is back to the old ones.
    gp, config = _graph([_named("a")]), _config()
    config.set_config = AsyncMock(return_value=True)
    last = await licence_lift.publish_connector_states(config, gp, _LOG, None)
    config.set_config = AsyncMock(side_effect=[False, True])
    gp.get_org_apps = AsyncMock(return_value=[_named("a"), _named("b")])
    after_failure = await licence_lift.publish_connector_states(config, gp, _LOG, last)
    gp.get_org_apps = AsyncMock(return_value=[_named("a")])
    assert await licence_lift.publish_connector_states(config, gp, _LOG, after_failure) == last
    assert config.set_config.await_args_list[-1].args == (licence_lift.LICENCE_CONNECTORS_KEY, last)


@pytest.mark.asyncio
async def test_a_failed_read_publishes_nothing_and_keeps_the_last_states() -> None:
    gp, config = _graph([_named("a")]), _config()
    gp.get_org_apps = AsyncMock(side_effect=ConnectionError("graph down"))
    last = {"connectors": []}
    assert await licence_lift.publish_connector_states(config, gp, _LOG, last) is last
    gp.get_all_orgs = AsyncMock(side_effect=ConnectionError("graph down"))
    assert await licence_lift.publish_connector_states(config, gp, _LOG, last) is last
    config.set_config.assert_not_awaited()


@pytest.mark.asyncio
async def test_every_check_publishes_after_its_pass() -> None:
    publish = AsyncMock(side_effect=lambda _c, _g, _l, last: {"n": (last or {}).get("n", 0) + 1})
    with patch.object(licence_lift, "publish_connector_states", new=publish):
        await _run_watch([False, True, True], AsyncMock(return_value=True))
    assert publish.await_count == 3
    assert publish.await_args_list[2].args[3] == {"n": 2}, "each check is given what the last one published"


@pytest.mark.asyncio
async def test_a_lapse_limits_the_gated_connectors_once() -> None:
    lapse = AsyncMock(return_value=True)
    await _run_watch([True, False, False], AsyncMock(return_value=True), lapse)
    lapse.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_lapse_pass_that_failed_runs_again_on_the_next_check() -> None:
    lapse = AsyncMock(side_effect=[False, True])
    await _run_watch([True, False, False, False], AsyncMock(return_value=True), lapse)
    assert lapse.await_count == 2


@pytest.mark.asyncio
async def test_an_unlicensed_first_check_runs_one_limiting_pass() -> None:
    # The startup sweep may have read the licence just before it lapsed.
    lapse = AsyncMock(return_value=True)
    await _run_watch([False, False], AsyncMock(return_value=True), lapse)
    lapse.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [True, False])
async def test_a_licence_not_checked_yet_neither_queues_nor_limits_until_it_is(answer: bool) -> None:
    queue, lapse = AsyncMock(return_value=True), AsyncMock(return_value=True)
    not_yet = LicenceNotCheckedError("not yet")
    await _run_watch([not_yet, not_yet], queue, lapse)
    queue.assert_not_awaited()
    lapse.assert_not_awaited()

    await _run_watch([not_yet, answer], queue, lapse)
    assert (queue.await_count, lapse.await_count) == ((1, 0) if answer else (0, 1))


@pytest.mark.asyncio
async def test_the_lapse_pass_limits_each_gated_connector_and_refreshes_one_already_limited() -> None:
    from app.connectors.core.base.data_processor import (
        data_source_entities_processor as dsep,
    )

    limited_app_level = {**_app("done"), "permissionModel": "APP_LEVEL"}
    gp = _graph([_app("jira", limit=None), _app("half"), limited_app_level, _app("bucket", limit=None, type_="S3")])
    processor = MagicMock()
    processor.limit_unlicensed = AsyncMock(side_effect=[None, ConnectionError("down"), None])
    with patch.object(dsep, "DataSourceEntitiesProcessor", return_value=processor):
        assert await limit_gated_connectors(gp, MagicMock(), MagicMock(), _LOG) is False, "one write failed: run again"
    assert [c.args[0] for c in processor.limit_unlicensed.await_args_list] == ["jira", "half", "done"], \
        "the one already limited too (its refreshes run again, so a failed one is retried), not the open storage type"
    assert processor.org_id == "org-1"
