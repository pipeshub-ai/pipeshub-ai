"""Jira Cloud: a project whose issue read aborts part way still closes what failed to build and saves what to retry.

Earlier batches have already moved the project checkpoint past the issues they could not finish. The project's own tail
(saving the retry list, closing the failed builds before a full sync keeps the project) does not run once the read
raises, so the run keeps the whole project with what that project's pass collected.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.sources.atlassian.jira_cloud.connector import ISSUE_PLACEMENT
from tests.unit.connectors.sources.test_jira_cloud_issue_security_sync import (
    PROJECT_ID,
    _connector,
    _present,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


async def test_the_whole_project_keep_closes_what_failed_to_build_before_the_read_aborted() -> None:
    c = _connector()

    async def sync(project, *_args) -> dict[str, int]:
        c._issues_failed_to_build, c._attachments_failed_to_build = set(), set()  # as each project's pass starts
        if project.short_name == "A":
            c._issues_failed_to_build.add("1001")
            c._attachments_failed_to_build.add("attachment_5")
            raise Exception("Issues response for project A has no issue list")
        return {"total_synced": 0, "new_count": 0, "updated_count": 0}

    c._sync_project_issues = sync
    c._sync_project_work_periods = AsyncMock()
    projects = [(MagicMock(short_name=k, external_group_id=f"id-{k}"), []) for k in ("A", "B")]
    stats = await c._sync_all_project_issues(projects, [], 1)
    assert stats["failed_project_keys"] == ["A"]

    c._keep_stored_records = AsyncMock()
    c._kept_after_refusal = [("project_issues", "A")]
    await c._note_kept_after_refusal(projects)
    c._keep_stored_records.assert_awaited_once_with("id-A", close={"1001"}, close_files={"attachment_5"})


async def test_a_project_kept_with_nothing_failed_closes_nothing() -> None:
    c = _connector()
    c._keep_stored_records = AsyncMock()
    c._kept_after_refusal = [("project_issues", "A")]
    await c._note_kept_after_refusal([(MagicMock(short_name="A", external_group_id="id-A"), [])])
    c._keep_stored_records.assert_awaited_once_with("id-A", close=set(), close_files=set())


async def test_an_aborted_read_saves_the_issues_an_earlier_batch_could_not_finish() -> None:
    c = _connector()
    point = {"issue_placement": ISSUE_PLACEMENT, "security_levels": json.dumps(_present().level_fingerprints(split=True)),
             "last_sync_time": 5, "last_issue_updated": 1_700_000_000_000}
    c.issues_sync_point = MagicMock()
    c.issues_sync_point.read_sync_point = AsyncMock(side_effect=lambda _key: dict(point))
    c.issues_sync_point.update_sync_point = AsyncMock(side_effect=lambda _key, data: point.update(data))
    c._load_issue_security = AsyncMock(return_value=_present())
    c._process_new_records = AsyncMock(side_effect=lambda *_a: c._issues_to_retry.add("1001"))

    async def fetch(*_args, **_kwargs) -> AsyncIterator:
        yield [(MagicMock(external_record_id="1001"), [], None)], True, 1_700_000_100_000
        raise Exception("Issues response for project PROJ has no issue list")

    c._fetch_issues_batched = fetch
    with pytest.raises(Exception, match="no issue list"):
        await c._sync_project_issues(MagicMock(short_name="PROJ", external_group_id=PROJECT_ID), [], 1)
    assert json.loads(point["issues_to_retry"]) == ["1001"]
    assert point["last_issue_updated"] == 1_700_000_100_000
