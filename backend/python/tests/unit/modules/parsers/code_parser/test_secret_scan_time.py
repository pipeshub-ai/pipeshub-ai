"""Every redaction rule takes linear time, and finds what the plain patterns find."""
from __future__ import annotations

import random
import re

import pytest

from app.modules.parsers.code_parser import secret_scan
from app.modules.parsers.code_parser.secret_scan import redact_secrets
from tests.support.cpu_budget import thread_cpu

_SIZE = 512 * 1024
# CPU time, far above what a linear rule needs at this size.
_LIMIT_SECONDS = 5.0


def _fill(unit: str, tail: str = "") -> str:
    return unit * (_SIZE // len(unit)) + tail


# Long texts for each rule, each holding the literal that lets the rule run.
_LONG = {
    "private-key": [_fill("-----BEGIN " + "PRIVATE KEY-----\n"), "-----BEGIN " + _fill("PRIVATE KEY ")],
    "aws-access-key": [_fill("AKIA-"), _fill("AKIA")],
    "github-token": [_fill("ghp_-"), _fill("github_pat_-"), "github_pat_" + _fill("a")],
    "gitlab-token": [_fill("glpat-"), "glpat-" + _fill("-")],
    "slack-token": [_fill("xoxb-"), "xoxb-" + _fill("-")],
    "slack-webhook": [_fill("https://hooks.slack.com/services/T"), _fill("https://hooks.slack.com/services/Ta/B")],
    "stripe-key": [_fill("sk_live_-"), "sk_live_" + _fill("a", "_")],
    "google-api-key": [_fill("AIza-")],
    "anthropic-key": [_fill("sk-ant--")],
    "openai-key": [_fill("sk-", " T3BlbkFJ"), "sk-" + "T3BlbkFJ" + _fill("-sk")],
    "jwt": [_fill("eyJaaaaaaaaaa-"), _fill("eyJaaaaaaaaaa.eyJ-"), _fill("-eyJ", ".eyJ")],
    "url-password": [_fill("ab://u:"), "ab://u:" + _fill("<", "@"), _fill("ab://"), _fill("a.")],
    "generic-secret": [_fill("token "), "token" + _fill(" ") + "x", "token=" + _fill("a1."), "token=" + _fill("<", " "),
                       _fill("{[ ,"), _fill("token=a\n"), _fill("secret.") + ":"],
}


def test_every_rule_has_a_long_text() -> None:
    assert {kind for kind, _ in secret_scan._TOKEN_RULES} | {"url-password", "generic-secret"} == set(_LONG)


@pytest.mark.parametrize("kind", list(_LONG))
def test_a_rule_reads_a_long_text_in_time(kind: str) -> None:
    for text in _LONG[kind]:
        with thread_cpu() as cpu:
            redact_secrets(text)
        assert cpu.seconds < _LIMIT_SECONDS, f"{kind}: {text[:40]!r}"


# The rules as plain patterns: what these find must be found.
_PLAIN = {
    "private-key": r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----.*?-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----",
    "openai-key": r"\bsk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_\-]{20,}T3BlbkFJ[A-Za-z0-9_\-]{20,}",
    "jwt": r"\beyJ[A-Za-z0-9_\-]{10,}\.eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}",
}
_PIECES = {
    "private-key": ["-----BEGIN ", "-----END ", "PRIVATE KEY", " BLOCK", "-----", "RSA ", "abc\n", " ",
                    "-----BEGIN RSA " + "PRIVATE KEY-----", "-----END " + "PRIVATE KEY-----"],
    "openai-key": ["sk-", "proj-", "T3BlbkFJ", "a" * 9, "b" * 21, "-", " ", ".", "x"],
    "jwt": ["eyJ", "a" * 7, "b" * 12, ".", "-", " ", "x", ".eyJ", "eyJ" + "c" * 12, ".eyJ" + "d" * 12, "." + "e" * 12],
}


@pytest.mark.parametrize("kind", list(_PLAIN))
def test_a_linear_rule_finds_what_the_plain_pattern_finds(kind: str) -> None:
    plain = re.compile(_PLAIN[kind], re.DOTALL)
    rule = dict(secret_scan._TOKEN_RULES)[kind]
    rng = random.Random(7)
    found = 0
    for _ in range(20_000):
        text = "".join(rng.choice(_PIECES[kind]) for _ in range(rng.randint(1, 14)))
        expected, n = plain.subn("#", text)
        found += n
        assert rule.sub(lambda _m: "#", text) == expected, repr(text)
    assert found > 100, "the random texts hardly ever match, so they prove little"
