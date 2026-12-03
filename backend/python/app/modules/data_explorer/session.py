"""Explorer sessions: short-lived grants an admin asks for, with a reason, before any read.

A grant is a token signed with a key derived from the server's JWT secret under its own label, so it is useless as a login token and a
login token is useless as a grant. It names the org, the user and the expiry; a grant presented by anyone else, or after it expired, is
refused. Nothing is stored: ending a session early is the client dropping its token.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from dataclasses import dataclass

_LABEL = b"pipeshub.data-explorer.session.v1"
_MAX_TOKEN = 1024


class SessionRefused(Exception):
    """The grant is missing, malformed, forged, expired or someone else's. The words never say which."""


@dataclass(frozen=True)
class Grant:
    org_id: str
    user_id: str
    expires_at: int
    session_id: str
    reason: str


def _key(jwt_secret: str) -> bytes:
    return hmac.new(jwt_secret.encode(), _LABEL, hashlib.sha256).digest()


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def issue(jwt_secret: str, *, org_id: str, user_id: str, minutes: int, reason: str, now: float | None = None) -> tuple[str, Grant]:
    grant = Grant(org_id, user_id, int((now or time.time()) + minutes * 60), secrets.token_urlsafe(9), reason)
    body = _b64(json.dumps({"o": grant.org_id, "u": grant.user_id, "e": grant.expires_at, "s": grant.session_id, "r": grant.reason},
                           separators=(",", ":")).encode())
    return f"{body}.{_b64(hmac.new(_key(jwt_secret), body.encode(), hashlib.sha256).digest())}", grant


def verify(jwt_secret: str, token: str | None, *, org_id: str, user_id: str, now: float | None = None) -> Grant:
    if not token or len(token) > _MAX_TOKEN or token.count(".") != 1:
        raise SessionRefused
    body, sig = token.split(".")
    try:
        good = hmac.compare_digest(_unb64(sig), hmac.new(_key(jwt_secret), body.encode(), hashlib.sha256).digest())
        claims = json.loads(_unb64(body)) if good else None
    except (ValueError, TypeError):
        raise SessionRefused from None
    if not isinstance(claims, dict):
        raise SessionRefused
    grant = Grant(claims.get("o"), claims.get("u"), claims.get("e"), claims.get("s"), claims.get("r"))
    if grant.org_id != org_id or grant.user_id != user_id or not isinstance(grant.expires_at, int) or grant.expires_at <= (now or time.time()):
        raise SessionRefused
    return grant
