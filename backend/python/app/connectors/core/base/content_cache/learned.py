"""What one account's fetches have taught the cost model, kept in the shared key-value store.

The observed rates (connect, throughput, want factor, gap between signs of life) and the memory samples are per
account, not per process: a restarted worker, or a second replica, starts from what the account has already shown
instead of from the priors. The record is small (bounded sample lists) and written once per repository sync.
"""

from __future__ import annotations

import logging
from typing import Final

from app.connectors.core.base.content_cache.rss_ledger import FittedRss, RssModel
from app.connectors.core.base.content_cache.source_choice import (
    KeyValueConfig,
    ObservedRates,
    segment,
)

logger = logging.getLogger(__name__)

LEARNED_ROOT: Final = "/services/connectors/github/learned"


def learned_root(connector_type: str = "github") -> str:
    """Learned rates are kept per connector type: one host's measured throughput says nothing of another's."""
    return f"/services/connectors/{segment(connector_type)}/learned"


def learned_key(org_id: str, account: str, connector_type: str = "github") -> str:
    """Per connector type, org and account: what one org's fetches taught is not another org's, and an org-bound store can
    bind the org from the key (the org is the first segment below the root)."""
    return f"{learned_root(connector_type)}/{segment(org_id)}/{segment(account)}"


async def load(
    kv: KeyValueConfig, org_id: str, account: str, bootstrap: RssModel, connector_type: str = "github"
) -> tuple[ObservedRates, FittedRss]:
    """The account's saved rates and memory samples, or fresh ones when none exist or the store cannot be read."""
    try:
        value = await kv.get_config(learned_key(org_id, account, connector_type), None)
    except Exception as exc:
        logger.warning("learned.unreadable error_class=%s", type(exc).__name__)
        value = None
    data: dict[str, object] = value if isinstance(value, dict) else {}  # type: ignore[assignment]
    saved_rates, saved_samples = data.get("rates"), data.get("rss")
    rates = ObservedRates.from_dict(saved_rates if isinstance(saved_rates, dict) else None)  # type: ignore[arg-type]
    return rates, FittedRss(bootstrap, samples=saved_samples if isinstance(saved_samples, list) else None)  # type: ignore[arg-type]


async def save(
    kv: KeyValueConfig, org_id: str, account: str, rates: ObservedRates, rss: FittedRss, connector_type: str = "github"
) -> None:
    """Best effort: what could not be saved is learned again."""
    try:
        learned = {"rates": rates.to_dict(), "rss": rss.to_list()}
        await kv.update_config(learned_key(org_id, account, connector_type), lambda _current: learned)
    except Exception as exc:
        logger.warning("learned.unsaved error_class=%s", type(exc).__name__)
