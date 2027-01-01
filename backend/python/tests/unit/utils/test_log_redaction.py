"""redact_secrets_in_text and the formatters and handlers that apply it."""

import ast
import gc
import io
import json
import logging
import logging.config
import os
import re
import subprocess
import sys
import time
import traceback
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from pydantic import BaseModel, Field, ValidationError

from app.utils import log_redaction
from app.utils.log_redaction import (
    REDACTED,
    WITHHELD,
    log_safe_validation_errors,
    redact_secrets_in_text,
)
from app.utils.logger import (
    JsonFormatter,
    RedactingFormatter,
    TextFormatter,
    create_logger,
    install_log_redaction,
)
from app.utils.sensitive_names import is_credential_name, name_words

JWT = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
    "eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4ifQ."
    "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
)
PEM = (
    "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA0SENTINELpem\nabcdef\n"
    "-----END RSA PRIVATE KEY-----"
)


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("Authorization: Bearer sentinel-bearer-token", "sentinel-bearer-token"),
        ("sending bearer sentinel-bearer-token now", "sentinel-bearer-token"),
        ("Basic dXNlcjpzZW50aW5lbA== rejected", "dXNlcjpzZW50aW5lbA=="),
        (f"token is {JWT}", JWT),
        ("pat phpat_SENTINELabcdefgh1234", "phpat_SENTINELabcdefgh1234"),
        ("key sk-proj-SENTINELabcdefghijklmnop", "sk-proj-SENTINELabcdefghijklmnop"),
        ("key sk-ant-api03-SENTINELabcdefghijk", "sk-ant-api03-SENTINELabcdefghijk"),
        ("aws AKIAIOSFODNN7SENTINL", "AKIAIOSFODNN7SENTINL"),
        ("file report_sk-SENTINELabcdefghijklmnop.txt", "sk-SENTINELabcdefghijklmnop"),
        ("file report-sk-SENTINELabcdefghijklmnop.txt", "sk-SENTINELabcdefghijklmnop"),
        ("file report.sk-SENTINELabcdefghijklmnop.txt", "sk-SENTINELabcdefghijklmnop"),
        ("file backup_AKIAIOSFODNN7SENTINL.csv", "AKIAIOSFODNN7SENTINL"),
        ("password=alice_sk-2026-account-production-report:SENTINEL-pw2@host", "SENTINEL-pw2"),
        ("file out_ghp_SENTINEL0123456789abcdefghijklmnopqrstuvwx", "ghp_SENTINEL0123456789abcdefghijklmnopqrstuvwx"),
        ("slack xoxb-123456789012-SENTINELabc", "xoxb-123456789012-SENTINELabc"),
        ("google AIzaSyA-SENTINEL_0123456789abcdefghijk", "AIzaSyA-SENTINEL_0123456789abcdefghijk"),
        ("gh ghp_SENTINEL0123456789abcdefghijklmnopqrstuvwx", "ghp_SENTINEL0123456789abcdefghijklmnopqrstuvwx"),
        (f"key material {PEM} done", "SENTINELpem"),
        ("connecting to postgresql://app:SENTINELpw@db:5432/x", "SENTINELpw"),
        ("GET https://h.example.com/v1/models?key=SENTINELkey&alt=json", "SENTINELkey"),
        ("redirect 'https://h.example.com/dl?token=SENTINELtok'", "SENTINELtok"),
        ('cfg {"clientSecret": "SENTINEL-cs", "clientId": "abc"}', "SENTINEL-cs"),
        ("cfg {'password': 'SENTINEL-pw', 'user': 'bob'}", "SENTINEL-pw"),
        ("cfg {'auth': {'patToken': 'SENTINEL-pat'}}", "SENTINEL-pat"),
        ("cfg {'privateKey': 'SENTINEL-pk'}", "SENTINEL-pk"),
        ("apiKey=SENTINEL-ak other=1", "SENTINEL-ak"),
        ("Error: password=SENTINEL-nested", "SENTINEL-nested"),
        ('escaped {"password": "a\\"SENTINEL-esc"}', "SENTINEL-esc"),
        ("truncated {'password': 'SENTINEL-cut", "SENTINEL-cut"),
        ("bytes password: b'SENTINEL-bytes'", "SENTINEL-bytes"),
        ("dsn connection_string='Server=x;Password=SENTINEL-cs2'", "SENTINEL-cs2"),
        (
            "connection_string=DefaultEndpointsProtocol=https;AccountName=acct;"
            "AccountKey=SENTINELazkey0123==;EndpointSuffix=core.windows.net",
            "SENTINELazkey0123",
        ),
        (
            "conn Endpoint=sb://ns.servicebus.windows.net/;SharedAccessKeyName=Root;"
            "SharedAccessKey=SENTINELsbkey0123=",
            "SENTINELsbkey0123",
        ),
        (
            "BlobEndpoint=https://a.blob.core.windows.net/;"
            "SharedAccessSignature=sv=2022-11-02&ss=b&sp=rl&sig=SENTINELsas%2Fsig",
            "SENTINELsas",
        ),
        (
            "1 validation error for Login\npassword\n  String should have at most 4 characters "
            "[type=string_too_long, input_value='SENTINEL-iv, x]', input_type=str]",
            "SENTINEL-iv",
        ),
        ("cut off ... [type=missing, input_value={'pwd2': 'SENTINEL-ivcut", "SENTINEL-ivcut"),
    ],
)
def test_secret_is_masked(text: str, secret: str) -> None:
    redacted = redact_secrets_in_text(text)

    assert secret not in redacted
    assert REDACTED in redacted or "REDACTED" in redacted


@pytest.mark.parametrize(
    "text",
    [
        "Getting key: /services/oauth/gmail",
        "📝 set_config called for key: /services/connectors/3fa85f64-5717-4562-b3fc-2c963f66afa6/config",
        "OAuth config 3fa85f64-5717-4562-b3fc-2c963f66afa6 not found",
        "chunking each passage by keyword with basic settings",
        "Using Basic auth",
        "token_limit=4096 max_tokens: 8000 prompt_tokens=12",
        "InvalidTokenError: token has expired",
        '  File "/app/python/app/config/configuration_service.py", line 97, in get_config',
        "2026-10-18 16:43:27,879 - etcd - DEBUG - [etcd3_store.py:395] - Getting key from ETCD: /services/endpoints",
        "task-runner-abcdefghijklmnopqrstuvwxyz finished on disk-cache",
        "risk-assessment-for-the-quarterly-review.pdf and desk-booking-report-final-v2.xlsx",
        "ask-the-team-about-the-migration-plan_v3 ask_sk-",
        "GET https://h.example.com/api/v1/records?page=2&limit=50 200",
        "password=",
        "secret: [REDACTED]",
        "AccountName=acct account_id=4242424242 accountIdentifier=xy12345.eu-west-1 AccountKind=StorageV2",
        # Near-misses of the connector token shapes: words, ids, hashes and URLs that only start like one.
        "ya29 is the error code; see the secret_santa sheet and the lin_api_docs page",
        "record 3fa85f64-5717-4562-b3fc-2c963f66afa6 moved to page 1//0 of 3",
        "```\ncommit 9fceb02d0ae598e95dc970b74767f19372d61af8\nsha256 e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855\n```",
        "https://gitlab.com/help/user/profile/personal_access_tokens glpat-docs and https://www.notion.so/My-Page-1a2b3c4d5e6f",
        "ATATT is the prefix Atlassian uses; Notion's start with ntn_ and older ones with secret_",
        "mysecret_0123456789012345678901234567890123456789 and xntn_0123456789012345678901234567890123456789",
    ],
)
def test_ordinary_text_is_unchanged(text: str) -> None:
    assert redact_secrets_in_text(text) == text


def _body(n: int) -> str:
    """``n`` token characters holding no other shape's trigger (no ``gh``, ``sk-``, ``eyj``...), so each case below
    fails when its own trigger or pattern is removed."""
    return ("SENTINELqrstuvwxyz0123456789QRSTUVWXYZ" * 4)[:n]


class TestConnectorTokenShapes:
    """The tokens PipesHub's connectors hold: Google OAuth access (user and service account) and refresh, GitLab
    personal and OAuth-application, Notion current and legacy, Atlassian, Linear API and OAuth."""

    @pytest.mark.parametrize(
        ("text", "token"),
        [
            (f"Drive said: Invalid Credentials for ya29.{_body(20)}", f"ya29.{_body(20)}"),
            (f"service account ya29.c.c0{_body(18)}.{_body(20)} expired", f"ya29.c.c0{_body(18)}.{_body(20)}"),
            (f"refresh 1//0{_body(30)} failed", f"1//0{_body(30)}"),
            (f"401 for PRIVATE-TOKEN glpat-{_body(20)}", f"glpat-{_body(20)}"),
            (f"file out_glpat-{_body(20)}.json", f"glpat-{_body(20)}"),
            (f"oauth app secret gloas-{_body(64)} refused", f"gloas-{_body(64)}"),
            (f"notion ntn_{_body(46)}", f"ntn_{_body(46)}"),
            (f"integration secret_{_body(43)} is invalid", f"secret_{_body(43)}"),
            (f"jira user:ATATT3xFfGF0{_body(14)}=A1B2C3D4 refused", f"ATATT3xFfGF0{_body(14)}=A1B2C3D4"),
            (f"linear lin_api_{_body(40)}", f"lin_api_{_body(40)}"),
            (f"linear oauth lin_oauth_{_body(64)}", f"lin_oauth_{_body(64)}"),
        ],
    )
    def test_the_token_is_masked(self, text: str, token: str) -> None:
        # Exactly one trigger in the text: its own, so removing it fails this case.
        assert sum(t in text.lower() for t in log_redaction._KEY_SHAPE_TRIGGERS) == 1, text
        redacted = redact_secrets_in_text(text)
        assert token not in redacted and REDACTED in redacted

    def test_an_atlassian_tokens_checksum_tail_is_masked_too(self) -> None:
        assert redact_secrets_in_text(f"ATATT3xFfGF0{_body(14)}=A1B2C3D4 refused") == f"{REDACTED} refused"

    @pytest.mark.parametrize(
        "text",
        [
            # One character short of each minimum length.
            f"code ya29.{_body(19)} here",
            f"page 1//0{_body(29)} here",
            f"see glpat-{_body(19)} here",
            f"see ATATT{_body(19)} here",
            f"see ntn_{_body(39)} here",
            f"see secret_{_body(42)} here",
            f"see lin_api_{_body(31)} here",
            # A legacy Notion token is exactly 43 characters, and never follows `_`: hashes in paths stay.
            f"see secret_{_body(44)} here",
            "loaded /cache/secret_9fceb02d0ae598e95dc970b74767f19372d61af8.json",
            f"top_secret_{_body(43)} stays",
            # Lookalikes that touch the prefix.
            "version ya29.1.0, page 1//0abc, ticket ATATT-12, an ATATTACK",
        ],
    )
    def test_a_lookalike_is_unchanged(self, text: str) -> None:
        assert redact_secrets_in_text(text) == text


class TestEnvSecrets:
    @pytest.fixture(autouse=True)
    def _restore(self) -> Iterator[None]:
        yield
        log_redaction.refresh_env_secrets()

    def test_secret_env_values_are_masked_anywhere(self, monkeypatch) -> None:
        monkeypatch.setenv("SECRET_KEY", "SENTINEL-env-secret-key")
        monkeypatch.setenv("REDIS_PASSWORD", "SENTINELredis")
        monkeypatch.setenv("QDRANT_API_KEY", "SENTINELqdrant-api")
        log_redaction.refresh_env_secrets()

        redacted = redact_secrets_in_text(
            "redis error at redis://:SENTINELredis@x, key SENTINEL-env-secret-key, SENTINELqdrant-api"
        )

        assert "SENTINEL" not in redacted

    def test_short_and_non_secret_env_values_are_left(self, monkeypatch) -> None:
        monkeypatch.setenv("ETCD_PASSWORD", "short")
        monkeypatch.setenv("ACCESS_TOKEN_EXPIRY", "86400000s")
        monkeypatch.setenv("OAUTH_TOKEN_URL", "https://oauth.example.com/token")
        monkeypatch.setenv("HIDE_SECRET_CONFIG", "true")
        log_redaction.refresh_env_secrets()

        text = "short 86400000s https://oauth.example.com/token true"
        assert redact_secrets_in_text(text) == text


class TestLinearTime:
    """Each shape below makes a backtracking pattern quadratic or worse.

    Each shape is timed at two sizes and only the growth is held: linear work grows about 4x from n to 4n, quadratic
    work 16x. The clock is this thread's CPU time, which a loaded host's other processes do not add to, and the two
    sizes alternate so that cache or frequency changes reach both alike.
    """

    SMALL = 250_000
    LARGE = 4 * SMALL
    # Below 8x, so a quadratic pass (16x) fails while timer noise on a linear one passes.
    MAX_GROWTH = 8
    # Absorbs jitter when both runs take only a few milliseconds; a quadratic pass over a megabyte takes far longer.
    SLACK_SECONDS = 0.02
    ROUNDS = 3

    @staticmethod
    def _repeat(unit: str, size: int) -> str:
        return (unit * (size // len(unit) + 1))[:size]

    @classmethod
    def _growth(cls, redact: Callable[[str], object], make: Callable[[int], str]) -> tuple[float, float]:
        small_text, large_text = make(cls.SMALL), make(cls.LARGE)
        small = large = float("inf")
        gc_was_enabled = gc.isenabled()
        gc.disable()
        try:
            for _ in range(cls.ROUNDS):
                for text in (small_text, large_text):
                    start = time.thread_time()
                    redact(text)
                    took = time.thread_time() - start
                    if text is small_text:
                        small = min(small, took)
                    else:
                        large = min(large, took)
        finally:
            if gc_was_enabled:
                gc.enable()
        return small, large

    def _assert_linear(self, make: Callable[[int], str], redact: Callable[[str], object] = redact_secrets_in_text) -> None:
        small, large = self._growth(redact, make)
        assert large < self.MAX_GROWTH * small + self.SLACK_SECONDS, (
            f"{self.SMALL} chars took {small:.4f}s, {self.LARGE} chars {large:.4f}s"
        )

    def test_the_check_fails_a_quadratic_redactor(self) -> None:
        """The growth check keeps its power: a redactor with a quadratic term fails it, a linear one passes."""
        step = 512

        def quadratic(text: str) -> None:
            for end in range(0, len(text), step):
                text.count("\0", 0, end)

        def linear(text: str) -> None:
            for start in range(0, len(text), step):
                text.count("\0", start, start + step)

        with pytest.raises(AssertionError, match="chars took"):
            self._assert_linear(lambda n: "x" * n, redact=quadratic)
        self._assert_linear(lambda n: "x" * n, redact=linear)

    def test_one_megabyte_single_token(self) -> None:
        text = "a" * self.LARGE
        assert redact_secrets_in_text(text) == text
        self._assert_linear(lambda n: "a" * n)

    @pytest.mark.parametrize(
        ("prefix", "unit"),
        [("", "org-"), ("", "org-a"), ("", "org_"), ("", "proj-a_b-"), ("", "org-aaaa-org_("), ("org-", "a")],
    )
    def test_account_id_shapes_in_error_text(self, prefix: str, unit: str) -> None:
        self._assert_linear(lambda n: prefix + self._repeat(unit, n), log_redaction.redact_error_for_log)

    @pytest.mark.parametrize(
        "unit",
        [
            "eyJ", "eyJaaaaaaaa.", "_eyJ", "-eyJaaaaaaaa.", "sk-", "_sk-", "_xoxb-", "AKIA", "phpat_", "xoxb-", "AIza", "gh",
            "ya29.", "ya29..", "1//0", "_1//0", "glpat-", "gloas-", "ntn_", "secret_", "_secret_", "ATATT", "lin_api_",
            "lin_oauth_",
            "password=", 'password:"', "password: '", "a:", "a=", "a.", "a" * 200 + ":",
            "-----BEGIN ", "-----BEGIN PRIVATE KEY-----", "Bearer ", "Basic AAAAAAA= ",
            "https://", "://", "https://h/?" + "=" * 900 + " ", "https://u:" + "p@" * 400 + " ",
            " ", "'", '"', "\\", "input_value=", "input_value=x, input_type",
            'File "', '  File "a", line 1, in f\n    token = x\n', '  File "a", line 1, in f\n', " |", "|" * 200 + "\n",
            # Kept values (presence words, times, OAuth endpoint URLs); the URL units hold heads that would keep URLs too.
            "token_url=https://", "tokenUrl:https://a/", "token_url:https://", "token_url='https://", "token_url='https://a' ",
            "token_at=1 token_url=https://b ", "token_url=https://h/token_expires_at:1/", "token_url='https://a/tokenUrl:'",
            "refresh_token=None", "has_token=true,", "token_expires_at=1:T", "exp_" * 30 + "token=1234567 ",
        ],
    )
    def test_pathological_shapes(self, unit: str) -> None:
        self._assert_linear(lambda n: self._repeat(unit, n))

    @pytest.mark.parametrize(
        ("prefix", "fill", "suffix"),
        [
            ("sk-", "a", ""),
            ("Bearer ", "A", ""),
            ('password: "', "x", ""),
            ("", "x", "://"),
            ("https://a/?", "=", ""),
            ("-----BEGIN PRIVATE KEY-----", "A", ""),
            ("input_value=", "x", ""),
            ('token\n  File "a", line ', "1", "\n"),
            ('token\n  File "a", line ', "1", ""),
            ('token\n  File "a", line 1, in ', "f", "\n    x"),
            ('  File "a", line 1, in f\n    ', "token=", ""),
            ('  File "a", line 1, in f\n    ', "a=token=", ""),
            ("token_expires_at=", "1", ""),
            ("token_url=https://h/", "a", ""),
            ("token_url=https://h/?", "token=", ""),
            ('  File "a", line 1, in f\n    token_url = \'', "https://", ""),
        ],
    )
    def test_one_long_run_after_a_trigger(self, prefix: str, fill: str, suffix: str) -> None:
        self._assert_linear(lambda n: prefix + self._repeat(fill, n) + suffix)


def _fail_with(message: str) -> None:
    raise RuntimeError(message)


async def _fail_async(message: str) -> None:
    raise RuntimeError(message)


# Python's own layout: a frame line, then its source line indented two more.
_TB_HEAD = 'Traceback (most recent call last):\n  File "/app/python/app/x.py", line 7, in refresh\n'


class TestTracebackSourceLines:
    """A traceback's source lines are code read from a source file, so a
    credential-named assignment there is masked only when it is a literal."""

    @pytest.mark.parametrize(
        "source",
        [
            "token_data = await self._make_token_request(data)",
            "new_token = await oauth_provider.refresh_access_token(refresh_token)",
            "password = await vault.get(name)",
            "secret = get_secret(name)",
            'secret = self.config["x"]',
            "access_token = token.access_token",
            'refresh_token = creds.get("refresh_token")',
            "token = None",
            "token_data = yield from x",
            "if token == expected:",
            "token_data: dict = {}",
            "password=password,",
            'return {"access_token": access_token, "expires_in": 3600}',
            "def refresh(self, token: str) -> None:",
            'secret_stack = "".join(parts)',
        ],
    )
    def test_source_line_is_kept(self, source: str) -> None:
        text = f"{_TB_HEAD}    {source}\n    ^^^^^\nRuntimeError: password=SENTINEL-msg"

        out = redact_secrets_in_text(text)

        assert f"\n    {source}\n" in out
        assert "SENTINEL-msg" not in out

    def test_exception_group_source_line_is_kept(self) -> None:
        text = (
            "  + Exception Group Traceback (most recent call last):\n"
            '  |   File "/app/python/app/x.py", line 8, in group\n'
            "  |     async with asyncio.TaskGroup() as tg:\n"
            "  | ExceptionGroup: unhandled errors in a TaskGroup (1 sub-exception)\n"
            "  +-+---------------- 1 ----------------\n"
            "    | Traceback (most recent call last):\n"
            '    |   File "/app/python/app/x.py", line 5, in refresh\n'
            "    |     token_data = await self._make_token_request(data)\n"
            "    |                  ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^\n"
            "    | RuntimeError: token=SENTINEL-group\n"
            "    +------------------------------------"
        )

        out = redact_secrets_in_text(text)

        assert "    |     token_data = await self._make_token_request(data)\n" in out
        assert "SENTINEL-group" not in out

    @pytest.mark.parametrize(
        "text",
        [
            # The exception line, also after a frame whose source is unavailable.
            f"{_TB_HEAD}    x = 1\nRuntimeError: password=SENTINEL-a",
            '  File "<generated>", line 2, in f\nRuntimeError: password=SENTINEL-a',
            # A message line under an exception line, or not indented as a source line.
            f"{_TB_HEAD}    x = 1\nValueError: bad\n    token=SENTINEL-a",
            '  File "/a.py", line 2, in f\n  token=SENTINEL-a',
            '  File "/a.py", line 2, in f\n\ttoken=SENTINEL-a',
            # Inside an exception group: same gutter, not two further spaces.
            '    |   File "/a.py", line 5, in f\n    | RuntimeError: token=SENTINEL-a',
            # The frame line itself, and a chained exception's message.
            '  File "/a.py", line 2, in f password=SENTINEL-a\n    x = 1',
            f"{_TB_HEAD}    x = 1\nKeyError: 'a'\n\nDuring handling of the above exception, another exception "
            "occurred:\n\nRuntimeError: secret: SENTINEL-a",
            # A SyntaxError's frame has no `, in`: the line under it is the parsed input.
            '  File "<unknown>", line 1\n    password=SENTINEL-a extra\n    ^\nSyntaxError: invalid syntax',
            # Literals on a source line: hard-coded, a captured local, or under a fake frame.
            f'{_TB_HEAD}    client = dict(password="SENTINEL-a")\nRuntimeError: x',
            f"{_TB_HEAD}    secret = b'SENTINEL-a'\nRuntimeError: x",
            "  File \"<generated>\", line 2, in g\n    password = 'SENTINEL-a'\nRuntimeError: x",
            '  File "x", line 1, in f\n    password="SENTINEL-a"',
            '  File "x", line 1, in f\r\n    password="SENTINEL-a"',
            # A pair inside a string or a comment on a source line is text, not code.
            f'{_TB_HEAD}    conn = connect("dbname=app user=app password=SENTINEL-a")\nRuntimeError: x',
            f'{_TB_HEAD}    q = "client_secret=SENTINEL-a&x=%s" % x\nRuntimeError: x',
            f"{_TB_HEAD}    hdr = 'X-Api-Key: SENTINEL-a'\nRuntimeError: x",
            f"{_TB_HEAD}    s = 'token=SENTINEL-a'\nRuntimeError: x",
            f'{_TB_HEAD}    url = f"a?x=1&token=SENTINEL-a"\nRuntimeError: x',
            f"{_TB_HEAD}    t = get()  # token=SENTINEL-a old\nRuntimeError: x",
            # Code-shaped text outside a traceback is indistinguishable from a pair.
            "    token = SENTINEL-a",
        ],
    )
    def test_everything_else_in_a_traceback_is_still_redacted(self, text: str) -> None:
        assert "SENTINEL-a" not in redact_secrets_in_text(text)

    def test_key_shapes_on_a_source_line_are_still_redacted(self) -> None:
        text = f"{_TB_HEAD}    client = OpenAI(api_key=key or sk-proj-SENTINELabcdefghijklmnop)\nRuntimeError: x"

        assert "SENTINELabcdefghijklmnop" not in redact_secrets_in_text(text)

    def test_formatted_traceback_keeps_the_failing_line(self) -> None:
        message = "upstream said password=" + "SENTINEL-real"
        try:
            token_data = _fail_with(message)  # noqa: F841
        except RuntimeError:
            record = _record("refresh failed", exc_info=sys.exc_info())

        out = RedactingFormatter("%(message)s").format(record)

        assert "    token_data = _fail_with(message)  # noqa: F841\n" in out
        assert "SENTINEL-real" not in out

    def test_formatted_traceback_keeps_await(self) -> None:
        message = "upstream said token=" + "SENTINEL-await"

        async def refresh() -> None:
            token_data = await _fail_async(message)  # noqa: F841

        coro = refresh()
        try:
            coro.send(None)
        except RuntimeError:
            record = _record("refresh failed", exc_info=sys.exc_info())

        out = RedactingFormatter("%(message)s").format(record)

        assert "    token_data = await _fail_async(message)  # noqa: F841\n" in out
        assert "SENTINEL-await" not in out

    def test_stack_info_keeps_the_calling_line(self) -> None:
        record = _record("checkpoint")
        # The credential-named variable is what puts its own line through the pair pass.
        secret_stack = "".join(traceback.format_stack())
        record.stack_info = f"Stack (most recent call last):\n{secret_stack}"

        out = RedactingFormatter("%(message)s").format(record)

        assert '    secret_stack = "".join(traceback.format_stack())\n' in out

    def test_a_hard_coded_pair_in_a_raise_message_is_still_redacted(self) -> None:
        try:
            raise RuntimeError("token=SENTINEL-raise")
        except RuntimeError:
            record = _record("refresh failed", exc_info=sys.exc_info())

        out = RedactingFormatter("%(message)s").format(record)

        assert '    raise RuntimeError("token=[REDACTED]")\n' in out
        assert "SENTINEL-raise" not in out

    @pytest.mark.parametrize("chained", [False, True])
    def test_syntax_error_input_is_still_redacted(self, chained: bool) -> None:
        stored = "{'password': 'SENTINEL-syntax', broken"
        try:
            try:
                ast.literal_eval(stored)
            except SyntaxError as err:
                if not chained:
                    raise
                raise ValueError("stored config is not a literal") from err
        except (SyntaxError, ValueError):
            record = _record("config unreadable", exc_info=sys.exc_info())

        out = RedactingFormatter("%(message)s").format(record)

        assert "SyntaxError" in out
        assert "SENTINEL-syntax" not in out

    def test_captured_locals_of_a_frame_without_source_are_still_redacted(self) -> None:
        code = compile("def g():\n    password = 'SENTINEL-local'\n    1 / 0\n", "<generated>", "exec")
        scope: dict = {}
        exec(code, scope)
        try:
            scope["g"]()
        except ZeroDivisionError as exc:
            text = "".join(traceback.TracebackException.from_exception(exc, capture_locals=True).format())

        assert "    password = 'SENTINEL-local'" in text
        assert "SENTINEL-local" not in redact_secrets_in_text(text)


_SECRET = "SENTINEL-f12"
_OAUTH_CALLBACK = (
    "OAuth token exchange completed for instance c-1 (connector_type: GMAIL). "
    "Token details - has_access_token: True, has_refresh_token: True, token_type: Bearer, expires_in: 3599, "
    "refresh_token_expires_in: 7776000, scope: openid email, has_id_token: False, uid: None, "
    "created_at: 2026-11-08 10:00:00"
)


class TestNonSecretValues:
    """Under a credential name, a value that says whether a credential exists,
    when it expires, or where an OAuth endpoint is, is not a secret."""

    @pytest.mark.parametrize(
        "text",
        [
            _OAUTH_CALLBACK,
            "Missing OAuth client credentials (client_id: True, client_secret: False).",
            "delegated Graph client (tenant=common, access_token=present, refresh_token=missing, expires_at=1730000000)",
            "refresh_token=None",
            "access_token=MISSING",
            "has_refresh_token=True",
            "password_changed=False",
            "token: undefined",
            '"refresh_token": null',
            '{"has_refresh_token": true}',
            "token_expires_at=1730000000",
            "refresh_token_expires_at=1730000000000",
            "token_expires_at=1730000000.123",
            "token_expires_at=2026-11-08T10:00:00+00:00",
            "token_expires_at=2026-11-08 10:00:00",
            "client_secret_expires_at=1762600000",
            "refreshed_token_expires_at=1730000000",
            "tokenIssuedAt: 1730000000",
            "refresh_token_expires_in: 7776000",
            "existing_token_expire_in_seconds=7776000",
            "{'token_expires_at': '1730000000'}",
            "token_url=https://oauth2.googleapis.com/token",
            "token_uri: https://oauth2.googleapis.com/token",
            "token_endpoint=https://h.example.com:8443/oauth/token",
            "tokenEndpoint: https://h.example.com/oauth/token",
            "authorization_url=https://accounts.google.com/o/oauth2/v2/auth",
            "authorization_endpoint=https://h.example.com/authorize",
            "TOKEN_URL=HTTPS://OAUTH2.GOOGLEAPIS.COM/TOKEN",
            "{'tokenUrl': 'https://login.microsoftonline.com/common/oauth2/v2.0/token', 'clientId': 'abc'}",
        ],
    )
    def test_value_that_describes_a_credential_is_kept(self, text: str) -> None:
        assert redact_secrets_in_text(text) == text

    def test_a_label_still_swallows_the_pair_after_it(self) -> None:
        text = "Current credentials: access_token=MISSING, refresh_token=None"

        assert redact_secrets_in_text(text) == f"Current credentials: {REDACTED}, refresh_token=None"

    @pytest.mark.parametrize(
        ("text", "secret"),
        [
            (f"refresh_token=1//0g{_SECRET}", _SECRET),
            (f"{{'refresh_token': '1//0g{_SECRET}'}}", _SECRET),
            (f'"refresh_token": "{_SECRET}"', _SECRET),
            (f"has_token: Bearer {_SECRET}", _SECRET),
            (f"client_secret: GOCSPX-{_SECRET}", _SECRET),
            ("password=changeme", "changeme"),
            # Presence words count only bare and whole.
            ("refresh_token='None'", "None"),
            ('"refresh_token": "null"', "null"),
            ("refresh_token=b'None'", "None"),
            (f"refresh_token=None_{_SECRET}", _SECRET),
            (f"refresh_token=None.{_SECRET}", _SECRET),
            (f"refresh_token=None-{_SECRET}", _SECRET),
            (f"refresh_token=None:{_SECRET}", _SECRET),
            (f"refresh_token=None/{_SECRET}", _SECRET),
            (f"has_refresh_token=True{_SECRET}", _SECRET),
            # A long number is a time only under a name that says so, after its last time word.
            ("password=73915528", "73915528"),
            ("token=1730000000", "1730000000"),
            ("access_token=1730000000.5", "1730000000.5"),
            ("token_in=12345678901", "12345678901"),
            ("updated_password=73915528", "73915528"),
            ("issued_token=84736251", "84736251"),
            ("refreshed_token=1730000000", "1730000000"),
            ("created_secret=1234-5678-9012", "1234-5678-9012"),
            ("exp_token=73915528", "73915528"),
            (f"token_expires_at={_SECRET}", _SECRET),
            (f"token_expires_at=1730000000{_SECRET}", _SECRET),
            # A URL is kept only under an OAuth endpoint name, as http(s) scheme, host and path.
            (f"token_url=https://h.example.com/t?refresh_token={_SECRET}", _SECRET),
            (f"token_url=https://h.example.com/t?auth={_SECRET}", _SECRET),
            (f"token_url=https://h.example.com/t?jwt={_SECRET}", _SECRET),
            (f"token_url=https://h.example.com/t#access_token={_SECRET}", _SECRET),
            (f"token_url=https://app:{_SECRET}@h.example.com/t", _SECRET),
            (f"token_url=https://h.example.com/t%3Ftoken%3D{_SECRET}", _SECRET),
            (f"token_url='https://h.example.com/t?x={_SECRET}'", _SECRET),
            (f"token_url=/x/{_SECRET}", _SECRET),
            (f"token_url=redis://{_SECRET}", _SECRET),
            (f"token_url=x://{_SECRET}", _SECRET),
            (f"token_url={_SECRET}://h", _SECRET),
            (f"token_url=javascript://{_SECRET}/x", _SECRET),
            (f"secret_url=https://hooks.slack.com/services/T/B/{_SECRET}", _SECRET),
            (f"password_reset_url=https://app.example.com/reset/{_SECRET}", _SECRET),
            (f"api_key_url=https://h.example.com/k/{_SECRET}", _SECRET),
            (f"webhook_secret_url=https://h.example.com/{_SECRET}", _SECRET),
            (f"reset_token_url=https://app.example.com/reset/{_SECRET}", _SECRET),
            (f"webhook_token_url=https://hooks.slack.com/services/T/B/{_SECRET}", _SECRET),
            (f"slack_token_endpoint=https://h.example.com/{_SECRET}", _SECRET),
            (f"secret_token_url=https://h.example.com/{_SECRET}", _SECRET),
            (f"token_url_secret=https://h.example.com/{_SECRET}", _SECRET),
            (f"oauth.tokenUrl=https://h.example.com/{_SECRET}", _SECRET),
            (f"connection_string=postgresql://app:{_SECRET}@db/x", _SECRET),
            # The later passes, and the pair rule itself, still apply inside a kept URL.
            ("token_url=https://h.example.com/sk-proj-SENTINELabcdefghijklmnop/t", "sk-proj-SENTINELabcdefghijklmnop"),
            (f"token_url=https://h.example.com/{JWT}", JWT),
            (f"token_url=https://h.example.com/password:{_SECRET}", _SECRET),
            (f"token_url=https://h.example.com/t,client_secret={_SECRET}", _SECRET),
            (f"token_url=https://h.example.com/t;client_secret={_SECRET}", _SECRET),
            (f"token_url=https://h.example.com/t,client_secret={_SECRET}&x=1", _SECRET),
            # The characters of _PUBLIC_URL's class that a secret can hide behind, one per row: dropping one must fail its row.
            (f"token_url=https://{_SECRET}@h/t", _SECRET),
            (f"token_url=https://h/t#{_SECRET}", _SECRET),
            (f"token_url=https://h/t%3Fauth%3D{_SECRET}", _SECRET),
            (f'{{"token_url": "https://h/t?auth={_SECRET}"}}', _SECRET),
            (f"token_url=https://h/t/auth={_SECRET}", _SECRET),
            (f"token_url=https://h/t?{_SECRET}", _SECRET),
            (f"token_url=https://h/t\\x3fauth\\x3d{_SECRET}", _SECRET),      # an escaped query
            # The endpoint names are exact: a refresh or access token's own URL can hold the token.
            (f"refresh_token_url=https://h/{_SECRET}", _SECRET),
            (f"access_token_url=https://h/{_SECRET}", _SECRET),
        ],
    )
    def test_credential_is_still_masked(self, text: str, secret: str) -> None:
        out = redact_secrets_in_text(text)

        assert secret not in out
        assert "REDACTED" in out

    @pytest.mark.parametrize(
        "source", ['token_url = "https://oauth2.googleapis.com/token"', 'refresh_token_expires_in = "7776000"'],
    )
    def test_source_line_literal_is_kept(self, source: str) -> None:
        text = f"{_TB_HEAD}    {source}\nRuntimeError: refresh failed"

        assert redact_secrets_in_text(text) == text

    @pytest.mark.parametrize(("source", "secret"), [('updated_password = "73915528"', "73915528"), ('password = "None"', "None")])
    def test_source_line_literal_is_still_masked(self, source: str, secret: str) -> None:
        out = redact_secrets_in_text(f"{_TB_HEAD}    {source}\nRuntimeError: refresh failed")

        assert secret not in out
        assert REDACTED in out

    def test_text_and_json_lines_keep_the_description_and_mask_the_token(self) -> None:
        record = _record(f"{_OAUTH_CALLBACK}, refresh_token={_SECRET}")

        text = TextFormatter("%(message)s").format(record)
        message = json.loads(JsonFormatter().format(record))["message"]

        for out in (text, message):
            assert out == f"{_OAUTH_CALLBACK}, refresh_token={REDACTED}"

    def test_text_fields_keep_booleans_and_times(self) -> None:
        record = _record("oauth.callback")
        record.has_refresh_token = True
        record.token_expires_at = 1730000000

        out = TextFormatter("%(message)s").format(record)

        assert out == "oauth.callback | has_refresh_token=true token_expires_at=1730000000"


class TestPydanticValidationErrors:
    class _Login(BaseModel):
        username: str
        password: str = Field(max_length=4)

    def test_str_of_a_validation_error_is_redacted_by_the_formatter(self) -> None:
        with pytest.raises(ValidationError) as exc_info:
            self._Login(username="bob", password="SENTINEL-pydantic-pw")
        assert "SENTINEL-pydantic-pw" in str(exc_info.value)

        out = RedactingFormatter("%(message)s").format(_record("invalid: %s", exc_info.value))

        assert "SENTINEL-pydantic-pw" not in out
        assert "password" in out
        assert "string_too_long" in out

    def test_log_safe_errors_keep_where_and_why_but_not_the_input(self) -> None:
        with pytest.raises(ValidationError) as exc_info:
            self._Login(username="bob", password="SENTINEL-pydantic-pw")

        safe = log_safe_validation_errors(exc_info.value.errors())

        assert safe == [{
            "type": "string_too_long",
            "loc": ("password",),
            "msg": "String should have at most 4 characters",
            "url": exc_info.value.errors()[0]["url"],
        }]


def _record(msg: str, *args, exc_info=None) -> logging.LogRecord:
    return logging.LogRecord("svc", logging.ERROR, __file__, 1, msg, args, exc_info)


class TestFormatters:
    def test_percent_args_are_redacted(self) -> None:
        out = RedactingFormatter("%(message)s").format(_record("password=%s", "SENTINEL-arg"))
        assert out == f"password={REDACTED}"

    def test_traceback_is_redacted(self) -> None:
        try:
            raise RuntimeError("upstream said Authorization: Bearer SENTINEL-tb")
        except RuntimeError:
            record = _record("call failed", exc_info=sys.exc_info())

        out = RedactingFormatter("%(message)s").format(record)

        assert "Traceback" in out
        assert "SENTINEL-tb" not in out


class TestInstallation:
    def test_create_logger_handlers_redact(self) -> None:
        logger = create_logger("test_log_redaction_service")
        try:
            assert logger.handlers
            # By attribute: tests that reload app.utils.logger leave new formatter classes behind.
            assert all(getattr(h.formatter, "_pipeshub_redacting", False) for h in logger.handlers)
        finally:
            for handler in logger.handlers:
                handler.close()
            logger.handlers.clear()

    def test_root_console_handler_redacts(self) -> None:
        # A fresh interpreter: under pytest the root logger already has
        # handlers, so the module adds no console handler of its own.
        backend = Path(__file__).resolve().parents[3]
        code = (
            "import logging, app.utils.logger; "
            "logging.getLogger('app.x').warning('password=%s', 'SENTINEL-basic')"
        )
        env = {**os.environ, "PYTHONPATH": str(backend)}
        result = subprocess.run(
            [sys.executable, "-c", code], cwd=backend, env=env, capture_output=True, text=True, timeout=60,
        )
        assert result.returncode == 0, result.stderr
        assert "password=" in result.stdout
        assert "SENTINEL-basic" not in result.stdout + result.stderr

    def test_a_module_logger_reaches_the_root_handler_redacted(self) -> None:
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        root = logging.getLogger()
        root.addHandler(handler)
        try:
            install_log_redaction()
            logging.getLogger("app.api.routes.parsing").error("apiKey=%s", "SENTINEL-root")
        finally:
            root.removeHandler(handler)
        assert "SENTINEL-root" not in stream.getvalue()
        assert "apiKey=" in stream.getvalue()

    def test_uvicorn_handlers_redact_after_uvicorn_configures_logging(self) -> None:
        from uvicorn.config import LOGGING_CONFIG

        names = ("uvicorn", "uvicorn.error", "uvicorn.access")
        saved = {n: (logging.getLogger(n).handlers[:], logging.getLogger(n).level) for n in names}
        stream = io.StringIO()
        try:
            logging.config.dictConfig(LOGGING_CONFIG)
            for name in ("uvicorn", "uvicorn.access"):
                for handler in logging.getLogger(name).handlers:
                    handler.setStream(stream)

            install_log_redaction()
            install_log_redaction()

            for name in ("uvicorn", "uvicorn.access"):
                handlers = logging.getLogger(name).handlers
                assert handlers
                assert all(getattr(h.formatter, "_pipeshub_redacting", False) for h in handlers)
                assert all(not getattr(getattr(h.formatter, "inner", None), "_pipeshub_redacting", False) for h in handlers)
            logging.getLogger("uvicorn.error").error("bad header Authorization: Bearer SENTINEL-uv")
            logging.getLogger("uvicorn.access").info(
                '%s - "%s %s HTTP/%s" %d', "1.2.3.4", "GET", "/x?api_key=SENTINEL-acc", "1.1", 200
            )
        finally:
            for name, (handlers, level) in saved.items():
                logger = logging.getLogger(name)
                logger.handlers[:] = handlers
                logger.setLevel(level)
        out = stream.getvalue()
        assert "GET /x" in out
        assert "SENTINEL" not in out


def test_every_service_installs_redaction_at_startup() -> None:
    """uvicorn replaces its handlers after app.utils.logger is imported, so
    each service's lifespan must install redaction again."""
    app_dir = Path(__file__).resolve().parents[3] / "app"
    # A service that serves through app.utils.uvicorn_launcher calls run_uvicorn rather than uvicorn.run itself.
    mains = sorted(p for p in app_dir.glob("*_main.py") if re.search(r"uvicorn\.run\(|run_uvicorn\(", p.read_text()))
    assert len(mains) >= 8
    for path in mains:
        tree = ast.parse(path.read_text())
        lifespans = [n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name in ("lifespan", "_start_service")]
        assert lifespans, path.name
        calls = {
            c.func.id
            for lifespan in lifespans
            for c in ast.walk(lifespan)
            if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)
        }
        assert "install_log_redaction" in calls, path.name


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("AccountKey", True),
        ("account_key", True),
        ("SharedAccessKey", True),
        ("SharedAccessSignature", True),
        ("AccountName", False),
        ("account_id", False),
        ("accountIdentifier", False),
        ("AccountKind", False),
        ("serviceAccountJson", True),
        ("awsAccessSecretKey", True),
        ("identityForwardingServiceApiKey", True),
    ],
)
def test_account_key_is_a_credential_name(name: str, expected: bool) -> None:
    assert is_credential_name(name) is expected


@pytest.mark.parametrize(
    "name",
    [
        "CONNECTION_STRING", "ConnectionString", "connection-string", "dbConnectionString", "MongoDBConnectionString",
        "PASSPHRASE", "sshKeyPassphrase", "SMTPPassphrase", "serviceAccountJSON", "SERVICE_ACCOUNT_JSON",
        "gcpServiceAccountJson", "service-account-json", "GCPServiceAccountJSON", "serviceAccountKey", "DBPassword",
        "AWSAccessKey", "AWSSecretKey", "awsSecretAccessKey", "privateKeyPem", "apiKey", "API_KEY", "x-api-key",
    ],
)
def test_credential_names_are_found_whatever_their_spelling(name: str) -> None:
    """Snake, kebab, camel, upper case, and an acronym glued to the credential word."""
    assert is_credential_name(name) is True


def test_a_very_long_upper_case_name_is_split_without_looking_back() -> None:
    """A run of capitals before a capitalised word is split at one character, so the cost stays linear."""
    assert name_words("A" * 100_000 + "Key") == ["a" * 100_000, "key"]
    assert is_credential_name("A" * 100_000) is False


@pytest.mark.parametrize("name", ["account", "accountId", "serviceAccountEmail", "jsonBody", "connection", "keyCount"])
def test_names_that_only_look_like_credentials_stay_readable(name: str) -> None:
    assert is_credential_name(name) is False


class TestRedactErrorForLog:
    """Provider error text on its way to a log line (app.utils.log_redaction.redact_error_for_log)."""

    @pytest.mark.parametrize("ours", [
        'File "/app/python/app/core/org_context.py", line 3',
        "KeyError: org_id_hash",
        "org_context_missing site=x",
        "account_service.get_user failed",
        "org-abcdef failed",
        "org_context1.py",
        "org-a1b2(x)",
        "proj_" + "a" * 20,
        "org-abcd\u0663",
    ])
    def test_our_own_names_survive(self, ours: str) -> None:
        from app.utils.log_redaction import redact_error_for_log

        assert redact_error_for_log(ours) == ours

    @pytest.mark.parametrize("provider_id", ["org-AbCd1234", "proj_abc123XYZ", "acct-9f8e7d"])
    def test_provider_account_ids_are_masked(self, provider_id: str) -> None:
        from app.utils.log_redaction import redact_error_for_log

        assert redact_error_for_log(f"quota for {provider_id} exceeded") == "quota for [redacted] exceeded"

    @pytest.mark.parametrize(("text", "expected"), [
        # The digit counts even past where `(?!\.py|\()` ends the match.
        ("org-abcd-1(", "[redacted]1("),
        ("account-x-org-1234", "[redacted]"),
        ("org-aaaa-org_x1 org-bbbb", "[redacted] org-bbbb"),
    ])
    def test_digit_anywhere_in_the_id_masks_it(self, text: str, expected: str) -> None:
        from app.utils.log_redaction import redact_error_for_log

        assert redact_error_for_log(text) == expected

    def test_urls_and_keys_masked_and_capped(self) -> None:
        from app.utils.log_redaction import redact_error_for_log

        out = redact_error_for_log("GET https://gen.example/v1?key=AIzaSyA1234567890abcdefghijklmnopqrstuv failed" + "x" * 2000)
        assert out.startswith("GET [url] failed") and "AIza" not in out and len(out) == 1000


class TestRedactValues:
    def test_overlapping_values_are_masked_as_one(self) -> None:
        from app.utils.log_redaction import redact_values

        long_key = "123q7Rz2mXv9LpT4wKsN3bY"
        masked = redact_values("key abc123q7Rz2mXv9LpT4wKsN3bY refused", ("abc123", long_key))

        assert masked == "key [REDACTED] refused"

    @pytest.mark.parametrize(("value", "in_url"), [
        ("q7Rz2mXv9L?pT4w KsN3bY", "q7Rz2mXv9L%3FpT4w%20KsN3bY"),
        ("q7Rz2mXv9L?pT4w KsN3bY", "q7Rz2mXv9L%3fpT4w%20KsN3bY"),
        ("q7Rz2mXv9L?pT4w+KsN3bY", "q7Rz2mXv9L%3FpT4w+KsN3bY"),
        ("q7Rz2mXv9L?pT4w KsN3bY", "q7Rz2mXv9L%3FpT4w+KsN3bY"),  # a form writes a space as `+`
        ("q7Rz2mXv9L?pT4w+KsN3bY", "q7Rz2mXv9L%3FpT4w%2BKsN3bY"),
        ("q7Rz2mXv9L/pT4w?KsN3bY", "q7Rz2mXv9L%2fpT4w%3FKsN3bY"),  # hex case mixed within the value
        ("q7Rz2mXv9L?pT4w[KsN3bY", "q7Rz2mXv9L%3FpT4w[KsN3bY"),
        ("q7Rz2mXv9L%?pT4wKsN3bY", "q7Rz2mXv9L%%3FpT4wKsN3bY"),
        ("pässwörd-q7Rz2mXv9L", "p%C3%A4ssw%c3%b6rd-q7Rz2mXv9L"),
        ("q7Rz2m%41Xv9L?pT4wKsN3bY", "q7Rz2m%41Xv9L%3FpT4wKsN3bY"),  # the value holds an escape itself
        ("q7Rz2m%41Xv9L?pT4wKsN3bY", "q7Rz2m%2541Xv9L%3FpT4wKsN3bY"),
        ("q7Rz%41mXv%42LpT4wKsN3bY", "q7Rz%2541mXv%42LpT4wKsN3bY"),  # one of its own escapes encoded, one not
        ("a%41b%42c%43d%44e%45f", "a%41b%42c%2543d%44e%45f"),  # past four of them, still each its own way
        ("q7Rz%2541mXv%42Lp%43T4%44wK%45sN3bY", "q7Rz%2541mXv%2542Lp%43T4%44wK%45sN3bY"),  # `%2541` in the value
        ("q7Rz%2541mXv%42Lp%43T4%44wK%45sN3bY", "q7Rz%252541mXv%2542Lp%2543T4%2544wK%2545sN3bY"),  # all of it quoted
        ("q7Rz9%9%41|?ZX", "q7Rz9%259A%7C%3FZX"),  # a server decoded it, then quoted the `%` it left
    ])
    def test_a_value_a_url_holds_percent_encoded_is_masked(self, value: str, in_url: str) -> None:
        from app.utils.log_redaction import redact_values

        masked = redact_values(f"no access to https://mcp.example.com/keys/{in_url}/mcp", (value,))

        assert masked == "no access to https://mcp.example.com/keys/[REDACTED]/mcp"

    @pytest.mark.parametrize(("text", "value", "expected"), [
        # Occurrences that overlap.
        ("%61%62%63%61%62%63%61%62%63", "abc%61bc", "[REDACTED]"),
        ("abcd%61bcd%61", "abcd%61", "[REDACTED]"),
        ("abaX%61%62%61%58%61%62%61", "aba%58aba", "[REDACTED]"),
        # A server that decoded the value before it echoed it, or wrote its space as `+`.
        ("secret+key", "secret%20key", "[REDACTED]"),
        ("hello+world+token", "hello%20world%20token", "[REDACTED]"),
        ("q7Rz2mAXv9L%3F", "q7Rz2m%41Xv9L?", "[REDACTED]"),
        # A form under 4 characters only where the text spelled it with an escape.
        ("rejected x%6B%39zy", "%6B9z", "rejected x[REDACTED]y"),
        ("the table is invalid %20", "a%62", "the table is invalid %20"),
        ("the table is invalid", "a%62", "the table is invalid"),
        # A text with no escape at all still holds a value a server decoded.
        ("rejected q7RzAmXv9L", "q7Rz%41mXv9L", "rejected [REDACTED]"),
        ("q7Rz2mAXv9L?", "q7Rz2m%41Xv9L?", "[REDACTED]"),
        ("secret key", "secret%20key", "[REDACTED]"),
        # Counted by escapes, not by width: `界` is three bytes and one character.
        ("rejected 界界%78", "界界x", "rejected [REDACTED]"),
        # Decoded once by the server, with a `%` left that a decoded view would read as an escape.
        ("invalid token abc%9AdefXYZ12", "abc%9%41defXYZ12", "invalid token [REDACTED]"),
        ("q7Rz9%9A|?ZX", "q7Rz9%9%41|?ZX", "[REDACTED]"),
        # Each escape encoded a different number of times.
        ("rejected q7Rz%252541%2541", "q7Rz%2541%2541", "rejected [REDACTED]"),
        ("rejected q7Rz%2541%252541", "q7Rz%2541%2541", "rejected [REDACTED]"),
        ("rejected q7Rz%2541%252541%25252541", "q7Rz%2541%2541%2541", "rejected [REDACTED]"),
        ("rejected q7Rz%252541%2542%43%44%45", "q7Rz%2541%42%43%44%45", "rejected [REDACTED]"),
        # The characters of an escape encoded themselves: `%25%32%35%34%31` is `%2541`.
        ("rejected q7Rz%25%32%35%34%31%252541", "q7Rz%2541%2541", "rejected [REDACTED]"),
        (
            "rejected q7Rz%25%32%35%34%31%252541%42%43%44", "q7Rz%2541%2541%42%43%44", "rejected [REDACTED]",
        ),
        ("rejected q7Rz%252541mXv9L%3FKsN3bY", "q7Rz%2541mXv9L?KsN3bY", "rejected [REDACTED]"),
        # A `+` of the value read as a space by the server.
        ("secret key", "secret+key", "[REDACTED]"),
        ("secret%20key", "secret+key", "[REDACTED]"),
        # Decoded by the server, then each byte encoded a different number of times.
        ("rejected %3D%26%2525253F%252525259a2%255Ca%25255D", "=&?%9%612\\a]", "rejected [REDACTED]"),
        ("prefix t%61%62le", "a%62", "prefix t[REDACTED]le"),
        # Overlapping candidates: the plain `aba` that the escape check drops does not hide the next.
        ("ab%61%62a", "a%62a", "[REDACTED]"),
        ("aba%62%61", "a%62a", "ab[REDACTED]"),
        # A long value that decodes to under 4 characters, echoed decoded: masked where it stands alone.
        ("rejected k9z", "%6B9z", "rejected [REDACTED]"),
        ("rejected k9z.", "%6B9z", "rejected [REDACTED]."),
        ("the k9zone is down", "%6B9z", "the k9zone is down"),
    ])
    def test_a_value_with_its_own_escapes_is_found_at_every_occurrence(self, text: str, value: str, expected: str) -> None:
        from app.utils.log_redaction import redact_values

        assert redact_values(text, (value,)) == expected

    @pytest.mark.parametrize(("text", "value", "expected"), [
        ("prefix k9%3F suffix", "k9?", "prefix [REDACTED] suffix"),
        ("rejected %6B9z", "k9z", "rejected [REDACTED]"),
        ("rejected %6B%39%7A", "k9z", "rejected [REDACTED]"),
        ("rejected k9%2F", "k9/", "rejected [REDACTED]"),
        ("rejected ok%39zz", "k9z", WITHHELD),
        ("HTTP 401 from /a%20b", "1", "HTTP 401 from /a%20b"),
        ("rejected x%6B%39zy", "%6B9z", "rejected x[REDACTED]y"),  # long as sent, though it decodes to 3
        ("rejected xä9xy", "ä9x", WITHHELD),
        ("rejected ä9x", "ä9x", "rejected [REDACTED]"),
        ("rejected x%C3%A49xy", "ä9x", WITHHELD),
        ("xx" + "ä9x".encode().decode("latin-1") + "yy", "ä9x", WITHHELD),  # its UTF-8 bytes read as Latin-1
        ("xx" + "ä9x".encode().decode("latin-1") + "yy %20", "ä9x", WITHHELD),
        ("the table is invalid %20", "a%62", "the table is invalid %20"),  # a plain `ab` is not its `%62`
    ])
    def test_a_short_value_follows_the_same_rules_when_encoded(self, text: str, value: str, expected: str) -> None:
        from app.utils.log_redaction import redact_values

        assert redact_values(text, (value,)) == expected

    def test_a_value_is_masked_in_every_encoding_a_server_echoes(self) -> None:
        """Seeded random values (own escapes, `%`, `?`, `#`, `+`, spaces, non-ASCII) in each way a
        server can echo them; none may survive."""
        import random
        import re
        import urllib.parse

        from app.utils.log_redaction import redact_values

        def some_characters(text: str) -> str:
            return "".join(urllib.parse.quote(c, safe="") if rng.random() < 0.5 else c for c in text)

        def mixed_hex(text: str) -> str:
            return re.sub(r"%[0-9A-F]{2}", lambda m: m.group() if rng.random() < 0.5 else m.group().lower(), text)

        encodings = {
            "raw": lambda v: v,
            "quote": lambda v: urllib.parse.quote(v, safe=""),
            "quote, default safe": urllib.parse.quote,
            "form": urllib.parse.quote_plus,
            "mixed hex case": lambda v: mixed_hex(urllib.parse.quote(v, safe="")),
            "some characters": lambda v: "".join(
                urllib.parse.quote(c, safe="") if rng.random() < 0.5 else c for c in v
            ),
            "decoded, then quoted": lambda v: urllib.parse.quote(urllib.parse.unquote(v), safe=""),
            "decoded": urllib.parse.unquote,
            "decoded as a form": urllib.parse.unquote_plus,
            "some characters, two or three times": lambda v: some_characters(some_characters(
                some_characters(v) if rng.random() < 0.5 else v,
            )),
            "decoded as a form, then quoted": lambda v: urllib.parse.quote(urllib.parse.unquote_plus(v), safe=""),
            "each escape encoded 1 to 3 times": lambda v: re.sub(
                "%", lambda _: "%" + "25" * rng.randint(0, 2), urllib.parse.quote(v, safe=""),
            ),
            "decoded, then each byte encoded 1 to 3 times": lambda v: re.sub(
                "%", lambda _: "%" + "25" * rng.randint(0, 2), urllib.parse.quote(urllib.parse.unquote(v), safe=""),
            ),
        }
        rng = random.Random(7)
        leaks = []
        for _ in range(300):
            value = "".join(rng.choice("abcXYZ0129%?# +/&=[]|^\\äé") for _ in range(rng.randint(8, 18)))
            if rng.random() < 0.4:
                # A literal `%` can sit right before one: `9%9%41` decodes to `9%9A`.
                value = value[:3] + rng.choice(["", "%", "%9"]) + "%" + rng.choice("2456") + rng.choice("1AbE") + value[3:]
            value = value.strip() or "abcdefgh"
            for name, encode in encodings.items():
                if name.startswith("decoded") and "\ufffd" in urllib.parse.unquote(value):
                    continue  # not UTF-8 once decoded, so no server echoes it that way
                masked = redact_values(f"rejected {encode(value)} for project PA", (value,))
                if masked not in (f"rejected {REDACTED} for project PA", WITHHELD):
                    leaks.append((name, value, masked))

        assert leaks == []

    def test_a_text_too_deep_to_decode_is_withheld(self) -> None:
        from app.utils.log_redaction import redact_values

        prefix = "q7Rz2mXv9LpT4wKsN3bY"
        # Each pass decodes the last `%31` to `1`, so `%4%3...%31` is `%41` after ten passes.
        for blocks, expected in ((8, f"rejected {REDACTED}"), (9, WITHHELD), (20, WITHHELD)):
            assert redact_values(f"rejected {prefix}%4{'%3' * blocks}1", (prefix + "A",)) == expected
        assert redact_values("the table is 100%25 full", ("q7Rz2mXv9L",)) == "the table is 100%25 full"

    @pytest.mark.parametrize("repeated", ["Q", "%51"])
    def test_a_repetitive_value_in_a_long_text_takes_linear_time(self, repeated: str) -> None:
        from app.utils.log_redaction import redact_values

        text = repeated * 200_000 + " tail"

        def seconds(value_chars: int) -> float:
            started = time.perf_counter()
            assert redact_values(text, ("Q" * value_chars,)) == "[REDACTED] tail"
            return time.perf_counter() - started

        control = min(seconds(1_024) for _ in range(3))
        long_value = min(seconds(16_384) for _ in range(3))
        # Timed against a control on the same machine: a scan that compares the whole value at every
        # position takes 16 times as long for a value 16 times as long; a linear one about the same.
        assert long_value < 4 * control + 0.05

    @pytest.mark.parametrize(
        ("text", "value", "expected"),
        [
            ("x abcabcabc y", "abcabc", "x [REDACTED] y"),  # overlaps itself by a period
            ("x abaXaba y", "abaXaba", "x [REDACTED] y"),
            ("x abaXabaXaba y", "abaXaba", "x [REDACTED] y"),  # overlaps itself by a border
            ("abaX abaX", "abaX", "[REDACTED] [REDACTED]"),
            ("aaaa aaaaa", "aaaa", "[REDACTED] [REDACTED]"),
        ],
    )
    def test_overlapping_occurrences_of_one_value_are_masked_as_one(self, text: str, value: str, expected: str) -> None:
        from app.utils.log_redaction import redact_values

        assert redact_values(text, (value,)) == expected

    def test_a_value_is_found_as_a_json_string_holds_it(self) -> None:
        from app.utils.log_redaction import redact_values

        token = 'q7Rz"2m\\Xv9L\u00e9'
        echoed = json.dumps({"message": f"bad token {token}"}, ensure_ascii=False)

        masked = redact_values(echoed, (token,))

        assert masked == '{"message": "bad token [REDACTED]"}'
        assert redact_values(json.dumps({"m": token}), (token,)) == '{"m": "[REDACTED]"}'
