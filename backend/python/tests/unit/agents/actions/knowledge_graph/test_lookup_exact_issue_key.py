"""Identifier lookup returns the issue that was asked for, or nothing.

Before #3914 the Jira browse-URL pattern was ``.*/browse/PP-8.*``, so looking
up PP-8 through ``/api/v1/knowledge-graph/lookup`` (the MCP
``pipeshub_get_record_content`` lookup mode) returned PP-80 when that row came
first, and an agent then read the wrong ticket. The provider tests in
``tests/unit/services/graph_db/test_jira_issue_key_lookup.py`` pin the regex;
these drive the whole resolver over the real providers, with each database
client faked to apply the bound regex the way that database does (Neo4j ``=~``
matches the whole string, Arango ``REGEX_TEST`` searches) and the near
neighbours listed first.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agents.actions.knowledge_graph.catalog import ConnectorCatalog, ConnectorInfo
from app.agents.actions.knowledge_graph.resolver import RecordResolver
from app.agents.actions.knowledge_graph.views import render_lookup_result
from app.config.constants.arangodb import Connectors, OriginTypes
from app.models.entities import Record, RecordType, TicketRecord
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.common.utils import jira_issue_browse_url_regex
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from tests.support.log_capture import assert_not_logged

if TYPE_CHECKING:
    from collections.abc import Iterator

    from app.agents.actions.knowledge_graph.models import LookupResult

SITE = "https://acme.atlassian.net"
Provider = Neo4jProvider | ArangoHTTPProvider


def _ticket(key: str) -> dict[str, Any]:
    return {
        "_key": f"rec-{key}",
        "recordName": f"{key} summary",
        "recordType": "TICKET",
        "connectorName": "JIRA",
        "webUrl": f"{SITE}/browse/{key}",
    }


PP_8, PP_80, PP_81 = _ticket("PP-8"), _ticket("PP-80"), _ticket("PP-81")
NEIGHBOURS_FIRST = [PP_80, PP_81, PP_8]


def _stub_exact_weburls(provider: Provider, rows: list[dict[str, Any]]) -> None:
    """The URL fallback: the rows stored under exactly the URL asked for, never a near neighbour's."""
    async def lookup(urls: list[str], org_id: str, per_address: int = 2) -> list[dict[str, Any]]:
        return [{**r, "id": r["_key"]} for r in rows if r["webUrl"] in urls][:per_address]

    provider.get_records_by_weburls = AsyncMock(side_effect=lookup)  # type: ignore[method-assign]
    provider.get_record_by_id = AsyncMock(return_value=None)  # type: ignore[method-assign]
    provider.get_document = AsyncMock(return_value=None)  # type: ignore[method-assign]


def _grant_every_node(provider: Provider) -> None:
    async def access(node_id: str, **_: object) -> dict[str, Any]:
        return {"id": node_id, "nodeType": "record"}

    provider.get_knowledge_hub_node_access = AsyncMock(side_effect=access)


def _neo4j(rows: list[dict[str, Any]]) -> Neo4jProvider:
    provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())

    async def execute_query(query: str, parameters: dict[str, Any], txn_id: str | None = None) -> list[dict]:
        assert "record.webUrl =~ $browse_pattern_regex" in query
        pattern = parameters["browse_pattern_regex"]
        return [{"record": row} for row in rows if re.fullmatch(pattern, row["webUrl"])][:1]

    provider.client = MagicMock()
    provider.client.execute_query = AsyncMock(side_effect=execute_query)
    provider._neo4j_to_arango_node = MagicMock(side_effect=lambda node, _collection: node)  # type: ignore[method-assign]
    _stub_exact_weburls(provider, rows)
    _grant_every_node(provider)
    return provider


def _arango(rows: list[dict[str, Any]]) -> ArangoHTTPProvider:
    provider = ArangoHTTPProvider(MagicMock(), AsyncMock())

    async def execute_aql(query: str, bind_vars: dict[str, Any], txn_id: str | None = None) -> list[dict]:
        assert "REGEX_TEST(record.webUrl, @browse_pattern_regex)" in query
        pattern = bind_vars["browse_pattern_regex"]
        return [{"record": row, "ticket": None} for row in rows if re.search(pattern, row["webUrl"])][:1]

    provider.http_client = MagicMock()
    provider.http_client.execute_aql = AsyncMock(side_effect=execute_aql)
    provider._create_typed_record_from_arango = MagicMock(side_effect=lambda record, _ticket: record)  # type: ignore[method-assign]
    _stub_exact_weburls(provider, rows)
    _grant_every_node(provider)
    return provider


@pytest.fixture(autouse=True)
def record_passthrough() -> Iterator[None]:
    with patch(
        "app.services.graph_db.neo4j.neo4j_provider.Record.from_arango_base_record",
        side_effect=lambda data: data,
    ):
        yield


MakeProvider = Callable[[list[dict[str, Any]]], Provider]
PROVIDERS: list[MakeProvider] = [_neo4j, _arango]


def _resolver(provider: Provider) -> RecordResolver:
    return RecordResolver(
        graph_provider=provider,
        catalog=ConnectorCatalog([ConnectorInfo(id="conn-jira", name="Jira Cloud", type="JIRA")]),
        org_id="org-1",
        user_id="user-1",
        user_key="user-key-1",
        folder_mime_types=[],
    )


@pytest.mark.parametrize("make_provider", PROVIDERS, ids=["neo4j", "arango"])
@pytest.mark.parametrize(
    ("identifier", "expected"),
    [
        ("PP-8", PP_8),
        ("PP-80", PP_80),
        ("PP-81", PP_81),
        (f"{SITE}/browse/PP-8", PP_8),
        (f"{SITE}/browse/PP-8?focusedCommentId=1", PP_8),
    ],
)
async def test_each_key_resolves_to_exactly_its_own_issue(
    make_provider: MakeProvider, identifier: str, expected: dict[str, Any],
) -> None:
    result = await _resolver(make_provider(NEIGHBOURS_FIRST)).resolve_many([identifier])

    assert [m.id for m in result.matches] == [expected["_key"]]
    assert result.not_found_identifiers == []
    assert result.ambiguous is False


@pytest.mark.parametrize("make_provider", PROVIDERS, ids=["neo4j", "arango"])
async def test_missing_key_is_not_found_rather_than_a_near_neighbour(
    make_provider: MakeProvider,
) -> None:
    result = await _resolver(make_provider([PP_80, PP_81])).resolve_many(["PP-8"])

    assert result.matches == []
    assert result.not_found_identifiers == ["PP-8"]



LINEAR = "https://linear.app/acme/issue"


def _linear(key: str, connector: str = "conn-linear") -> dict[str, Any]:
    workspace = {"conn-linear": LINEAR, "conn-other": LINEAR.replace("/acme/", "/beta/")}[connector]
    return {"_key": f"{connector}-{key}", "recordName": f"[{key}] the button", "recordType": "TICKET", "connectorName": "LINEAR",
            "connectorId": connector, "webUrl": f"{workspace}/{key}/the-button"}


def _two_trackers(provider: Provider, rows: list[dict[str, Any]], *, refused: frozenset[str] = frozenset()) -> RecordResolver:
    """A resolver over a Jira and two Linear workspaces; the store finds a ticket within the connector it is asked for."""
    async def by_key(connector_id: str, issue_key: str, transaction: str | None = None) -> dict[str, Any] | None:
        pattern = jira_issue_browse_url_regex(issue_key)
        return next((r for r in rows if r.get("connectorId", "conn-jira") == connector_id and re.search(pattern, r["webUrl"])), None)

    async def access(node_id: str, **_: object) -> dict[str, Any] | None:
        return None if node_id in refused else {"id": node_id, "nodeType": "record"}

    provider.get_record_by_issue_key = AsyncMock(side_effect=by_key)  # type: ignore[method-assign]
    provider.get_record_by_external_id = AsyncMock(return_value=None)  # type: ignore[method-assign]
    provider.get_knowledge_hub_node_access = AsyncMock(side_effect=access)
    return RecordResolver(
        graph_provider=provider, org_id="org-1", user_id="user-1", user_key="user-key-1", folder_mime_types=[],
        catalog=ConnectorCatalog([ConnectorInfo(id="conn-jira", name="Jira Cloud", type="JIRA"),
                                  ConnectorInfo(id="conn-linear", name="Linear", type="LINEAR"),
                                  ConnectorInfo(id="conn-other", name="Linear, second workspace", type="LINEAR")]),
    )


@pytest.mark.parametrize("make_provider", PROVIDERS, ids=["neo4j", "arango"])
@pytest.mark.parametrize(("identifier", "found"), [
    ("ENG-1", "ENG-1"), (f"{LINEAR}/ENG-1/an-older-title", "ENG-1"), (f"{LINEAR}/ENG-1", "ENG-1"),
    ("H2O-1", "H2O-1"), (f"{LINEAR}/H2O-1", "H2O-1"),
])
async def test_a_linear_ticket_is_found_by_its_key_beside_a_jira(make_provider: MakeProvider, identifier: str, found: str) -> None:
    """Linear stores its own id as the record's external id, so the key was never found."""
    rows = [PP_8, _linear("ENG-12"), _linear("ENG-1"), _linear("H2O-1")]
    result = await _two_trackers(make_provider(rows), rows).resolve_many([identifier])
    assert [m.id for m in result.matches] == [f"conn-linear-{found}"]


@pytest.mark.parametrize("make_provider", PROVIDERS, ids=["neo4j", "arango"])
@pytest.mark.parametrize("opens_both", [False, True])
@pytest.mark.parametrize("address", [
    "https://linear.app/beta/issue/ENG-1/the-button", "https://linear.app/gamma/issue/ENG-1/x", f"{SITE}/browse/ENG-1",
])
async def test_an_address_never_answers_with_the_ticket_of_another_workspace(
    make_provider: MakeProvider, address: str, opens_both: bool,
) -> None:
    """The same key in the workspace of the address, or none at all there: never the namesake the person can open."""
    mine, theirs = _linear("ENG-1"), _linear("ENG-1", "conn-other")
    resolver = _two_trackers(make_provider([mine, theirs]), [mine, theirs],
                             refused=frozenset() if opens_both else frozenset({theirs["_key"]}))
    result = await resolver.resolve_many([address])
    assert [m.id for m in result.matches] == ([theirs["_key"]] if opens_both and "/beta/" in address else [])
    assert result.ambiguous is False


@pytest.mark.parametrize("make_provider", PROVIDERS, ids=["neo4j", "arango"])
async def test_a_linear_ticket_the_person_cannot_open_reads_as_a_key_that_does_not_exist(make_provider: MakeProvider) -> None:
    mine, theirs = _linear("ENG-1"), _linear("ENG-1", "conn-other")
    alone = await _two_trackers(make_provider([mine]), [mine]).resolve_many(["ENG-1", "ENG-2"])
    beside = await _two_trackers(
        make_provider([mine, theirs]), [theirs, mine, _linear("ENG-2", "conn-other")],
        refused=frozenset({theirs["_key"], "conn-other-ENG-2"}),
    ).resolve_many(["ENG-1", "ENG-2"])
    assert [m.id for m in alone.matches] == [mine["_key"]] and alone.not_found_identifiers == ["ENG-2"]
    assert beside == alone


def _jira(key: str) -> dict[str, Any]:
    return {**_ticket(key), "connectorId": "conn-jira"}


@pytest.mark.parametrize("make_provider", PROVIDERS, ids=["neo4j", "arango"])
@pytest.mark.parametrize("key", ["ENG-1", "H2O-1"])
async def test_a_linear_address_is_never_answered_with_the_jira_ticket_of_the_same_key(make_provider: MakeProvider, key: str) -> None:
    """Two trackers use one key for two tickets, and the address names its tracker: the namesake is not even asked for."""
    mine, namesake, address = _linear(key), _jira(key), f"{LINEAR}/{key}/the-button"

    async def ask(rows: list[dict[str, Any]], *refused: str) -> LookupResult:
        resolver = _two_trackers(make_provider(rows), rows, refused=frozenset(refused))
        return await resolver.resolve_many([address])

    alone, nothing = await ask([mine]), await ask([])
    assert [m.id for m in alone.matches] == [mine["_key"]] and nothing.not_found_identifiers == [address]
    assert await ask([namesake, mine]) == await ask([namesake, mine], namesake["_key"]) == alone
    # Without a ticket there that the person can open, the same words as for a key nobody has.
    assert await ask([namesake]) == await ask([namesake, mine], mine["_key"]) == nothing


@pytest.mark.parametrize("make_provider", PROVIDERS, ids=["neo4j", "arango"])
async def test_a_jira_address_and_a_bare_key_are_asked_of_jira_first_as_before(make_provider: MakeProvider) -> None:
    rows = [_linear("ENG-1"), _jira("ENG-1")]
    for identifier in ("ENG-1", f"{SITE}/browse/ENG-1"):
        resolver = _two_trackers(make_provider(rows), rows)
        assert [m.id for m in (await resolver.resolve_many([identifier])).matches] == ["rec-ENG-1"], identifier
    provider = make_provider(rows)
    missed = await _two_trackers(provider, []).resolve_many([f"{SITE}/browse/ENG-9"])
    assert missed.not_found_identifiers and [c.args for c in provider.get_record_by_issue_key.await_args_list] == [("conn-jira", "ENG-9")]


STORED = f"{LINEAR}/ENG-1/a-title-nobody-typed"


def _stored_ticket(**fields: Any) -> TicketRecord:  # noqa: ANN401
    return TicketRecord(id="rec-1", org_id="org-1", record_name="[ENG-1] the button", record_type=RecordType.TICKET, external_record_id="ext-1", version=1,
                        origin=OriginTypes.CONNECTOR, connector_name=Connectors.LINEAR, connector_id="conn-linear", weburl=STORED,
                        status="IN_PROGRESS", priority="HIGH", assignee="Ann Lee", assignee_email="ann@acme.example", **fields)


def _over_records(ticket: TicketRecord | None, *, by_key: bool = True, loads: bool = True, hides: bool = False) -> RecordResolver:
    """A resolver over a store that gives the base record for a key, as Neo4j and PostgreSQL do. ``by_key`` False: the key step
    finds nothing, so an exact address is found the way it was before there was one."""
    provider = MagicMock()
    base = Record(**{name: getattr(ticket, name) for name in Record.model_fields}) if ticket else None

    async def by_address(urls: list[str], org_id: str, per_address: int = 2) -> list[dict[str, Any]]:
        return [{"id": ticket.id, "webUrl": STORED}] if ticket and STORED in urls else []

    provider.get_record_by_issue_key = AsyncMock(return_value=base if by_key else None)
    provider.get_record_by_id = AsyncMock(return_value=ticket) if loads else AsyncMock(side_effect=RuntimeError("the store is gone"))
    provider.get_records_by_weburls = AsyncMock(side_effect=by_address)
    provider.get_document = AsyncMock(return_value=None)
    provider.get_knowledge_hub_node_access = AsyncMock(return_value={"id": "rec-1", "nodeType": "record", "recordType": "TICKET", "connector": "LINEAR",
                                                                     "connectorId": "conn-linear", "hideWeburl": hides})
    return RecordResolver(
        graph_provider=provider, org_id="org-1", user_id="user-1", user_key="user-key-1", folder_mime_types=[],
        catalog=ConnectorCatalog([ConnectorInfo(id="conn-linear", name="Linear", type="LINEAR")]),
    )


async def test_an_exact_address_says_as_much_as_it_did_before_it_was_looked_up_by_its_key() -> None:
    before, now = [await _over_records(_stored_ticket(), by_key=by_key).resolve_many([STORED]) for by_key in (False, True)]
    assert now.matches == before.matches
    assert all(word in now.matches[0].context_block for word in ("IN_PROGRESS", "HIGH", "Ann Lee"))


async def test_a_ticket_whose_fields_cannot_be_read_is_still_found_by_its_key() -> None:
    result = await _over_records(_stored_ticket(), loads=False).resolve_many(["ENG-1"])
    assert [(m.id, m.name) for m in result.matches] == [("rec-1", "[ENG-1] the button")]


async def test_a_stored_address_is_compared_and_never_told(caplog: pytest.LogCaptureFixture) -> None:
    """A record may hide its link. In the wrong workspace it reads as a key nobody has; found, its link stays unsaid."""
    caplog.set_level("DEBUG")
    ticket, elsewhere = _stored_ticket(hide_weburl=True), "https://linear.app/beta/issue/ENG-1"

    async def like_a_key_nobody_has(address: str) -> bool:
        return await _over_records(ticket, hides=True).resolve_many([address]) == await _over_records(None).resolve_many([address])

    assert await like_a_key_nobody_has(elsewhere)
    for loads in (True, False):
        found = await _over_records(ticket, hides=True, loads=loads).resolve_many([f"{LINEAR}/ENG-1"])
        assert [m.web_url for m in found.matches] == [None] and "a-title-nobody-typed" not in render_lookup_result(found)
    assert_not_logged(caplog.records, "a-title-nobody-typed")
    # The title typed by the asker is in the log as their own words, so this comes after the look at the log.
    assert await like_a_key_nobody_has(f"{elsewhere}/a-title-nobody-typed")
