"""The connector-card item for Slack channel filters that leave no channel to sync."""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.connectors.core.base.connector.connector_service import (
    ActionItem,
    replace_action_item,
)
from app.connectors.core.registry.filters import SyncFilterKey

if TYPE_CHECKING:
    from app.connectors.core.base.connector.connector_service import BaseConnector
    from app.connectors.core.registry.filters import FilterCollection

NO_CHANNEL_MATCHES_ITEM = "slack_no_channel_matches"


def report_channel_match(connector: BaseConnector, sync_filters: FilterCollection, *, matched: bool) -> None:
    """Tell the admin on the card when the channel filters leave nothing to sync, and clear that once a channel matches.

    Only for a channel list read to its end: a shorter one cannot say that nothing matches.
    """
    chosen = (sync_filters.get(key) for key in (SyncFilterKey.CHANNEL_IDS, SyncFilterKey.CHANNEL_TYPES))
    filtered = any(f is not None and f.get_value() for f in chosen)
    replace_action_item(connector, NO_CHANNEL_MATCHES_ITEM, ActionItem(
        code=NO_CHANNEL_MATCHES_ITEM,
        title="No Slack channel matches the filters",
        message=(
            "Nothing was synced, because no Slack channel matches both the Channel and the Channel Types filter. "
            "Check both filters, and that the connected Slack account can still see the channels you want to sync."
        ),
    ) if filtered and not matched else None)
