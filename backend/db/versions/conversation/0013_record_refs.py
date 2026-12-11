"""conversation: the answers that read a record and the saved searches that list one, so a deleted record's text leaves them"""
from alembic import op
from db.lib.ddl import ensure_partitioned_index

revision = "conversation_0013"
down_revision = "conversation_0012"
branch_labels = None
depends_on = None
older_code_compatible = "adds an index only; older code never reads through it"

# A deleted record's tool results leave every answer whose `sourcesRead` names it (`redactRecordText`; only answers
# that carry a `sourcesRead` are indexed), and its entry leaves every saved search that lists it (`dropRecords`).
ONLINE_INDEXES = [
    {"table": "conversation.chat_messages", "name": "chat_messages_sources_read",
     "cols": "org_id, ((harness->'sourcesRead'->'recordIds')) jsonb_path_ops",
     "where": "harness ? 'sourcesRead'", "using": "gin"},
    {"table": "conversation.semantic_searches", "name": "semantic_searches_record_keys",
     "cols": "org_id, records", "using": "gin"},
]


def upgrade():
    # db.migrate builds ONLINE_INDEXES before this transaction without blocking writers; here they are found valid (a new install builds them, empty)
    for ix in ONLINE_INDEXES:
        ensure_partitioned_index(op.get_bind(), **ix, blocking=True)


def downgrade():
    for ix in ONLINE_INDEXES:
        op.execute(f"DROP INDEX IF EXISTS conversation.{ix['name']}")
