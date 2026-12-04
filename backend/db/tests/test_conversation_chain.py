"""A database that applied the temporary chat step under its first number (``conversation_0007``) never ran the chat lifecycle step
(Alembic took that number as done). ``conversation_0012`` gives it the lifecycle columns and indexes, and leaves its temporary chat ones."""
from .conftest import run_migrate
from .test_integration import connect

LIFECYCLE_COLUMNS = {"deleted_at", "access_revoked_at"}
TEMPORARY_COLUMNS = {"is_temporary", "expires_at"}
INDEXES = {"chat_sessions_purge", "chat_sessions_by_agent_key", "chat_sessions_temporary_expiry"}


def _state(c):
    cols = {r[0] for r in c.execute("SELECT column_name FROM information_schema.columns WHERE table_schema = 'conversation' "
                                    "AND table_name = 'chat_sessions'")}
    idx = {r[0] for r in c.execute("SELECT indexname FROM pg_indexes WHERE schemaname = 'conversation' AND tablename = 'chat_sessions'")}
    return cols & (LIFECYCLE_COLUMNS | TEMPORARY_COLUMNS), idx & INDEXES


def test_a_database_that_took_the_temporary_chat_step_as_0007_gets_the_lifecycle_columns_and_indexes(db):
    cluster, name = db
    url = cluster.url(name, "pipeshub_migrate")
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    r = run_migrate(url, "downgrade", "conversation_0007", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        # what that database holds: the temporary chat columns and index, and none of the lifecycle ones
        c.execute("ALTER TABLE conversation.chat_sessions ADD COLUMN is_temporary boolean NOT NULL DEFAULT false, "
                  "ADD COLUMN expires_at timestamptz")
        c.execute("CREATE INDEX chat_sessions_temporary_expiry ON conversation.chat_sessions (expires_at) "
                  "WHERE is_temporary AND expires_at IS NOT NULL")
        c.execute("DROP INDEX conversation.chat_sessions_purge, conversation.chat_sessions_by_agent_key")
        c.execute("ALTER TABLE conversation.chat_sessions DROP COLUMN deleted_at, DROP COLUMN access_revoked_at")
        assert _state(c) == (TEMPORARY_COLUMNS, {"chat_sessions_temporary_expiry"})
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert _state(c) == (LIFECYCLE_COLUMNS | TEMPORARY_COLUMNS, INDEXES)
