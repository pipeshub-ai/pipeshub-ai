"""A full sync hands every merge request and issue to the save with its links read.

A full sync deletes the connector's sync points first, so the listings start
with no checkpoint. Link repair after a rollback relies on that: a record
unchanged at GitLab since the last sync, and already stored, must still reach
``on_new_records`` with ``related_external_records`` set, or its stored links
are kept as they were and the repair never happens.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.core.base.data_processor.record_links import mentions_in
from app.connectors.sources.gitlab.issues import IssuesSync
from app.connectors.sources.gitlab.item_keys import merge_request_key
from app.connectors.sources.gitlab.merge_requests import MergeRequestsSync
from app.utils.time_conversion import parse_timestamp

from .conftest import make_mock_connector

pytestmark = pytest.mark.anyio

_UPDATED = "2024-01-02T00:00:00Z"
_DESCRIPTION = "Follows up https://github.com/acme/widgets/issues/7"


@pytest.fixture()
def anyio_backend() -> str:
    return "asyncio"


def _connector_after_full_sync_prep(stored: object) -> MagicMock:
    c = make_mock_connector()
    # The full-sync prep deleted every sync point of the connector.
    c.record_sync_point.read_sync_point = AsyncMock(return_value=None)
    # The record is stored with the revision GitLab still reports.
    c.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=stored)
    c.attachments.parse_gitlab_uploads = AsyncMock(return_value=([], ""))
    c.attachments.make_files_records_from_notes = AsyncMock(return_value=[])
    c.attachments.make_files_records_from_notes_mr = AsyncMock(return_value=[])
    c.issues = IssuesSync(c)
    return c


def _stored(external_id: str, group_id: str, name: str, record_type: str) -> SimpleNamespace:
    return SimpleNamespace(
        id=f"stored-{external_id}", external_record_id=external_id, record_name=name,
        external_revision_id=str(parse_timestamp(_UPDATED)), source_updated_at=parse_timestamp(_UPDATED),
        external_record_group_id=group_id, record_type=record_type,
    )


def _saved(c: MagicMock) -> list[object]:
    return [
        record
        for call in c.data_entities_processor.on_new_records.await_args_list
        for record, _perms in call.args[0]
    ]


async def test_a_full_sync_hands_an_unchanged_merge_request_to_the_save_with_its_links_read() -> None:
    c = _connector_after_full_sync_prep(_stored(merge_request_key(501), "42-merge-requests", "Add feature", "PULL_REQUEST"))
    mr = SimpleNamespace(
        id=501, iid=5, title="Add feature", description=_DESCRIPTION, state="opened", project_id=42,
        web_url="https://gitlab.com/ns/proj/-/merge_requests/5", labels=[], assignees=[], reviewers=[],
        merged_by=None, merge_status="can_be_merged", merged_at=None, closed_at=None,
        updated_at=_UPDATED, created_at="2024-01-01T00:00:00Z",
    )
    c.runtime.ds_call = AsyncMock(return_value=MagicMock(success=True, data=[mr], error=None))

    await MergeRequestsSync(c).fetch_prs_batched(42)

    saved = [r for r in _saved(c) if r.external_record_id == merge_request_key(501)]
    assert len(saved) == 1
    assert saved[0].id == f"stored-{merge_request_key(501)}"
    links = saved[0].related_external_records
    assert links is not None
    assert links == mentions_in("Add feature", _DESCRIPTION) and links


async def test_a_full_sync_hands_an_unchanged_issue_to_the_save_with_links_set() -> None:
    """GitLab issues read no links from their text: the save gets an empty list, never
    None, so whatever the store holds for the issue is replaced rather than kept."""
    c = _connector_after_full_sync_prep(_stored("601", "42-work-items", "Bug", "TICKET"))
    issue = SimpleNamespace(
        id=601, iid=6, title="Bug", description=_DESCRIPTION, issue_type="issue", state="opened",
        project_id=42, web_url="https://gitlab.com/ns/proj/-/issues/6", labels=[], confidential=False,
        author={}, assignees=[], milestone=None, iteration=None, weight=None, closed_at=None,
        due_date=None, updated_at=_UPDATED, created_at="2024-01-01T00:00:00Z",
    )
    c.runtime.ds_call = AsyncMock(return_value=MagicMock(success=True, data=[issue], error=None))

    await c.issues.fetch_issues_batched(42)

    saved = [r for r in _saved(c) if r.external_record_id == "601"]
    assert len(saved) == 1
    assert saved[0].id == "stored-601"
    assert saved[0].related_external_records is not None
