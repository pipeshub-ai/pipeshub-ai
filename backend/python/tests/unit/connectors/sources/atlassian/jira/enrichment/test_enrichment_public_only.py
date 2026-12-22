"""Live Jira enrichment holds a personal connector's client to public addresses.

Enrichment builds its own client from the connector's saved config, so it has to apply the same
rule as the connector: a personal connector's address is typed by its owner, who reads the
fetched fields in chat. The scope comes from the saved connector (``public_only_for``); without
a way to ask, the strict rule applies.
"""

from __future__ import annotations

import socket
from typing import TYPE_CHECKING, Never
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import Connectors
from app.connectors.core.address_policy import connector_public_only
from app.connectors.sources.atlassian.jira.enrichment import service
from app.utils.url_fetcher import PRIVATE_ADDRESS_SWITCH_ENV

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv(PRIVATE_ADDRESS_SWITCH_ENV, raising=False)
    for cache in (service._data_sources, service._unavailable_until, service._is_cloud, service._auth_types):
        cache.clear()
    yield
    for cache in (service._data_sources, service._unavailable_until, service._is_cloud, service._auth_types):
        cache.clear()


@pytest.fixture
def connects(monkeypatch: pytest.MonkeyPatch) -> list:
    seen: list = []

    def _connect(self, address) -> Never:
        seen.append(address)
        raise ConnectionRefusedError("test: no real connection")

    monkeypatch.setattr(socket.socket, "connect", _connect)
    monkeypatch.setattr(socket.socket, "connect_ex", lambda self, address: seen.append(address) or 111)
    return seen


def _config(auth_type: str, base_url: str) -> MagicMock:
    auth = {"authType": auth_type, "baseUrl": base_url}
    auth.update({"email": "me@example.com", "apiToken": "tok"} if auth_type == "CLOUD_TOKEN" else {"apiToken": "pat"})
    if auth_type == "CLOUD_TOKEN":
        auth["authType"] = "API_TOKEN"
    cs = MagicMock()
    cs.get_config = AsyncMock(return_value={"auth": auth})
    return cs


def _ticket(connector_name, connector_id: str) -> MagicMock:
    ticket = MagicMock()
    ticket.connector_name = connector_name
    ticket.connector_id = connector_id
    ticket.external_record_id = "10001"
    ticket.parent_external_record_id = None
    return ticket


def _personal_graph(scope: str) -> MagicMock:
    graph = MagicMock()
    graph.get_document = AsyncMock(return_value={"scope": scope})
    return graph


class TestTheClientIsPublicOnlyForAPersonalConnector:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("name", "auth_type"),
        [
            (Connectors.JIRA_DATA_CENTER_PERSONAL, "API_TOKEN"),
            (Connectors.JIRA_CLOUD_PERSONAL, "CLOUD_TOKEN"),
        ],
    )
    async def test_the_saved_scope_decides(self, connects, name, auth_type) -> None:
        graph = _personal_graph("personal")
        ds = await service._get_data_source(
            _config(auth_type, "http://10.0.0.7:8080"), "conn-1", name, lambda cid: connector_public_only(graph, cid)
        )
        assert ds is not None
        assert ds._client.get_client()._public_only is True

    @pytest.mark.asyncio
    async def test_a_team_connector_keeps_the_deployment_rule(self, connects) -> None:
        graph = _personal_graph("team")
        ds = await service._get_data_source(
            _config("API_TOKEN", "http://10.0.0.7:8080"),
            "conn-2",
            Connectors.JIRA_DATA_CENTER,
            lambda cid: connector_public_only(graph, cid),
        )
        assert ds is not None
        assert ds._client.get_client()._public_only is False

    @pytest.mark.asyncio
    async def test_without_a_way_to_ask_the_strict_rule_applies(self, connects) -> None:
        ds = await service._get_data_source(
            _config("API_TOKEN", "http://10.0.0.7:8080"), "conn-3", Connectors.JIRA_DATA_CENTER
        )
        assert ds is not None
        assert ds._client.get_client()._public_only is True

    @pytest.mark.asyncio
    async def test_an_unknown_connector_gets_the_strict_rule(self, connects) -> None:
        graph = MagicMock()
        graph.get_document = AsyncMock(return_value=None)
        ds = await service._get_data_source(
            _config("API_TOKEN", "http://10.0.0.7:8080"),
            "conn-4",
            Connectors.JIRA_DATA_CENTER,
            lambda cid: connector_public_only(graph, cid),
        )
        assert ds._client.get_client()._public_only is True


class TestEnrichmentOpensNoSocketToAnInwardAddress:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("base_url", ["http://10.0.0.7:8080", "http://127.0.0.1:8080", "http://169.254.169.254"])
    async def test_a_personal_ticket_read_in_chat(self, connects, base_url) -> None:
        graph = _personal_graph("personal")
        text = await service.enrich_ticket_llm_context(
            "base",
            _ticket(Connectors.JIRA_DATA_CENTER_PERSONAL, "conn-5"),
            _config("API_TOKEN", base_url),
            None,
            lambda cid: connector_public_only(graph, cid),
        )
        assert text == "base"
        assert connects == [], f"enrichment dialled {connects}"

    @pytest.mark.asyncio
    async def test_a_ticket_with_no_scope_lookup_is_refused_too(self, connects) -> None:
        await service.enrich_ticket_llm_context(
            "base", _ticket(Connectors.JIRA_DATA_CENTER_PERSONAL, "conn-6"), _config("API_TOKEN", "http://10.0.0.7:8080"), None
        )
        assert connects == [], f"enrichment dialled {connects}"


class _FlakyGraph:
    """A graph store as the providers behave: a failed read raises only when asked to, else answers None."""

    def __init__(self, scope: str) -> None:
        self.scope = scope
        self.down = True

    async def get_document(self, key, collection, transaction=None, *, raise_on_error: bool = False) -> dict | None:
        if self.down:
            if raise_on_error:
                raise RuntimeError("test: graph unavailable")
            return None
        return {"_key": key, "scope": self.scope}


class TestAGraphOutageIsNotCached:
    @pytest.mark.asyncio
    async def test_a_failed_scope_read_builds_nothing_and_the_next_answer_asks_again(self, connects) -> None:
        graph = _FlakyGraph("team")
        cs = _config("API_TOKEN", "http://10.0.0.7:8080")
        ask = lambda cid: connector_public_only(graph, cid)  # noqa: E731

        assert await service._get_data_source(cs, "conn-7", Connectors.JIRA_DATA_CENTER, ask) is None
        assert "conn-7" not in service._data_sources

        graph.down = False
        ds = await service._get_data_source(cs, "conn-7", Connectors.JIRA_DATA_CENTER, ask)
        assert ds is not None
        assert ds._client.get_client()._public_only is False


class TestAPersonalClientBehindAProxy:
    """With an environment proxy and the host listed in PIPESHUB_PROXY_ALLOWED_HOSTS, a personal
    connector's client still never hands a name it cannot resolve to the proxy: the proxy's own
    lookup is unchecked and could answer with a private address."""

    @pytest.mark.asyncio
    async def test_a_name_only_the_proxy_can_resolve_is_not_sent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import httpx

        from app.agents.mcp import url_guard

        monkeypatch.setenv(url_guard.PROXY_ALLOWED_HOSTS_ENV, "*.corp.example")
        monkeypatch.setattr("urllib.request.getproxies", lambda: {"https": "http://proxy.corp.example:3128"})
        monkeypatch.setattr("urllib.request.proxy_bypass", lambda _host: False)

        def nxdomain(*_a: object, **_k: object) -> list:
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")

        monkeypatch.setattr(socket, "getaddrinfo", nxdomain)
        graph = _personal_graph("personal")
        ds = await service._get_data_source(
            _config("API_TOKEN", "https://jira.corp.example"),
            "conn-8",
            Connectors.JIRA_DATA_CENTER_PERSONAL,
            lambda cid: connector_public_only(graph, cid),
        )
        http = await ds._client.get_client()._ensure_client()
        guard = http._transport._guard_for(httpx.Request("GET", "https://jira.corp.example/rest/api/2/myself"))
        assert guard._proxied, "the test must run behind the proxy"
        sent: list = []
        guard._inner = httpx.MockTransport(lambda r: sent.append(r) or httpx.Response(200))
        with pytest.raises(httpx.ConnectError):
            await http.get("https://jira.corp.example/rest/api/2/myself")
        assert sent == []
