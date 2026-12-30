"""A full sync whose issue listing fails, three times in a row, on a real graph: it owes exactly one retry
(pendingFullSync True, False, True), unlinks nothing the earlier clean sync linked, and a clean full
sync afterwards is clean."""


import pytest

from app.config.constants.arangodb import CollectionNames
from app.connectors.core.constants import ConnectorStateKeys
from tests.integration.gitlab_simulated.helpers import ends, fail, pid


async def _owed(world) -> bool:
    doc = await world.graph.get_document(document_key=world.connector_id, collection=CollectionNames.APPS.value)
    return bool((doc or {}).get(ConnectorStateKeys.PENDING_FULL_SYNC))


async def _check(world, org) -> None:
    gl, p = world.gl, org["project"]
    gl.add_issue(p, "Kept issue", author=org["dev"])
    gl.add_mr(p, "Kept MR", author=org["dev"])
    await world.sync(full=True)
    emails = [org[n].email for n in ("maya", "dev", "rita", "pat", "gus", "olga")] + [world.creator_email]
    before = {e: await world.visible_to(e) for e in emails}
    assert any(before.values()), "nothing visible after the clean sync"
    assert not await _owed(world)
    fail(world, ends(f"{pid(p)}/issues"), status=502, times=100_000)
    owed = []
    for _ in range(3):
        err = await world.sync(full=True, expect_error=True)
        assert type(err).__name__ == "GitLabSyncIncompleteError", repr(err)
        owed.append(await _owed(world))
        assert {e: await world.visible_to(e) for e in emails} == before, "a failed full sync unlinked something"
    assert owed == [True, False, True]
    world.gl.faults.clear()
    await world.sync(full=True)
    assert not await _owed(world)
    if world.personal:
        # Owner-only: the team oracle in diff() does not apply; the creator still sees what they saw.
        assert await world.visible_to(world.creator_email) == before[world.creator_email]
        return
    diff = await world.diff()
    assert diff.clean(), diff


async def test_failed_full_syncs_owe_one_retry_and_unlink_nothing(world, org) -> None:
    await _check(world, org)


@pytest.mark.personal
async def test_failed_full_syncs_owe_one_retry_and_unlink_nothing_personal(world, org) -> None:
    await _check(world, org)
