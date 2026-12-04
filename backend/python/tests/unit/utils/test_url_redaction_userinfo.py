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
    "https://tok3n:1234?x@host.example/v1",
    "https://tok3n:1234/x@host.example/v1",
    "https://tok3n?x@host.example/v1",
    "https://tok3n#@host.example/v1",
    "https://tok3n?@[fd00::5]/",
    "https://admin:123456#@host.example/",
    "https://admin:123456?x@host.example/v1",
    "https://tok3n:1234#x@10.0.0.5/v1",
    "https://tok3n:1234?x@[fd00::5]/v1",
    "https://tok3n:1234/x@localhost",
    "ftp://tok3n:hunter2:8080/v1?api_key=sk-secret-token",
]


@pytest.mark.parametrize("url", LEAKY)
def test_no_part_of_the_user_info_is_shown(url: str) -> None:
    shown = redact_url(url)
    assert not any(secret in shown for secret in ("hunter2", "tok3n", "us%2F", "us/", "sk-secret-token", "user", "1234", "123456", "admin"))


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
        ("https://host.example:8080/a@b?x=1", "https://host.example:8080/a@b"),
        ("https://host.example:8080/@alice.smith/feed", "https://host.example:8080/@alice.smith/feed"),
        ("https://host.example:8080/p?email=a@b.com", "https://host.example:8080/p"),
        ("https://[::1]:8080/a@b.example", "https://[::1]:8080/a@b.example"),
    ],
)
def test_ordinary_urls_are_unchanged(url: str, kept: str) -> None:
    assert redact_url(url) == kept


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        ("Failed to connect to http://localhost:8080.", "Failed to connect to http://localhost:8080."),
        ("endpoints: http://10.0.0.5:9200, http://10.0.0.6:9200; retrying", "endpoints: http://10.0.0.5:9200, http://10.0.0.6:9200; retrying"),
        ("(http://host:8080) and [http://host:8080]", "(http://host:8080) and [http://host:8080]"),
        ("GET https://host.example:8443/x: 500", "GET https://host.example:8443/x: 500"),
        ("see https://u:p@host.example:8443/x?token=1.", "see https://host.example:8443/x."),
    ],
)
def test_a_url_in_prose_keeps_its_host_when_punctuation_follows(text: str, kept: str) -> None:
    from app.utils.url_redaction import redact_urls_in_text

    assert redact_urls_in_text(text) == kept


@pytest.mark.parametrize("url", ["http://host:8080.", "http://host:${PORT}/x"])
def test_a_port_that_is_not_a_number_is_not_shown(url: str) -> None:
    assert redact_url(url) == "<redacted-url>"
