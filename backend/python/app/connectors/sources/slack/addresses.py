"""The Slack address family.

It reads no address yet: a pasted Slack message address is a generic address. Its
connectors keep each address a message pastes as a LINK record under the message, which
is how a record saved after the message finds the message that linked it.
"""

from __future__ import annotations

from app.config.constants.arangodb import Connectors
from app.connectors.core.interfaces.connector.addresses import AddressScheme

SLACK_CONNECTOR_TYPES = (Connectors.SLACK_WORKSPACE.value, Connectors.SLACK.value)


class SlackScheme(AddressScheme):
    family = "slack"
    keeps_link_records = True
