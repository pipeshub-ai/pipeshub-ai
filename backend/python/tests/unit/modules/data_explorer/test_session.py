"""Explorer sessions: a grant works only for the org, user and time it was issued for, and cannot be forged or edited."""
import base64
import json

import pytest

from app.modules.data_explorer import session as s

SECRET = "jwt-secret-for-tests"
NOW = 1_800_000_000.0


def _issue(**kw: object) -> tuple[str, s.Grant]:
    args = {"org_id": "o1", "user_id": "u1", "minutes": 30, "reason": "debugging", "now": NOW, **kw}
    return s.issue(SECRET, **args)


def test_a_grant_verifies_for_its_own_org_and_user_until_it_expires() -> None:
    token, grant = _issue()
    assert grant.expires_at == int(NOW) + 1800 and grant.reason == "debugging"
    assert s.verify(SECRET, token, org_id="o1", user_id="u1", now=NOW + 1799) == grant
    with pytest.raises(s.SessionRefused):
        s.verify(SECRET, token, org_id="o1", user_id="u1", now=NOW + 1800)


@pytest.mark.parametrize(("org", "user"), [("o2", "u1"), ("o1", "u2"), ("", ""), ("o2", "u2")])
def test_another_org_or_user_is_refused(org: str, user: str) -> None:
    token, _ = _issue()
    with pytest.raises(s.SessionRefused):
        s.verify(SECRET, token, org_id=org, user_id=user, now=NOW)


def test_another_secret_or_an_edited_body_is_refused() -> None:
    token, _ = _issue()
    with pytest.raises(s.SessionRefused):
        s.verify("another-secret", token, org_id="o1", user_id="u1", now=NOW)
    body, sig = token.split(".")
    claims = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    claims["e"] += 10_000
    forged = base64.urlsafe_b64encode(json.dumps(claims, separators=(",", ":")).encode()).decode().rstrip("=")
    with pytest.raises(s.SessionRefused):
        s.verify(SECRET, f"{forged}.{sig}", org_id="o1", user_id="u1", now=NOW)


@pytest.mark.parametrize("token", [None, "", "x", "a.b.c", "....", "x" * 2000, "!!.??", "e30.AAAA"])
def test_garbage_is_refused_never_raised_otherwise(token: str | None) -> None:
    with pytest.raises(s.SessionRefused):
        s.verify(SECRET, token, org_id="o1", user_id="u1", now=NOW)


def test_a_login_token_signed_with_the_jwt_secret_is_no_grant() -> None:
    import hashlib
    import hmac

    body = base64.urlsafe_b64encode(json.dumps({"o": "o1", "u": "u1", "e": int(NOW) + 60, "s": "x", "r": "debugging"}).encode()).decode().rstrip("=")
    raw = base64.urlsafe_b64encode(hmac.new(SECRET.encode(), body.encode(), hashlib.sha256).digest()).decode().rstrip("=")
    with pytest.raises(s.SessionRefused):
        s.verify(SECRET, f"{body}.{raw}", org_id="o1", user_id="u1", now=NOW)
