"""PostgreSQL's deletion log is written by a trigger on ``graph.nodes``, so no delete statement can miss it. What the
code must keep: the trigger covers every logged collection, and only a purge turns the per-node rows off, always with a row of
its own scope in the same transaction."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from app.services.graph_db.deletion_log import LOGGED_COLLECTIONS

PY = Path(__file__).resolve().parents[4]
MIGRATION = PY.parent / "db" / "versions" / "graph" / "0047_deletion_log.sql"
POSTGRES = PY / "app" / "services" / "graph_db" / "postgres"


def test_the_trigger_logs_every_delete_of_a_logged_collection() -> None:
    sql = MIGRATION.read_text()
    assert re.search(r"CREATE TRIGGER deletion_log_nodes AFTER DELETE ON graph\.nodes REFERENCING OLD TABLE AS oldtab\s+FOR EACH STATEMENT", sql)
    listed = re.search(r"o\.coll IN \(([^)]*)\)", sql)
    assert listed is not None
    assert {c.strip(" '") for c in listed.group(1).split(",")} == set(LOGGED_COLLECTIONS)


def _calls_to_deletion_scope(tree: ast.AST) -> list[tuple[str, int]]:
    return [(fn.name, node.lineno) for fn in ast.walk(tree) if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))
            for node in ast.walk(fn)
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and "pipeshub.deletion_scope" in node.value]


def test_only_a_purge_turns_the_per_node_rows_off_and_it_writes_its_own_row() -> None:
    allowed = {"_purge_scope", "_delete_connector_logged"}  # the second resets the setting for the caller's later deletes
    for path in POSTGRES.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8-sig"))
        for name, line in _calls_to_deletion_scope(tree):
            assert name in allowed, f"{path.name}:{line}: {name} sets pipeshub.deletion_scope outside a purge"
    src = (POSTGRES / "delete.py").read_text()
    purge = src[src.index("async def _purge_scope"):src.index("async def _delete_connector(")]
    assert "INSERT INTO graph.deletion_log" in purge


def test_every_purge_unit_writes_its_scope_row() -> None:
    src = (POSTGRES / "delete.py").read_text()
    batches = src[src.index("async def _delete_in_batches"):src.index("class DeleteMixin")]
    assert "await _purge_scope(tx, org, SCOPE_CONNECTOR, connector_id)" in batches
    atomic = src[src.index("async def _delete_connector_logged"):src.index("async def _stash")]
    assert "await _purge_scope(tx, org, SCOPE_CONNECTOR, connector_id)" in atomic
    org_page = src[src.index("async def delete_org_data_page"):src.index("async def read_deletion_log")]
    assert "await _purge_scope(tx, org, SCOPE_ORG, None)" in org_page


ATTR_REV_MIGRATION = PY.parent / "db" / "versions" / "graph" / "0046_record_attr_rev.sql"


def test_the_trigger_writes_only_while_the_release_switch_is_on() -> None:
    body = MIGRATION.read_text().split("CREATE FUNCTION graph.deletion_log_nodes()")[1].split("$fn$;")[0]
    gate = body[:body.index("INSERT INTO graph.deletion_log")]
    assert "current_setting('pipeshub.attr_rev_write', true) IS DISTINCT FROM 'on'" in gate
    assert "RETURN NULL" in gate


def test_a_scope_row_is_written_only_while_the_release_switch_is_on() -> None:
    src = (POSTGRES / "delete.py").read_text()
    for fn in ("async def _purge_scope", "async def log_scope_deletion"):
        body = src[src.index(fn):]
        body = body[:body.index("INSERT INTO graph.deletion_log")]
        assert "if not attr_rev.ATTR_REV_WRITE:\n" in body, fn


def test_the_attr_rev_and_deletion_triggers_fire_under_replica_role_too() -> None:
    # gated by pipeshub.attr_rev_write, which no apply or restore session sets; ALWAYS keeps them on like the stats triggers
    sql = ATTR_REV_MIGRATION.read_text() + MIGRATION.read_text()
    for trigger in ("record_attr_rev", "record_type_rows_bump_records_ins", "record_type_rows_bump_records_upd", "deletion_log_nodes"):
        assert re.search(rf"ENABLE ALWAYS TRIGGER {trigger}\b", sql), trigger


_WHOLE_DOC = re.compile(r"SET doc = (EXCLUDED\.doc|\$\d+(::jsonb)?|jsonb_strip_nulls\(\$\d+::jsonb\))(?!\s*\|\|)")
#: Statements that write a whole node document, and why no record loses its attrRev or claims there.
_WHOLE_DOC_NODE_WRITES = {
    "graph.replace_named_entity_values": "named entity value nodes, never records",
    "graph.import_nodes": "a copy from another graph store writes the source's whole document, its claims and attrRev included; "
                          "the trigger counts attrRev on from the stored row",
}


def test_no_statement_replaces_a_whole_record_document() -> None:
    """The attrRev reset residual: a whole-document write of a record would drop its claims (the trigger counts attrRev on from
    OLD whatever the payload). ``update_node_if_match`` merges the kept fields back after the payload."""
    found: dict[str, str] = {}
    for path in POSTGRES.rglob("*.py"):
        src = path.read_text()
        for stmt in src.split("/* pipeshub:")[1:]:
            name = stmt.split(" */", 1)[0]
            if re.search(r"(INSERT INTO|UPDATE) graph\.nodes", stmt) and _WHOLE_DOC.search(stmt):
                found[name] = path.name
    assert set(found) <= set(_WHOLE_DOC_NODE_WRITES), {n: p for n, p in found.items() if n not in _WHOLE_DOC_NODE_WRITES}
    lookups = (POSTGRES / "lookups.py").read_text()
    replace = lookups[lookups.index("async def update_node_if_match"):lookups.index("async def remove_nodes_by_field")]
    assert "refuse_claims_in_replacement(collection, node)" in replace
    assert "RECORD_FIELDS_A_REPLACE_KEEPS" in replace and "WHERE k.key = ANY($8::text[]))" in replace


def test_the_type_row_bump_runs_once_per_statement_and_skips_records_this_transaction_wrote() -> None:
    # a row-level trigger ran a nested UPDATE per type row; a record written in the same transaction was bumped twice
    sql = ATTR_REV_MIGRATION.read_text()
    for event, name in (("INSERT", "record_type_rows_bump_records_ins"), ("UPDATE", "record_type_rows_bump_records_upd")):
        assert re.search(rf"CREATE TRIGGER {name} AFTER {event} ON graph\.nodes REFERENCING NEW TABLE AS newtab FOR EACH STATEMENT", sql), name
    assert "FOR EACH ROW\n  WHEN (current_setting" not in sql
    assert "n.xmin <> pg_current_xact_id()::xid" in sql


def test_the_type_rows_that_bump_their_record_are_the_record_type_collections() -> None:
    # a new record type bumps its record on Neo4j and ArangoDB through the mapping; the trigger's literal list must follow it
    from app.config.constants.arangodb import RECORD_TYPE_COLLECTION_MAPPING

    body = ATTR_REV_MIGRATION.read_text().split("CREATE FUNCTION graph.record_type_rows_bump_records()", 1)[1]
    listed = re.search(r"typed text\[\] := ARRAY\[(.*?)\];", body, re.S)
    assert listed, "the trigger's list of type collections"
    assert set(re.findall(r"'(\w+)'", listed.group(1))) == set(RECORD_TYPE_COLLECTION_MAPPING.values())


MIGRATOR = PY.parent / "db"


def test_every_migration_transaction_carries_the_release_switch() -> None:
    # the migrator runs from its own image and imports nothing of the app: its copy of the switch must be the app's
    from app.services.graph_db import attr_rev

    tree = ast.parse((MIGRATOR / "lib" / "release.py").read_text())
    copied = next(n.value.value for n in tree.body if isinstance(n, ast.Assign) and n.targets[0].id == "ATTR_REV_WRITE")
    assert copied is attr_rev.ATTR_REV_WRITE
    env = (MIGRATOR / "env.py").read_text()
    begin = env.split('@event.listens_for(engine, "begin")', 1)[1].split("\n\n", 1)[0]
    assert "set_config('pipeshub.attr_rev_write', '{attr_rev_write_setting()}', true)" in begin


class _AbortingTx:
    """A transaction a failed statement aborted: every later statement raises until the rollback."""

    def __init__(self) -> None:
        self.aborted = False
        self.statements: list[str] = []

    async def execute(self, sql: str, *args: object) -> None:
        if self.aborted:
            raise RuntimeError("current transaction is aborted, commands ignored until end of transaction block")
        self.statements.append(sql)


async def test_a_failed_connector_delete_raises_its_own_error_not_the_scope_reset(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.graph_db import attr_rev
    from app.services.graph_db.postgres import delete

    monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", True)
    tx = _AbortingTx()

    async def failing(tx_: _AbortingTx, org: str, connector_id: str) -> dict:
        tx_.aborted = True
        raise LookupError("the delete's own failure")

    monkeypatch.setattr(delete, "_delete_connector", failing)
    with pytest.raises(LookupError, match="own failure"):
        await delete._delete_connector_logged(tx, "org-1", "conn-1")
