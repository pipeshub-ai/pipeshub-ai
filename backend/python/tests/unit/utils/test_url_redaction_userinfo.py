"""``redact_url`` and ``redact_urls_in_text``, table-driven against the one rule in ``redact_url``'s docstring.

A browser ends the authority at the first ``/ ? # \\``; a lenient parser reads the last ``@`` of the whole
remainder as the end of the user info. If a later ``@`` could end the user info (it is not a path ``@name``
with no ``:`` before it, and not inside a ``name=value`` pair) the readings disagree about the host and the
whole URL is ``<redacted-url>``. Otherwise ``scheme://host[:port]`` and the path are shown.
"""

from __future__ import annotations

import pytest

from app.utils import url_redaction
from app.utils.log_redaction import redact_secrets_in_text
from app.utils.url_redaction import redact_url, redact_urls_in_text

REDACTED = "<redacted-url>"

# Rule 2: a later ``@`` could end the user info. Every example from the review threads is here.
DISAGREE = [
    "https://us/er:hunter2@host.example/v1",
    "https://us%2Fer:hunter2?x@host.example/v1",
    "https://us%2Fer?x@host.example/v1",
    "https://us%2Fer:hunter2:8080/v1",
    "https://user:hunter2?x@host.example/v1",
    "https://user:hunter2#x@10.0.0.5/v1",
    "https://user:hunter2/x@10.0.0.5/v1",
    "https://tok3n:1234?x@host.example/v1",
    "https://tok3n:1234/x@host.example/v1",
    "https://tok3n:1234#x@10.0.0.5/v1",
    "https://tok3n:1234?x@[fd00::5]/v1",
    "https://tok3n:1234/x@localhost",
    "https://tok3n?x@host.example/v1",
    "https://tok3n?x@host",
    "https://tok3n#@host.example/v1",
    "https://tok3n?@[fd00::5]/",
    "https://admin:123456#@host.example/",
    "https://admin:123456?x@host.example/v1",
    "https://alice@gmail.com:1234/extra@host.example/v1",
    "https://user:1234/x@my_db.local/v1",
    "https://user:1234?x@my_db.local/v1",
    "https://user:1234/x@host.example./v1",
    "https://admin:1/secret@postgres/db",
    "https://host.example:8080/a@b",
    "https://user:1234?email=a@host.example/v1",
    "https://user:8080?ssl=true@db.internal/app",
    "https://user:1234?x=@host.example/v1",
    "https://user:65536?x=1@host.example/v1",
    "https://user:1234?x%40host.example/v1",
    "https://user:1234/x%40host.example/v1",
    "https://user:1234/x%2540host.example/v1",
    "https://host.example:8080?email=a@b.com",
    "https://[fe80::1%25eth0]/x:y@host.example",
    "http://user:/=tok3n%23@localhost/v1",
    "http://user:/tok3n=@intranet/v1",
    "http://user:/&tok3n=%40@10.0.0.5/v1",
    "http://user:@tok3n?=@10.0.0.5/v1",
    "http://user:/tok3n#=@localhost/v1",
    "ftp://tok3n:hunter2:8080/v1?api_key=sk-secret-token",
]
# Rule 3: the port or host is not one, or the parsers read the authority differently.
NOT_A_HOST = [
    "http://host:8080.",
    "http://host:${PORT}/x",
    "https://b%C3%BCcher.example/",
    "https://tok3n\\@host.example/",
]
# Rule 4: both readings agree. User info before the host is dropped, and the query and fragment are not shown.
SHOWN = {
    "https://us%2Fer:hunter2@host.example/v1": "https://host.example/v1",
    "https://user:pw@host.example:8443/a?token=x#f": "https://host.example:8443/a",
    "https://user@host/repo.git": "https://host/repo.git",
    "https://tok3n:hunter2:443@host.example/v1": "https://host.example/v1",
    "https://alice@gmail.com:1234/extra": "https://gmail.com:1234/extra",
    "https://host.example:8080": "https://host.example:8080",
    "http://localhost:11434/v1": "http://localhost:11434/v1",
    "https://[fe80::1%25eth0]:80/x": "https://[fe80::1%25eth0]:80/x",
    "http://[::1]/": "http://[::1]/",
    "https://host:/x": "https://host:/x",
    # O-144: a path ``@name`` with no ``:`` before it is not a credential, and ``@`` in a value is not either.
    "https://medium.com/@alice/post": "https://medium.com/@alice/post",
    "https://a.com/x@y.com/p": "https://a.com/x@y.com/p",
    "https://[fe80::1]/@alice/a@b": "https://[fe80::1]/@alice/a@b",
    "https://host/p?email=a@b.com": "https://host/p",
    "https://host/p?email=a%40b.com": "https://host/p",
    "https://host/a%40b": "https://host/a%40b",
    "https://[fe80::1%25eth0]/@alice": "https://[fe80::1%25eth0]/@alice",
    "https://[fe80::1%25eth0]/@alice/a@b": "https://[fe80::1%25eth0]/@alice/a@b",
    "https://host/x?redirect=https://a@b": "https://host/x",
}
SECRETS = ("1234", "8080", "65536", "hunter2", "tok3n", "us%2F", "sk-secret-token", "123456", "1234", "admin", "alice", "my_db", "postgres")


@pytest.mark.parametrize("url", [*DISAGREE, *NOT_A_HOST])
def test_a_url_whose_readings_disagree_or_whose_host_is_not_one_is_redacted(url: str) -> None:
    assert redact_url(url) == REDACTED


@pytest.mark.parametrize("url", DISAGREE)
def test_no_part_of_the_user_info_is_shown(url: str) -> None:
    assert not any(secret in redact_url(url) for secret in SECRETS)


@pytest.mark.parametrize(("url", "shown"), list(SHOWN.items()))
def test_a_url_both_readings_agree_on_shows_its_host(url: str, shown: str) -> None:
    assert redact_url(url) == shown


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("Failed to connect to http://localhost:8080.", "Failed to connect to http://localhost:8080."),
        ("endpoints: http://10.0.0.5:9200, http://10.0.0.6:9200; retrying", "endpoints: http://10.0.0.5:9200, http://10.0.0.6:9200; retrying"),
        ("(http://host:8080) and [http://host:8080]", "(http://host:8080) and [http://host:8080]"),
        ("GET https://host.example:8443/x: 500", "GET https://host.example:8443/x: 500"),
        ("see https://u:p@host.example:8443/x?token=1.", "see https://host.example:8443/x."),
        # Closers are cut only when nothing in the URL opened them.
        ("see http://[::1]", "see http://[::1]"),
        ("see http://[::1].", "see http://[::1]."),
        ("see <http://[::1]>", "see <http://[::1]>"),
        ("[http://[::1]]", "[http://[::1]]"),
        ("see https://us/er:hunter2@host.example/v1.", "see <redacted-url>."),
        ("(http://10.0.0.5:9200)", "(http://10.0.0.5:9200)"),
        ("(https://host/p?token=sekret)", "(https://host/p)"),
    ],
)
def test_a_url_in_prose_keeps_its_host_when_punctuation_follows(text: str, shown: str) -> None:
    assert redact_urls_in_text(text) == shown


class _CountingSet(frozenset):
    """A set that counts membership tests: one per character the trimming loop examines."""

    tests = 0

    def __contains__(self, item: object) -> bool:
        type(self).tests += 1
        return super().__contains__(item)


@pytest.mark.parametrize("tail", ["!", "]", ".,;:!?]}>"])
def test_trimming_trailing_punctuation_does_work_linear_in_the_input(
    tail: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Counts the characters examined, not seconds: each trailing character is examined once."""
    monkeypatch.setattr(url_redaction, "_SENTENCE_PUNCTUATION", _CountingSet(".,;:!?"))
    work = {}
    for n in (1_000, 4_000):
        size = n * len(tail)
        _CountingSet.tests = 0
        url_redaction.redact_urls_in_text("http://host/" + tail * n + "x")  # ends in a letter: nothing to cut
        url_redaction.redact_urls_in_text("http://host/" + tail * n)  # all of the run is examined
        work[size] = _CountingSet.tests
    small, large = sorted(work)
    assert work[small] >= small, work  # the loop is what examines the run
    assert work[small] <= small + 4 and work[large] <= large + 4, work
    assert work[large] <= 4 * work[small] + 8, work


@pytest.mark.parametrize("url_head", ["http://h/", "http://h/?x=1"])
def test_a_run_of_at_signs_does_work_linear_in_the_input(url_head: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Counts binary searches (one per ``@`` inside a query pair), not seconds."""
    calls = 0
    real = url_redaction.bisect_left

    def counting(*args: object) -> int:
        nonlocal calls
        calls += 1
        return real(*args)  # type: ignore[arg-type]

    monkeypatch.setattr(url_redaction, "bisect_left", counting)
    work = {}
    for n in (1_000, 4_000):
        calls = 0
        redact_url(url_head + "@" * n)
        work[n] = calls
    assert work[4_000] <= 4 * work[1_000] + 8, work
    assert work[1_000] <= 3 * 1_000, work


TEXT_ENTRY_POINTS = [redact_urls_in_text, redact_secrets_in_text]


@pytest.mark.parametrize("entry", TEXT_ENTRY_POINTS, ids=lambda f: f.__name__)
@pytest.mark.parametrize("url", [u for u in DISAGREE if not u.startswith("ftp:")])
def test_every_text_entry_point_hides_what_redact_url_hides(entry, url: str) -> None:
    """The log path must not show what the URL path hides: same table, same verdict."""
    out = entry(f"GET {url} failed")
    assert not any(secret in out for secret in SECRETS), out
    assert out == f"GET {REDACTED} failed", out


@pytest.mark.parametrize("url", [u for u in DISAGREE if u.startswith("ftp:")])
def test_the_log_path_also_hides_a_non_http_url(url: str) -> None:
    assert redact_secrets_in_text(f"GET {url} failed") == f"GET {REDACTED} failed"


@pytest.mark.parametrize("entry", TEXT_ENTRY_POINTS, ids=lambda f: f.__name__)
@pytest.mark.parametrize("url", ["https://host/p?email=a@b.com", "https://medium.com/@alice/post", "http://localhost:8080/v1"])
def test_every_text_entry_point_keeps_an_ordinary_url(entry, url: str) -> None:
    assert REDACTED not in entry(f"see {url}.")


def test_the_ipv6_literal_pattern_does_not_span_an_opening_bracket() -> None:
    """A class that accepts ``[`` restarts at every bracket of a run and is quadratic in it."""
    assert url_redaction._IPV6_LITERAL.fullmatch("[a[b]") is None
    assert url_redaction._IPV6_LITERAL.fullmatch("[fe80::1%25eth0]") is not None


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        # An opener before the scheme belongs to the prose, not the URL: its closer is cut, not kept.
        ("(http://10.0.0.5:9200)", "(http://10.0.0.5:9200)"),
        ("(http://host:8080)", "(http://host:8080)"),
        ("[http://host:8080]", "[http://host:8080]"),
        ("(https://host/p?token=sekret)", "(https://host/p?token=[REDACTED])"),
        ("(see https://us/er:hunter2@host.example/v1)", "(see <redacted-url>)"),
        ("[http://[::1]:8080]", "[http://[::1]:8080]"),
    ],
)
def test_the_log_path_keeps_the_closer_of_prose_brackets_around_a_url(text: str, shown: str) -> None:
    assert redact_secrets_in_text(text) == shown


# A URL runs from its scheme to the end of its whitespace-separated word (less trailing punctuation), so a quote,
# `)` or `](` inside a password or token never ends it early and leaks the rest. O-149: no leak beats readability.
SECRET_SHAPES = [
    "'https://user:pa'SECRET@db.example/x'",
    "\"https://user:pa\"SECRET@db.example/x\"",
    "'https://user:pa'SECRET@db.example/x'.",
    "'https://u:p'x'y'SECRET@h.example/'",
    "https://user:pa'SECRET@db.example/x",
    "https://host/p?token=ab(SECRET",
    "https://host/p?token=ab](SECRET",
    "https://host/p?api_key=ab](SECRET@x",
    "https://user:ab](SECRET@host.example/x",
    "https://user:ab](SECRET@host.example/x\"",
    "[x](https://user:ab](SECRET@host.example/x)",
    "https://host/p?q=a](b&sig=SECRET",
    "https://host/p?token=[SECRET",
    "'https://host/p?token=a'SECRET'",
    "note 'https://user:it's-SECRET@host/x' end",
    '{"url":"https://example.com/cb?code=ab\\"cdSECRET","n":1}',
    "https://host/x](?token=SECRET)",
    "\"https://us\"er:SECRET@host/x\"",
    "https://us](er:SECRET@host/x",
    "https://us/er](name:SECRET@host/x",
]


@pytest.mark.parametrize("entry", TEXT_ENTRY_POINTS, ids=lambda f: f.__name__)
@pytest.mark.parametrize("text", SECRET_SHAPES)
def test_no_secret_survives_a_quote_or_a_markdown_join_inside_a_url(entry, text: str) -> None:
    assert "SECRET" not in entry(text), entry(text)
    assert "SECRET" not in entry(f"error: {text} (retry)"), entry(f"error: {text} (retry)")


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("GET HTTPS://Example.COM/Path 200", "GET HTTPS://Example.COM/Path 200"),
        ("hTtPs://u:p@Example.COM/Path", "hTtPs://Example.COM/Path"),
    ],
)
def test_the_scheme_keeps_the_case_it_was_written_in(text: str, shown: str) -> None:
    assert redact_urls_in_text(text) == shown


@pytest.mark.parametrize("entry", TEXT_ENTRY_POINTS, ids=lambda f: f.__name__)
@pytest.mark.parametrize(
    "text",
    [
        "HTTPS://us/er:hunter2@host/x",
        "Http://user:1234?email=a@host.example/v1",
        'https://us"er:hunter2@host.example/v1',
        "https://us'er:hunter2@host.example/v1",
        "https://us)er:hunter2@host.example/v1",
        'HTTP://us"er:hunter2@host.example/v1.',
    ],
)
def test_a_mixed_case_scheme_or_a_quote_in_the_user_info_does_not_hide_the_password(entry, text: str) -> None:
    assert "hunter2" not in entry(text)
    assert "1234" not in entry(text)


def _count_all_scanning(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """Counts every character the URL scan examines: the trim loop, each ``find`` and each ``url_end`` call."""
    work = {"loop": 0, "find": 0, "url_end": 0}

    class Counting(frozenset):
        def __contains__(self, item: object) -> bool:
            work["loop"] += 1
            return super().__contains__(item)

    real_find, real_end = url_redaction._find, url_redaction.url_end

    def find(text: str, needle: str, start: int) -> int:
        at = real_find(text, needle, start)
        work["find"] += (len(text) if at == -1 else at) - start + 1
        return at

    def end(url: str) -> int:
        work["url_end"] += len(url)
        return real_end(url)

    monkeypatch.setattr(url_redaction, "_SENTENCE_PUNCTUATION", Counting(".,;:!?"))
    monkeypatch.setattr(url_redaction, "_find", find)
    monkeypatch.setattr(url_redaction, "url_end", end)
    return work


SCAN_SHAPES = [
    ("http://a", ".'"), ("http://a", ")'"), ("http://a", "]\""), ("http://a", ".,;:!?]}>'\""),
    ("", "a://"), ("", "http://"), ("", "'a://]("), ("", "\"a://"), ("http://a/", "]("), ("", "x" * 40 + "://"),
]


@pytest.mark.parametrize(("head", "unit"), SCAN_SHAPES)
@pytest.mark.parametrize("entry", TEXT_ENTRY_POINTS, ids=lambda f: f.__name__)
def test_scanning_for_urls_does_work_linear_in_the_input(entry, head: str, unit: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Counts characters examined (not seconds), up to about 1 million characters: a constant number of
    passes over the text, never one per URL, quote or cut character."""
    work = _count_all_scanning(monkeypatch)
    totals = {}
    for n in (1_000, 4_000, 1_000_000 // len(unit)):
        for key in work:
            work[key] = 0
        text = head + unit * n
        entry(text)
        totals[len(text)] = sum(work.values())
    for size, examined in totals.items():
        assert examined <= 12 * size + 100, totals


def test_the_text_helper_drops_the_whole_query_even_after_a_markdown_join() -> None:
    """`redact_urls_in_text` shows no query, so a name that is no credential word cannot keep a value."""
    assert "SECRET" not in redact_urls_in_text("https://host/x](?notacred=SECRET)")
