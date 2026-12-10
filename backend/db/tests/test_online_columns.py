"""db.migrate's ONLINE_COLUMNS step (kg_0035 adds kg.records.hdepth with it): a nullable column with no default is added before the upgrade's transaction, so that an
ONLINE_INDEXES entry of the same revisions can key on it and be built without blocking writers; any other column is refused; a column added for an upgrade that did
not commit is dropped again, and a run that commits leaves the surface the snapshot names."""
import pytest

from db import migrate

from .conftest import run_migrate
from .test_integration import connect


@pytest.mark.parametrize("col", [{"table": "kg.records", "name": "x", "type": "smallint"}, {"table": "kg.records", "name": "x", "type": "bigint[]"},
                                 {"table": "kg.records", "name": "x", "type": "character varying(10)"}])
def test_a_nullable_column_with_no_default_is_taken(col):
    assert migrate._online_column(col) == (col["table"], col["name"], col["type"])


@pytest.mark.parametrize("col", [{"table": "kg.records", "name": "x", "type": "smallint DEFAULT 0"}, {"table": "kg.records", "name": "x", "type": "int NOT NULL"},
                                 {"table": "kg.records", "name": "x", "type": "int generated always as (1) stored"}, {"table": "kg.records", "name": "x", "type": "int check (x > 0)"},
                                 {"table": "kg.records", "name": "x", "type": "int; DROP TABLE kg.records"}, {"table": "kg.records", "name": "x", "type": "int", "default": "0"},
                                 {"table": "kg.records", "name": "x", "type": "int", "nullable": False}, {"table": "kg.records", "name": "X; DROP", "type": "int"},
                                 {"table": "kg.records", "name": "x", "type": "serial"}, {"table": "kg.records", "name": "x", "type": "bigserial"},
                                 {"table": "kg.records", "name": "x", "type": "smallserial"}, {"table": "kg.records", "name": "x", "type": "serial8"}])
def test_anything_but_a_nullable_column_with_no_default_is_refused(col):
    with pytest.raises((migrate.RunnerError, ValueError)) as e:
        migrate._online_column(col)
    assert not isinstance(e.value, migrate.RunnerError) or e.value.code == migrate.EXIT_CONFIG


def _hdepth(c) -> bool:
    return c.execute("SELECT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = 'kg.records'::regclass AND attname = 'hdepth' AND NOT attisdropped)").fetchone()[0]


@pytest.mark.postgres
def test_a_column_added_for_an_upgrade_that_did_not_commit_is_dropped_and_a_committed_run_matches_the_surface(db, tmp_path):
    """From kg_0034: the upgrade's checks refuse it (exit 4), so its revisions roll back; the column and the index the online steps added for kg_0035 are dropped again
    and the database is as kg_0034 left it. The next run adds both before its transaction, commits and passes the surface check (exit 0)."""
    cluster, name = db
    url = cluster.url(name, "pipeshub_migrate")
    assert run_migrate(url).returncode == 0
    r = run_migrate(url, "downgrade", "kg_0034", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout + r.stderr
    with connect(cluster, name) as c:
        assert not _hdepth(c)
    extra = tmp_path / "surface.extra.txt"
    extra.write_text("index kg.records_never on kg.records unique=false exclusion=false valid=true def=0\n")
    r = run_migrate(url, PG_MIGRATE_SURFACE_FILES=str(extra))
    assert r.returncode == 4, r.stdout + r.stderr
    assert "column kg.records.hdepth: added online" in r.stdout and "column kg.records.hdepth: dropped (the upgrade did not commit)" in r.stdout, r.stdout
    assert "index kg.records_depth_name: dropped (the upgrade did not commit)" in r.stdout, r.stdout
    with connect(cluster, name) as c:
        assert not _hdepth(c)
        assert c.execute("SELECT to_regclass('kg.records_depth_name') IS NULL").fetchone()[0]
        assert c.execute("SELECT epoch FROM kernel.schema_epoch WHERE branch = 'kg'").fetchone()[0] == 34
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout + r.stderr          # the surface check of a committed run passes: what was added is what the snapshot names
    assert "column kg.records.hdepth: added online" in r.stdout and "index kg.records_depth_name: built in" in r.stdout, r.stdout
    # kg_0036: its index keys on the column too, so it is built online after it; kg_0035's goes after the commit
    assert "index kg.records_depth_updated: built in" in r.stdout and "index kg.records_depth_name: dropped (retired by a revision)" in r.stdout, r.stdout
    with connect(cluster, name) as c:
        assert _hdepth(c)
        assert c.execute("SELECT epoch FROM kernel.schema_epoch WHERE branch = 'kg'").fetchone()[0] == 37
