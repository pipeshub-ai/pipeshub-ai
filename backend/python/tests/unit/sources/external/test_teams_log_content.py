"""What the Teams client logs while it reads a chat: counts and ids, never what people wrote or who they are."""
import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from msgraph.generated.models.o_data_errors.main_error import MainError
from msgraph.generated.models.o_data_errors.o_data_error import ODataError

from app.agents.actions.microsoft.teams.teams import Teams
from app.agents.actions.microsoft.teams.teams import logger as toolset_logger
from app.sources.external.microsoft.teams.teams import (
    TeamsDataSource,
    TeamsResponse,
    logger,
)
from app.utils.api_call import ApiCallError
from tests.support.log_capture import assert_text_free, logged_line

NAME, MAIL, TEXT = "Priya Example", "priya@example.com", "the offer is 90k, keep it quiet"


def _get(value: list[object]) -> SimpleNamespace:
    return SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(value=value)))


@pytest.fixture
def teams() -> TeamsDataSource:
    person = SimpleNamespace(id="u1", display_name=NAME, mail=MAIL, user_principal_name=MAIL)
    message = SimpleNamespace(
        id="m1", created_date_time=datetime.now(timezone.utc), body=SimpleNamespace(content=TEXT),
        from_=SimpleNamespace(user=SimpleNamespace(display_name=NAME)),
    )
    chat = SimpleNamespace(members=_get([SimpleNamespace(user_id="u1")]), messages=_get([message]))
    source = TeamsDataSource.__new__(TeamsDataSource)
    source.client = SimpleNamespace(
        users=_get([person]), me=SimpleNamespace(chats=_get([SimpleNamespace(id="c1")])),
        chats=SimpleNamespace(by_chat_id=MagicMock(return_value=chat)),
    )
    return source


PRIVATE = (TEXT, "Priya", MAIL, "someone.else@example.com")


@pytest.mark.asyncio
async def test_reading_a_conversation_logs_no_message_name_or_address(
    teams: TeamsDataSource, caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.DEBUG, logger=logger.name):
        found = await teams.teams_get_conversation_with_user(MAIL, minutes=5)
        missing = await teams.teams_get_conversation_with_user("someone.else@example.com", minutes=5)
        teams._handle_teams_response({"value": [{"body": {"content": TEXT}}]})

    assert TEXT in str(found.data)  # the caller still gets the message
    assert not missing.success
    logged_line(caplog.records, logging.INFO, "completed response_count=1")
    assert_text_free(caplog.records, *PRIVATE)


@pytest.mark.asyncio
async def test_a_refusal_is_logged_by_its_kind_and_not_by_what_microsoft_wrote(
    teams: TeamsDataSource, caplog: pytest.LogCaptureFixture,
) -> None:
    refused = ApiCallError(f"Chat with {MAIL} not found: {TEXT}", 404)
    teams.client.users.get.side_effect = refused
    with caplog.at_level(logging.DEBUG, logger=logger.name):
        await teams.teams_get_conversation_with_user(MAIL, minutes=5)
        await teams.teams_send_message_to_user(MAIL, TEXT)

    logged_line(caplog.records, logging.ERROR, "Error in teams_get_conversation_with_user", "HTTP 404")
    logged_line(caplog.records, logging.ERROR, "Error in teams_send_message_to_user", "HTTP 404")
    assert_text_free(caplog.records, *PRIVATE)


@pytest.mark.asyncio
async def test_a_failed_lookup_in_the_toolset_does_not_name_the_person(caplog: pytest.LogCaptureFixture) -> None:
    toolset = Teams.__new__(Teams)
    toolset.client = MagicMock()
    toolset.client.teams_get_user = AsyncMock(return_value=TeamsResponse(success=False, error="not found"))
    toolset.client.teams_list_users = AsyncMock(side_effect=ApiCallError(f"no user {MAIL}", 404))
    with caplog.at_level(logging.DEBUG, logger=toolset_logger.name):
        assert await toolset._resolve_user_identifier(MAIL) is None
        toolset._handle_error(ApiCallError(f"no user {MAIL}", 404), "get conversation")
    toolset.client.teams_list_users.assert_awaited_once()
    logged_line(caplog.records, logging.ERROR, "Error resolving a Teams user identifier", "HTTP 404")
    logged_line(caplog.records, logging.ERROR, "Failed to get conversation", "HTTP 404")
    assert_text_free(caplog.records, *PRIVATE)


@pytest.mark.asyncio
async def test_a_team_that_could_not_be_created_is_not_named(
    teams: TeamsDataSource, caplog: pytest.LogCaptureFixture,
) -> None:
    teams.client.teams = SimpleNamespace(post=AsyncMock(side_effect=ApiCallError(f"name {TEXT} is taken", 409)))
    with caplog.at_level(logging.DEBUG, logger=logger.name):
        answer = await teams.teams_team_create_team({"displayName": TEXT})
    assert not answer.success
    logged_line(caplog.records, logging.ERROR, "Error in teams_team_create_team", "HTTP 409")
    assert_text_free(caplog.records, *PRIVATE)


@pytest.mark.asyncio
async def test_a_graph_error_is_logged_with_its_code_and_status(
    teams: TeamsDataSource, caplog: pytest.LogCaptureFixture,
) -> None:
    refused = ODataError(response_status_code=403, error=MainError(code="Authorization_RequestDenied", message=TEXT))
    teams.client.users.get.side_effect = refused
    with caplog.at_level(logging.DEBUG, logger=logger.name):
        await teams.teams_get_conversation_with_user(MAIL, minutes=5)
    logged_line(
        caplog.records, logging.ERROR, "Error in teams_get_conversation_with_user",
        "forbidden: Authorization_RequestDenied (ODataError, HTTP 403)",
    )
    assert_text_free(caplog.records, *PRIVATE)
