"""What one account's fetches have taught the cost model, kept in the shared key-value store.

The observed rates (connect, throughput, want factor, gap between signs of life) and the memory samples are per
account, not per process: a restarted worker, or a second replica, starts from what the account has already shown
instead of from the priors. The record is small (bounded sample lists) and written once per repository sync.

It also keeps, per connector, how many syncs running each repository's host stalled (``stalled``): a rebuilt connector
instance or a restart continues the count instead of starting it again.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Final

from app.connectors.core.base.content_cache.rss_ledger import FittedRss, RssModel
from app.connectors.core.base.content_cache.source_choice import (
    KeyValueConfig,
    ObservedRates,
    segment,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

logger = logging.getLogger(__name__)

LEARNED_ROOT: Final = "/services/connectors/github/learned"


def learned_root(connector_type: str = "github") -> str:
    """Learned rates are kept per connector type: one host's measured throughput says nothing of another's."""
    return f"/services/connectors/{segment(connector_type)}/learned"


def learned_key(org_id: str, account: str, connector_type: str = "github") -> str:
    """Per connector type, org and account: what one org's fetches taught is not another org's, and an org-bound store can
    bind the org from the key (the org is the first segment below the root)."""
    return f"{learned_root(connector_type)}/{segment(org_id)}/{segment(account)}"


def _counts(value: object) -> dict[str, int]:
    if not isinstance(value, dict):
        return {}
    return {str(k): v for k, v in value.items() if type(v) is int and v > 0}


async def load(
    kv: KeyValueConfig, org_id: str, account: str, bootstrap: RssModel, connector_type: str = "github", *,
    connector_id: str | None = None,
) -> tuple[ObservedRates, FittedRss, dict[str, int]]:
    """The account's saved rates and memory samples, or fresh ones when none exist or the store cannot be read, and
    ``connector_id``'s stalled-sync counts by repository id (none without a connector)."""
    try:
        value = await kv.get_config(learned_key(org_id, account, connector_type), None)
    except Exception as exc:
        logger.warning("learned.unreadable error_class=%s", type(exc).__name__)
        value = None
    data: dict[str, object] = value if isinstance(value, dict) else {}  # type: ignore[assignment]
    saved_rates, saved_samples = data.get("rates"), data.get("rss")
    rates = ObservedRates.from_dict(saved_rates if isinstance(saved_rates, dict) else None)  # type: ignore[arg-type]
    rss = FittedRss(bootstrap, samples=saved_samples if isinstance(saved_samples, list) else None)  # type: ignore[arg-type]
    stalled = data.get("stalled")
    return rates, rss, (_counts(stalled.get(connector_id)) if isinstance(stalled, dict) and connector_id else {})


async def save(
    kv: KeyValueConfig, org_id: str, account: str, rates: ObservedRates, rss: FittedRss, connector_type: str = "github", *,
    connector_id: str | None = None, stalled: Mapping[str, int] | None = None,
) -> None:
    """Best effort: what could not be saved is learned again. ``stalled`` replaces ``connector_id``'s counts; the other
    connectors' counts on the account are kept as stored."""

    def merged(current: object) -> dict[str, object]:
        kept = current.get("stalled") if isinstance(current, dict) else None
        streaks = {k: v for k, v in kept.items() if k != connector_id} if isinstance(kept, dict) else {}
        if connector_id and stalled:
            streaks[connector_id] = dict(stalled)
        return {"rates": rates.to_dict(), "rss": rss.to_list(), "stalled": streaks}

    try:
        await kv.update_config(learned_key(org_id, account, connector_type), merged)
    except Exception as exc:
        logger.warning("learned.unsaved error_class=%s", type(exc).__name__)
