"""The issuer's side of the decision plane: the claims a caller adds to the parse grant it mints.

The caller that mints the ``document:parse`` token (indexing, through ``ParsingClient``) computes the record's plan
in core with the org's full configuration and signs it into the grant as ``caps``, next to ``rec``, ``rev`` and
``jti``. The claims are bound for the one request (``bound_grant_claims``) because the token is minted below it, in
the shared client; a request that binds none carries none, and the parsing pod then runs the record as it always has.
"""

from __future__ import annotations

import contextlib
import logging
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from app.services.paid_cache.locks import MAX_RECORD_BUDGET_S
from app.services.paid_calls.grant import GRANT_SLACK_SECONDS, new_jti

if TYPE_CHECKING:
    from collections.abc import Iterator

    from app.config.configuration_service import ConfigurationService

logger = logging.getLogger(__name__)

_claims: ContextVar[dict[str, Any] | None] = ContextVar("paid_calls_grant_claims", default=None)
_ttl_s: ContextVar[float | None] = ContextVar("paid_calls_grant_ttl_s", default=None)


def current_grant_claims() -> dict[str, Any]:
    return dict(_claims.get() or {})


def current_grant_ttl_s() -> float | None:
    """How long the grant lives (the record budget plus slack) when the request bound claims; else the default."""
    return _ttl_s.get() if _claims.get() else None


@contextlib.contextmanager
def bound_grant_claims(claims: dict[str, Any], *, record_budget_s: float | None = None) -> Iterator[None]:
    token = _claims.set(claims)
    # Capped where the stage deadline is: a grant never outlives the run state and counters that bound its spend.
    ttl = min(record_budget_s, MAX_RECORD_BUDGET_S) + GRANT_SLACK_SECONDS if record_budget_s is not None else None
    ttl_token = _ttl_s.set(ttl)
    try:
        yield
    finally:
        _ttl_s.reset(ttl_token)
        _claims.reset(token)


async def grant_claims_for(
    config_service: ConfigurationService | None, org_id: str | None, record_id: str | None, content_rev: str,
) -> dict[str, Any]:
    """``{rec, rev, jti, caps}`` for one parse request; ``{}`` when the record or its plan is unknown (never a guess:
    the parsing pod then runs the record on the legacy path)."""
    if config_service is None or not org_id or not record_id:
        return {}
    from app.services.paid_calls.plan import compute_caps

    try:
        caps = await compute_caps(config_service, org_id)
    except Exception as exc:
        logger.info("paid_calls.caps_unavailable", extra={"error_type": type(exc).__name__})
        return {}
    return {"rec": record_id, "rev": content_rev, "jti": new_jti(), "caps": caps.to_claim()}
