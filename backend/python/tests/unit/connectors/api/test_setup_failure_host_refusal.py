"""Enabling a personal database connector that points at a private host is the user's error (400), not an outage."""

import logging
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

from app.connectors.api.router import _raise_setup_failure
from app.connectors.core.base.connector.connector_service import ConnectorInitError
from app.utils.url_fetcher import HostCheckError

REFUSAL = "172.19.0.10 is not a public server address. Personal connectors can only connect to public servers."


def _postgres_refusal() -> ConnectorInitError:
    # As postgres/connector.py raises it: the client wraps the guard's refusal in a ConnectionError.
    try:
        try:
            raise ConnectionError("Failed to connect to PostgreSQL") from HostCheckError(REFUSAL)
        except ConnectionError as e:
            raise ConnectorInitError(str(e.__cause__)) from e
    except ConnectorInitError as init_error:
        return init_error


def test_a_refused_private_host_is_a_400_with_the_guards_words() -> None:
    with pytest.raises(HTTPException) as exc:
        _raise_setup_failure(_postgres_refusal(), MagicMock(display_name="PostgreSQL"), logging.getLogger("t"), "c1")
    assert (exc.value.status_code, exc.value.detail) == (400, REFUSAL)
