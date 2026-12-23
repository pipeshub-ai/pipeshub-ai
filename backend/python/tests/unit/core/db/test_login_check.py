"""The start-up login check without a server: the embedded SQL is the shared file, and a row maps to a refusal or a report."""

from pathlib import Path

import pytest

from app.core.db import DbConfigError
from app.core.db import login_check as lc

BACKEND = Path(__file__).resolve().parents[5]


def _row(problems=(), tls=False, version=None, io_method=None) -> dict:
    return {"problems": list(problems), "server_tls": tls, "tls_version": version, "io_method": io_method}


def test_the_embedded_sql_is_the_shared_file() -> None:
    assert (BACKEND / "db" / "lib" / "login_check.sql").read_text(encoding="utf-8") == lc.CHECK_SQL


def test_a_plain_login_passes_and_is_reported() -> None:
    c = lc.evaluate(_row(tls=True, version="TLSv1.3", io_method="worker"))
    lc.refuse(c, "main", "query")
    assert c.summary() == "server_tls=on(TLSv1.3) io_method=worker"
    assert lc.evaluate(_row()).summary() == "server_tls=off io_method="     # PostgreSQL 17: no io_method, printed empty


@pytest.mark.parametrize("problem", ["login_superuser postgres", "login_bypassrls helper", "login_replication r", "login_createrole r",
                                     "login_admin_member rds_superuser", "login_reads_all pg_read_all_data", "login_writes_all pg_write_all_data",
                                     "login_unscoped_role pipeshub_backup", "login_owns_definer pipeshub_vetted_kg",
                                     "login_server_files pg_read_server_files", "login_owns_rls_table pipeshub_owner"])
def test_every_problem_refuses_and_names_the_login_and_role_never_a_dsn(problem) -> None:
    with pytest.raises(DbConfigError) as e:
        lc.refuse(lc.evaluate(_row([problem])), "jobs", "indexing")
    msg = str(e.value)
    assert "the jobs database login of service indexing (PG_JOBS_URL or PGVECTOR_JOBS_DSN)" in msg, msg
    assert problem in msg and "postgresql://" not in msg


def test_no_problems_column_is_a_failure_not_a_pass() -> None:
    with pytest.raises(KeyError):
        lc.evaluate({"server_tls": False, "tls_version": None, "io_method": None})
