"""The Created by picker reads the directory from Graph now, never the synced users: who is offered, how pages
follow, and how saved values are labelled."""

from __future__ import annotations

from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest

from app.connectors.core.registry.filters import SyncFilterKey
from app.connectors.sources.microsoft.sharepoint_online.connector import (
    SharePointConnector,
)
from tests.unit.connectors.sources.microsoft.test_graph_sdk_retry import (
    _graph,
    onedrive_graph_client,
)

USERS = "https://graph.microsoft.com/v1.0/users"


def _query(request: object) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(urlparse(str(request.url)).query).items()}  # type: ignore[attr-defined]


async def test_a_search_asks_graph_for_names_mails_and_sign_in_names_that_start_with_the_words(monkeypatch) -> None:
    graph, seen = onedrive_graph_client(monkeypatch, [_graph(200, {
        "value": [
            {"id": "u-1", "displayName": "Ann Lee", "mail": "ann@acme.test", "userPrincipalName": "ann@acme.test"},
            {"id": "u-2", "displayName": "Ann Bo", "mail": None, "userPrincipalName": "annbo@acme.test"},
        ],
        "@odata.nextLink": f"{USERS}?$top=2&$skiptoken=NEXT-1",
    })])

    users, token = await graph.search_users(' ann "x ', 2)

    assert users == [
        {"id": "u-1", "name": "Ann Lee", "login": "ann@acme.test"},
        {"id": "u-2", "name": "Ann Bo", "login": "annbo@acme.test"},
    ]
    assert token == "NEXT-1"
    request = seen[0]
    assert (request.url.host, request.url.path) == ("graph.microsoft.com", "/v1.0/users")
    assert request.headers["ConsistencyLevel"] == "eventual"
    query = _query(request)
    assert query["$search"] == '"displayName:ann  x" OR "mail:ann  x" OR "userPrincipalName:ann  x"'
    assert query["$top"] == "2" and "$skiptoken" not in query


async def test_nothing_typed_lists_everyone_by_name_and_the_last_page_has_no_token(monkeypatch) -> None:
    graph, seen = onedrive_graph_client(monkeypatch, [_graph(200, {"value": []})])

    users, token = await graph.search_users("", 20, "NEXT-1")

    assert (users, token) == ([], None)
    query = _query(seen[0])
    assert "$search" not in query and query["$orderby"] == "displayName"
    # Only the token comes back from the browser: the page is still asked of Graph itself.
    assert seen[0].url.host == "graph.microsoft.com" and query["$skiptoken"] == "NEXT-1"


async def test_a_user_is_read_by_object_id_or_sign_in_name_and_none_when_there_is_no_such_user(monkeypatch) -> None:
    graph, _ = onedrive_graph_client(monkeypatch, [
        _graph(200, {"id": "u-1", "displayName": "Ann Lee", "mail": None, "userPrincipalName": "ann@acme.test"}),
        _graph(404, {"error": {"code": "Request_ResourceNotFound", "message": "no such user"}}),
    ])

    assert await graph.read_user("ann@acme.test") == {"id": "u-1", "name": "Ann Lee", "login": "ann@acme.test"}
    assert await graph.read_user("gone@acme.test") is None


async def test_a_directory_read_that_fails_raises(monkeypatch) -> None:
    graph, _ = onedrive_graph_client(monkeypatch, [
        _graph(403, {"error": {"code": "Authorization_RequestDenied", "message": "denied"}}),
    ])

    with pytest.raises(Exception):  # noqa: B017 - an outage is not "nobody"
        await graph.read_user("u-1")


class _Directory:
    def __init__(self) -> None:
        self.searched: list[tuple[str, int, str | None]] = []
        self.users = {"u-1": {"id": "u-1", "name": "Ann Lee", "login": "ann@acme.test"},
                      "bo@acme.test": {"id": "u-2", "name": "", "login": "bo@acme.test"}}

    async def search_users(
        self, search: str, top: int, skip_token: str | None = None,
    ) -> tuple[list[dict[str, str]], str | None]:
        self.searched.append((search, top, skip_token))
        return [self.users["u-1"]], "NEXT-1"

    async def read_user(self, key: str) -> dict[str, str] | None:
        return self.users.get(key)


async def test_created_by_options_come_from_the_directory_with_graphs_token_as_the_cursor() -> None:
    directory = _Directory()
    connector = SimpleNamespace(msgraph_client=directory)

    got = await SharePointConnector._get_people_options(connector, 1, 500, "ann", "NEXT-0")  # type: ignore[arg-type]

    assert [(o.id, o.label) for o in got.options] == [("u-1", "Ann Lee (ann@acme.test)")]
    assert got.has_more and got.cursor == "NEXT-1"
    assert directory.searched == [("ann", 100, "NEXT-0")]


async def test_saved_created_by_values_are_labelled_from_the_directory_and_unknown_ones_left_out() -> None:
    connector = SimpleNamespace(msgraph_client=_Directory())

    labels = await SharePointConnector.get_filter_option_labels(
        connector, SyncFilterKey.CREATED_BY, ["u-1", "bo@acme.test", "gone@acme.test", " "],  # type: ignore[arg-type]
    )

    assert [(o.id, o.label) for o in labels] == [("u-1", "Ann Lee (ann@acme.test)"), ("bo@acme.test", "bo@acme.test")]
