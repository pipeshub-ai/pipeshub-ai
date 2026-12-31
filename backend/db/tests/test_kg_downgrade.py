"""Taking the kg writers away (a development downgrade to kg_0001) leaves a database the catalog check accepts, and an upgrade brings them back."""
import psycopg
import pytest

from .conftest import run_migrate
from .test_integration import connect


def test_downgrading_the_writers_leaves_a_clean_catalog_and_an_upgrade_brings_them_back(db):
    cluster, name = db
    url = cluster.url(name, "pipeshub_migrate")
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    r = run_migrate(url, "downgrade", "kg_0001", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert [tuple(x) for x in c.execute("SELECT rule, object FROM kernel.rls_violations")] == []
        assert c.execute("SELECT count(*) FROM pg_proc WHERE pronamespace = 'kg'::regnamespace").fetchone()[0] == 0
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert c.execute("SELECT count(DISTINCT proc) FROM kernel.vetted_write_pins WHERE rel::text LIKE 'kg.%'").fetchone()[0] == 42


def test_downgrading_the_writers_touches_nothing_that_is_not_theirs(db):
    """A function of kg that another revision owns, with its registry row and its pin on a table the writers also write, survives the downgrade, and so does the write grant that pin needs."""
    cluster, name = db
    url = cluster.url(name, "pipeshub_migrate")
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        c.execute("CREATE FUNCTION kg.sentinel_not_mine() RETURNS int LANGUAGE sql AS 'SELECT 1'")
        c.execute("INSERT INTO kernel.function_registry (proc, class) VALUES ('kg.sentinel_not_mine()'::regprocedure, 'read')")
        c.execute("INSERT INTO kernel.vetted_write_pins (proc, rel, op, key_cols, set_cols, txn_col, max_items) VALUES ('kg.sentinel_not_mine()'::regprocedure, 'kg.node_keys'::regclass, 'upsert', NULL, '{}', NULL, 1)")
        c.execute("INSERT INTO kernel.vetted_write_pins (proc, rel, op, key_cols, set_cols, txn_col, max_items) VALUES ('kg.sentinel_not_mine()'::regprocedure, 'kg.links'::regclass, 'insert', NULL, NULL, NULL, 1)")
        others = lambda cur: sorted(  # noqa: E731
            [tuple(x) for x in cur.execute("SELECT proc::text FROM kernel.function_registry WHERE proc::text NOT LIKE 'kg.w\\_%' ORDER BY 1")],
        )
        before = others(c)
        pins_before = sorted(tuple(x) for x in c.execute("SELECT proc::text, rel::text, op FROM kernel.vetted_write_pins WHERE proc::text NOT LIKE 'kg.w\\_%'"))
    r = run_migrate(url, "downgrade", "kg_0001", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert c.execute("SELECT count(*) FROM pg_proc WHERE pronamespace = 'kg'::regnamespace AND proname LIKE 'w\\_%'").fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM pg_proc WHERE pronamespace = 'kg'::regnamespace AND proname = 'sentinel_not_mine'").fetchone()[0] == 1
        assert others(c) == before
        assert sorted(tuple(x) for x in c.execute("SELECT proc::text, rel::text, op FROM kernel.vetted_write_pins WHERE proc::text NOT LIKE 'kg.w\\_%'")) == pins_before
        assert c.execute("SELECT has_table_privilege('pipeshub_vetted_kg', 'kg.node_keys', 'INSERT')").fetchone()[0] is True      # the sentinel's pin still needs it
        assert c.execute("SELECT has_table_privilege('pipeshub_vetted_kg', 'kg.records', 'INSERT')").fetchone()[0] is False       # only the writers' pins gave this one
        # a remaining pin keeps exactly the operations it needs: kg.links had insert and delete pins of the writers, the sentinel keeps insert
        assert [c.execute(f"SELECT has_table_privilege('pipeshub_vetted_kg', 'kg.links', '{op}')").fetchone()[0] for op in ("INSERT", "UPDATE", "DELETE")] == [True, False, False]
        c.execute("DELETE FROM kernel.vetted_write_pins WHERE proc = 'kg.sentinel_not_mine()'::regprocedure")
        c.execute("DELETE FROM kernel.function_registry WHERE proc = 'kg.sentinel_not_mine()'::regprocedure")
        c.execute("DROP FUNCTION kg.sentinel_not_mine()")
        c.execute("SELECT kernel._sync_vetted_privs('kg.node_keys'::regclass)")
        c.execute("SELECT kernel._sync_vetted_privs('kg.links'::regclass)")
        assert [tuple(x) for x in c.execute("SELECT rule, object FROM kernel.rls_violations")] == []
        assert c.execute("SELECT count(*) FROM kernel.pin_violations").fetchone()[0] == 0
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout


def test_downgrading_the_stamp_writer_alone_leaves_the_other_writers_and_a_clean_catalog(db):
    cluster, name = db
    url = cluster.url(name, "pipeshub_migrate")
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    r = run_migrate(url, "downgrade", "kg_0004", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert c.execute("SELECT count(*) FROM pg_proc WHERE pronamespace = 'kg'::regnamespace AND proname = 'w_stamps_set'").fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM pg_proc WHERE pronamespace = 'kg'::regnamespace AND proname LIKE 'w\\_%'").fetchone()[0] == 16
        assert [tuple(x) for x in c.execute("SELECT rule, object FROM kernel.rls_violations")] == []
        assert c.execute("SELECT count(*) FROM kernel.pin_violations").fetchone()[0] == 0
        assert c.execute("SELECT has_table_privilege('pipeshub_vetted_kg', 'kg.records', 'INSERT')").fetchone()[0] is True      # the records writer's pin still needs it
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert c.execute("SELECT count(*) FROM pg_proc WHERE pronamespace = 'kg'::regnamespace AND proname = 'w_stamps_set'").fetchone()[0] == 1


def test_downgrading_the_restamp_queue_removes_only_its_own_objects(db):
    cluster, name = db
    url = cluster.url(name, "pipeshub_migrate")
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    r = run_migrate(url, "downgrade", "kg_0005", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert c.execute("SELECT to_regclass('kg.restamp_queue') IS NULL").fetchone()[0] is True
        assert c.execute("SELECT to_regclass('kg.job_id_seq') IS NULL").fetchone()[0] is True
        assert c.execute("SELECT count(*) FROM information_schema.columns WHERE table_schema = 'kg' AND table_name = 'records' AND column_name = 'fence_job'").fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM pg_proc WHERE pronamespace = 'kg'::regnamespace AND proname IN ('w_fence_rows', 'w_queue_add', 'w_queue_touch', 'w_queue_release', 'w_queue_done')").fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM pg_proc WHERE pronamespace = 'kg'::regnamespace AND proname LIKE 'w\\_%'").fetchone()[0] == 17        # the stamp writer and the rest stay
        assert [tuple(x) for x in c.execute("SELECT rule, object FROM kernel.rls_violations")] == []
        assert c.execute("SELECT count(*) FROM kernel.pin_violations").fetchone()[0] == 0
        assert c.execute("SELECT has_table_privilege('pipeshub_vetted_kg', 'kg.records', 'UPDATE')").fetchone()[0] is True       # the records writers' pins still need it
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert c.execute("SELECT to_regclass('kg.restamp_queue') IS NOT NULL").fetchone()[0] is True




def test_downgrading_the_access_lists_removes_only_their_own_objects(db):
    cluster, name = db
    url = cluster.url(name, "pipeshub_migrate")
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    r = run_migrate(url, "downgrade", "kg_0007", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert c.execute("SELECT to_regclass('kg.scopes') IS NULL").fetchone()[0] is True
        assert c.execute("SELECT count(*) FROM information_schema.columns WHERE table_schema = 'kg' AND table_name = 'records' AND column_name = 'r13'").fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM pg_proc WHERE pronamespace = 'kg'::regnamespace AND proname IN ('w_scopes_set', 'w_scopes_delete', 'w_r13_set')").fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM pg_proc WHERE pronamespace = 'kg'::regnamespace AND proname LIKE 'w\\_%'").fetchone()[0] == 22      # the rest stay
        assert [tuple(x) for x in c.execute("SELECT rule, object FROM kernel.rls_violations")] == []
        assert c.execute("SELECT count(*) FROM kernel.pin_violations").fetchone()[0] == 0
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert c.execute("SELECT to_regclass('kg.scopes') IS NOT NULL").fetchone()[0] is True


def test_downgrading_the_listing_writer_removes_only_its_own_objects(db):
    cluster, name = db
    url = cluster.url(name, "pipeshub_migrate")
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    r = run_migrate(url, "downgrade", "kg_0008", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert c.execute("SELECT count(*) FROM pg_proc WHERE pronamespace = 'kg'::regnamespace AND proname = 'w_listing_set'").fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM pg_proc WHERE pronamespace = 'kg'::regnamespace AND proname LIKE 'w\\_%'").fetchone()[0] == 25      # the rest stay
        assert c.execute("SELECT count(*) FROM information_schema.columns WHERE table_schema = 'kg' AND table_name = 'records' AND column_name IN ('folder', 'hide_children', 'alien')").fetchone()[0] == 3
        assert c.execute("SELECT count(*) FROM kernel.pin_violations").fetchone()[0] == 0
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert c.execute("SELECT count(*) FROM pg_proc WHERE pronamespace = 'kg'::regnamespace AND proname = 'w_listing_set'").fetchone()[0] == 1


@pytest.mark.parametrize("down, writer, old_check", [("kg_0009", "w_records_upsert", "%4000%"), ("kg_0011", "w_grants_set", "%p_roles has an item of the wrong length%"),
                                                     ("kg_0016", "w_records_upsert", "%'RESTRICTED')%")],
                         ids=["kg_0010-long-names", "kg_0012-long-roles", "kg_0017-parent-and-grant"])
def test_downgrading_a_revision_that_relaxes_a_writer_keeps_the_writer_and_an_upgrade_replaces_it(db, down, writer, old_check):
    """kg_0010, kg_0012 and kg_0017 replace the body of a writer kg_0002 owns: a downgrade keeps the writer, its registry row and its pin (kg_0002 runs the same generated file),
    and an upgrade from there replaces it again with nothing left over."""
    cluster, name = db
    url = cluster.url(name, "pipeshub_migrate")
    sig = f"'kg.{writer}'::regproc::regprocedure"

    def state(c) -> tuple:
        return (c.execute("SELECT count(*) FROM pg_proc WHERE pronamespace = 'kg'::regnamespace AND proname = %s", (writer,)).fetchone()[0],
                c.execute(f"SELECT count(*) FROM kernel.function_registry WHERE proc = {sig}").fetchone()[0],
                c.execute(f"SELECT count(*) FROM kernel.vetted_write_pins WHERE proc = {sig}").fetchone()[0],
                c.execute("SELECT count(*) FROM pg_proc WHERE pronamespace = 'kg'::regnamespace AND proname = %s AND prosrc LIKE %s", (writer, old_check)).fetchone()[0])
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    r = run_migrate(url, "downgrade", down, PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert state(c) == (1, 1, 1, 0)
        assert [tuple(x) for x in c.execute("SELECT rule, object FROM kernel.rls_violations")] == []
        assert c.execute("SELECT count(*) FROM kernel.pin_violations").fetchone()[0] == 0
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert state(c) == (1, 1, 1, 0)
        assert c.execute("SELECT count(*) FROM kernel.pin_violations").fetchone()[0] == 0
        assert c.execute("SELECT count(DISTINCT proc) FROM kernel.vetted_write_pins WHERE rel::text LIKE 'kg.%'").fetchone()[0] == 42


def test_a_function_that_only_shares_a_writers_name_is_not_taken_away_with_the_writers(db):
    """The writers are selected by exact signature: an overload of a writer's name keeps its function, its registry row and its pin."""
    cluster, name = db
    url = cluster.url(name, "pipeshub_migrate")
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        c.execute("CREATE FUNCTION kg.w_records_upsert(text) RETURNS int LANGUAGE sql AS 'SELECT 1'")
        c.execute("INSERT INTO kernel.function_registry (proc, class) VALUES ('kg.w_records_upsert(text)'::regprocedure, 'read')")
        c.execute("INSERT INTO kernel.vetted_write_pins (proc, rel, op, key_cols, set_cols, txn_col, max_items) VALUES ('kg.w_records_upsert(text)'::regprocedure, 'kg.links'::regclass, 'insert', NULL, NULL, NULL, 1)")
    r = run_migrate(url, "downgrade", "kg_0001", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert c.execute("SELECT count(*) FROM pg_proc WHERE pronamespace = 'kg'::regnamespace AND proname LIKE 'w\\_%'").fetchone()[0] == 1
        assert c.execute("SELECT count(*) FROM pg_proc WHERE oid = 'kg.w_records_upsert(text)'::regprocedure").fetchone()[0] == 1
        assert c.execute("SELECT count(*) FROM kernel.function_registry WHERE proc = 'kg.w_records_upsert(text)'::regprocedure").fetchone()[0] == 1
        assert c.execute("SELECT count(*) FROM kernel.vetted_write_pins WHERE proc = 'kg.w_records_upsert(text)'::regprocedure").fetchone()[0] == 1
        c.execute("DELETE FROM kernel.vetted_write_pins WHERE proc = 'kg.w_records_upsert(text)'::regprocedure")
        c.execute("DELETE FROM kernel.function_registry WHERE proc = 'kg.w_records_upsert(text)'::regprocedure")
        c.execute("DROP FUNCTION kg.w_records_upsert(text)")
        c.execute("SELECT kernel._sync_vetted_privs('kg.links'::regclass)")
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout


def _drop_one_writer_by_hand(c) -> str:
    from pathlib import Path

    from db.lib.vetted import load
    sig = next(f.signature for f in load(Path(__file__).resolve().parents[1] / "versions" / "kg" / "vetted" / "manifest.yaml") if f.qualified == "kg.w_links_delete")
    c.execute(f"DROP FUNCTION {sig}")
    return sig


def test_a_downgrade_refuses_when_a_dropped_writer_left_its_rows_behind(db):
    cluster, name = db
    url = cluster.url(name, "pipeshub_migrate")
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        _drop_one_writer_by_hand(c)
    r = run_migrate(url, "downgrade", "kg_0002", PG_MIGRATE_ALLOW_DOWNGRADE="1")      # the later revisions take their own writers back first, each in its own step
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        pins = c.execute("SELECT count(*) FROM kernel.vetted_write_pins").fetchone()[0]
    r = run_migrate(url, "downgrade", "kg_0001", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode != 0 and "no longer exists" in r.stdout, r.stdout
    with connect(cluster, name) as c:        # nothing was deleted or dropped
        assert c.execute("SELECT count(*) FROM kernel.vetted_write_pins").fetchone()[0] == pins
        assert c.execute("SELECT count(*) FROM pg_proc WHERE pronamespace = 'kg'::regnamespace AND proname LIKE 'w\\_%'").fetchone()[0] == 15


def test_a_downgrade_goes_through_when_a_dropped_writer_took_its_rows_with_it(db):
    cluster, name = db
    url = cluster.url(name, "pipeshub_migrate")
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        sig = _drop_one_writer_by_hand(c)
        c.execute("DELETE FROM kernel.vetted_write_pins WHERE proc::oid NOT IN (SELECT oid FROM pg_proc)")
        c.execute("DELETE FROM kernel.function_registry WHERE proc::oid NOT IN (SELECT oid FROM pg_proc)")
        assert sig
        c.execute("SELECT kernel._sync_vetted_privs('kg.links'::regclass)")
    r = run_migrate(url, "downgrade", "kg_0001", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert [tuple(x) for x in c.execute("SELECT rule, object FROM kernel.rls_violations")] == []
        assert c.execute("SELECT count(*) FROM pg_proc WHERE pronamespace = 'kg'::regnamespace AND proname LIKE 'w\\_%'").fetchone()[0] == 0
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout


def test_downgrading_the_projector_epoch_gives_the_writers_back_their_earlier_signatures(db):
    """kg_0013 down: the six writers lose the projection code epoch again (the signatures of kg_0012, which the code of that release calls), the catalog stays
    clean, and an upgrade takes it back with nothing left over."""
    cluster, name = db
    url = cluster.url(name, "pipeshub_migrate")
    old = ["kg.w_stamps_set(bigint[],smallint[],text[],smallint[],bytea[],bigint[],boolean[],boolean[],boolean[],boolean[],smallint[],boolean[])",
           "kg.w_fence_rows(bigint[],smallint[],text[],smallint[],bigint[])", "kg.w_queue_touch(bigint,bigint,text,integer,text)", "kg.w_queue_done(bigint)",
           "kg.w_changes_ack()", "kg.w_changes_delete(bigint[])"]
    new = [s[:-1] + (",integer)" if not s.endswith("()") else "integer)") for s in old]

    def present(c, sigs: list[str]) -> list[bool]:
        return [c.execute("SELECT to_regprocedure(%s) IS NOT NULL", (s,)).fetchone()[0] for s in sigs]

    def clean_catalog(c, pinned: int) -> None:
        assert [tuple(x) for x in c.execute("SELECT rule, object FROM kernel.rls_violations")] == []
        assert c.execute("SELECT count(*) FROM kernel.pin_violations").fetchone()[0] == 0
        assert c.execute("SELECT count(DISTINCT proc) FROM kernel.vetted_write_pins WHERE rel::text LIKE 'kg.%'").fetchone()[0] == pinned

    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert present(c, old) == [False] * 6 and present(c, new) == [True] * 6
    r = run_migrate(url, "downgrade", "kg_0012", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert present(c, old) == [True] * 6 and present(c, new) == [False] * 6
        clean_catalog(c, 26)                                                # the counters' two writers (kg_0015), the analyze request's (kg_0016), the trash writer (kg_0019), pc_top's (kg_0024), the grant marks' (kg_0025), the knowledge-base listing's (kg_0026), node_parent's (kg_0027) and the stamps-with-r13 one (kg_0028) went down too
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert present(c, old) == [False] * 6 and present(c, new) == [True] * 6
        clean_catalog(c, 42)


def test_the_parent_child_links_revision_moves_the_floor_and_the_kinds_and_its_downgrade_takes_them_back(db):
    """kg_0014: the links writers take kind 3 (a PARENT_CHILD parent) and the projection writers refuse epoch 5 (code that wrote no such links); down to kg_0013, the
    writers take epoch 5 again and the links writers keep kind 3 (older code reads no such kind and drops the rows as it copies each node again), the catalog is clean;
    an upgrade takes the floor back."""
    import psycopg

    from .rls_fixture import ORG_A as org
    from .test_kg_writers import EPOCH, call
    cluster, name = db
    url = cluster.url(name, "pipeshub_migrate")

    def accepts(c, fn: str, args: tuple, epoch: int | None = None) -> bool:
        try:
            if epoch is None:
                call(c, fn, org, args)
            else:
                call(c, fn, org, args, epoch=epoch)
        except psycopg.errors.InvalidParameterValue:
            return False
        return True

    def state(c) -> tuple[bool, bool, bool]:
        return (accepts(c, "kg.w_links_set", ([1], [3], [2])), accepts(c, "kg.w_changes_ack", (), 5), accepts(c, "kg.w_changes_ack", (), EPOCH))

    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert state(c) == (True, False, True)
        assert c.execute("SELECT count(*) FROM kg.links WHERE kind = 3").fetchone()[0] == 1
    r = run_migrate(url, "downgrade", "kg_0013", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert state(c) == (True, True, True)
        assert [tuple(x) for x in c.execute("SELECT rule, object FROM kernel.rls_violations")] == []
        assert c.execute("SELECT count(*) FROM kernel.pin_violations").fetchone()[0] == 0
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert state(c) == (True, False, True)
        assert c.execute("SELECT count(DISTINCT proc) FROM kernel.vetted_write_pins WHERE rel::text LIKE 'kg.%'").fetchone()[0] == 42


def test_the_parent_and_grant_revision_moves_the_floor_and_its_downgrade_takes_it_back(db):
    """kg_0017: the projection writers refuse epoch 6 (code that read PARENT_AND_GRANT as an unknown rule) and the records writer takes the rule; down to kg_0016,
    the writers take epoch 6 again and the records writer keeps the rule (older code never writes it), the catalog is clean; an upgrade takes the floor back."""
    import psycopg

    from .rls_fixture import ORG_A as org
    from .test_kg_writers import EPOCH, call
    cluster, name = db
    url = cluster.url(name, "pipeshub_migrate")

    def state(c) -> tuple[bool, bool, int]:
        took = []
        for epoch in (6, EPOCH):
            try:
                call(c, "kg.w_changes_ack", org, (), epoch=epoch)
                took.append(True)
            except psycopg.errors.InvalidParameterValue:
                took.append(False)
        rule = c.execute("SELECT count(*) FROM pg_proc WHERE pronamespace = 'kg'::regnamespace AND proname = 'w_records_upsert' AND prosrc LIKE %s",
                         ("%'PARENT_AND_GRANT')%",)).fetchone()[0]
        return (*took, rule)

    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert state(c) == (False, True, 1)
    r = run_migrate(url, "downgrade", "kg_0016", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert state(c) == (True, True, 1)
        assert [tuple(x) for x in c.execute("SELECT rule, object FROM kernel.rls_violations")] == []
        assert c.execute("SELECT count(*) FROM kernel.pin_violations").fetchone()[0] == 0
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert state(c) == (False, True, 1)
        assert c.execute("SELECT count(DISTINCT proc) FROM kernel.vetted_write_pins WHERE rel::text LIKE 'kg.%'").fetchone()[0] == 42


def test_the_trash_revision_moves_the_floor_and_its_downgrade_takes_back_its_columns_and_its_writer(db):
    """kg_0019: the trash columns, their writer and indexes, the projected delete time and batch, and the projection writers refuse epoch 7 (code that wrote no trash
    columns); down to kg_0018, the writer, the columns and the indexes are gone, the projected subset is kg_0018's, epoch 7 is taken again and the catalog is clean; an
    upgrade brings them back."""
    import psycopg

    from .rls_fixture import ORG_A as org
    from .test_kg_writers import EPOCH, call
    cluster, name = db
    url = cluster.url(name, "pipeshub_migrate")

    def state(c) -> tuple:
        took = []
        for epoch in (7, EPOCH):
            try:
                call(c, "kg.w_changes_ack", org, (), epoch=epoch)
                took.append(True)
            except psycopg.errors.InvalidParameterValue:
                took.append(False)
        return (*took,
                c.execute("SELECT count(*) FROM pg_proc WHERE pronamespace = 'kg'::regnamespace AND proname = 'w_trash_set'").fetchone()[0],
                c.execute("SELECT count(*) FROM information_schema.columns WHERE table_schema = 'kg' AND table_name = 'records' AND column_name IN ('deleted_ms', 'delete_batch')").fetchone()[0],
                c.execute("SELECT count(*) FROM pg_indexes WHERE schemaname = 'kg' AND indexname IN ('records_trash', 'records_trash_batch')").fetchone()[0],
                c.execute("""SELECT kg.proj_doc('records', '{"deleteBatchId": "b", "deletedAtTimestamp": 1, "recordName": "n"}'::jsonb)::text""").fetchone()[0],
                # kg_0029's index of the same columns, valid
                c.execute("SELECT count(*) FROM pg_index WHERE indexrelid = to_regclass('kg.records_trash_app_batch') AND indisvalid").fetchone()[0])

    with_trash = '{"recordName": "n", "deleteBatchId": "b", "deletedAtTimestamp": 1}'
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert state(c) == (False, True, 1, 2, 2, with_trash, 1)
    r = run_migrate(url, "downgrade", "kg_0018", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert state(c) == (True, True, 0, 0, 0, '{"recordName": "n"}', 0)
        assert [tuple(x) for x in c.execute("SELECT rule, object FROM kernel.rls_violations")] == []
        assert c.execute("SELECT count(*) FROM kernel.pin_violations").fetchone()[0] == 0
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    # an install behind kg_0019: the online pre-build of kg_0029's index names columns kg_0019 adds, so kg_0029 builds it in the upgrade's transaction
    assert "index kg.records_trash_app_batch: built in the upgrade's transaction instead" in r.stdout, r.stdout
    with connect(cluster, name) as c:
        assert state(c) == (False, True, 1, 2, 2, with_trash, 1)
        assert c.execute("SELECT count(DISTINCT proc) FROM kernel.vetted_write_pins WHERE rel::text LIKE 'kg.%'").fetchone()[0] == 42



def test_the_trash_revision_never_touches_the_graph_tables():
    """kg_0019 changes kg.records (its columns and indexes), replaces kg.proj_doc, writes the kernel's registry and pin rows of its writers and relabels kg.projection_state
    (whose row security alone it lifts, for that statement); it reads no graph row and changes no graph table, so no graph read or write waits for it. The copies made before
    it are brought up to date by the bootstrap job, connector by connector (kg.backfill.fill_trash)."""
    import re
    from pathlib import Path
    d = Path(__file__).resolve().parents[1] / "versions" / "kg"
    text = (d / "0019_trash.py").read_text(encoding="utf-8") + (d / "0019_trash.sql").read_text(encoding="utf-8")
    assert "graph." not in text
    assert set(re.findall(r"ALTER TABLE (\S+) (?:NO )?FORCE ROW LEVEL SECURITY", text)) == {"kg.projection_state"}


def test_a_copy_labelled_epoch_8_when_the_trash_columns_are_added_is_relabelled_7_for_the_fill(db):
    """After a downgrade to kg_0018 and an upgrade back, the trash columns are new and empty: a copy labelled epoch 8 (or later) must not be served from them. Both directions
    label it epoch 7, which the bootstrap fills in place before serving it again; kg_0018's code serves epoch 7 copies."""
    from .rls_fixture import ORG_A as org
    cluster, name = db
    url = cluster.url(name, "pipeshub_migrate")
    assert run_migrate(url).returncode == 0

    def epochs(c) -> list[int]:
        return [r[0] for r in c.execute("SELECT code_epoch FROM kg.projection_state WHERE org_id = %s ORDER BY app_sk", (org,))]
    with connect(cluster, name) as c:
        c.execute("INSERT INTO kg.projection_state (org_id, app_sk, code_epoch, mode, backfill_cursor, verified_at) VALUES (%s, 1, 8, 'enforce', 'done', now()), (%s, 2, 6, 'legacy', 'done', NULL)",
                  (org, org))
    r = run_migrate(url, "downgrade", "kg_0018", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert epochs(c) == [7, 6]
        c.execute("UPDATE kg.projection_state SET code_epoch = 8 WHERE org_id = %s AND app_sk = 1", (org,))      # as a downgrade that did not relabel left it
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert epochs(c) == [7, 6]
        assert c.execute("SELECT mode, backfill_cursor, verified_at IS NOT NULL FROM kg.projection_state WHERE org_id = %s AND app_sk = 1", (org,)).fetchone() == ("enforce", "done", True)
        assert c.execute("SELECT relforcerowsecurity FROM pg_class WHERE oid = 'kg.projection_state'::regclass").fetchone()[0] is True
        assert [tuple(x) for x in c.execute("SELECT rule, object FROM kernel.rls_violations")] == []


def test_the_counters_revision_keeps_no_facet_2_and_its_downgrade_keeps_it_again(db):
    """kg_0023: a live, decided record adds a facet 1 delta and no facet 2 delta, and the facet 2 rows kept before the upgrade are gone; down to kg_0022 a write adds facet 2
    deltas again (kg_0015's body) and the catalog is clean."""
    from .rls_fixture import ORG_A as org
    from .test_kg_writers import call, rec_args, rec_values
    cluster, name = db
    url = cluster.url(name, "pipeshub_migrate")

    def write(c, sk: int) -> None:
        rid = f"rec-{sk}"
        call(c, "kg.w_records_upsert", org, rec_args((sk, rec_values(id=rid, deleted=False))))
        call(c, "kg.w_stamps_set", org, ([sk], [3], [rid], [3], [b"\x00\x01"], [9], [True], [True], [False], [True], [4], [False]))
        call(c, "kg.w_r13_set", org, ([sk], [3], [rid], [3], [False]))

    def facets(c) -> list[tuple]:
        return [tuple(r) for r in c.execute("SELECT facet, sum(n)::int FROM kg.counts WHERE org_id = %s AND app_sk <> 0 GROUP BY facet ORDER BY facet", (org,))]

    assert run_migrate(url).returncode == 0
    r = run_migrate(url, "downgrade", "kg_0022", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        write(c, 11)
        assert facets(c) == [(1, 1), (2, 1)]
        assert [tuple(x) for x in c.execute("SELECT rule, object FROM kernel.rls_violations")] == []
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert facets(c) == [(1, 1)]                                         # the facet 2 rows of every org are gone
        write(c, 12)
        assert facets(c) == [(1, 2)]
        assert c.execute("SELECT relforcerowsecurity FROM pg_class WHERE oid = 'kg.counts'::regclass").fetchone()[0] is True
        assert [tuple(x) for x in c.execute("SELECT rule, object FROM kernel.rls_violations")] == []


def test_the_capture_only_revision_refuses_a_services_own_row_and_its_downgrade_takes_the_refusal_back(db):
    """kg_0022: a change-log row a service inserts itself is refused; down to kg_0021 it is taken again (kg_0004's body) and the catalog is clean; an upgrade refuses it again."""
    import psycopg

    from .rls_fixture import ORG_A as org
    from .test_vetted_pins import unit
    cluster, name = db
    url = cluster.url(name, "pipeshub_migrate")

    def takes(c) -> bool:
        try:
            with unit(c, "pipeshub_query", org):
                c.execute("INSERT INTO kg.graph_changes (org_id, ends) VALUES (%s, ARRAY['3:forged'])", (org,))
        except psycopg.errors.InsufficientPrivilege:
            return False
        c.execute("DELETE FROM kg.graph_changes")
        return True

    assert run_migrate(url).returncode == 0
    with connect(cluster, name) as c:
        assert not takes(c)
    r = run_migrate(url, "downgrade", "kg_0021", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert takes(c)
        assert [tuple(x) for x in c.execute("SELECT rule, object FROM kernel.rls_violations")] == []
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert not takes(c)
        assert [tuple(x) for x in c.execute("SELECT rule, object FROM kernel.rls_violations")] == []


def test_the_grant_only_revision_moves_the_floor_and_its_downgrade_takes_back_the_mark_and_the_relabel(db):
    """kg_0021: the change log's rows carry grant_only (the capture sets it), the projection writers refuse epoch 8 (code that compiled stamps from the graph's grants) and copies
    labelled 8 are relabelled 9; down to kg_0020, the column and the capture's mark are gone, epoch 8 is taken again, copies labelled 9 are 8 again and the catalog is clean; an
    upgrade brings them back."""
    import psycopg

    from .rls_fixture import ORG_A as org
    from .test_kg_writers import EPOCH, call
    cluster, name = db
    url = cluster.url(name, "pipeshub_migrate")

    def state(c) -> tuple:
        took = []
        for epoch in (8, EPOCH):
            try:
                call(c, "kg.w_changes_ack", org, (), epoch=epoch)
                took.append(True)
            except psycopg.errors.InvalidParameterValue:
                took.append(False)
        return (*took,
                c.execute("SELECT count(*) FROM information_schema.columns WHERE table_schema = 'kg' AND table_name = 'graph_changes' AND column_name = 'grant_only'").fetchone()[0],
                "grant_only" in c.execute("SELECT prosrc FROM pg_proc WHERE oid = 'kg.log_graph_change()'::regprocedure").fetchone()[0],
                [r[0] for r in c.execute("SELECT code_epoch FROM kg.projection_state WHERE org_id = %s ORDER BY app_sk", (org,))])

    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert state(c) == (False, True, 1, True, [])
        c.execute("INSERT INTO kg.projection_state (org_id, app_sk, code_epoch, mode, backfill_cursor, verified_at) VALUES (%s, 1, 9, 'enforce', 'done', now()), (%s, 2, 0, 'legacy', NULL, NULL)",
                  (org, org))
    r = run_migrate(url, "downgrade", "kg_0020", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert state(c) == (True, True, 0, False, [8, 0])
        assert [tuple(x) for x in c.execute("SELECT rule, object FROM kernel.rls_violations")] == []
        assert c.execute("SELECT count(*) FROM kernel.pin_violations").fetchone()[0] == 0
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert state(c) == (False, True, 1, True, [9, 0])
        assert c.execute("SELECT count(DISTINCT proc) FROM kernel.vetted_write_pins WHERE rel::text LIKE 'kg.%'").fetchone()[0] == 42


def test_the_root_revision_moves_the_floor_and_its_downgrade_takes_back_its_column_writer_index_and_relabel(db):
    """kg_0024: pc_top, its writer and index, and the projection writers refuse epoch 9 (code that wrote no pc_top); a copy labelled 10 or later is labelled 9 for the
    bootstrap's fill both ways (the column comes back false). Down to kg_0023, the writer, the index and the column are gone, epoch 9 is taken again and the catalog is
    clean; an upgrade brings them back."""
    import psycopg

    from .rls_fixture import ORG_A as org
    from .test_kg_writers import EPOCH, call
    cluster, name = db
    url = cluster.url(name, "pipeshub_migrate")

    def state(c) -> tuple:
        took = []
        for epoch in (9, EPOCH):
            try:
                call(c, "kg.w_changes_ack", org, (), epoch=epoch)
                took.append(True)
            except psycopg.errors.InvalidParameterValue:
                took.append(False)
        return (*took,
                c.execute("SELECT count(*) FROM pg_proc WHERE pronamespace = 'kg'::regnamespace AND proname = 'w_pc_top_set'").fetchone()[0],
                c.execute("SELECT count(*) FROM information_schema.columns WHERE table_schema = 'kg' AND table_name = 'records' AND column_name = 'pc_top'").fetchone()[0],
                c.execute("SELECT count(*) FROM pg_indexes WHERE schemaname = 'kg' AND indexname = 'records_pc_tops'").fetchone()[0],
                [r[0] for r in c.execute("SELECT code_epoch FROM kg.projection_state WHERE org_id = %s ORDER BY app_sk", (org,))])

    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert state(c) == (False, True, 1, 1, 1, [])
        c.execute("INSERT INTO kg.projection_state (org_id, app_sk, code_epoch, mode, backfill_cursor, verified_at) VALUES (%s, 1, 10, 'enforce', 'done', now()), (%s, 2, 0, 'legacy', NULL, NULL)",
                  (org, org))
    r = run_migrate(url, "downgrade", "kg_0023", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert state(c) == (True, True, 0, 0, 0, [9, 0])
        assert [tuple(x) for x in c.execute("SELECT rule, object FROM kernel.rls_violations")] == []
        assert c.execute("SELECT count(*) FROM kernel.pin_violations").fetchone()[0] == 0
        c.execute("UPDATE kg.projection_state SET code_epoch = 10 WHERE org_id = %s AND app_sk = 1", (org,))      # as a downgrade that did not relabel left it
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert state(c) == (False, True, 1, 1, 1, [9, 0])
        assert c.execute("SELECT mode, backfill_cursor, verified_at IS NOT NULL FROM kg.projection_state WHERE org_id = %s AND app_sk = 1", (org,)).fetchone() == ("enforce", "done", True)
        assert c.execute("SELECT relforcerowsecurity FROM pg_class WHERE oid = 'kg.projection_state'::regclass").fetchone()[0] is True
        assert c.execute("SELECT count(DISTINCT proc) FROM kernel.vetted_write_pins WHERE rel::text LIKE 'kg.%'").fetchone()[0] == 42


def test_the_root_revision_never_touches_the_graph_tables():
    """kg_0024 changes kg.records (a column and an index), writes the kernel's registry and pin rows of its writers and relabels kg.projection_state (whose row security alone it
    lifts, for that statement); it reads no graph row. The copies made before it are filled by the bootstrap job from kg's own links (kg.backfill.fill_pc_tops)."""
    import re
    from pathlib import Path
    d = Path(__file__).resolve().parents[1] / "versions" / "kg"
    text = (d / "0024_pc_tops.py").read_text(encoding="utf-8") + (d / "0024_pc_tops.sql").read_text(encoding="utf-8")
    assert "graph." not in text
    assert set(re.findall(r"ALTER TABLE (\S+) (?:NO )?FORCE ROW LEVEL SECURITY", text)) == {"kg.projection_state"}


def test_the_grant_marks_revision_moves_the_floor_and_its_downgrade_takes_back_its_columns_writer_index_and_relabel(db):
    """kg_0025: the marks of grants, their writer and index, and the projection writers refuse epoch 10 (code that wrote no marks); a copy labelled 11 or later is labelled 10
    for the bootstrap's fill both ways (the marks come back at their defaults). Down to kg_0024, the writer, the index and the columns are gone, epoch 10 is taken again and
    the catalog is clean; an upgrade brings them back."""
    import psycopg

    from .rls_fixture import ORG_A as org
    from .test_kg_writers import EPOCH, call
    cluster, name = db
    url = cluster.url(name, "pipeshub_migrate")

    def state(c) -> tuple:
        took = []
        for epoch in (10, EPOCH):
            try:
                call(c, "kg.w_changes_ack", org, (), epoch=epoch)
                took.append(True)
            except psycopg.errors.InvalidParameterValue:
                took.append(False)
        return (*took,
                c.execute("SELECT count(*) FROM pg_proc WHERE pronamespace = 'kg'::regnamespace AND proname = 'w_grant_marks_set'").fetchone()[0],
                c.execute("SELECT count(*) FROM information_schema.columns WHERE table_schema = 'kg' AND table_name = 'scope_members' AND column_name IN ('parent_held', 'node_group')").fetchone()[0],
                c.execute("SELECT count(*) FROM pg_indexes WHERE schemaname = 'kg' AND indexname IN ('scope_members_tops', 'scope_members_grants')").fetchone()[0],
                [r[0] for r in c.execute("SELECT code_epoch FROM kg.projection_state WHERE org_id = %s ORDER BY app_sk", (org,))])

    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert state(c) == (False, True, 1, 2, 1, [])
        c.execute("INSERT INTO kg.projection_state (org_id, app_sk, code_epoch, mode, backfill_cursor, verified_at) VALUES (%s, 1, 11, 'enforce', 'done', now()), (%s, 2, 0, 'legacy', NULL, NULL)",
                  (org, org))
    r = run_migrate(url, "downgrade", "kg_0024", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert state(c) == (True, True, 0, 0, 0, [10, 0])
        assert [tuple(x) for x in c.execute("SELECT rule, object FROM kernel.rls_violations")] == []
        assert c.execute("SELECT count(*) FROM kernel.pin_violations").fetchone()[0] == 0
        c.execute("UPDATE kg.projection_state SET code_epoch = 11 WHERE org_id = %s AND app_sk = 1", (org,))      # as a downgrade that did not relabel left it
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert state(c) == (False, True, 1, 2, 1, [10, 0])
        assert c.execute("SELECT mode, backfill_cursor, verified_at IS NOT NULL FROM kg.projection_state WHERE org_id = %s AND app_sk = 1", (org,)).fetchone() == ("enforce", "done", True)
        assert c.execute("SELECT relforcerowsecurity FROM pg_class WHERE oid = 'kg.projection_state'::regclass").fetchone()[0] is True
        assert c.execute("SELECT count(DISTINCT proc) FROM kernel.vetted_write_pins WHERE rel::text LIKE 'kg.%'").fetchone()[0] == 42


def test_the_grant_marks_revision_never_touches_the_graph_tables():
    """kg_0025 changes kg.scope_members (two columns and an index), writes the kernel's registry and pin rows of its writers and relabels kg.projection_state (whose row
    security alone it lifts, for that statement); it reads no graph row. The copies made before it are filled by the bootstrap job from kg's own rows (kg.backfill.fill_grant_marks)."""
    import re
    from pathlib import Path
    d = Path(__file__).resolve().parents[1] / "versions" / "kg"
    text = (d / "0025_grant_marks.py").read_text(encoding="utf-8") + (d / "0025_grant_marks.sql").read_text(encoding="utf-8")
    assert "graph." not in text
    assert set(re.findall(r"ALTER TABLE (\S+) (?:NO )?FORCE ROW LEVEL SECURITY", text)) == {"kg.projection_state"}


def test_the_knowledge_base_listing_revision_moves_the_floor_and_its_downgrade_takes_back_its_columns_writer_capture_and_relabel(db):
    """kg_0026: the knowledge-base listing columns and their writer, the capture of a status, a connector name, an isOfType edge and a file document, and the projection writers
    refuse epoch 11 (code that wrote none of it); a copy labelled 12 or later is labelled 11 for the bootstrap's fill both ways. Down to kg_0025 the columns, the writer and the
    capture are gone, epoch 11 is taken again and the catalog is clean; an upgrade brings them back."""
    import psycopg

    from .rls_fixture import ORG_A as org
    from .test_kg_writers import EPOCH, call
    cluster, name = db
    url = cluster.url(name, "pipeshub_migrate")
    columns = ("indexing_status", "connector_name", "doc_created_ms", "doc_updated_ms", "file_size", "file_kind", "kb_odd")

    def state(c) -> tuple:
        took = []
        for epoch in (11, EPOCH):
            try:
                call(c, "kg.w_changes_ack", org, (), epoch=epoch)
                took.append(True)
            except psycopg.errors.InvalidParameterValue:
                took.append(False)
        return (*took,
                c.execute("SELECT count(*) FROM pg_proc WHERE pronamespace = 'kg'::regnamespace AND proname = 'w_kb_listing_set'").fetchone()[0],
                c.execute("SELECT count(*) FROM information_schema.columns WHERE table_schema = 'kg' AND table_name = 'records' AND column_name = ANY(%s)", (list(columns),)).fetchone()[0],
                c.execute("""SELECT kg.proj_doc('records', '{"indexingStatus": "DONE"}') ? 'indexingStatus', kg.proj_doc('files', '{"isFile": true}') IS NOT NULL,
                    (SELECT count(*) FROM kg.edge_ends('isOfType', 'records', 'r', 'files', 'f', '{}'))""").fetchone(),
                [r[0] for r in c.execute("SELECT code_epoch FROM kg.projection_state WHERE org_id = %s ORDER BY app_sk", (org,))])

    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert state(c) == (False, True, 1, 7, (True, True, 1), [])
        c.execute("INSERT INTO kg.projection_state (org_id, app_sk, code_epoch, mode, backfill_cursor, verified_at) VALUES (%s, 1, 12, 'enforce', 'done', now()), (%s, 2, 0, 'legacy', NULL, NULL)",
                  (org, org))
    r = run_migrate(url, "downgrade", "kg_0025", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert state(c) == (True, True, 0, 0, (False, False, 0), [11, 0])
        assert [tuple(x) for x in c.execute("SELECT rule, object FROM kernel.rls_violations")] == []
        assert c.execute("SELECT count(*) FROM kernel.pin_violations").fetchone()[0] == 0
        c.execute("UPDATE kg.projection_state SET code_epoch = 12 WHERE org_id = %s AND app_sk = 1", (org,))      # as a downgrade that did not relabel left it
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert state(c) == (False, True, 1, 7, (True, True, 1), [11, 0])
        assert c.execute("SELECT mode, backfill_cursor, verified_at IS NOT NULL FROM kg.projection_state WHERE org_id = %s AND app_sk = 1", (org,)).fetchone() == ("enforce", "done", True)
        assert c.execute("SELECT relforcerowsecurity FROM pg_class WHERE oid = 'kg.projection_state'::regclass").fetchone()[0] is True
        assert c.execute("SELECT count(DISTINCT proc) FROM kernel.vetted_write_pins WHERE rel::text LIKE 'kg.%'").fetchone()[0] == 42


def test_the_grant_parent_revision_moves_the_floor_and_its_downgrade_takes_back_its_column_writer_index_and_relabel(db):
    """kg_0027: the node_parent mark of grants, its writer, the chain-top index with the mark, and the projection writers refuse epoch 12 (code that wrote no node_parent); a
    copy labelled 13 or later is labelled 12 for the bootstrap's fill both ways. Down to kg_0026 the writer and the column are gone, the index is kg_0025's again, epoch 12 is
    taken again and the catalog is clean; an upgrade brings them back."""
    import psycopg

    from .rls_fixture import ORG_A as org
    from .test_kg_writers import EPOCH, call
    cluster, name = db
    url = cluster.url(name, "pipeshub_migrate")

    def state(c) -> tuple:
        took = []
        for epoch in (12, EPOCH):
            try:
                call(c, "kg.w_changes_ack", org, (), epoch=epoch)
                took.append(True)
            except psycopg.errors.InvalidParameterValue:
                took.append(False)
        return (*took,
                c.execute("SELECT count(*) FROM pg_proc WHERE pronamespace = 'kg'::regnamespace AND proname = 'w_grant_parent_set'").fetchone()[0],
                c.execute("SELECT count(*) FROM information_schema.columns WHERE table_schema = 'kg' AND table_name = 'scope_members' AND column_name = 'node_parent'").fetchone()[0],
                c.execute("SELECT indexdef LIKE '%node_parent%' FROM pg_indexes WHERE schemaname = 'kg' AND indexname IN ('scope_members_tops', 'scope_members_grants')").fetchone()[0],
                [r[0] for r in c.execute("SELECT code_epoch FROM kg.projection_state WHERE org_id = %s ORDER BY app_sk", (org,))])

    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert state(c) == (False, True, 1, 1, True, [])
        c.execute("INSERT INTO kg.projection_state (org_id, app_sk, code_epoch, mode, backfill_cursor, verified_at) VALUES (%s, 1, 13, 'enforce', 'done', now()), (%s, 2, 0, 'legacy', NULL, NULL)",
                  (org, org))
    r = run_migrate(url, "downgrade", "kg_0026", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert state(c) == (True, True, 0, 0, False, [12, 0])
        assert [tuple(x) for x in c.execute("SELECT rule, object FROM kernel.rls_violations")] == []
        assert c.execute("SELECT count(*) FROM kernel.pin_violations").fetchone()[0] == 0
        assert c.execute("SELECT count(DISTINCT proc) FROM kernel.vetted_write_pins WHERE rel::text LIKE 'kg.%'").fetchone()[0] == 33
        c.execute("UPDATE kg.projection_state SET code_epoch = 13 WHERE org_id = %s AND app_sk = 1", (org,))      # as a downgrade that did not relabel left it
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert state(c) == (False, True, 1, 1, True, [12, 0])
        assert c.execute("SELECT mode, backfill_cursor, verified_at IS NOT NULL FROM kg.projection_state WHERE org_id = %s AND app_sk = 1", (org,)).fetchone() == ("enforce", "done", True)
        assert c.execute("SELECT relforcerowsecurity FROM pg_class WHERE oid = 'kg.projection_state'::regclass").fetchone()[0] is True
        assert c.execute("SELECT count(DISTINCT proc) FROM kernel.vetted_write_pins WHERE rel::text LIKE 'kg.%'").fetchone()[0] == 42


def test_the_grant_parent_revision_never_touches_the_graph_tables():
    """kg_0027 changes kg.scope_members (a column and an index), writes the kernel's registry and pin rows of its writers and relabels kg.projection_state (whose row security
    alone it lifts, for that statement); it reads no graph row. The copies made before it are filled by the bootstrap job from kg's own rows (kg.backfill.fill_grant_parents)."""
    import re
    from pathlib import Path
    d = Path(__file__).resolve().parents[1] / "versions" / "kg"
    text = (d / "0027_grant_parent.py").read_text(encoding="utf-8") + (d / "0027_grant_parent.sql").read_text(encoding="utf-8")
    assert "graph." not in text
    assert set(re.findall(r"ALTER TABLE (\S+) (?:NO )?FORCE ROW LEVEL SECURITY", text)) == {"kg.projection_state"}


def test_the_stamps_r13_revision_adds_one_writer_and_its_downgrade_takes_it_back(db):
    """kg_0028: kg.w_stamps_r13_set, its registry row and its pin; down to kg_0027 they are gone and the catalog is clean, and w_stamps_set and w_r13_set (which the previous
    release calls) are there both ways."""
    cluster, name = db
    url = cluster.url(name, "pipeshub_migrate")

    def state(c) -> tuple:
        procs = [c.execute("SELECT count(*) FROM pg_proc WHERE pronamespace = 'kg'::regnamespace AND proname = %s", (n,)).fetchone()[0]
                 for n in ("w_stamps_r13_set", "w_stamps_set", "w_r13_set")]
        return (*procs, c.execute("SELECT count(DISTINCT proc) FROM kernel.vetted_write_pins WHERE rel::text LIKE 'kg.%'").fetchone()[0])
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert state(c) == (1, 1, 1, 42)
    r = run_migrate(url, "downgrade", "kg_0027", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert state(c) == (0, 1, 1, 34)
        assert [tuple(x) for x in c.execute("SELECT rule, object FROM kernel.rls_violations")] == []
        assert c.execute("SELECT count(*) FROM kernel.pin_violations").fetchone()[0] == 0
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert state(c) == (1, 1, 1, 42)


def test_the_gone_deletes_revision_adds_four_writers_and_its_downgrade_takes_them_back(db):
    """kg_0033: the deletes of node keys, projection state, classes and their anchors, with their registry rows and pins; down to kg_0032 they are gone, the vetted
    role keeps no DELETE it has no pin for, and the catalog is clean."""
    cluster, name = db
    url = cluster.url(name, "pipeshub_migrate")
    names = ("w_node_keys_delete", "w_projection_delete", "w_classes_delete", "w_class_literals_delete")

    def state(c) -> tuple:
        procs = c.execute("SELECT count(*) FROM pg_proc WHERE pronamespace = 'kg'::regnamespace AND proname = ANY(%s)", (list(names),)).fetchone()[0]
        deletes = c.execute("SELECT count(*) FROM unnest(ARRAY['kg.node_keys', 'kg.projection_state', 'kg.scope_classes', 'kg.class_literals']) t "
                            "WHERE has_table_privilege('pipeshub_vetted_kg', t, 'DELETE')").fetchone()[0]
        return procs, deletes, c.execute("SELECT count(DISTINCT proc) FROM kernel.vetted_write_pins WHERE rel::text LIKE 'kg.%'").fetchone()[0]
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert state(c) == (4, 4, 42)
    r = run_migrate(url, "downgrade", "kg_0032", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert state(c) == (0, 0, 35)
        assert [tuple(x) for x in c.execute("SELECT rule, object FROM kernel.rls_violations")] == []
        assert c.execute("SELECT count(*) FROM kernel.pin_violations").fetchone()[0] == 0
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert state(c) == (4, 4, 42)


def test_the_write_marks_revision_adds_its_triggers_and_its_downgrade_takes_them_back(db):
    """kg_0034: the write mark function, its reviewed exemption and its six statement triggers on kg.records and kg.links; down to kg_0033 they are gone, the
    counters' own triggers stay, and the catalog is clean."""
    cluster, name = db
    url = cluster.url(name, "pipeshub_migrate")

    def state(c) -> tuple:
        triggers = c.execute("SELECT count(*) FROM pg_trigger WHERE tgfoid = to_regprocedure('kg.write_mark()') AND NOT tgisinternal").fetchone()[0]
        exempt = c.execute("SELECT count(*) FROM kernel.trigger_exemptions WHERE proc::text = 'kg.write_mark()'").fetchone()[0]
        counters = c.execute("SELECT count(*) FROM pg_trigger WHERE tgfoid = 'kg.count_change()'::regprocedure AND NOT tgisinternal").fetchone()[0]
        return triggers, exempt, counters
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert state(c) == (6, 1, 3)
    r = run_migrate(url, "downgrade", "kg_0033", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert state(c) == (0, 0, 3)
        assert c.execute("SELECT to_regprocedure('kg.write_mark()')").fetchone()[0] is None
        assert [tuple(x) for x in c.execute("SELECT rule, object FROM kernel.rls_violations")] == []
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert state(c) == (6, 1, 3)


def test_the_depths_revision_adds_its_columns_trigger_writers_and_index_and_its_downgrade_takes_them_back(db):
    """kg_0035: kg.records.hdepth, kg.projection_state.depth_ready, the depth trigger function with its exemption and six statement triggers, its restore trigger,
    three writers with their pins and the depth index; down to kg_0034 they are gone, the vetted role keeps no grant they gave it, and the catalog is clean."""
    cluster, name = db
    url = cluster.url(name, "pipeshub_migrate")
    names = ("w_depth_set", "w_depth_pending", "w_depth_ready")

    def state(c) -> tuple:
        cols = c.execute("SELECT count(*) FROM pg_attribute WHERE NOT attisdropped AND ((attrelid = 'kg.records'::regclass AND attname = 'hdepth') "
                         "OR (attrelid = 'kg.projection_state'::regclass AND attname = 'depth_ready'))").fetchone()[0]
        procs = c.execute("SELECT count(*) FROM pg_proc WHERE pronamespace = 'kg'::regnamespace AND proname = ANY(%s)", ([*names, "depth_stale", "depth_restored"],)).fetchone()[0]
        triggers = c.execute("SELECT count(*) FROM pg_trigger WHERE (tgfoid = to_regprocedure('kg.depth_stale()') OR tgname = 'kg_projection_depth_restore') "
                             "AND NOT tgisinternal").fetchone()[0]
        exempt = c.execute("SELECT count(*) FROM kernel.trigger_exemptions WHERE proc::text = 'kg.depth_stale()'").fetchone()[0]
        index = c.execute("SELECT to_regclass('kg.records_depth_pending') IS NOT NULL").fetchone()[0]
        return cols, procs, triggers, exempt, index, c.execute("SELECT count(DISTINCT proc) FROM kernel.vetted_write_pins WHERE rel::text LIKE 'kg.%'").fetchone()[0]
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert state(c) == (2, 5, 7, 1, True, 42)
    r = run_migrate(url, "downgrade", "kg_0034", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert state(c) == (0, 0, 0, 0, False, 39)
        assert c.execute("SELECT to_regclass('kg.records_depth_name') IS NULL AND to_regclass('kg.records_depth_updated') IS NULL").fetchone()[0]
        assert [tuple(x) for x in c.execute("SELECT rule, object FROM kernel.rls_violations")] == []
        assert c.execute("SELECT count(*) FROM kernel.pin_violations").fetchone()[0] == 0
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert state(c) == (2, 5, 7, 1, True, 42)


def test_a_retired_index_whose_drop_was_stopped_half_way_is_dropped_by_the_next_run(db):
    """The drop of a retired index runs after the commit, without blocking the table: first it marks the index invalid, then it waits for the
    transactions that may still use it. A runner stopped in that wait leaves an invalid index, which the next run drops; it refuses any other one."""
    cluster, name = db
    url = cluster.url(name, "pipeshub_migrate")
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout

    def stop_half_way(index: str) -> None:
        with connect(cluster, name) as reader, connect(cluster, name) as owner:
            owner.execute(f"CREATE INDEX {index} ON retrieval.record_index_v2 (org_id, connector_id, record_id)")
            reader.execute("BEGIN")
            reader.execute("SELECT 1 FROM retrieval.record_index_v2 LIMIT 1")
            owner.execute("SET statement_timeout = '500ms'")
            with pytest.raises(psycopg.errors.QueryCanceled):
                owner.execute(f"DROP INDEX CONCURRENTLY retrieval.{index}")
            reader.execute("ROLLBACK")

    def invalid() -> list[str]:
        with connect(cluster, name) as c:
            return [x[0] for x in c.execute("SELECT object FROM kernel.rls_violations WHERE rule = '23 invalid index' ORDER BY 1")]
    stop_half_way("record_index_v2_connector")
    assert invalid() == ["retrieval.record_index_v2_connector"]
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    assert "index retrieval.record_index_v2_connector: dropped (retired by a revision)" in r.stdout, r.stdout
    assert invalid() == []
    stop_half_way("record_index_v2_other")
    r = run_migrate(url)
    assert r.returncode != 0 and "('23 invalid index', 'retrieval.record_index_v2_other')" in r.stdout, r.stdout


@pytest.mark.parametrize(("before", "made", "retired"), [(35, ("records_depth_updated",), ("records_depth_name",)),
                                                         (41, ("records_types", "records_groups", "links_more", "records_below", "records_list_updated_path", "records_children_updated_class",
                                                           "scope_members_grants", "principal_closure_by_app"),
                                                          ("records_list_updated_desc", "records_children_updated_desc", "scope_members_viewer", "scope_members_tops"))])
def test_a_revisions_indexes_are_built_online_those_they_replace_retired_after_the_commit_and_the_downgrade_restores_them(db, before, made, retired):
    """kg_0036 and kg_0042: from the revision before, the new indexes are built before the upgrade's transaction and the old ones are dropped after its commit; down again
    the old indexes are back and the new ones gone, with a clean catalog; up again, the same as the first time."""
    def _indexes(c) -> tuple[bool | None, bool | None]:
        """Whether the old indexes are all there and valid, and the new ones (None: some of them)."""
        def valid(indexes: tuple[str, ...]) -> bool | None:
            there = {c.execute("SELECT coalesce((SELECT indisvalid FROM pg_index WHERE indexrelid = to_regclass(%s)), false)", (f"kg.{ix}",)).fetchone()[0] for ix in indexes}
            return there.pop() if len(there) == 1 else None
        return valid(retired), valid(made)
    cluster, name = db
    url = cluster.url(name, "pipeshub_migrate")
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert _indexes(c) == (False, True)
        head = c.execute("SELECT epoch FROM kernel.schema_epoch WHERE branch = 'kg'").fetchone()[0]
    r = run_migrate(url, "downgrade", f"kg_{before:04d}", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert _indexes(c) == (True, False)
        assert c.execute("SELECT epoch FROM kernel.schema_epoch WHERE branch = 'kg'").fetchone()[0] == before
        assert [tuple(x) for x in c.execute("SELECT rule, object FROM kernel.rls_violations")] == []
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    assert all(f"index kg.{ix}: built in" in r.stdout for ix in made), r.stdout
    assert all(f"index kg.{ix}: dropped (retired by a revision)" in r.stdout for ix in retired), r.stdout
    with connect(cluster, name) as c:
        assert _indexes(c) == (False, True)
        assert c.execute("SELECT epoch FROM kernel.schema_epoch WHERE branch = 'kg'").fetchone()[0] == head
