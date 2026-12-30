"""A connector that cannot start says which app refused it, why, and what to do. An outage is never shown as wrong credentials."""

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.connectors.core.base.connector.connector_service import ConnectorInitError
from app.connectors.core.base.error.stream_errors import (
    SOURCE_OUTAGE_HEADER,
    outage_status_for,
)
from app.connectors.sources.atlassian.core.connection_test import jira_connection_error
from app.connectors.sources.atlassian.jira_cloud.connector import JiraConnector
from app.connectors.sources.atlassian.jira_data_center.connector import (
    JiraDataCenterConnector,
)
from app.connectors.sources.linear.connector import LinearConnector
from app.sources.client.graphql.response import GraphQLError, GraphQLResponse

SITE = "https://acme.atlassian.net"


class _Lines(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@pytest.fixture
def lines() -> _Lines:
    return _Lines()


@pytest.fixture
def logger(lines: _Lines) -> logging.Logger:
    log = logging.Logger("connection-test")
    log.addHandler(lines)
    return log


class TestJira:
    @pytest.fixture(params=[(JiraConnector, "get_current_user"), (JiraDataCenterConnector, "get_current_user_v2")])
    def jira(self, request: pytest.FixtureRequest, logger: logging.Logger) -> tuple[object, MagicMock]:
        cls, call = request.param
        connector = object.__new__(cls)
        connector.logger, connector.site_url, connector.data_source = logger, SITE, MagicMock()
        response = MagicMock()
        source = MagicMock(**{call: AsyncMock(return_value=response)})
        connector._get_fresh_datasource = AsyncMock(return_value=source)
        return connector, response

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("status", "says"), [
        (401, "rejected the credentials (HTTP 401). Check the "),
        (403, "refused access (HTTP 403). Give the connector's account access"),
        (404, "(HTTP 404). Check the site URL"),
    ])
    async def test_a_refusal_names_jira_and_the_next_step(self, jira: tuple, lines: _Lines, status: int, says: str) -> None:
        connector, response = jira
        response.status = status
        with pytest.raises(ConnectorInitError) as refused:
            await connector.test_connection_and_access()
        assert "Jira" in str(refused.value) and SITE in str(refused.value) and says in str(refused.value)
        assert outage_status_for(refused.value) is None  # answered as a 400: the admin's to fix
        assert not lines.records  # the caller logs it, once

    @pytest.mark.asyncio
    async def test_an_outage_is_not_called_wrong_credentials(self, jira: tuple) -> None:
        connector, response = jira
        response.status = 503
        with pytest.raises(ConnectorInitError, match="did not answer the connection test") as outage:
            await connector.test_connection_and_access()
        assert "credential" not in str(outage.value)
        answer = outage_status_for(outage.value)
        assert answer is not None and answer.status_code == 502 and answer.headers == {SOURCE_OUTAGE_HEADER: "1"}

    def test_a_rate_limit_is_not_called_a_missing_answer(self) -> None:
        limited = jira_connection_error(429, SITE, "Check it.")
        answer = outage_status_for(limited)
        assert "limiting this account's requests" in str(limited) and answer is not None and answer.status_code == 429

    def test_no_site_known(self) -> None:
        assert str(jira_connection_error(401, None, "Check it.")) == "Jira rejected the credentials (HTTP 401). Check it."


class TestLinear:
    async def _refused(self, logger: logging.Logger, answer: GraphQLResponse, renewal: object = None) -> ConnectorInitError:
        connector = object.__new__(LinearConnector)
        connector.logger, connector.config_service, connector.connector_id = logger, MagicMock(), "c1"
        connector._with_transient_retry = AsyncMock(return_value=answer)
        where = "app.connectors.sources.linear.connector."
        with (
            patch(where + "LinearClient.build_from_services", AsyncMock()),
            patch(where + "LinearDataSource"),
            patch(where + "renew_access_token", AsyncMock(side_effect=[renewal])),
            pytest.raises(ConnectorInitError) as refused,
        ):
            await connector.init()
        return refused.value

    @pytest.mark.asyncio
    async def test_a_sign_in_that_could_not_be_renewed_now_is_worth_another_try(self, logger: logging.Logger) -> None:
        error = await self._refused(
            logger, GraphQLResponse(success=False, message="expired", status_code=401), RuntimeError("https://token.internal down"),
        )
        assert "Try again in a few minutes" in str(error) and "token.internal" not in str(error)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("status", "answered"), [(503, 502), (None, 502), (429, 429)])
    async def test_an_outage_is_answered_as_one(self, logger: logging.Logger, status: int | None, answered: int) -> None:
        error = await self._refused(logger, GraphQLResponse(success=False, message="upstream", status_code=status))
        assert "Try again in a few minutes" in str(error) and "credential" not in str(error)
        answer = outage_status_for(error)
        assert answer is not None and answer.status_code == answered

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("status", "code", "answered"), [
        (400, "RATELIMITED", 429), (200, "RATELIMITED", 429), (200, "INTERNAL_SERVER_ERROR", 502), (400, "INTERNAL_SERVER_ERROR", 502),
    ])
    async def test_what_linear_says_decides_over_the_http_status(
        self, logger: logging.Logger, status: int, code: str, answered: int,
    ) -> None:
        answer = GraphQLResponse(
            success=False, message="upstream", status_code=status, errors=[GraphQLError(message="no", extensions={"code": code})],
        )
        refused = await self._refused(logger, answer)
        mapped = outage_status_for(refused)
        assert mapped is not None and mapped.status_code == answered
        assert str(refused.__cause__.__cause__) == "upstream", "the log keeps what Linear said"
