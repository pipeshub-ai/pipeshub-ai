"""The parse grant: the ``document:parse`` service token, forwarded unchanged to the endpoint.

v1 is the existing HS256 token **with no ``aud`` claim** (older verifiers reject ``aud``) and no ``kid``. The claims
added for the paid-call grant are ``rec`` and ``rev`` (the record and its content revision), ``jti`` (the grant id, for the spend
ceiling), ``caps`` (the plan, ``caps.py``) and any further claims an edition's ``paid_call_scope`` reads. Old parsers ignore claims
they do not know.

Verifier rule: a token with **no ``kid``** is v1 and is verified as HS256; a token **with a ``kid``** is verified with
the algorithm the kid registry names, never with the header's ``alg``. The registry is empty for now, so any
``kid`` is refused until a key is registered.
"""

from __future__ import annotations

import re
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import jwt

from app.config.constants.service import TokenScopes
from app.services.paid_calls.caps import CAPS_CLAIM, Caps, CapsInvalid

GRANT_HEADER = "X-PipesHub-Parse-Grant"
V1_ALGORITHM = "HS256"
#: Slack on top of the record budget (long parses end after the budget the caller waits for).
GRANT_SLACK_SECONDS = 120

#: ``kid`` -> algorithm. Empty for now: a kid is only meaningful once a key is registered.
KID_REGISTRY: Mapping[str, str] = {}

_ID = re.compile(r"^[A-Za-z0-9._:\-]{1,256}$")


class GrantRejected(Exception):
    """The grant is not acceptable. ``status`` is the HTTP status the endpoint answers; ``reason`` a short code."""

    def __init__(self, reason: str, status: int = 401) -> None:
        super().__init__(reason)
        self.reason = reason
        self.status = status


def new_jti() -> str:
    return secrets.token_hex(12)


def algorithm_for(header: Mapping[str, Any], registry: Mapping[str, str] = KID_REGISTRY) -> str:
    """The algorithm the token must be verified with (``GrantRejected`` for anything else)."""
    kid = header.get("kid")
    if kid is None:
        if header.get("alg") != V1_ALGORITHM:
            raise GrantRejected("alg_not_allowed")
        return V1_ALGORITHM
    algorithm = registry.get(str(kid)) if isinstance(kid, str) else None
    if algorithm is None:
        raise GrantRejected("unknown_kid")
    return algorithm


def decode_grant(token: str, secret: str, registry: Mapping[str, str] = KID_REGISTRY) -> dict[str, Any]:
    """Verifies signature and expiry; returns the claims."""
    try:
        header = jwt.get_unverified_header(token)
        algorithm = algorithm_for(header, registry)
        claims = jwt.decode(token, secret, algorithms=[algorithm], options={"require": ["exp"], "verify_aud": False})
    except GrantRejected:
        raise
    except jwt.ExpiredSignatureError:
        raise GrantRejected("expired") from None
    except jwt.PyJWTError:
        raise GrantRejected("invalid_token") from None
    return dict(claims)


@dataclass(frozen=True)
class GrantClaims:
    org_id: str
    record_id: str
    content_rev: str
    jti: str
    caps: Caps
    raw: Mapping[str, Any]


def _identifier(value: object, reason: str) -> str:
    if not isinstance(value, str) or not _ID.match(value):
        raise GrantRejected(reason, 403)
    return value


def read_claims(claims: Mapping[str, Any]) -> GrantClaims:
    """The grant's fields from verified claims. Fail closed: a missing or malformed field refuses the grant."""
    scopes = claims.get("scopes")
    if not isinstance(scopes, list) or TokenScopes.DOCUMENT_PARSE.value not in scopes:
        raise GrantRejected("scope_not_accepted", 403)
    org_id = _identifier(claims.get("orgId"), "missing_org")
    record_id = _identifier(claims.get("rec"), "missing_record")
    content_rev = _identifier(claims.get("rev"), "missing_rev")
    jti = _identifier(claims.get("jti"), "missing_jti")
    pcp = claims.get("pcp")
    if isinstance(pcp, Mapping) and pcp.get("rec") not in (None, record_id):
        raise GrantRejected("record_mismatch", 403)
    if CAPS_CLAIM not in claims:
        raise GrantRejected("missing_caps", 403)
    try:
        caps = Caps.from_claim(claims[CAPS_CLAIM])
    except CapsInvalid:
        raise GrantRejected("invalid_caps", 403) from None
    return GrantClaims(org_id, record_id, content_rev, jti, caps, claims)
