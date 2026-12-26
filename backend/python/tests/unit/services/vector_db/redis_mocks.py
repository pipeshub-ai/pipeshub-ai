"""A mocked Redis client that answers ``client()`` as redis-py's does: a client that holds one pool connection for an ``async with``
block. Here that client is the mock itself, so a test reads every command, a search leg's too, from one ``execute_command``."""
from unittest.mock import AsyncMock, MagicMock


def holding(client: MagicMock) -> MagicMock:
    client.client = MagicMock(return_value=client)
    client.__aenter__.return_value = client
    client.__aexit__.return_value = False
    client.connection.check_health = AsyncMock()
    return client
