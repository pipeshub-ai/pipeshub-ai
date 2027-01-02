"""A pull request's review decision and the issues it may close, read for a page of pull requests in one GraphQL call
(``review_state.ReviewStateReader``) and stored with the pull request.

GitHub's GraphQL schema (docs.github.com/public/fpt/schema.docs.graphql): ``PullRequest.reviewDecision`` is a nullable
``PullRequestReviewDecision`` (APPROVED, CHANGES_REQUESTED, REVIEW_REQUIRED); ``closingIssuesReferences`` is a nullable
``IssueConnection`` that needs ``first`` (1-100). A call may ask for at most 500,000 nodes
(docs.github.com/en/graphql/overview/rate-limits-and-query-limits-for-the-graphql-api).
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.config.constants.arangodb import RecordRelations
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_processor.record_links import mentions_in
from app.connectors.sources.github_teams.constants import PR_PAGE_SIZE
from app.connectors.sources.github_teams.pull_requests import PullRequestsSync
from app.connectors.sources.github_teams.review_state import (
    CLOSING_ISSUES_PER_PULL_REQUEST,
    REVIEW_READ_POINTS_FLOOR,
    ReviewState,
    ReviewStateReader,
)
from app.models.entities import PULL_REQUEST_REVIEW_DECISIONS, RecordType
from tests.unit.connectors.sources.test_github_teams.conftest import (
    failed_response,
    make_mock_connector,
    make_repo,
    ok_response,
)
from tests.unit.connectors.sources.test_github_teams.test_pull_requests import _pr

pytestmark = pytest.mark.anyio

GRAPHQL_NODE_LIMIT = 500_000


@pytest.fixture()
def anyio_backend() -> str:
    return "asyncio"


def _issue(number: int, repo_id: int, full_name: str) -> dict:
    return {"number": number, "url": f"https://github.com/{full_name}/issues/{number}",
            "repository": {"databaseId": repo_id}}


def _answer(pulls: dict, remaining: int = 4000) -> SimpleNamespace:
    return ok_response({"rateLimit": {"cost": 1, "remaining": remaining, "resetAt": "2027-01-02T12:00:00Z"},
                        "repository": pulls})


def _limited(error: str = "You have exceeded a secondary rate limit.") -> SimpleNamespace:
    res = failed_response(error, status_code=403)
    res.is_rate_limited = True
    return res


def test_the_decisions_are_the_schemas_and_a_page_stays_under_the_node_limit() -> None:
    assert PULL_REQUEST_REVIEW_DECISIONS == ("APPROVED", "CHANGES_REQUESTED", "REVIEW_REQUIRED")
    assert 1 <= CLOSING_ISSUES_PER_PULL_REQUEST <= 100
    assert PR_PAGE_SIZE * (1 + CLOSING_ISSUES_PER_PULL_REQUEST) <= GRAPHQL_NODE_LIMIT


def test_a_closing_link_is_a_link_every_save_rewrites() -> None:
    assert RecordRelations.CLOSES.value in DataSourceEntitiesProcessor.LINK_RELATION_TYPES


async def test_one_call_reads_a_page_of_pull_requests() -> None:
    c = make_mock_connector()
    c.runtime.ds_call = AsyncMock(return_value=_answer({
        "pr5": {"number": 5, "reviewDecision": "APPROVED", "closingIssuesReferences": {
            "totalCount": 2, "nodes": [_issue(7, 10, "acme/widgets"), _issue(3, 11, "acme/other")]}},
        "pr6": {"number": 6, "reviewDecision": None, "closingIssuesReferences": {"totalCount": 0, "nodes": []}},
        # Gone since the listing: not read, so not known.
        "pr8": None,
        # A value the schema does not list: not known, never stored.
        "pr9": {"number": 9, "reviewDecision": "DISMISSED", "closingIssuesReferences": {"totalCount": 0, "nodes": []}},
        # No connection: its links are not known.
        "pr11": {"number": 11, "reviewDecision": "APPROVED", "closingIssuesReferences": None},
    }))

    got = await ReviewStateReader(c).read(make_repo(repo_id=10), [5, 6, 8, 9, 11])

    (call,) = c.runtime.ds_call.await_args_list
    assert call.args[0] is c.data_source.graphql_query
    query, variables = call.args[1], call.args[2]
    assert variables == {"owner": "acme", "name": "widgets"}
    assert query.count("pullRequest(number:") == 5
    assert query.count(f"closingIssuesReferences(first: {CLOSING_ISSUES_PER_PULL_REQUEST})") == 5
    assert "rateLimit" in query
    assert set(got) == {5, 6}
    assert got[5].decision == "APPROVED"
    assert [(r.external_record_id, r.weburl, r.record_type, r.relation_type) for r in got[5].closes] == [
        ("10/issues/7", "https://github.com/acme/widgets/issues/7", RecordType.TICKET, RecordRelations.CLOSES),
        ("11/issues/3", "https://github.com/acme/other/issues/3", RecordType.TICKET, RecordRelations.CLOSES),
    ]
    assert got[6] == ReviewState(decision=None, closes=())


async def test_a_failed_read_leaves_the_page_unknown_and_the_next_page_is_read() -> None:
    c = make_mock_connector()
    c.runtime.ds_call = AsyncMock(side_effect=[failed_response("Could not resolve"), _answer({
        "pr2": {"number": 2, "reviewDecision": "REVIEW_REQUIRED", "closingIssuesReferences": {"nodes": []}}})])
    reader = ReviewStateReader(c)
    assert await reader.read(make_repo(), [1]) == {}
    assert set(await reader.read(make_repo(), [2])) == {2}


@pytest.mark.parametrize("refusal", [_limited(), failed_response("[{'type': 'RATE_LIMITED', 'message': 'API rate "
                                                                 "limit exceeded'}]")])
async def test_a_rate_limit_stops_the_reads_for_the_rest_of_the_run(refusal: SimpleNamespace) -> None:
    c = make_mock_connector()
    c.runtime.ds_call = AsyncMock(return_value=refusal)
    reader = ReviewStateReader(c)
    assert await reader.read(make_repo(), [1]) == {}
    assert await reader.read(make_repo(), [2]) == {}
    assert c.runtime.ds_call.await_count == 1


async def test_a_budget_below_the_floor_stops_the_reads_after_this_page() -> None:
    c = make_mock_connector()
    c.runtime.ds_call = AsyncMock(return_value=_answer(
        {"pr1": {"number": 1, "reviewDecision": "APPROVED", "closingIssuesReferences": {"nodes": []}}},
        remaining=REVIEW_READ_POINTS_FLOOR - 1))
    reader = ReviewStateReader(c)
    assert set(await reader.read(make_repo(), [1])) == {1}
    assert await reader.read(make_repo(), [2]) == {}
    assert c.runtime.ds_call.await_count == 1


async def test_a_read_pull_request_stores_its_decision_and_closing_links_beside_its_mentions() -> None:
    c = make_mock_connector()
    pr = _pr(number=5, title="Fix export")
    review = ReviewState(decision="CHANGES_REQUESTED", closes=(
        (await _closing(c))))
    ru = await PullRequestsSync(c).process_pull_request(make_repo(repo_id=10), pr, review)
    stored = ru.record.to_arango_record()
    assert stored["reviewDecision"] == "CHANGES_REQUESTED" and isinstance(stored["reviewReadAt"], int)
    assert ru.record.related_external_records == [*mentions_in(pr.title or "", pr.body or ""), *review.closes]


async def test_a_pull_request_read_with_no_decision_is_known_to_have_none() -> None:
    ru = await PullRequestsSync(make_mock_connector()).process_pull_request(
        make_repo(repo_id=10), _pr(number=5), ReviewState(decision=None, closes=()))
    stored = ru.record.to_arango_record()
    assert stored["reviewDecision"] is None and isinstance(stored["reviewReadAt"], int)


async def test_a_pull_request_not_read_keeps_its_links_and_its_decision_is_not_known() -> None:
    ru = await PullRequestsSync(make_mock_connector()).process_pull_request(make_repo(repo_id=10), _pr(number=5))
    stored = ru.record.to_arango_record()
    assert (stored["reviewDecision"], stored["reviewReadAt"]) == (None, None)
    # None: the save leaves the stored links as they are, so a closing link is never dropped for a missed read.
    assert ru.record.related_external_records is None


async def test_a_page_of_the_listing_is_read_in_one_call_and_each_pull_request_gets_its_own_answer() -> None:
    c = make_mock_connector()
    sync = PullRequestsSync(c)
    sync.review_state.read = AsyncMock(return_value={
        5: ReviewState(decision="APPROVED", closes=())})
    records = await sync._build_pr_records(make_repo(repo_id=10), [_pr(number=5), _pr(number=6)])
    sync.review_state.read.assert_awaited_once()
    assert sync.review_state.read.await_args.args[1] == [5, 6]
    by_number = {r.record.external_record_id: r.record for r in records}
    assert by_number["10/pull/5"].review_decision == "APPROVED"
    assert by_number["10/pull/6"].review_read_at is None


async def _closing(c: object) -> tuple:
    c.runtime.ds_call = AsyncMock(return_value=_answer({"pr5": {"number": 5, "reviewDecision": "CHANGES_REQUESTED",
                                                                "closingIssuesReferences": {"nodes": [
                                                                    _issue(7, 10, "acme/widgets")]}}}))
    return (await ReviewStateReader(c).read(make_repo(repo_id=10), [5]))[5].closes
