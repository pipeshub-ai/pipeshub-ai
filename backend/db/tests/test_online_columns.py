"""db.migrate's ONLINE_COLUMNS step: a nullable column with no default is added before the upgrade's transaction, so that an ONLINE_INDEXES entry of the same
revisions can key on it and be built without blocking writers; any other column is refused."""
import pytest

from db import migrate


@pytest.mark.parametrize("col", [{"table": "kg.records", "name": "x", "type": "smallint"}, {"table": "kg.records", "name": "x", "type": "bigint[]"},
                                 {"table": "kg.records", "name": "x", "type": "character varying(10)"}])
def test_a_nullable_column_with_no_default_is_taken(col):
    assert migrate._online_column(col) == (col["table"], col["name"], col["type"])


@pytest.mark.parametrize("col", [{"table": "kg.records", "name": "x", "type": "smallint DEFAULT 0"}, {"table": "kg.records", "name": "x", "type": "int NOT NULL"},
                                 {"table": "kg.records", "name": "x", "type": "int generated always as (1) stored"}, {"table": "kg.records", "name": "x", "type": "int check (x > 0)"},
                                 {"table": "kg.records", "name": "x", "type": "int; DROP TABLE kg.records"}, {"table": "kg.records", "name": "x", "type": "int", "default": "0"},
                                 {"table": "kg.records", "name": "x", "type": "int", "nullable": False}, {"table": "kg.records", "name": "X; DROP", "type": "int"}])
def test_anything_but_a_nullable_column_with_no_default_is_refused(col):
    with pytest.raises((migrate.RunnerError, ValueError)) as e:
        migrate._online_column(col)
    assert not isinstance(e.value, migrate.RunnerError) or e.value.code == migrate.EXIT_CONFIG
