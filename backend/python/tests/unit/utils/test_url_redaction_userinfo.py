"""``redact_url`` shows no part of the user info, however its delimiters are written.

A parser ends the authority at the first ``/``, ``?`` or ``#``, so a user name or password that holds one
(raw or percent-encoded) leaves the start of the credentials where the host should be.
"""

from __future__ import annotations

import pytest

from app.utils.url_redaction import redact_url

LEAKY = [
    "https://us%2Fer:hunter2?x@host.example/v1",
    "https://us%2Fer?x@host.example/v1",
    "https://us%3Fer:hunter2@host.example/v1?x",
    "https://us%2Fer:hunter2:8080/v1",
    "https://user:hunter2?x@host.example/v1",
    "https://user:hunter2#x@10.0.0.5/v1",
    "https://user:hunter2/x@10.0.0.5/v1",
    "https://tok3n:hunter2:443@host.example/v1",
    "ftp://tok3n:hunter2:8080/v1?api_key=sk-secret-token",
]


@pytest.mark.parametrize("url", LEAKY)
def test_no_part_of_the_user_info_is_shown(url: str) -> None:
    shown = redact_url(url)
    assert not any(secret in shown for secret in ("hunter2", "tok3n", "us%2F", "us/", "sk-secret-token", "user"))


@pytest.mark.parametrize(
    ("url", "kept"),
    [
        ("https://us%2Fer:hunter2@host.example/v1", "https://host.example/v1"),
        ("https://u:p@host.example:8443/a?token=x#f", "https://host.example:8443/a"),
        ("https://10.0.0.5:8443/@user/feed", "https://10.0.0.5:8443/@user/feed"),
        ("https://medium.com/@alice/post", "https://medium.com/@alice/post"),
        ("https://[fe80::1%25eth0]:80/x", "https://[fe80::1%25eth0]:80/x"),
        ("http://[::1]/", "http://[::1]/"),
        ("https://host:/x", "https://host:/x"),
    ],
)
def test_ordinary_urls_are_unchanged(url: str, kept: str) -> None:
    assert redact_url(url) == kept
