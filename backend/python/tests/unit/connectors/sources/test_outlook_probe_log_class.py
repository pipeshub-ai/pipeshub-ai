"""A connection test refused by the customer's own app registration logs as that refusal (WARNING), not as our bug."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.connectors.core.base.connector.connector_service import ConnectorInitError
from app.connectors.sources.microsoft.outlook.connector import OutlookConnector
from app.utils.error_class import classify_error


@pytest.mark.parametrize(
    ("graph_error", "expected"),
    [("Authorization_RequestDenied: Insufficient privileges", "forbidden"), ("APIError Code: 401 message: Access token validation failure", "auth_expired")],
)
def test_a_refused_permission_probe_is_classed_as_the_refusal(graph_error: str, expected: str) -> None:
    with pytest.raises(ConnectorInitError) as raised:
        OutlookConnector._raise_for_probe(MagicMock(), SimpleNamespace(success=False, error=graph_error), "Mail.Read")
    assert classify_error(raised.value) == expected
