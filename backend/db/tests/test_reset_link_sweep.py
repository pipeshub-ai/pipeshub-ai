"""identity_0009: the jobs role reads and deletes used reset links in every organisation, for the TTL sweeper, and does nothing else
with them; the application keeps its own organisation's rows only."""
import psycopg
import pytest

from .conftest import run_migrate
from .test_integration import MIGRATE, connect

A, B = "a" * 24, "b" * 24
# the Node TTL sweeper's statement, with the cutoff (an hour before now) written in
SWEEP = ("DELETE FROM identity.used_reset_links WHERE ctid IN (SELECT ctid FROM identity.used_reset_links "
         "WHERE expires_at < now() - interval '1 hour' LIMIT %s)")


def plant(c):
    for org, link, hours in ((A, "a1", -3), (B, "b1", -3), (A, "a2", -2), (A, "a3", -0.5), (B, "b2", 2)):
        c.execute("INSERT INTO identity.used_reset_links (org_id, link_hash, user_id, expires_at, created_at, updated_at) "
                  "VALUES (%s, %s, 'u', now() + make_interval(secs => %s), now(), now())", (org, link, hours * 3600))


def links(c):
    c.execute("RESET ROLE")
    return sorted(r[0] for r in c.execute("SELECT link_hash FROM identity.used_reset_links"))


def test_the_sweep_removes_links_expired_an_hour_ago_in_every_organisation_and_honours_its_limit(rdb):
    cluster, name = rdb
    with connect(cluster, name) as c:
        plant(c)
        c.execute("SET ROLE pipeshub_jobs")      # no app.org_id: the sweeper runs across organisations
        assert [c.execute(SWEEP, (2,)).rowcount for _ in range(3)] == [2, 1, 0]
        assert links(c) == ["a3", "b2"]


@pytest.mark.parametrize("stmt", ["INSERT INTO identity.used_reset_links (org_id, link_hash, user_id, expires_at, created_at, updated_at) "
                                  "VALUES ('" + "c" * 24 + "', 'x', 'u', now(), now(), now())",
                                  "UPDATE identity.used_reset_links SET expires_at = now()",
                                  "SELECT 1 FROM identity.user_credentials"])
def test_the_jobs_role_may_not_write_or_read_anything_else(rdb, stmt):
    cluster, name = rdb
    with connect(cluster, name) as c:
        c.execute("SET ROLE pipeshub_jobs")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute(stmt)


def test_the_application_still_sees_its_own_organisation_only(rdb):
    cluster, name = rdb
    with connect(cluster, name) as c:
        plant(c)
        c.execute("SET ROLE pipeshub_node")
        c.execute("SELECT set_config('app.org_id', %s, false)", (B,))
        assert sorted(r[0] for r in c.execute("SELECT link_hash FROM identity.used_reset_links")) == ["b1", "b2"]


def test_the_downgrade_takes_the_jobs_access_back(rdb):
    cluster, name = rdb
    r = run_migrate(cluster.url(name, MIGRATE), "downgrade", "identity_0007", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert c.execute("SELECT count(*) FROM pg_policies WHERE schemaname = 'identity' AND tablename = 'used_reset_links' "
                         "AND policyname = 'jobs_all'").fetchone()[0] == 0
        c.execute("SET ROLE pipeshub_jobs")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute("DELETE FROM identity.used_reset_links")
        c.execute("RESET ROLE")
        assert [tuple(x) for x in c.execute("SELECT rule, object FROM kernel.rls_violations")] == []
