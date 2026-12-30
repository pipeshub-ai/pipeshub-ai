"""identity_0014 notes which organisations had a custom source and touches no account: every sign-in waits for its lock on the accounts.
Row security is forced on the organisations, also for the migrate login that owns them: without lifting it the update changes nothing
and reports no error."""
from pathlib import Path

import psycopg
import pytest

from .conftest import run_migrate
from .test_integration import connect

MIGRATE = "pipeshub_migrate"
ORGS = ("a" * 24, "b" * 24)
SQL = Path(__file__).parents[1] / "versions/identity/0014_push_hold.sql"


def _seed(c):
    for n, org in enumerate(ORGS):
        c.execute("INSERT INTO identity.orgs (org_id, slug, domain, contact_email, account_type, created_at, updated_at) "
                  "VALUES (%s, %s, 'x.test', 'a@x.test', 'business', now(), now())", (org, f"hold-{n}"))
        for i, (name, removed, kind) in enumerate((("live", False, "human"), ("gone", True, "human"), ("bot", True, "service"))):
            c.execute("INSERT INTO identity.users (org_id, id, slug, email, kind, is_deleted, created_at, updated_at) "
                      "VALUES (%s, %s, %s, %s, %s, %s, now(), now())",
                      (org, f"{n}{i}".ljust(24, "c"), f"{name}-{n}", f"{name}{n}@x.test", kind, removed))


def test_the_upgrade_leaves_every_account_as_it_is_and_the_way_down_refuses_where_a_source_was(db):
    cluster, name = db
    url = cluster.url(name, MIGRATE)
    assert run_migrate(url).returncode == 0
    r = run_migrate(url, "downgrade", "identity_0013", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout + r.stderr
    with connect(cluster, name) as c:
        _seed(c)
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout + r.stderr
    with connect(cluster, name) as c:
        assert c.execute("SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = %s", (MIGRATE,)).fetchone()[0] is False
        rows = c.execute("SELECT org_id, split_part(slug, '-', 1), push_hold, push_life, push_closed_life FROM identity.users").fetchall()
        assert set(rows) == {(o, n, None, None, None) for o in ORGS for n in ("live", "gone", "bot")}
        assert c.execute("SELECT count(*) FROM identity.used_addresses").fetchone()[0] == 0
        c.execute("INSERT INTO identity.users (org_id, id, slug, email, created_at, updated_at) VALUES (%s, %s, 'later', 'later@x.test', now(), now())", (ORGS[0], "9" * 24))
        assert c.execute("DELETE FROM identity.users WHERE slug = 'later' RETURNING push_hold").fetchone() == ("unchecked",)
        assert c.execute("SELECT org_id, had_custom_source FROM identity.orgs ORDER BY 1").fetchall() == [(o, False) for o in ORGS]
        assert c.execute("SELECT bool_and(relrowsecurity AND relforcerowsecurity) FROM pg_class "
                         "WHERE oid IN ('identity.users'::regclass, 'identity.orgs'::regclass)").fetchone()[0]
        # Nobody comes back before the close step once the organisation has used a custom source (without one: test_identity_older_release.py).
        c.execute("UPDATE identity.orgs SET had_custom_source = true WHERE org_id = %s", (ORGS[0],))
        with pytest.raises(psycopg.errors.CheckViolation):
            c.execute("UPDATE identity.users SET is_deleted = false WHERE slug = 'gone-0'")
    # The way down would lose the hold, so it refuses and leaves everything as it was.
    r = run_migrate(url, "downgrade", "identity_0013", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode != 0 and "identity_0014 downgrade refused" in r.stdout + r.stderr, r.stdout + r.stderr
    with connect(cluster, name) as c:
        assert c.execute("SELECT count(*) FROM identity.users").fetchone()[0] == 6 and c.execute("SELECT to_regclass('identity.used_addresses') IS NOT NULL").fetchone()[0]
        assert c.execute("SELECT bool_and(relforcerowsecurity) FROM pg_class WHERE oid = 'identity.orgs'::regclass").fetchone()[0]
        c.execute("UPDATE identity.orgs SET had_custom_source = CASE WHEN org_id = %s THEN false END", (ORGS[0],))
    # Not known counts as having had one. The refusal names that organisation only, and what to do.
    r = run_migrate(url, "downgrade", "identity_0013", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    said = r.stdout + r.stderr
    assert r.returncode != 0 and "may have used a custom source" in said and "custom-source-operations.md" in said, said
    assert ORGS[1] in said and ORGS[0] not in said, said
    with connect(cluster, name) as c:
        assert c.execute("SELECT count(*) FROM identity.users").fetchone()[0] == 6 and c.execute("SELECT to_regclass('identity.used_addresses') IS NOT NULL").fetchone()[0]
        c.execute("UPDATE identity.orgs SET had_custom_source = false")
    r = run_migrate(url, "downgrade", "identity_0013", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout + r.stderr
    with connect(cluster, name) as c:
        assert c.execute("SELECT to_regproc('identity.hold_unaware_write') IS NULL AND to_regproc('identity.erased_before_noted') IS NULL AND to_regproc('identity.used_address_hash') IS NULL AND to_regclass('identity.used_addresses') IS NULL").fetchone()[0]
        assert c.execute("SELECT bool_and(relforcerowsecurity) FROM pg_class WHERE oid = 'identity.orgs'::regclass").fetchone()[0]


@pytest.mark.parametrize("trace", ["client", "ledger"])
def test_the_upgrade_looks_up_whether_an_organisation_had_a_custom_source(db, trace):
    """Neither trace can be there at the first upgrade. After a downgrade, or in rows copied in, it can."""
    cluster, name = db
    url = cluster.url(name, MIGRATE)
    assert run_migrate(url).returncode == 0
    r = run_migrate(url, "downgrade", "identity_0013", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout + r.stderr
    clients = [(ORGS[0], "connector:ingest"), (ORGS[1], "semantic:read")]        # the second organisation's is no push client
    with connect(cluster, name) as c:
        _seed(c)
        for n, (org, scope) in enumerate(clients if trace == "client" else clients[1:]):
            c.execute("INSERT INTO oauth.apps (org_id, id, slug, client_id, client_secret_encrypted, name, created_by, allowed_scopes, "
                      "is_deleted, created_at, updated_at) VALUES (%s, %s, %s, %s, 'x', 'x', %s, %s, true, now(), now())",
                      (org, f"{n}".ljust(24, "d"), f"app-{n}", f"client-{n}", "e" * 24, [scope]))
        if trace == "ledger":
            c.execute("INSERT INTO ingest.ingest_ledger (org_id, id, connector_id, entity, external_id) VALUES (%s, 'l1', 'c1', 'item', 'x1')", (ORGS[0],))
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout + r.stderr
    with connect(cluster, name) as c:
        assert c.execute("SELECT org_id, had_custom_source FROM identity.orgs ORDER BY 1").fetchall() == [(ORGS[0], True), (ORGS[1], False)]
        assert c.execute("SELECT bool_and(relrowsecurity AND relforcerowsecurity) FROM pg_class "
                         "WHERE oid IN ('oauth.apps'::regclass, 'ingest.ingest_ledger'::regclass)").fetchone()[0]


def test_the_step_refuses_to_run_while_row_security_hides_rows(db):
    cluster, name = db
    assert run_migrate(cluster.url(name, MIGRATE)).returncode == 0
    with connect(cluster, name) as c:
        _seed(c)
    block = SQL.read_text().split("DO $$", 1)[1].split("END $$;", 1)[0]
    with connect(cluster, name, MIGRATE) as c, pytest.raises(psycopg.errors.RaiseException, match="row security hides rows"):
        c.execute(f"DO $${block}END $$;")


def test_the_upgrade_neither_reads_nor_writes_the_accounts():
    """By reading: what runs from the first change of the accounts on is a change of the catalog, however many people there are. The one
    scan is the check of columns that were just added."""
    sql = "\n".join(line for line in SQL.read_text().splitlines() if not line.startswith("--"))
    before, _, after = sql.partition("ALTER TABLE identity.users")
    assert "identity.users" not in before
    assert "UPDATE identity.users SET" not in after and "FROM identity.users" not in after
