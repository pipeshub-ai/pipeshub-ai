"""A pull request's review decision and the issues it may close, read for a page of pull requests in one GraphQL call.

Neither is on the REST pull request listing. GitHub's GraphQL schema (docs.github.com/public/fpt/schema.docs.graphql,
read 2027-01-02): ``PullRequest.reviewDecision: PullRequestReviewDecision`` (nullable) and
``PullRequest.closingIssuesReferences: IssueConnection`` (nullable; ``first`` must be 1-100). One call for a page of
``PR_PAGE_SIZE`` pull requests asks for at most ``PR_PAGE_SIZE * (1 + CLOSING_ISSUES_PER_PULL_REQUEST)`` nodes, far under
the 500,000 a call may ask for (docs.github.com/en/graphql/overview/rate-limits-and-query-limits-for-the-graphql-api).

The call is charged to the token's GraphQL points, which the sync's other GraphQL reads share: its own ``rateLimit``
answer stops the reads for the rest of the run once fewer than ``REVIEW_READ_POINTS_FLOOR`` points are left, and a rate
limit (primary or secondary) stops them at once. A page not read is left out of the answer: its pull requests keep their
decision not known and their stored links as they are.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import RecordRelations
from app.connectors.core.sync.run_context import get_run_sync_id
from app.models.entities import (
    PULL_REQUEST_REVIEW_DECISIONS,
    RecordType,
    RelatedExternalRecord,
)
from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from app.connectors.sources.github_teams.connector import GitHubTeamsConnector
    from app.sources.external.github.github_async import GhObject

# Closing references read per pull request; a pull request names few, and more than this are left unlinked.
CLOSING_ISSUES_PER_PULL_REQUEST = 25
# GraphQL points left below which no more pages are read this run, so the sync's other GraphQL reads keep their share.
REVIEW_READ_POINTS_FLOOR = 500


@dataclass(frozen=True)
class ReviewState:
    """What GitHub gave for one pull request: its decision (None: it gave none) and the issues it may close."""

    decision: str | None
    closes: tuple[RelatedExternalRecord, ...]


def review_query(numbers: list[int]) -> str:
    pulls = " ".join(
        f"pr{n}: pullRequest(number: {int(n)}) {{ number reviewDecision "
        f"closingIssuesReferences(first: {CLOSING_ISSUES_PER_PULL_REQUEST}) "
        "{ nodes { number url repository { databaseId } } } }"
        for n in numbers
    )
    return ("query($owner: String!, $name: String!) { rateLimit { cost remaining resetAt } "
            f"repository(owner: $owner, name: $name) {{ {pulls} }} }}")


def _closes(connection: Any) -> tuple[RelatedExternalRecord, ...] | None:  # noqa: ANN401 - GitHub's answer
    nodes = connection.get("nodes") if isinstance(connection, dict) else None
    if not isinstance(nodes, list):
        return None
    out: list[RelatedExternalRecord] = []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        number, url = node.get("number"), node.get("url")
        repo_id = (node.get("repository") or {}).get("databaseId")
        if not isinstance(number, int) or not isinstance(url, str) or not url or not isinstance(repo_id, int):
            continue
        # By address: an issue is linked only where a connector stores it, and no placeholder is made for one that
        # is not synced (another repository, or outside the sync scope).
        out.append(RelatedExternalRecord(external_record_id=f"{repo_id}/issues/{number}", record_type=RecordType.TICKET,
                                         weburl=url, relation_type=RecordRelations.CLOSES))
    return tuple(out)


def _rate_limited(res: Any) -> bool:  # noqa: ANN401 - a GitHubResponse
    # A secondary limit can answer 200 with an error naming it, as a spent primary budget does (RATE_LIMITED).
    return res.is_rate_limited is True or "rate limit" in str(res.error or "").lower() \
        or "rate_limited" in str(res.error or "").lower()


_NOT_STOPPED = object()


class ReviewStateReader:
    def __init__(self, connector: GitHubTeamsConnector) -> None:
        self.c = connector
        self.logger = connector.logger
        # The sync run the reads were stopped in (a rate limit, a low budget); a later run reads again.
        self._stopped_run: object = _NOT_STOPPED

    async def read(self, repo: GhObject, numbers: list[int]) -> dict[int, ReviewState]:
        """Each pull request of ``numbers`` GitHub answered for; one not answered is left out."""
        if not numbers or self._stopped_run == get_run_sync_id():
            return {}
        c = self.c
        res = await c.runtime.ds_call(c.data_source.graphql_query, review_query(numbers),
                                      {"owner": repo.owner.login, "name": repo.name})
        if not res.success:
            limited = _rate_limited(res)
            if limited:
                self._stopped_run = get_run_sync_id()
            log_event(self.logger, "github_teams.review_state.read_failed", level=logging.WARNING, repo_id=repo.id,
                      pull_requests=len(numbers), status_code=res.status_code, rate_limited=limited)
            return {}
        data = res.data if isinstance(res.data, dict) else {}
        remaining = (data.get("rateLimit") or {}).get("remaining")
        if isinstance(remaining, int) and remaining < REVIEW_READ_POINTS_FLOOR:
            self._stopped_run = get_run_sync_id()
            log_event(self.logger, "github_teams.review_state.budget_low", level=logging.INFO, repo_id=repo.id,
                      points_left=remaining)
        pulls = data.get("repository") if isinstance(data.get("repository"), dict) else {}
        out: dict[int, ReviewState] = {}
        for number in numbers:
            node = pulls.get(f"pr{number}")
            if not isinstance(node, dict):
                continue
            decision = node.get("reviewDecision")
            closes = _closes(node.get("closingIssuesReferences"))
            if (decision is not None and decision not in PULL_REQUEST_REVIEW_DECISIONS) or closes is None:
                continue
            out[number] = ReviewState(decision=decision, closes=closes)
        return out
