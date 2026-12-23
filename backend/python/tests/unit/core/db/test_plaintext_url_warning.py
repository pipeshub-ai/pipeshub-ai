import logging

import pytest

from app.core.db import tls
from app.core.db.config import DbConfig

SECRET = "s3cretpw"
REMOTE = f"postgresql://app:{SECRET}@db.example.com:5432/x"


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tls, "_SEEN", set())
    monkeypatch.delenv("PGSSLMODE", raising=False)
    monkeypatch.delenv("PG_ALLOW_PLAINTEXT", raising=False)


@pytest.mark.parametrize(("url", "want"), [
    (REMOTE, "plaintext"),
    (REMOTE + "?sslmode=prefer", "plaintext"),
    (REMOTE + "?sslmode=allow", "plaintext"),
    (REMOTE + "?sslmode=disable", "disabled"),
    (REMOTE + "?sslmode=require", "tls"),
    (f"postgresql+psycopg://app:{SECRET}@db.example.com/x?sslmode=verify-full", "tls"),
    ("postgresql+asyncpg://app@10.0.0.5/x", "plaintext"),
    (f"postgresql://app:{SECRET}@localhost/x", "local"),
    (f"postgresql://app:{SECRET}@127.0.0.1/x", "local"),
    (f"postgresql://app:{SECRET}@[::1]/x", "local"),
    (f"postgresql://app:{SECRET}@/x?host=/var/run/postgresql", "local"),
    ("", None),
    ("not a url", None),
])
def test_state_reads_the_url_as_libpq_and_asyncpg_do(url: str, want: str | None) -> None:
    assert tls.state(url) == want


def test_no_sslmode_in_the_url_reads_pgsslmode() -> None:
    assert tls.state(REMOTE, env={"PGSSLMODE": "verify-full"}) == "tls"
    assert tls.state(REMOTE, env={"PGSSLMODE": "disable"}) == "disabled"
    assert tls.state(REMOTE + "?sslmode=prefer", env={"PGSSLMODE": "verify-full"}) == "plaintext"


@pytest.mark.parametrize("host", ["pgbouncer", "10.0.0.5", "db.example.com"])
def test_a_url_that_may_fall_back_to_plaintext_warns_without_the_url(caplog: pytest.LogCaptureFixture, host: str) -> None:
    with caplog.at_level(logging.INFO):
        tls.note_plaintext("PG_CORE_URL", f"postgresql://app:{SECRET}@{host}:5432/x?sslmode=prefer")
    assert [r.levelno for r in caplog.records] == [logging.WARNING]
    assert "PG_CORE_URL" in caplog.text and "without TLS" in caplog.text
    assert SECRET not in caplog.text and host not in caplog.text


def test_an_explicit_disable_is_an_opt_out_logged_once_at_info(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO):
        for _ in range(3):
            tls.note_plaintext("PG_CORE_URL", REMOTE + "?sslmode=disable")
    assert [r.levelno for r in caplog.records] == [logging.INFO]


def test_pg_allow_plaintext_allows_every_url_and_says_so_once(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PG_ALLOW_PLAINTEXT", "1")
    with caplog.at_level(logging.INFO):
        tls.note_plaintext("PG_CORE_URL", REMOTE)
        tls.note_plaintext("PG_JOBS_URL", "postgresql://app@pgbouncer/jobs")
    assert [(r.levelno, "PG_ALLOW_PLAINTEXT" in r.getMessage()) for r in caplog.records] == [(logging.INFO, True)]


def test_local_or_tls_is_silent(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO):
        for url in ("postgresql://app@localhost/x", REMOTE + "?sslmode=verify-full", ""):
            tls.note_plaintext("PG_CORE_URL", url)
    assert not caplog.records


def test_same_variable_and_url_warns_once_per_process(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PG_CORE_URL", f"postgresql://app:{SECRET}@pgbouncer:6432/x")
    monkeypatch.setenv("PG_JOBS_URL", f"postgresql://app:{SECRET}@pgbouncer:6432/jobs")
    with caplog.at_level(logging.WARNING):
        for _ in range(5):
            DbConfig.from_env("query")
    assert sorted(r.getMessage().split()[0] for r in caplog.records) == ["PG_CORE_URL", "PG_JOBS_URL"]


def test_another_variable_or_host_still_warns(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        tls.note_plaintext("PG_CORE_URL", "postgresql://app@pgbouncer/x")
        tls.note_plaintext("PG_CORE_URL", "postgresql://app@pgbouncer/x")
        tls.note_plaintext("PGVECTOR_DSN", "postgresql://app@pgbouncer/x")
        tls.note_plaintext("PG_CORE_URL", "postgresql://app@db.example.com/x")
    assert len(caplog.records) == 3


def test_the_listen_url_is_checked(caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.pg_runtime import listen_dsn

    monkeypatch.setenv("PG_LISTEN_URL", "postgresql://app@postgres:5432/x")
    with caplog.at_level(logging.WARNING):
        listen_dsn()
    assert [r.getMessage().split()[0] for r in caplog.records] == ["PG_LISTEN_URL"]

