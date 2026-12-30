import logging
import os
import re
from unittest import mock

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from app.core.db import tls
from app.core.db.config import DbConfig

SECRET = "s3cretpw"
REMOTE = f"postgresql://app:{SECRET}@db.example.com:5432/x"


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tls, "_SEEN", set())
    for var in tls.ENV_VARS:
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
    # the scheme is case-insensitive
    ("POSTGRESQL://app@db.example.com/x", {}, "plaintext"),
    ("PostgreSQL://app@db.example.com/x?sslmode=require", {}, "tls"),
    # no host at all: asyncpg tries its socket directories, then localhost
    ("postgresql:///x", {}, "local"),
    ("postgresql://app@/x?host=/var/run/postgresql", {}, "local"),
    ("postgresql://app@db.example.com/x", {"PGSSLMODE": "require"}, "tls"),
]


def _asyncpg_reads(url: str, env: dict[str, str]) -> tuple[bool, str] | None:
    """What asyncpg itself resolves (parse only, no connection): every address local or not, and its sslmode; None when it
    refuses the URL (it then never connects)."""
    from asyncpg import connect_utils

    clean = {k: v for k, v in os.environ.items() if k not in (*tls.ENV_VARS, "PGPORT")}
    with mock.patch.dict(os.environ, {**clean, "PGSERVICEFILE": "/nonexistent", "PGPASSFILE": "/nonexistent", **env}, clear=True):
        try:
            addrs, params = connect_utils._parse_connect_dsn_and_args(
                dsn=url, host=None, port=None, user=None, password=None, passfile=None, database=None, ssl=None, service=None,
                servicefile=None, direct_tls=None, server_settings=None, target_session_attrs=None, krbsrvname=None, gsslib=None)
        except Exception:  # any refusal means no connection
            return None
    local = all(isinstance(a, str) or a[0] in ("localhost", "127.0.0.1", "::1") for a in addrs)
    return local, params.sslmode.name.replace("_", "-")


def _asyncpg_says(url: str, env: dict[str, str]) -> str:
    said = _asyncpg_reads(url, env)
    assert said is not None, url
    local, mode = said
    return "local" if local else "disabled" if mode == "disable" else "plaintext" if mode in ("allow", "prefer") else "tls"


@pytest.mark.parametrize(("url", "env", "want"), ASYNCPG_CASES)
def test_the_asyncpg_reading_matches_asyncpg(url: str, env: dict[str, str], want: str) -> None:
    assert _asyncpg_says(url, env) == want  # the case itself is what asyncpg does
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
    # what drivers (or SQLAlchemy in front of them) read differently is "unknown", whatever sslmode the URL or PGSSLMODE names:
    # a service entry, a "%" in the host part or in a query key, a stray "@", a repeated key, a fragment
    ("postgresql://%2Ftmp%2Cx/db", {}, "unknown"),
    ("postgresql://%2Ftmp%2Cdb.example.com/x?sslmode=disable", {}, "unknown"),
    ("postgresql://app@%2Ftmp%2Cdb.example.com/x?sslmode=require", {}, "unknown"),
    ("postgresql://app:p%40ss@db.example.com/x?sslmode=require", {}, "tls"),   # an encoded password is not the host
    ("postgresql://app@x@db.example.com/x?sslmode=require", {}, "unknown"),
    ("postgresql:///x?service=remote", {}, "unknown"),
    ("postgresql:///x", {"PGSERVICE": "remote"}, "unknown"),
    ("postgresql:///x?service=remote&sslmode=require", {}, "unknown"),
    ("postgresql://app@db.example.com/x", {"PGSERVICE": "remote", "PGSSLMODE": "require"}, "unknown"),
    ("postgresql://app@db.example.com/x?%73slmode=disable", {}, "unknown"),
    ("postgresql://app@db.example.com/x?sslmode=require&%73slmode=disable", {}, "unknown"),
    ("postgresql://app@db.example.com/x?sslmode=require&sslmode=prefer", {}, "unknown"),
    ("postgresql://app@db.example.com/x?sslmode=require&sslmode=disable", {}, "unknown"),
    ("postgresql:///x?host=localhost&host=db.example.com", {}, "unknown"),
    ("postgresql://app@db.example.com/x#f?sslmode=require", {}, "unknown"),
    ("postgresql://app@db.example.com/x?sslmode=require#f", {}, "unknown"),
    # a control character anywhere, or whitespace at either end: drivers strip or keep it as they each see fit
    ("\tpostgresql://app@db.example.com/x", {}, "unknown"),
    (" postgresql://app@db.example.com/x?sslmode=require", {}, "unknown"),
    ("postgresql://app@db.example.com/x?sslmode=disable\n", {}, "unknown"),
    ("postgresql:///x?ho\nst=db.example.com", {}, "unknown"),
    ("post\tgresql://app@db.example.com/x?sslmode=require", {}, "unknown"),
    ("postgresql://app@db.example.com/x?sslmode=require\x00", {}, "unknown"),
    ("postgresql://app@db.example\x7f.com/x?sslmode=require", {}, "unknown"),
    ("\ufeffpostgresql://app@db.example.com/x?sslmode=require", {}, "unknown"),   # a byte order mark, which JS trim() removes
    ("postgresql://app@db.example.com/x?sslmode=require\ufeff", {}, "unknown"),
    # what the classifier does not model is "unknown" too, unless the URL or PGSSLMODE says what it means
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
    assert caplog.records[0].getMessage() == (
        "PG_LISTEN_URL: cannot tell whether this connection uses TLS; give the URL a plain host with no service and a single "
        "sslmode=require (or sslmode=disable for an in-network server), or set PG_ALLOW_PLAINTEXT=1 to accept the connection as it is")


_HOSTS = ["", "localhost", "127.0.0.1", "[::1]", "db.example.com", "db.example.com:5432", "localhost,db.example.com",
          "db%2Eexample.com", "%2Ftmp", "x@db.example.com"]
_PARAMS = [f"sslmode={m}" for m in ("disable", "allow", "prefer", "require")] + [
    "host=db.example.com", "host=localhost", "host=/tmp", "service=remote", "%73slmode=disable", "sslmode=%64isable", "user=app",
    "sslrootcert=system"]
_URLS = st.builds(
    lambda scheme, user, host, params, fragment: f"{scheme}://{user}{host}/x" + ("?" + "&".join(params) if params else "") + fragment,
    st.sampled_from(["postgresql", "postgres", "POSTGRESQL", "PostgreSQL", "postgresql+asyncpg"]),
    st.sampled_from(["", "app@", "app:pw@", "app:p%40w@"]),
    st.sampled_from(_HOSTS),
    st.lists(st.sampled_from(_PARAMS), max_size=3),
    st.sampled_from(["", "#f", "#f?sslmode=require", "#?sslmode=disable"]),
)
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _noisy(url: str, control: str, at: int, edge: str) -> str:
    at %= len(url) + 1
    return edge + url[:at] + control + url[at:] + edge


# a control character at any place, or whitespace at both ends, in about half the URLs
_NOISY_URLS = st.builds(_noisy, _URLS, st.sampled_from(["", "", "", "\t", "\n", "\r", "\x00", "\x7f", "\x85"]),
                        st.integers(0, 120), st.sampled_from(["", "", "", "", " ", "\ufeff", "\u3000", "\xa0", "\u2028"]))
def test_the_edge_set_is_what_either_runtime_trims() -> None:
    """``EDGE_SPACE`` is Python's whitespace that is not a control character, plus U+FEFF, which JS ``trim()`` also removes:
    ``TLS_EDGE_SPACE`` in pool.ts holds the same set, and its test checks it against ``trim()``. Each one at either end is
    ``unknown``."""
    assert set(tls.EDGE_SPACE) == {chr(c) for c in range(0x110000) if chr(c).isspace() and not _CONTROL.match(chr(c))} | {"\ufeff"}
    for ch in tls.EDGE_SPACE:
        assert tls.state(ch + REMOTE + "?sslmode=require") == "unknown", hex(ord(ch))
        assert tls.state(REMOTE + "?sslmode=require" + ch) == "unknown", hex(ord(ch))
        assert tls.state(REMOTE + "?sslmode=require" + ch, driver="libpq") == "unknown", hex(ord(ch))


_ENVS = st.fixed_dictionaries({}, optional={
    "PGSSLMODE": st.sampled_from(["disable", "prefer", "require"]),
    "PGHOST": st.sampled_from(["db.example.com", "localhost"]),
    "PGSERVICE": st.just("remote"),
})


@settings(max_examples=500, suppress_health_check=[HealthCheck.function_scoped_fixture])  # the fixture only resets state
@given(url=_NOISY_URLS, env=_ENVS)
def test_a_quiet_answer_is_what_asyncpg_itself_does(url: str, env: dict[str, str]) -> None:
    """``local``, ``tls`` and ``disabled`` (the answers that do not warn) only when asyncpg's own parse agrees; a service entry
    could say anything, so it never gets one, and a control character or edge whitespace is always ``unknown``. A URL asyncpg
    refuses never connects, so any answer is safe."""
    got = tls.state(url, env=env)
    if _CONTROL.search(url) or url != url.strip().strip("\ufeff"):
        assert got == "unknown", (url, got)
        return
    if "sslrootcert=system" in url:   # asyncpg opens a file named "system": never a quiet answer
        assert got in ("system_ca", "unknown"), (url, got)
        return
    said = _asyncpg_reads(url, env)
    if said is None:
        return
    assert got is not None, url
    if got not in ("local", "tls", "disabled"):
        return
    assert "service=" not in url and "PGSERVICE" not in env, (url, env, got)
    local, mode = said
    assert {"local": local, "tls": mode in ("require", "verify-ca", "verify-full"), "disabled": mode == "disable"}[got], (
        url, env, got, said)


WARNING_TEXT = ("PG_CORE_URL may connect to a non-local PostgreSQL server without TLS; a later release will refuse it. Set "
                "sslmode=verify-full and sslrootcert=<CA file> in the URL's query, once each (for a public CA, the image's bundle "
                "/etc/ssl/certs/ca-certificates.crt), or sslmode=disable to keep this connection in plaintext on a private network; or "
                "set PG_ALLOW_PLAINTEXT=1 for every connection")
SYSTEM_CA_TEXT = ("PG_CORE_URL: sslrootcert=system is read only by libpq; asyncpg and node-pg read it as a file named system and "
                  "cannot verify the server. Set sslrootcert to a CA file path (for a public CA, the image's bundle "
                  "/etc/ssl/certs/ca-certificates.crt)")


def test_the_warning_says_to_name_a_ca_file(caplog: pytest.LogCaptureFixture) -> None:
    """asyncpg never reads the system's CA store: ``sslmode=verify-full`` alone fails to start, even for a public CA."""
    with caplog.at_level(logging.INFO):
        tls.note_plaintext("PG_CORE_URL", REMOTE)
    assert [r.getMessage() for r in caplog.records] == [WARNING_TEXT]


@pytest.mark.parametrize(("url", "env"), [
    (REMOTE + "?sslrootcert=system", {}),
    (REMOTE + "?sslmode=verify-full&sslrootcert=system", {}),
    (REMOTE + "?sslrootcert=system&sslmode=require", {}),
    (REMOTE + "?sslmode=disable&sslrootcert=system", {}),
    (REMOTE + "?sslrootcert=%73ystem&sslmode=verify-full", {}),
    ("postgresql://app@localhost/x?sslmode=verify-full&sslrootcert=system", {}),
    (REMOTE, {"PGSSLROOTCERT": "system", "PGSSLMODE": "verify-full"}),
    (REMOTE + "?sslmode=verify-full", {"PGSSLROOTCERT": "system"}),
])
def test_sslrootcert_system_is_its_own_state_for_asyncpg(url: str, env: dict[str, str]) -> None:
    assert tls.state(url, env=env) == "system_ca"


def test_a_ca_file_named_in_the_url_wins_over_pgsslrootcert() -> None:
    assert tls.state(REMOTE + "?sslmode=verify-full&sslrootcert=/certs/ca.pem", env={"PGSSLROOTCERT": "system"}) == "tls"


def test_libpq_still_reads_sslrootcert_system_as_its_own_ca_store() -> None:
    """The db tools connect with libpq, where ``system`` is valid: no new warning for them."""
    assert tls.state(REMOTE + "?sslmode=verify-full&sslrootcert=system", env={}, driver="libpq") == "tls"


def test_sslrootcert_system_warns_even_with_pg_allow_plaintext(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The plaintext opt-out does not hide a connection that cannot verify the server."""
    monkeypatch.setenv("PG_ALLOW_PLAINTEXT", "1")
    with caplog.at_level(logging.INFO):
        tls.note_plaintext("PG_CORE_URL", REMOTE + "?sslmode=verify-full&sslrootcert=system")
    assert [(r.levelno, r.getMessage()) for r in caplog.records] == [(logging.WARNING, SYSTEM_CA_TEXT)]


def test_node_words_every_tls_note_as_python_does() -> None:
    """pool.ts puts its own label where Python puts the variable; the rest of each text is the same."""
    from pathlib import Path

    pool_ts = (Path(tls.__file__).parents[4] / "nodejs" / "apps" / "src" / "libs" / "db" / "pool.ts").read_text()
    for text in (tls.WARNING, tls.UNKNOWN, tls.SYSTEM_CA):
        assert text.startswith("%s")
        assert text[2:] in pool_ts, text
