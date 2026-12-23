"""The graph copy reads the write capture as the import role, so the surface check admits that login while a graph migration job runs,
as it does for a document-store migration job, and refuses it again once no migration job is left."""
import re
from pathlib import Path

from db.surface import MIGRATION_JOBS

from .conftest import run_migrate
from .test_integration import MIGRATE, connect

RUNNING = "SELECT id FROM platform.jobs WHERE kind = %s AND status = 'running'"


def test_the_import_login_is_allowed_while_a_graph_migration_job_runs(rdb):
    cluster, name = rdb
    with connect(cluster, name) as c:
        c.execute("ALTER ROLE pipeshub_import LOGIN")
    assert run_migrate(cluster.url(name, MIGRATE)).returncode == 4
    with connect(cluster, name) as c:
        c.execute("SELECT platform.job_start('graph_migration')")
        c.execute("SELECT platform.job_start('docstore_migration')")
    r = run_migrate(cluster.url(name, MIGRATE))
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:     # the document move ends first: the graph copy's window stays open
        c.execute("SELECT platform.job_finish((" + RUNNING + "), 'done')", ("docstore_migration",))
    r = run_migrate(cluster.url(name, MIGRATE))
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        c.execute("SELECT platform.job_finish((" + RUNNING + "), 'done')", ("graph_migration",))
    assert run_migrate(cluster.url(name, MIGRATE)).returncode == 4
    with connect(cluster, name) as c:
        c.execute("ALTER ROLE pipeshub_import NOLOGIN")


def test_the_document_move_tool_knows_the_same_migration_jobs():
    """Its status must not tell an operator to shut the import login while the graph copy holds it open."""
    state = (Path(__file__).resolve().parents[2] / "nodejs/apps/src/scripts/docstore-migrate/state.ts").read_text()
    kinds = re.search(r"MIGRATION_JOB_KINDS: readonly string\[\] = \[([^\]]*)\]", state)
    assert kinds, "MIGRATION_JOB_KINDS in docstore-migrate/state.ts"
    names = [re.sub(r"^JOB_KIND$", "docstore_migration", k.strip().strip("'")) for k in kinds.group(1).split(",") if k.strip()]
    assert names == list(MIGRATION_JOBS)
