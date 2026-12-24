import logging

import pytest

from app.core.db import tls
from app.core.db.config import DbConfig

SECRET = "s3cretpw"
REMOTE = f"postgresql://app:{SECRET}@db.example.com:5432/x"


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tls, "_SEEN", set())
    for var in ("PGSSLMODE", "PGHOST", "PG_ALLOW_PLAINTEXT"):
        monkeypatch.delenv(var, raising=False)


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



# The services connect with asyncpg: the classifier must resolve the host list and sslmode as asyncpg 0.32.0 does.
ASYNCPG_CASES = [
    # the authority host comes first; ?host= only when there is none
    ("postgresql://app@db.example.com/x?host=localhost", {}, "plaintext"),
    ("postgresql:///x?host=db.example.com", {}, "plaintext"),
    # PGHOST only when the URL names no host
    ("postgresql:///x?user=app", {"PGHOST": "db.example.com"}, "plaintext"),
    ("postgresql://app@localhost/x", {"PGHOST": "db.example.com"}, "local"),
    # every host of a list must be local
    ("postgresql:///x?host=/tmp,db.example.com&user=app", {}, "plaintext"),
    ("postgresql://app@[::1]:5432,db.example.com:5432/x", {}, "plaintext"),
    ("postgresql://app@[::1]:5432,localhost:5433/x", {}, "local"),
    # a repeated sslmode: the last one wins
    ("postgresql://app@db.example.com/x?sslmode=require&sslmode=prefer", {}, "plaintext"),
    ("postgresql://app@db.example.com/x?sslmode=prefer&sslmode=require", {}, "tls"),
    ("postgresql://app@db.example.com/x?sslmode=require&sslmode=disable", {}, "disabled"),
    # no host at all: asyncpg tries its socket directories, then localhost
    ("postgresql:///x", {}, "local"),
    ("postgresql://app@/x?host=/var/run/postgresql", {}, "local"),
    ("postgresql://app@db.example.com/x", {"PGSSLMODE": "require"}, "tls"),
]


def _asyncpg_says(url: str, env: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> str:
    """What asyncpg itself resolves (parse only, no connection): every address local or not, and its sslmode."""
    from asyncpg import connect_utils

    for var in ("PGHOST", "PGSSLMODE", "PGPORT", "PGSERVICE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("PGSERVICEFILE", "/nonexistent")
    monkeypatch.setenv("PGPASSFILE", "/nonexistent")
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    addrs, params = connect_utils._parse_connect_dsn_and_args(
        dsn=url, host=None, port=None, user=None, password=None, passfile=None, database=None, ssl=None, service=None,
        servicefile=None, direct_tls=None, server_settings=None, target_session_attrs=None, krbsrvname=None, gsslib=None)
    local = all(isinstance(a, str) or a[0] in ("localhost", "127.0.0.1", "::1") for a in addrs)
    mode = params.sslmode.name.replace("_", "-")
    return "local" if local else "disabled" if mode == "disable" else "plaintext" if mode in ("allow", "prefer") else "tls"


@pytest.mark.parametrize(("url", "env", "want"), ASYNCPG_CASES)
def test_the_asyncpg_reading_matches_asyncpg(url: str, env: dict[str, str], want: str, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _asyncpg_says(url, env, monkeypatch) == want  # the case itself is what asyncpg does
    assert tls.state(url, env=env) == want


def test_each_effective_host_warns_once(caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.vector_db.pgvector.config import PgVectorConfig

    monkeypatch.delenv("PGVECTOR_DSN", raising=False)
    monkeypatch.delenv("PGVECTOR_JOBS_DSN", raising=False)
    with caplog.at_level(logging.WARNING):
        for host in ("remote-a", "remote-b", "remote-a"):
            PgVectorConfig.from_dict({"dsn": f"postgresql:///x?host={host}"})
    assert [r.getMessage().split()[0] for r in caplog.records] == ["PGVECTOR_DSN", "PGVECTOR_DSN"]


@pytest.mark.parametrize(("url", "env", "want"), [
    # what the classifier does not model is "unknown", which warns, unless the URL or PGSSLMODE says what it means
    ("postgresql://%2Ftmp%2Cx/db", {}, "unknown"),                      # a percent-encoded separator in the authority
    ("postgresql://%2Ftmp%2Cx/db?sslmode=disable", {}, "disabled"),
    ("postgresql:///x?service=remote", {}, "unknown"),                  # a service file entry
    ("postgresql:///x", {"PGSERVICE": "remote"}, "unknown"),
    ("postgresql:///x?service=remote&sslmode=require", {}, "tls"),
    ("postgresql://a@db.example.com/x?hostaddr=10.0.0.5", {}, "unknown"),
    ("postgresql://a@db.example.com/x?foo", {}, "unknown"),           # a query asyncpg refuses to parse
    ("postgresql://a@db.example.com/x?foo", {"PGSSLMODE": "verify-full"}, "tls"),
    # the bundled Compose URLs stay quiet: an explicit opt-out, logged once at info
    ("postgresql://pipeshub_kv_login:pw@pgbouncer:6432/pipeshub?sslmode=disable", {}, "disabled"),
    ("postgresql://pipeshub_kv_login:pw@postgres:5432/pipeshub?sslmode=disable", {}, "disabled"),
])
def test_what_is_not_modelled_is_unknown(url: str, env: dict[str, str], want: str) -> None:
    assert tls.state(url, env=env) == want


def test_unknown_warns_and_says_how_to_settle_it(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO):
        tls.note_plaintext("PG_LISTEN_URL", "postgresql:///x?service=remote")
    assert [r.levelno for r in caplog.records] == [logging.WARNING]
    assert "PG_LISTEN_URL: cannot tell whether this connection uses TLS; set sslmode=require" in caplog.text
