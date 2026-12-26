"""Jira Data Center: a full sync hands every issue to the save with its links read, changed at Jira or not.

A link repair after a rollback asks for a full sync and relies on it: the save replaces an issue's stored
links only when the issue comes with ``related_external_records`` set. An issue left out as unchanged, or
handed over with ``None``, keeps the links the rollback left behind.
"""

from typing import Any

import httpx
import pytest
from atlassian_behaviour_fakes import (
    AtlassianApiStub,
    FakeCheckpointStore,
    run_full_sync,
)
from test_jira_dc_sync_behaviour import (
    IssueSearch,
    JiraRecordsDb,
    issue,
    make_connector,
    stub_site,
    ts,
)

from app.models.entities import RecordType, TicketRecord
from app.sources.client.http.http_client import HTTPClient


@pytest.fixture
def jira(atlassian_api: AtlassianApiStub, monkeypatch: pytest.MonkeyPatch) -> AtlassianApiStub:
    async def _ensure_client(self: HTTPClient) -> httpx.AsyncClient:
        if self.client is None:
            atlassian_api.install(self)
        return self.client

    monkeypatch.setattr(HTTPClient, "_ensure_client", _ensure_client)
    return atlassian_api


def linked_issue(iid: str, key: str, updated: str, to: tuple[str, str]) -> dict[str, Any]:
    found = issue(iid, key, updated)
    found["fields"]["issuelinks"] = [{
        "id": "77",
        "type": {"name": "Blocks", "inward": "is blocked by", "outward": "blocks"},
        "outwardIssue": {"id": to[0], "key": to[1]},
    }]
    return found


def handed_over(db: JiraRecordsDb, external_id: str) -> list[TicketRecord]:
    """Every copy of the issue handed to the save, new-record writes and content updates alike."""
    written = [r for batch in db.record_batches for r in batch] + list(db.content_updates)
    return [r for r in written if isinstance(r, TicketRecord) and r.external_record_id == external_id]


async def test_a_full_sync_hands_an_unchanged_issue_to_the_save_with_its_links_read(jira) -> None:
    db, store, search = JiraRecordsDb(), FakeCheckpointStore(), IssueSearch()
    stub_site(jira, search)
    search.add("ENG", 0, [linked_issue("1001", "ENG-1", ts(1), to=("1002", "ENG-2")), issue("1002", "ENG-2", ts(2))])
    connector, _ = await make_connector(db, store)
    await connector.run_sync()
    assert handed_over(db, "1001"), "the first sync stores the issue"

    # Jira still answers the same issue, with the same `updated`: an incremental sync leaves it alone.
    db.record_batches.clear()
    db.content_updates.clear()
    await connector.run_sync()
    assert handed_over(db, "1001") == [], "an incremental sync still skips an issue unchanged at Jira"

    store.sync_points.clear()  # a full sync's prep deletes every sync point, not the records
    await run_full_sync(connector, db)

    (record,) = handed_over(db, "1001")
    assert record.related_external_records is not None, "None would keep the stored links"
    assert ("1002", RecordType.TICKET) in [(r.external_record_id, r.record_type) for r in record.related_external_records]
