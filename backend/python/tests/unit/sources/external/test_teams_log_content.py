"""What the Teams client logs while it reads a chat: counts and ids, never what people wrote or who they are."""
import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.sources.external.microsoft.teams.teams import TeamsDataSource, logger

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
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "completed response_count=1" in logged
    for private in (TEXT, NAME, MAIL, "someone.else"):
        assert private not in logged
