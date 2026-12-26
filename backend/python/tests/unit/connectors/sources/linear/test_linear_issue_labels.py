"""Every label of an issue reaches its record. The queries carry the first labels of an issue and the ids of all of
them; an issue with more is read again for the whole list, and a list that cannot be read never replaces a stored one
nor holds up the rest of its issue.

``_Linear`` answers from the connector's own GraphQL text: it cuts an issue's labels where the query's ``first`` does
and leaves out ``labelIds`` when the query does not ask for it.
"""

from __future__ import annotations

import asyncio
import re
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.sources.linear.api_gateway import LinearApiError
from app.connectors.sources.linear.connector import IssueRefreshIncompleteError
from app.models.entities import ItemType, TicketRecord
from app.sources.client.graphql.response import GraphQLResponse
from app.sources.client.linear.graphql_op import LinearGraphQLOperations
from tests.unit.connectors.sources.linear.test_linear_connector_behaviour import (
    NOW,
    _issue,
    _make_connector,
    _ok,
    _page,
    _team_rg,
    _ticket,
    _use_datasource,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

_UPDATED_MS = 1_717_236_000_000  # _issue's updatedAt


def _labels(count: int) -> list[dict[str, str]]:
    return [{"id": f"l{n}", "name": f"label-{n:03d}"} for n in range(count)]


def _names(count: int) -> list[str]:
    return [label["name"] for label in _labels(count)]


class _Linear:
    """Issues with their labels, as the data source answers for them."""

    def __init__(self, **labels: list[dict[str, str]]) -> None:
        self.labels = labels
        self.label_requests: list[dict[str, Any]] = []
        self.label_answer: Any = None  # replaces the answer to a read of one issue's labels
        self.archived: dict[str, set[str]] = {}

    def _node(self, issue_id: str, fragment: str) -> dict[str, Any]:
        text = LinearGraphQLOperations.FRAGMENTS[fragment]
        first = int(re.search(r"labels\(first: (\d+)\)", text).group(1))
        shown = [x for x in self.labels[issue_id] if x["id"] not in self.archived.get(issue_id, set())]
        node = _issue(issue_id, issue_id.upper(), labels={"nodes": shown[:first]})
        if re.search(r"\blabelIds\b", text):
            node["labelIds"] = [x["id"] for x in self.labels[issue_id]]
        return node

    async def issues(self, first: int = 50, after: str | None = None, filter: dict[str, Any] | None = None,  # noqa: A002
                     **_: object) -> GraphQLResponse:
        wanted = ((filter or {}).get("id") or {}).get("in") or list(self.labels)
        return _ok({"issues": _page([self._node(i, "IssueListFields") for i in wanted])})

    async def issue(self, id: str) -> GraphQLResponse:  # noqa: A002
        return _ok({"issue": self._node(id, "IssueFields")})

    async def execute_operation(self, name: str, variables: dict[str, Any]) -> GraphQLResponse:
        assert name in LinearGraphQLOperations.QUERIES, f"{name} is not registered"
        if name == "issueChildren":  # attachments and documents of an issue new to the store
            return _ok({"issues": _page([])})
        if name in ("issueAttachments", "issueDocuments"):  # of an issue that changed team
            return _ok({"issue": {"id": variables["id"], "attachments": _page([]), "documents": _page([])}})
        assert name == "labelsOfIssue"
        self.label_requests.append(variables)
        if self.label_answer is not None:
            return self.label_answer
        shown = [x for x in self.labels[variables["id"]] if x["id"] not in self.archived.get(variables["id"], set())]
        start = int(variables.get("after") or 0)
        end = start + variables["first"]
        return _ok({"issue": {"id": variables["id"], "labels": _page(shown[start:end], end < len(shown), str(end))}})


def _connected(linear: _Linear) -> Any:  # noqa: ANN401
    connector = _make_connector()
    _use_datasource(connector, linear)
    return connector


def _stored(connector: Any) -> dict[str, TicketRecord]:  # noqa: ANN401
    calls = connector.data_entities_processor.on_new_records.await_args_list
    return {r.external_record_id: r for call in calls for r, _ in call.args[0]}


FAILED = GraphQLResponse(success=False, message="Forbidden", status_code=403)
UNREADABLE = [
    pytest.param(FAILED, id="refused"),
    pytest.param(_ok({"issue": None}), id="no-issue"),
    pytest.param(_ok({"issue": {"id": "many", "labels": {}}}), id="empty-connection"),
    pytest.param(_ok({"issue": {"id": "many", "labels": {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": None}}}}),
                 id="no-cursor"),
]


@pytest.mark.parametrize("count", [21, 60, 250])
async def test_a_sync_stores_every_label_of_an_issue(count: int) -> None:
    connector = _connected(_Linear(many=_labels(count)))

    await connector._sync_issues_for_teams([(_team_rg(), [])])

    assert _stored(connector)["many"].labels == _names(count)


async def test_an_issue_whose_labels_fit_the_listing_costs_no_request() -> None:
    linear = _Linear(none=[], few=_labels(3), full=_labels(20), many=_labels(21))
    connector = _connected(linear)

    await connector._sync_issues_for_teams([(_team_rg(), [])])

    assert {k: len(r.labels) for k, r in _stored(connector).items()} == {"none": 0, "few": 3, "full": 20, "many": 21}
    assert [r["id"] for r in linear.label_requests] == ["many"]


async def test_a_label_id_the_listing_leaves_out_costs_no_request_while_the_list_is_not_full() -> None:
    """``labelIds`` may name a label the ``labels`` list hides; asking again on every sync would change nothing."""
    linear = _Linear(few=_labels(3))
    linear.archived["few"] = {"l1"}
    connector = _connected(linear)

    await connector._sync_issues_for_teams([(_team_rg(), [])])

    assert _stored(connector)["few"].labels == ["label-000", "label-002"]
    assert linear.label_requests == []


async def test_the_type_is_read_from_a_label_past_the_first_ones() -> None:
    connector = _connected(_Linear(many=[*_labels(30), {"id": "bug", "name": "Bug"}]))

    await connector._sync_issues_for_teams([(_team_rg(), [])])

    assert _stored(connector)["many"].type == ItemType.BUG


async def test_a_refresh_after_a_comment_stores_every_label() -> None:
    connector = _connected(_Linear(many=_labels(60)))

    await connector._refresh_issues(["many"], {"team-1"})

    assert _stored(connector)["many"].labels == _names(60)


async def test_a_reindex_stores_every_label() -> None:
    """The single-issue query carries more labels than the listing, and is cut all the same."""
    connector = _connected(_Linear(many=_labels(120)))
    connector._team_in_filter = MagicMock(return_value=True)

    record, _ = await connector._check_and_fetch_updated_issue(_ticket("many", source_updated_at=1))

    assert record.labels == _names(120)


async def test_a_reindex_of_labels_that_fit_costs_no_request() -> None:
    linear = _Linear(some=_labels(45))
    connector = _connected(linear)
    connector._team_in_filter = MagicMock(return_value=True)

    record, _ = await connector._check_and_fetch_updated_issue(_ticket("some", source_updated_at=1))

    assert record.labels == _names(45)
    assert linear.label_requests == []


@pytest.mark.parametrize("answer", UNREADABLE)
async def test_a_new_issue_whose_labels_cannot_be_read_is_stored_with_the_first_ones_and_read_again(answer: GraphQLResponse) -> None:
    linear = _Linear(few=_labels(2), many=_labels(60))
    linear.label_answer = answer
    connector = _connected(linear)
    checkpoint = connector._team_issue_checkpoint("team-1")
    await connector.issues_sync_point.update_sync_point(checkpoint._key, {"last_sync_time": NOW - 1_000_000})
    connector._team_has_changes = AsyncMock(return_value=True)

    _, failed = await connector._sync_issues_for_teams([(_team_rg(), [])])

    assert {k: r.labels for k, r in _stored(connector).items()} == {"few": _names(2), "many": _names(20)}
    assert failed == ["Engineering"]
    assert await checkpoint.last_completed() == NOW - 1_000_000
    assert connector._read_everything is False

    linear.label_answer = None
    await connector._sync_issues_for_teams([(_team_rg(), [])])

    assert _stored(connector)["many"].labels == _names(60)
    assert await checkpoint.last_completed() == NOW


async def test_an_issue_that_changed_team_moves_and_keeps_its_labels_when_they_cannot_be_read() -> None:
    """The team decides who may read the issue: the move never waits for the labels."""
    linear = _Linear(many=_labels(60))
    linear.label_answer = FAILED
    connector = _connected(linear)
    stored = _ticket("many", labels=["Kept", *_names(40)], external_record_group_id="team-old")
    connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=stored)
    connector.data_entities_processor.get_typed_record_by_external_id = AsyncMock(return_value=stored)

    _, failed = await connector._sync_issues_for_teams([(_team_rg(), [])])

    record = _stored(connector)["many"]
    assert record.external_record_group_id == "team-1"
    assert record.labels == ["Kept", *_names(40)]
    assert failed == ["Engineering"]


async def test_a_run_cut_short_after_a_failed_issue_resumes_before_its_page() -> None:
    linear = _Linear(many=_labels(60), few=_labels(2), last=_labels(1))
    linear.label_answer = FAILED
    connector = _connected(linear)
    checkpoint = connector._team_issue_checkpoint("team-1")

    async def one_a_page(first: int = 50, after: str | None = None, **_: object) -> GraphQLResponse:  # noqa: ARG001
        start = int(after or 0)
        if start == 2:
            raise asyncio.CancelledError
        name = list(linear.labels)[start]
        return _ok({"issues": _page([linear._node(name, "IssueListFields")], True, str(start + 1))})

    linear.issues = one_a_page
    with pytest.raises(asyncio.CancelledError):
        await connector._sync_issues_for_teams([(_team_rg(), [])])
    assert set(_stored(connector)) == {"many", "few"}
    assert (await checkpoint.begin()).cursor is None


@pytest.mark.parametrize("broken", ["labels", "comments"])
async def test_an_issue_that_cannot_be_refreshed_holds_up_no_other_issue_or_project(broken: str) -> None:
    linear = _Linear(first=_labels(60), second=_labels(2))
    connector = _connected(linear)
    if broken == "labels":
        linear.label_answer = FAILED
    else:
        complete = connector._api.complete

        async def refused(issue: dict[str, Any], *args: object, **kwargs: object) -> list[dict[str, Any]]:
            if issue["id"] == "first":
                raise LinearApiError("Forbidden")
            return await complete(issue, *args, **kwargs)

        connector._api.complete = refused
    activity = {"commentActivity": [{"issue": {"id": "first"}}, {"issue": {"id": "second"}}], "projectUpdateActivity": [{"project": {"id": "p"}}]}

    listed = connector._api.pages

    async def pages(operation: str, *args: object, **kwargs: object) -> AsyncIterator[tuple[list, Any, Any]]:
        if operation in activity:
            yield activity[operation], None, None
            return
        async for page in listed(operation, *args, **kwargs):
            yield page

    connector._api.pages = pages
    connector._refresh_projects = AsyncMock()
    checkpoint = connector._checkpoint(connector.issues_sync_point, "comment_activity")
    await connector.issues_sync_point.update_sync_point(checkpoint._key, {"last_sync_time": NOW - 1_000_000})

    if broken == "labels":  # stored with the labels at hand; the team listing reads the rest
        await connector._sync_comment_activity({"team-1"})
    else:
        with pytest.raises(IssueRefreshIncompleteError, match="FIRST"):
            await connector._sync_comment_activity({"team-1"})

    assert set(_stored(connector)) == ({"first", "second"} if broken == "labels" else {"second"})
    connector._refresh_projects.assert_awaited_once_with(["p"], {"team-1"})
    assert await checkpoint.last_completed() == (NOW if broken == "labels" else NOW - 1_000_000)


@pytest.mark.parametrize("answer", UNREADABLE)
async def test_a_reindex_whose_labels_cannot_be_read_still_updates_the_issue_and_keeps_its_labels(answer: GraphQLResponse) -> None:
    linear = _Linear(many=_labels(120))
    linear.label_answer = answer
    connector = _connected(linear)
    connector._team_in_filter = MagicMock(return_value=True)
    stored = _ticket("many", labels=_names(120), source_updated_at=1)
    connector.data_entities_processor.get_typed_record_by_external_id = AsyncMock(return_value=stored)

    record, _ = await connector._check_and_fetch_updated_issue(stored)

    assert record.source_updated_at == _UPDATED_MS and record.labels == _names(120)


async def test_a_full_sync_restores_cut_labels_of_an_unchanged_issue() -> None:
    """A stored issue that has not changed is listed only by a full sync, which writes its labels whole."""
    connector = _connected(_Linear(many=_labels(60)))
    stored = _ticket("many", labels=_names(20), source_updated_at=_UPDATED_MS, external_revision_id=str(_UPDATED_MS))
    connector.data_entities_processor.get_record_by_external_id = AsyncMock(return_value=stored)

    full, _ = await connector._sync_issues_for_teams([(_team_rg(), [])])

    assert full == {"team-1"}
    assert _stored(connector)["many"].labels == _names(60)


async def test_a_reindex_of_an_unchanged_issue_does_not_read_it_again() -> None:
    connector = _connected(_Linear(many=_labels(60)))
    connector._parse_linear_datetime = MagicMock(return_value=_UPDATED_MS)

    assert await connector._check_and_fetch_updated_issue(_ticket("many", source_updated_at=_UPDATED_MS)) is None
