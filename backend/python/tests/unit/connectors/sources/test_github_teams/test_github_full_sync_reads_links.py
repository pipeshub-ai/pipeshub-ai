"""A full sync hands every issue and pull request to the save with its links read.

A full sync deletes the connector's sync points first, so the listings start
with no checkpoint. Link repair after a rollback relies on that: a record
unchanged at GitHub since the last sync must still reach ``on_new_records``
with ``related_external_records`` set, or its stored links are kept as they
were and the repair never happens.
"""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.config.constants.arangodb import Connectors, RecordRelations
from app.connectors.core.base.data_processor.record_links import mentions_in
from app.connectors.sources.github_teams.common.utils import epoch_ms_or_now
from app.connectors.sources.github_teams.issues import IssuesSync
from app.connectors.sources.github_teams.pull_requests import PullRequestsSync
from app.models.entities import PullRequestRecord, TicketRecord
from tests.unit.connectors.sources.test_github_teams.conftest import (
    make_mock_connector,
    make_repo,
    ok_response,
)

pytestmark = pytest.mark.anyio

_UPDATED = datetime(2024, 1, 2, tzinfo=timezone.utc)
_BODY = "Follows up https://github.com/acme/widgets/issues/7"


@pytest.fixture()
def anyio_backend() -> str:
    return "asyncio"


def _dispatch(c: object, mapping: dict[str, object]) -> object:
    by_identity = {getattr(c.data_source, name): response for name, response in mapping.items()}

    def _fn(method: object, *args: object, **kwargs: object) -> object:
        if method in by_identity:
            return by_identity[method]
        raise AssertionError(f"unmocked ds_call for {method!r}")

    return _fn


def _connector_after_full_sync_prep(stored: object) -> object:
    c = make_mock_connector()
    # The full-sync prep deleted every sync point of the connector.
    c.record_sync_point.read_sync_point = AsyncMock(return_value=None)
    # The record is stored with the revision GitHub still reports.
    c.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=stored)
    c.comments.clean_github_content = AsyncMock(return_value=("", []))
    c.issues = IssuesSync(c)
    return c


def _saved(c: object) -> list[object]:
    return [
        record
        for call in c.data_entities_processor.on_new_records.await_args_list
        for record, _perms in call.args[0]
    ]


async def test_a_full_sync_hands_an_unchanged_issue_to_the_save_with_its_links_read() -> None:
    repo = make_repo(repo_id=1)
    stored = TicketRecord(
        id="stored-1", record_name="Bug", external_record_id="1/issues/3",
        external_revision_id=str(epoch_ms_or_now(_UPDATED)), source_updated_at=epoch_ms_or_now(_UPDATED),
        connector_id="github-conn-1", connector_name=Connectors.GITHUB_TEAMS, org_id="org-1", version=1,
        record_type="TICKET", origin="CONNECTOR", mime_type="text/blocks",
    )
    c = _connector_after_full_sync_prep(stored)
    issue = SimpleNamespace(
        number=3, title="Bug", state="open", state_reason=None, _rawData={}, body=_BODY,
        user=SimpleNamespace(login="bob", id=901), labels=[], assignees=[],
        html_url="https://github.com/acme/widgets/issues/3",
        created_at=_UPDATED, updated_at=_UPDATED, closed_at=None, pull_request=None,
    )
    c.runtime.ds_call.side_effect = _dispatch(c, {"list_issues": ok_response([issue])})

    assert await c.issues.fetch_issues_batched(repo) is True

    tickets = [r for r in _saved(c) if r.external_record_id == "1/issues/3"]
    assert len(tickets) == 1
    links = tickets[0].related_external_records
    assert links is not None
    assert links == mentions_in("Bug", _BODY) and links


async def test_a_full_sync_hands_an_unchanged_pull_request_to_the_save_with_its_links_read() -> None:
    repo = make_repo(repo_id=1)
    stored = PullRequestRecord(
        id="stored-pr-5", record_name="Add feature", external_record_id="1/pull/5",
        external_revision_id=str(epoch_ms_or_now(_UPDATED)), source_updated_at=epoch_ms_or_now(_UPDATED),
        connector_id="github-conn-1", connector_name=Connectors.GITHUB_TEAMS, org_id="org-1", version=1,
        record_type="PULL_REQUEST", origin="CONNECTOR", mime_type="text/blocks",
    )
    c = _connector_after_full_sync_prep(stored)
    pr = SimpleNamespace(
        number=5, title="Add feature", state="open", _rawData={}, body=_BODY,
        merged_at=None, closed_at=None, labels=[], assignees=[],
        html_url="https://github.com/acme/widgets/pull/5",
        created_at=_UPDATED, updated_at=_UPDATED, head=SimpleNamespace(sha="abc"),
        user=SimpleNamespace(login="carol", id=701), requested_reviewers=[],
    )
    # The page's review state: one GraphQL call; the issue it may close is linked beside its mentions.
    c.runtime.ds_call.side_effect = _dispatch(c, {"list_pulls": ok_response([pr]), "graphql_query": ok_response({
        "rateLimit": {"cost": 1, "remaining": 4000, "resetAt": "2027-01-02T12:00:00Z"},
        "repository": {"pr5": {"number": 5, "reviewDecision": None, "closingIssuesReferences": {"nodes": [
            {"number": 7, "url": "https://github.com/acme/widgets/issues/7", "repository": {"databaseId": 1}}]}}}})})

    assert await PullRequestsSync(c).fetch_prs_batched(repo) is True

    prs = [r for r in _saved(c) if r.external_record_id == "1/pull/5"]
    assert len(prs) == 1
    links = prs[0].related_external_records
    assert links is not None
    closes = [r for r in links if r.relation_type is RecordRelations.CLOSES]
    assert [r for r in links if r not in closes] == mentions_in("Add feature", _BODY) and links
    assert [(r.external_record_id, r.weburl) for r in closes] == [("1/issues/7", "https://github.com/acme/widgets/issues/7")]
