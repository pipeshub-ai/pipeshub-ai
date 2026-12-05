"""The conversation branch migrates from empty to its head, and its last step (temporary chats) goes back and forth."""
from .conftest import run_migrate
from .test_integration import connect

COLUMNS = {"is_temporary", "expires_at"}
INDEX = "chat_sessions_temporary_expiry"


def _state(c):
    cols = {r[0] for r in c.execute("SELECT column_name FROM information_schema.columns WHERE table_schema = 'conversation' "
                                    "AND table_name = 'chat_sessions'")}
    idx = {r[0] for r in c.execute("SELECT indexname FROM pg_indexes WHERE schemaname = 'conversation' AND tablename = 'chat_sessions'")}
    return cols & COLUMNS, idx & {INDEX}


def test_the_temporary_chat_step_goes_down_to_conversation_0011_and_up_again(db):
    cluster, name = db
    url = cluster.url(name, "pipeshub_migrate")
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert _state(c) == (COLUMNS, {INDEX})
    r = run_migrate(url, "downgrade", "conversation_0011", PG_MIGRATE_ALLOW_DOWNGRADE="1")
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert _state(c) == (set(), set())
    r = run_migrate(url)
    assert r.returncode == 0, r.stdout
    with connect(cluster, name) as c:
        assert _state(c) == (COLUMNS, {INDEX})
