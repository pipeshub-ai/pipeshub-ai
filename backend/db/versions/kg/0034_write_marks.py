"""kg: the write marks of an organisation's typed graph: a counter row per statement that changes kg.records or kg.links, whose sum is the epoch the access check caches by"""
from alembic import op
from db.lib.run_sql import run_sql

revision = "kg_0034"
down_revision = "kg_0033"
branch_labels = None
depends_on = None
older_code_compatible = ("adds a trigger function and statement triggers on kg.records and kg.links that only insert into kg.counts under app_sk 0, a key no release "
                         "reads or seeds; the fold of an earlier release folds those rows like any other key")


def upgrade():
    run_sql(__file__)


def downgrade():
    for t in ("records", "links"):
        for op_ in ("insert", "update", "delete"):
            op.execute(f"DROP TRIGGER kg_{t}_mark_{op_} ON kg.{t}")
    op.execute("DELETE FROM kernel.trigger_exemptions WHERE proc = 'kg.write_mark()'::regprocedure")
    op.execute("DROP FUNCTION kg.write_mark()")
