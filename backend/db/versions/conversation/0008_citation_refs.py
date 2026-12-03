"""conversation: the messages that name a citation, so a citation goes only once no message of the org names it"""
from alembic import op
from db.lib.ddl import ensure_partitioned_index

revision = "conversation_0008"
down_revision = "conversation_0007"
branch_labels = None
depends_on = None
older_code_compatible = "adds an index only; older code never reads through it"

# A regenerate, an edit, a discard or an erasure removes a citation only once no message of the org names it
# (`citationIdsInUse`): forks and Compare branches share citation ids. Only messages with citations are indexed.
ONLINE_INDEXES = [
    {"table": "conversation.chat_messages", "name": "chat_messages_citation_refs", "cols": "org_id, citations jsonb_path_ops",
     "where": "citations <> '[]'::jsonb", "using": "gin"},
]


def upgrade():
    # db.migrate builds ONLINE_INDEXES before this transaction without blocking writers; here they are found valid (a new install builds them, empty)
    for ix in ONLINE_INDEXES:
        ensure_partitioned_index(op.get_bind(), **ix, blocking=True)


def downgrade():
    for ix in ONLINE_INDEXES:
        op.execute(f"DROP INDEX IF EXISTS conversation.{ix['name']}")
