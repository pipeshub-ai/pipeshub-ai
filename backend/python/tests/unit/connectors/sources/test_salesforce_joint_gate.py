"""A partner is let in to a deal or case once the text that says something internal is out of search, never before. And what is
internal comes back at one time, posts and files."""
from __future__ import annotations

from contextlib import suppress
from unittest.mock import AsyncMock

import pytest

from app.config.constants.arangodb import ProgressStatus
from app.connectors.core.base.connector.connector_service import IncompleteSyncError
from app.connectors.sources.salesforce.connector import (
    _INTERNAL_POSTS,
    CASES_SYNC_POINT_KEY,
    DEALS_SYNC_POINT_KEY,
)
from app.connectors.sources.salesforce.field_security import FieldSecurity
from app.services.graph_db.common.record_visibility import (
    indexed_copy_fields,
    is_readable_record,
)
from tests.unit.connectors.sources.test_salesforce_field_security import _OrgWithRights
from tests.unit.connectors.sources.test_salesforce_files_on_records import (
    CASE,
    DEAL,
    PAT,
    REPORT,
    _World,
    staged,
)

COMPLETED = ProgressStatus.COMPLETED.value


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    world = staged(monkeypatch)
    world.with_access()
    connector = world.connector

    # No field is hidden from anybody, and no rule is there.
    monkeypatch.setattr(FieldSecurity, "hidden", AsyncMock(return_value=frozenset()))
    monkeypatch.setattr(FieldSecurity, "open_to_all", AsyncMock(return_value=True))
    connector._tasks_withheld = AsyncMock(return_value=False)
    del connector._field_rights      # the real one
    world.org.sobject_describe = _OrgWithRights().sobject_describe      # this org describes nothing
    await world.sync()
    for record in (DEAL, CASE):
        world.trash.row(record).update(indexingStatus=COMPLETED, **indexed_copy_fields(COMPLETED))
    world.trash.settle()
    world.saw: list[str] = []
    add = world.trash.graph.add_edge

    def adds(collection: str, edge: dict) -> dict:
        stored = add(collection, edge)
        world.saw += [record for record in (DEAL, CASE) if PAT in world.opens(record) and is_readable_record(world.trash.row(record))]
        return stored

    world.trash.graph.add_edge = adds
    return world


@pytest.mark.parametrize("full", [False, True], ids=["normal", "full"])
@pytest.mark.parametrize("internal_file", [False, True])
@pytest.mark.parametrize("how", ["got an account", "is new in Salesforce", "got one, and nobody can be asked"])
async def test_a_partner_never_finds_the_old_text(world: _World, how: str, *, internal_file: bool, full: bool) -> None:
    if internal_file:
        world.somebody_adds(REPORT, "Opportunity", DEAL)
    sync = world.full_sync if full else world.sync
    if how == "is new in Salesforce":
        async def links(*_: object) -> None:
            world.partner()

        world.connector._sync_user_list.side_effect = links
    else:
        world.partner(joined=False)
        await world.sync()
        world.joins()
    if how == "got one, and nobody can be asked":
        world.org.refused.add("User WHERE Id IN")
        with suppress(IncompleteSyncError):
            await world.connector.run_sync()
        world.org.refused.clear()
        first = {record: PAT in world.opens(record) for record in (DEAL, CASE)}
    else:
        await sync()
        first = None

    assert world.saw == [], "let in while the old text was found"
    for _ in range(2):
        await sync()
    assert world.saw == []
    assert [PAT in world.opens(record) for record in (DEAL, CASE)] == [True, True], "and let in at last"
    assert first in (None, {DEAL: False, CASE: False})


async def test_what_is_internal_comes_back_at_one_time(world: _World) -> None:
    """Once the last partner has left: a post is not in a text again while the files are still closed."""
    def left_out() -> list[bool]:
        """Of the deals and of the cases, as their steps wrote them."""
        points = {name.rpartition("/")[2]: point for name, point in world.trash.graph.sync_points.items()}
        return [_INTERNAL_POSTS in points[key]["hiddenFields"] for key in (DEALS_SYNC_POINT_KEY, CASES_SYNC_POINT_KEY)]

    report = world.somebody_adds(REPORT, "Opportunity", DEAL)
    world.partner()
    await world.sync()
    assert (world.opens(report), left_out()) == (set(), [True, True])

    world.leaves()
    for _ in range(3):
        await world.sync()
        assert left_out() == [not world.opens(report)] * 2
    assert world.opens(report)


async def test_one_that_returns_without_a_change_gets_a_text_if_it_has_none(world: _World) -> None:
    """Left out by a date filter, and its text was taken out of search meanwhile."""
    world.only_changed_since_2025()
    await world.full_sync()
    world.config.clear()
    world.trash.graph.sync_points.clear()
    await world.sync_without("Case")
    world.trash.settle()
    world.trash.row(CASE).update(indexingStatus=ProgressStatus.NOT_STARTED.value, **indexed_copy_fields(ProgressStatus.NOT_STARTED.value))
    assert world.there(CASE) == [False]

    await world.sync()

    assert world.there(CASE) == [True]
    assert CASE in world.sent_for_indexing()
