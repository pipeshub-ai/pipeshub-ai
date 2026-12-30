"""Jira Cloud: a full sync hands every issue to the save with its links read, changed at Jira or not.

A link repair after a rollback asks for a full sync and relies on it: the save replaces an issue's stored
links only when the issue comes with ``related_external_records`` set. An issue left out as unchanged, or
handed over with ``None``, keeps the links the rollback left behind.
"""

from typing import Any

import pytest
from atlassian_behaviour_fakes import AtlassianApiStub, json_response, run_full_sync
from atlassian_cloud_fakes import one_site, route_every_http_client
from test_jira_cloud_sync_behaviour import (
    AUDIT,
    JIRA,
    SEARCH,
    IssueSearchWithIdListing,
    SiteDb,
    ids,
    issue,
    ready_connector,
    stub_site,
)

from app.models.entities import RecordType, TicketRecord


def linked_issue(num: int, updated: str, to: int) -> dict[str, Any]:
    found = issue(num, updated)
    # The search asks for ``comment``, so Jira returns it even when there is none; without it the links are unknown.
    found["fields"]["comment"] = {"comments": [], "maxResults": 0, "total": 0, "startAt": 0}
    found["fields"]["issuelinks"] = [{
        "id": "77",
        "type": {"name": "Blocks", "inward": "is blocked by", "outward": "blocks"},
        "outwardIssue": {"id": str(to), "key": f"ENG-{to}"},
    }]
    return found


def handed_over(db: SiteDb, external_id: str) -> list[TicketRecord]:
    """Every copy of the issue handed to the save, new-record writes and content updates alike."""
    written = [r for batch in db.record_batches for r in batch] + list(db.content_updates)
    return [r for r in written if isinstance(r, TicketRecord) and r.external_record_id == external_id]


@pytest.fixture
def site(atlassian_api: AtlassianApiStub, monkeypatch: pytest.MonkeyPatch) -> IssueSearchWithIdListing:
    api = atlassian_api
    route_every_http_client(monkeypatch, api)
    one_site(api)
    api.on("GET", f"{JIRA}/myself", {"accountId": "me", "emailAddress": "sync@acme.com", "timeZone": "UTC"})
    stub_site(api)
    listing = IssueSearchWithIdListing()
    api.on("POST", SEARCH, listing)
    listing.add("ENG", None, {"issues": [
        linked_issue(1, "2024-05-01T10:00:00.000+0000", to=2),
        issue(2, "2024-05-01T11:00:00.000+0000"),
    ]})
    listing.id_pages[None] = {"issues": ids(1, 2), "isLast": True}
    api.on("GET", AUDIT, json_response({"records": [], "total": 0}))
    return listing


async def test_a_full_sync_hands_an_unchanged_issue_to_the_save_with_its_links_read(site, checkpoints) -> None:
    db = SiteDb()
    connector, _ = await ready_connector(db, checkpoints)
    await connector.run_sync()
    assert handed_over(db, "1"), "the first sync stores the issue"

    # Jira still answers the same issue, with the same `updated`: an incremental sync leaves it alone.
    db.record_batches.clear()
    db.content_updates.clear()
    await connector.run_sync()
    assert handed_over(db, "1") == [], "an incremental sync still skips an issue unchanged at Jira"

    checkpoints.sync_points.clear()  # a full sync's prep deletes every sync point, not the records
    await run_full_sync(connector, db)

    (record,) = handed_over(db, "1")
    assert record.related_external_records is not None, "None would keep the stored links"
    assert ("2", RecordType.TICKET) in [(r.external_record_id, r.record_type) for r in record.related_external_records]
