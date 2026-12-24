"""The run reference: a signed opaque id that ties one run to one grant (org, record, revision, ``jti``).

Every call carries it, so a replica that did not open the run can serve the call, and a call can never act for another
record's run: the signature covers the fields the grant names, and the endpoint recomputes it from the verified grant.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets

from app.services.paid_calls.grant import GrantClaims, GrantRejected

RUN_REF_HEADER = "X-PipesHub-Run-Ref"


def _mac(secret: str, run_id: str, grant: GrantClaims) -> str:
    message = "\x1f".join((run_id, grant.org_id, grant.record_id, grant.content_rev, grant.jti)).encode()
    return hmac.new(b"paid-calls-run:" + secret.encode(), message, hashlib.sha256).hexdigest()[:32]


def new_run_id() -> str:
    return secrets.token_hex(12)


def sign_run_ref(secret: str, run_id: str, grant: GrantClaims) -> str:
    return f"{run_id}.{_mac(secret, run_id, grant)}"


def verify_run_ref(secret: str, token: str, grant: GrantClaims) -> str:
    """The run id, or ``GrantRejected`` when the reference is not this grant's."""
    run_id, _, mac = (token or "").partition(".")
    if not run_id or not mac or not hmac.compare_digest(mac, _mac(secret, run_id, grant)):
        raise GrantRejected("run_ref_mismatch", 403)
    return run_id
