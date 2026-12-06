"""How an endpoint is shown in a guard error: scheme and host only, and nothing that was a secret.

A parser ends the authority at the first ``/``, ``?`` or ``#`` and reads the last ``@`` as the end of
the user info, so each is a way for part of a password or token to be shown as the host.
"""

from __future__ import annotations

import pytest

from app.utils.aimodels import _shown
from app.utils.url_redaction import redact_url

PASSWORDS = ["hunter2", "hunter2:x", "hunter2@x", "hunter2/x", "hunter2#x", "hunter2?x",
             "hunter2%40x", "hunter2%2Fx", "hunter2%23x", "hunter2%3Fx", "hunter2%253Ax", "hunter2 x"]
TAILS = ["host.example/v1", "host.example/v1?api_key=sk-secret-token", "169.254.169.254:8080/v1#frag", "[fd00::5]:80/"]


@pytest.mark.parametrize("scheme", ["https", "http", "ftp"])
@pytest.mark.parametrize("tail", TAILS)
@pytest.mark.parametrize("password", PASSWORDS)
@pytest.mark.parametrize("user", ["user", "tok3n"])
def test_no_part_of_the_password_is_shown(scheme: str, tail: str, password: str, user: str) -> None:
    shown = _shown(f"{scheme}://{user}:{password}@{tail}")
    assert not any(secret in shown for secret in ("hunter2", "sk-secret-token", "frag", "tok3n", "8080", "v1"))


@pytest.mark.parametrize("sep", ["?", "#", "/", ":x?", ":x#"])
@pytest.mark.parametrize("tail", ["[fd00::5]/", "host.example/v1", "10.0.0.5:8443/x"])
def test_a_token_used_as_the_user_name_is_not_shown_as_the_host(sep: str, tail: str) -> None:
    assert "tok3n" not in _shown(f"https://tok3n{sep}@{tail}")


@pytest.mark.parametrize(
    "endpoint",
    [
        "ftp://tok3n:hunter2:8080/v1?api_key=sk-secret-token",
        "https://tok3n:hunter2/v1",
        "https://sk-secret-token:hunter2:443/v1",
        "https://tok3n:hunter2:8080@host.example/v1",
        "https://user:pw@tok3n:hunter2:443/v1",
        "https://tok3n:x:1:2/v1",
    ],
)
def test_a_password_after_the_first_colon_is_not_shown_as_a_host_or_port(endpoint: str) -> None:
    """urllib splits the host at the first ``:`` and reads the rest as the port."""
    assert not any(secret in _shown(endpoint) for secret in ("tok3n", "hunter2", "sk-secret-token", "8080"))


@pytest.mark.parametrize(
    ("endpoint", "shown"),
    [
        ("https://user:pw@host.example:8443/v1?api_key=k", "https://host.example"),
        ("http://localhost:11434/", "http://localhost"),
        ("https://[fd00::5]:80/x", "https://[fd00::5]"),
        ("https://10.0.0.5:8443/@user/feed", "<redacted-url>"),
        ("user:pw@host", "<redacted-url>"),
        ("not a url", "<redacted-url>"),
    ],
)
def test_shown_forms(endpoint: str, shown: str) -> None:
    assert _shown(endpoint) == repr(shown)


@pytest.mark.parametrize(
    ("url", "kept"),
    [
        # A port with a later `@` is `<redacted-url>`: `user:1234/x@host` has the same shape, so the
        # parsers disagree about the host (rule 2 in `redact_url`, tested in test_url_redaction_userinfo.py).
        ("https://10.0.0.5:8443/@user/feed", "<redacted-url>"),
        ("https://host.example:8443/@user/feed?token=abc#f", "<redacted-url>"),
        ("http://host.example/a/@b", "http://host.example/a/@b"),
        ("https://u:p@host.example:443/v1", "https://host.example:443/v1"),
    ],
)
def test_redact_url_keeps_the_host_of_an_ordinary_url_and_redacts_a_port_with_a_later_at(url: str, kept: str) -> None:
    assert redact_url(url) == kept
