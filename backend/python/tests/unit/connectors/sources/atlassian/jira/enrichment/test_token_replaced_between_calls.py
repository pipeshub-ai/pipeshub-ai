"""A new OAuth token can arrive between two calls that together decide one thing. Jira Cloud answers an expired token with
200 as an anonymous visitor, so an answer to one token is never judged by an account confirmed with another.

The real token sync, client and data source over a Jira that answers by the token it was sent."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.config.constants.arangodb import Connectors
from app.connectors.sources.atlassian.jira.enrichment import (
    field_discovery,
    field_lists,
    service,
    site_fields,
)
from app.connectors.sources.atlassian.jira.enrichment.site_fields import (
    NOT_READ_LINE,
    NOT_RETURNED_LINE,
    UNCONFIRMED_LINE,
)
from app.models.entities import OriginTypes, RecordType, TicketRecord
from app.sources.client.jira.jira import JiraClient, JiraRESTClientViaToken
from tests.support.settle import settle

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

BASE = "Record: PROJ-1"
CONNECTORS = pytest.mark.parametrize("connector", [Connectors.JIRA, Connectors.JIRA_DATA_CENTER])


def _field(number: int, name: str) -> dict[str, Any]:
    return {"id": f"customfield_{number}", "name": name, "custom": True,
            "schema": {"custom": "com.atlassian.jira.plugin.system.customfieldtypes:select"}}


PUBLIC, PRIVATE = _field(1, "Public field"), _field(2, "Private field")


class Jira:
    """Knows the token ``live``; every other token is an anonymous visitor's, or signs in ``others``."""

    def __init__(self, connector: Connectors = Connectors.JIRA) -> None:
        self.connector, self.stored = connector, "expired"
        self.has_issue = True
        self.public = False  # whether an anonymous visitor finds the issue, without its private field
        self.others: dict[str, list[dict[str, Any]]] = {}  # token -> the fields its account sees
        self.names_account = False
        self.calls: list[tuple[str, str]] = []
        self.after: dict[str, Callable[[], Awaitable[None]]] = {}  # what happens once, as this call's answer is on its way
        self.config = AsyncMock()
        self.config.get_config = AsyncMock(side_effect=self._read_config)

    async def _read_config(self, *_a: object, **_k: object) -> dict[str, Any]:
        return {"auth": {"authType": "OAUTH"}, "credentials": {"access_token": self.stored}}

    def client(self, token: str) -> JiraClient:
        rest = JiraRESTClientViaToken("https://jira.example/ex", token)
        rest.client = httpx.AsyncClient(transport=httpx.MockTransport(self._answer), headers=rest.headers)
        return JiraClient(rest)

    async def _answer(self, request: httpx.Request) -> httpx.Response:
        token = request.headers["authorization"].removeprefix("Bearer ")
        call = request.url.path.rsplit("/", 1)[-1]
        call = call if call in ("field", "myself") else "search"
        self.calls.append((call, token))
        known = token == "live" or token in self.others
        if call == "field":
            body: Any = self.others.get(token) or ([PUBLIC, PRIVATE] if known else [PUBLIC])
        elif call == "myself":
            body = {"accountId": token, "name": token}
        else:
            values = {"customfield_1": {"value": "p"}, **({"customfield_2": {"value": "x"}} if known else {})}
            body = {"issues": [{"id": "1", "fields": values}] if self.has_issue and (known or self.public) else []}
        then = self.after.pop(call, None)
        if then is not None:
            await then()
        if call == "myself" and not known:
            return httpx.Response(401, json={"message": "Unauthorized"})
        return httpx.Response(200, json=body, headers={"X-AAccountId": token} if known and self.names_account else {})

    async def connect(self) -> None:
        with patch.object(service.JiraClient, "build_from_services", new=AsyncMock(return_value=self.client(self.stored))):
            await service._get_data_source(self.config, "c1", self.connector)
        service._is_cloud["c1"] = self.connector == Connectors.JIRA

    async def refresh(self) -> None:
        """The token is renewed, and another open of the connector picks it up."""
        self.stored = "live"
        await service._get_data_source(self.config, "c1", self.connector)

    async def open(self) -> str:
        ticket = TicketRecord(
            record_name="PROJ-1", record_type=RecordType.TICKET, external_record_id="1", version=1,
            origin=OriginTypes.CONNECTOR, connector_name=self.connector, connector_id="c1",
        )
        text = await service.enrich_ticket_llm_context(BASE, ticket, self.config, AsyncMock(return_value=set()))
        await asyncio.gather(*field_lists._reads.values())
        return text


def _names() -> list[str]:
    return sorted(f.label for f in site_fields.site_fields("c1") or ())


@CONNECTORS
@pytest.mark.asyncio
async def test_a_list_read_with_the_old_token_is_not_kept_for_the_new_ones_account(connector: Connectors) -> None:
    jira = Jira(connector)
    await jira.connect()
    jira.after["field"] = jira.refresh
    first = await jira.open()
    assert [t for c, t in jira.calls if c == "field"] == ["expired"]
    assert not field_discovery.list_is_fresh("c1") and "Private field" not in first
    assert NOT_READ_LINE in first
    # Nothing delays the next read, and it is the new token's.
    second = await jira.open()
    third = await jira.open()
    assert _names() == ["Private field", "Public field"] and field_discovery.list_is_fresh("c1")
    assert "* Private field: x" in third, (second, third)


@CONNECTORS
@pytest.mark.parametrize("slow_check", [False, True])
@pytest.mark.asyncio
async def test_an_issue_the_old_token_could_not_see_is_not_called_gone(
    connector: Connectors, slow_check: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    jira = Jira(connector)
    await jira.connect()
    field_discovery._discovery_cache["c1"] = (field_discovery.time.monotonic(), {})
    if slow_check:
        monkeypatch.setattr(field_lists, "ACCOUNT_WAIT_S", 0.0)

    async def renewed_and_confirmed() -> None:
        await jira.refresh()
        field_discovery._confirmed_at["c1"] = field_discovery.time.monotonic()

    jira.after["search"] = renewed_and_confirmed
    text = await jira.open()
    assert NOT_RETURNED_LINE not in text and NOT_READ_LINE in text
    # With one token throughout, a missing issue is still said to be gone.
    jira.has_issue = False
    monkeypatch.setattr(field_lists, "ACCOUNT_WAIT_S", 0.5)
    assert NOT_RETURNED_LINE in await jira.open()


@pytest.mark.parametrize("names_account", [False, True])
@pytest.mark.asyncio
async def test_a_read_that_ends_after_the_new_tokens_list_does_not_replace_it(names_account: bool) -> None:
    """Whether the late list is an anonymous visitor's or that of the account signed in before."""
    jira = Jira()
    jira.names_account = names_account
    if names_account:
        jira.others["expired"] = [PUBLIC]
    await jira.connect()
    held, on_its_way = asyncio.Event(), asyncio.Event()

    async def hold() -> None:
        on_its_way.set()
        await held.wait()

    jira.after["field"] = hold
    first = asyncio.create_task(jira.open())
    await settle(on_its_way.wait())
    late = field_lists._reads["field-list", "c1"]
    await jira.refresh()
    await jira.open()
    assert _names() == ["Private field", "Public field"]
    kept = field_discovery._discovery_cache["c1"]
    held.set()
    await asyncio.gather(first, late, return_exceptions=True)
    assert _names() == ["Private field", "Public field"] and field_discovery._discovery_cache["c1"] is kept


@pytest.mark.parametrize("known", ["expired", "live"])
@pytest.mark.asyncio
async def test_an_account_check_with_the_old_token_says_nothing_about_the_new_one(known: str) -> None:
    jira = Jira()
    if known == "expired":  # the old token was good, so a late answer would confirm the new one unasked
        jira.others["expired"] = [PUBLIC]
    await jira.connect()

    async def renewed() -> None:
        await jira.refresh()
        if known == "live":  # confirmed already, which a late refusal of the old token must not undo
            field_discovery._confirmed_at["c1"] = field_discovery.time.monotonic()

    jira.after["myself"] = renewed
    account = await field_discovery.check_account(service._data_sources["c1"], is_cloud=True, connector_id="c1")
    assert account is field_discovery.Account.UNKNOWN
    assert field_discovery.account_confirmed_lately("c1") is (known == "live")


@pytest.mark.asyncio
async def test_a_confirmation_from_before_the_new_token_does_not_answer_for_it() -> None:
    jira = Jira()
    await jira.connect()
    field_discovery._confirmed_at["c1"] = field_discovery.time.monotonic()
    await jira.refresh()
    assert not field_discovery.account_confirmed_lately("c1")


@pytest.mark.asyncio
async def test_opens_that_build_the_first_client_together_use_one() -> None:
    """Each could hold a token of its own, and a check made with one would answer for a search made with the other."""
    jira = Jira()
    built = []

    async def build(*_a: object, **_k: object) -> JiraClient:
        await asyncio.sleep(0)
        built.append(jira.client(jira.stored))
        jira.stored = "live"  # renewed between the two builds
        return built[-1]

    with patch.object(service.JiraClient, "build_from_services", new=build):
        one, other = await asyncio.gather(*(service._get_data_source(jira.config, "c1", Connectors.JIRA) for _ in range(2)))
    assert len(built) == 2 and one is other is service._data_sources["c1"]
    assert one._client.get_token() == "live"


def _list_is_known(*fields: dict[str, Any]) -> None:
    field_discovery._discovery_cache["c1"] = (field_discovery.time.monotonic(), {})
    site_fields.remember_site_fields("c1", list(fields))


@CONNECTORS
@pytest.mark.parametrize("names_account", [False, True])
@pytest.mark.parametrize("when", ["signed out", "replaced after the search", "replaced during the check"])
@pytest.mark.asyncio
async def test_an_issue_found_with_a_token_that_is_not_signed_in_says_more_may_be_missing(
    connector: Connectors, names_account: bool, when: str,
) -> None:
    jira = Jira(connector)
    jira.public, jira.names_account = True, names_account
    await jira.connect()
    _list_is_known(PUBLIC, PRIVATE)
    if when != "signed out":
        jira.after["search" if when == "replaced after the search" else "myself"] = jira.refresh
    text = await jira.open()
    assert text.endswith(UNCONFIRMED_LINE) and "* Public field: p" in text and "Private field" not in text
    # The next open with a good token shows everything, with no line.
    await jira.refresh()
    text = await jira.open()
    assert "* Private field: x" in text and UNCONFIRMED_LINE not in text


@CONNECTORS
@pytest.mark.parametrize("names_account", [False, True])
@pytest.mark.asyncio
async def test_a_signed_in_open_is_not_asked_for_its_account_each_time(connector: Connectors, names_account: bool) -> None:
    jira = Jira(connector)
    jira.stored, jira.names_account = "live", names_account
    await jira.connect()
    _list_is_known(PUBLIC, PRIVATE)
    for _ in range(3):
        text = await jira.open()
        assert "* Private field: x" in text and UNCONFIRMED_LINE not in text
    assert [call for call, _ in jira.calls] == (["search"] * 3 if names_account else ["search", "myself", "search", "search"])
