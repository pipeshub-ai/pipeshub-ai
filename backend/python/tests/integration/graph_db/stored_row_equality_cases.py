"""The assertions of the stored-row equality test, shared by the three stores' test files."""

from __future__ import annotations

from dataclasses import replace

from app.config.constants.arangodb import ProgressStatus
from app.connectors.core.base.content_cache.types import StoredRow
from app.services.graph_db.common.record_visibility import RecordVisibility
from tests.integration.graph_db.stored_row_equality_support import (
    DIVERGENT,
    EVERY,
    SCENARIOS,
    Scenario,
    World,
)


def expected(s: Scenario, world: World) -> StoredRow:
    """The row the write path must have stored for the scenario: stated here, not read back, so a read that drops a field fails."""
    if s.status is not None:
        status = s.status
    else:
        status = ProgressStatus.AUTO_INDEX_OFF.value if s.placeholder else None
    return StoredRow(
        record_id=world.ids[s.path], path=s.path.encode(), sha=s.sha, status=status or "", placeholder=s.placeholder,
        trashed=s.trashed_by is not None, delete_source=s.trashed_by, origin="CONNECTOR", revision=s.revision or s.sha,
        mime=s.mime, name=s.path.rsplit("/", 1)[-1], undecidable=s.foreign_external_id is not None, reason=s.reason,
    )


async def check_equality(world: World) -> None:
    live = await world.listing(RecordVisibility.LIVE)
    trashed = await world.listing(RecordVisibility.DELETED)
    listed = {**live, **trashed}
    assert set(listed) == {s.path for s in EVERY}, "the listing must hold every stored file once"
    for s in SCENARIOS:
        from_listing, from_tx = listed[s.path], await world.transactional(s)
        assert from_tx is not None, f"the transactional read does not find {s.path}"
        assert from_listing == from_tx, f"{s.path}: listing row and transactional row differ"
        want = expected(s, world)
        if s.status is None and not s.placeholder:
            # a record saved with no status of its own: the save picks it; the rule is the processor's, the equality is ours
            want = replace(want, status=from_tx.status)
            assert from_tx.status, f"{s.path}: a saved record has an indexing status"
        assert from_tx == want, f"{s.path}: the stored row is not what the write path was given"


async def check_visibility(world: World) -> None:
    live = await world.listing(RecordVisibility.LIVE)
    trashed = await world.listing(RecordVisibility.DELETED)
    assert set(trashed) == {s.path for s in EVERY if s.trashed_by}
    assert set(live) == {s.path for s in EVERY if not s.trashed_by}
    assert all(r.trashed for r in trashed.values()) and not any(r.trashed for r in live.values())


async def check_divergent(world: World) -> None:
    """A record whose external revision id is not its content hash must read as one row, whichever read gives it."""
    listed = (await world.listing(RecordVisibility.LIVE))[DIVERGENT.path]
    from_tx = await world.transactional(DIVERGENT)
    assert from_tx is not None
    assert listed == from_tx, f"listing sha={listed.sha!r}, transactional sha={from_tx.sha!r}"
