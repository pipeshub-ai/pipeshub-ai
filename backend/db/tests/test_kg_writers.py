"""The vetted writers of schema kg (kg_0002): another org cannot be targeted, no org does nothing, bad arguments are 22023, only the connectors
service executes them, and the statements are the pinned shapes (the catalog is clean). The per-org row policy is in test_vetted_org_policy.py."""
# ruff: noqa: F811
import os

import pytest
from psycopg import errors as pg

from db.lib import vetted

from .rls_fixture import ORG_A, ORG_B
from .test_vetted import KG
from .test_vetted_pins import (  # noqa: F401  (pdb is the module fixture)
    FNS,
    conn,
    pdb,
    unit,
)

# the shipped writers: the kg module's own manifest, not FNS (which also holds what the build's extra locations register)
WRITERS = sorted(f.qualified for f in vetted.load(KG) if f.schema == "kg")
R = ([11], [3], ["rec"], [3], [None], [None], [None], [None], [None], [None], ["name"], ["name"], [None], [None], [None], [None], [None], [None], [False], [False], [False])
CALLS = {   # name -> (arguments of one call, the table, a count query for one org)
    "kg.w_nodes_upsert": (([3], ["needle"]), "kg.node_keys"),
    "kg.w_records_upsert": (R, "kg.records"),
    "kg.w_records_delete": (([11],), "kg.records"),
    "kg.w_links_set": (([1], [1], [2]), "kg.links"),
    "kg.w_links_delete": (([1], [1], [2]), "kg.links"),
    "kg.w_grants_set": (([1], [2], ["USER"], ["READER"], [None], [False]), "kg.scope_members"),
    "kg.w_grants_delete": (([1], [2], ["USER"]), "kg.scope_members"),
    "kg.w_closure_set": (([1], [2], [0], ["self"]), "kg.principal_closure"),
    "kg.w_closure_delete": (([1], [2], [0]), "kg.principal_closure"),
    "kg.w_changes_ack": ((), "kg.graph_changes"),
    "kg.w_changes_delete": (([1],), "kg.graph_changes"),
    "kg.w_projection_set": ((5, 1, "shadow", "digest", "cursor", None), "kg.projection_state"),
    "kg.w_app_cross_set": (([5],), "kg.projection_state"),
    "kg.w_classes_set": (([7], [1], [None], ['[[1,"@self"]]'], [b"\x01" * 32]), "kg.scope_classes"),
    "kg.w_class_literals_set": (([5], [7]), "kg.class_literals"),
    "kg.w_app_facts_set": ((5, True, False), "kg.projection_state"),
    "kg.w_fence_rows": (([11], [3], ["fenced"], [3], [9]), "kg.records"),
    "kg.w_queue_add": ((9, 5, "rows", "reach", True), "kg.restamp_queue"),
    "kg.w_queue_touch": ((9, 0, "worker-1", 1, None), "kg.restamp_queue"),
    "kg.w_queue_release": ((9, "worker-1"), "kg.restamp_queue"),
    "kg.w_queue_done": ((9,), "kg.restamp_queue"),
    "kg.w_stamps_set": (([11], [3], ["rec"], [3], [b"\x00" * 8], [None], [False], [False], [False], [False], [None], [True]), "kg.records"),
    "kg.w_r13_set": (([11], [3], ["rec"], [3], [True]), "kg.records"),
    "kg.w_stamps_r13_set": (([11], [3], ["rec"], [3], [b"\x00" * 8], [None], [False], [False], [False], [False], [None], [True], [False]), "kg.records"),
    "kg.w_scopes_set": (([11], [3], [5], [True], [True], [False], [False]), "kg.scopes"),
    "kg.w_scopes_delete": (([11],), "kg.scopes"),
    "kg.w_listing_set": (([11], [3], ["rec"], [3], [True], [False], [False], [b"\x00r"]), "kg.records"),
    "kg.w_trash_set": (([11], [3], ["rec"], [3], [1790000000000], ["bt1"]), "kg.records"),
    "kg.w_pc_top_set": (([11], [3], ["rec"], [3], [True]), "kg.records"),
    "kg.w_grant_marks_set": (([1], [11], ["USER"], [True], [None]), "kg.scope_members"),
    "kg.w_grant_parent_set": (([1], [11], ["USER"], [None]), "kg.scope_members"),
    "kg.w_kb_listing_set": (([11], [3], ["rec"], [3], ["COMPLETED"], [None], [10], [20], [30], [1], [False]), "kg.records"),
    "kg.w_counts_add": (([5], [1], [7], [3], [False], [None], [None], [2]), "kg.counts"),
    "kg.w_counts_delete": (([1],), "kg.counts"),
    "kg.w_analyze_request": ((5,), "kg.analyze_requests"),
    "kg.w_node_keys_delete": (([3], ["needle"]), "kg.node_keys"),
    "kg.w_projection_delete": ((5,), "kg.projection_state"),
    "kg.w_classes_delete": (([7],), "kg.scope_classes"),
    "kg.w_class_literals_delete": (([5], [7]), "kg.class_literals"),
    "kg.w_depth_set": (([11], [3], ["rec"], [3], [2]), "kg.records"),
    "kg.w_depth_pending": ((5, -7), "kg.projection_state"),
    "kg.w_depth_ready": ((5, -7, 7), "kg.projection_state"),
}
CASTS = {   # the arguments psycopg cannot type from a list of Nones, or that are not what it sends
    "kg.w_counts_add": ["%s::bigint[]", "%s::smallint[]", "%s::bigint[]", "%s::smallint[]", "%s::boolean[]", "%s::text[]", "%s::text[]", "%s::bigint[]"],
    "kg.w_listing_set": ["%s::bigint[]", "%s::smallint[]", "%s::text[]", "%s::smallint[]", "%s::boolean[]", "%s::boolean[]", "%s::boolean[]", "%s::bytea[]"],
    "kg.w_trash_set": ["%s::bigint[]", "%s::smallint[]", "%s::text[]", "%s::smallint[]", "%s::bigint[]", "%s::text[]"],
    "kg.w_pc_top_set": ["%s::bigint[]", "%s::smallint[]", "%s::text[]", "%s::smallint[]", "%s::boolean[]"],
    "kg.w_depth_set": ["%s::bigint[]", "%s::smallint[]", "%s::text[]", "%s::smallint[]", "%s::smallint[]"],
    "kg.w_grant_marks_set": ["%s::bigint[]", "%s::bigint[]", "%s::text[]", "%s::boolean[]", "%s::bigint[]"],
    "kg.w_grant_parent_set": ["%s::bigint[]", "%s::bigint[]", "%s::text[]", "%s::bigint[]"],
    "kg.w_kb_listing_set": ["%s::bigint[]", "%s::smallint[]", "%s::text[]", "%s::smallint[]", "%s::text[]", "%s::text[]", "%s::bigint[]", "%s::bigint[]", "%s::bigint[]",
                            "%s::smallint[]", "%s::boolean[]"],
    "kg.w_r13_set": ["%s::bigint[]", "%s::smallint[]", "%s::text[]", "%s::smallint[]", "%s::boolean[]"],
    "kg.w_stamps_r13_set": ["%s::bigint[]", "%s::smallint[]", "%s::text[]", "%s::smallint[]", "%s::bytea[]", "%s::bigint[]", "%s::boolean[]", "%s::boolean[]", "%s::boolean[]", "%s::boolean[]",
                            "%s::smallint[]", "%s::boolean[]", "%s::boolean[]", "%s"],
    "kg.w_scopes_set": ["%s::bigint[]", "%s::smallint[]", "%s::bigint[]", "%s::boolean[]", "%s::boolean[]", "%s::boolean[]", "%s::boolean[]"],
    "kg.w_fence_rows": ["%s::bigint[]", "%s::smallint[]", "%s::text[]", "%s::smallint[]", "%s::bigint[]", "%s"],
    "kg.w_stamps_set": ["%s::bigint[]", "%s::smallint[]", "%s::text[]", "%s::smallint[]", "%s::bytea[]", "%s::bigint[]", "%s::boolean[]", "%s::boolean[]", "%s::boolean[]", "%s::boolean[]",
                        "%s::smallint[]", "%s::boolean[]", "%s"],
    "kg.w_classes_set": ["%s::bigint[]", "%s::bigint[]", "%s::bigint[]", "%s::text[]::jsonb[]", "%s::bytea[]"],
    "kg.w_grants_set": ["%s::bigint[]", "%s::bigint[]", "%s::text[]", "%s::text[]", "%s::bigint[]", "%s::boolean[]"],
}


def marks(args: tuple, name: str | None = None) -> str:
    return ", ".join(CASTS[name]) if name in CASTS and len(args) == len(CASTS[name]) else ", ".join("%s" for _ in args)


# The writers that take the caller's projection code epoch last (kg_0013); call() passes it.
GUARDED = ("kg.w_stamps_set", "kg.w_stamps_r13_set", "kg.w_fence_rows", "kg.w_queue_touch", "kg.w_queue_done", "kg.w_changes_ack", "kg.w_changes_delete")
EPOCH = 13


def call(c, name: str, org: str | None, args: tuple, *, epoch: int | None = EPOCH):
    args = (*args, epoch) if name in GUARDED else args
    sql = f"SELECT * FROM {name}({marks(args, name)})" if name == "kg.w_nodes_upsert" else f"SELECT {name}({marks(args, name)})"
    with unit(c, "pipeshub_connectors", org):
        return c.execute(sql, args).fetchall()


def rows(c, table: str, org: str) -> list:
    return c.execute(f"SELECT * FROM {table} WHERE org_id = %s ORDER BY 1, 2, 3", (org,)).fetchall()


def clean(c) -> None:
    for t in sorted({v[1] for v in CALLS.values()}, key=lambda t: t != "kg.records"):      # the records first: their delete adds counter deltas (kg_0015)
        c.execute(f"DELETE FROM {t}")


def test_the_manifest_has_the_writers_and_the_catalog_is_clean(pdb):
    assert WRITERS == sorted(CALLS)
    with conn(pdb) as c:
        assert [tuple(r) for r in c.execute("SELECT rule, object FROM kernel.rls_violations")] == []
        assert vetted.problems(c, FNS) == []
        pins = {r[0] for r in c.execute("SELECT DISTINCT proc::regprocedure::text FROM kernel.vetted_write_pins WHERE rel::text LIKE 'kg.%'")}
        shipped = {p for p in pins if p.split("(")[0] in {w.split("(")[0] for w in CALLS}}      # a build's extra locations may pin more kg writers
        assert len(shipped) == len(CALLS) and all(p.startswith("kg.w_") for p in shipped)


def test_every_kg_table_requires_the_per_org_policy_and_is_plain_with_org_first_in_every_key(pdb):
    """A kg table added without ``kernel.require_vetted_org_policy`` fails here; a key without org_id first would block a later partition conversion."""
    with conn(pdb) as c:
        tables = c.execute("SELECT c.oid::regclass::text, c.relkind::text, c.relispartition, COALESCE(r.vetted_org_policy, false), r.class FROM pg_class c "
                           "LEFT JOIN kernel.rls_registry r ON r.rel = c.oid WHERE c.relnamespace = 'kg'::regnamespace AND c.relkind IN ('r', 'p')").fetchall()
        assert len(tables) == 13, tables         # kg_0016 added kg.analyze_requests
        assert [t[0] for t in tables if not t[3]] == [], "kg tables without kernel.require_vetted_org_policy"
        # rule 128 exempts a table the vetted role also reads unbound; no kg table is one (its vetted functions read through the per-org policy), and one that set the flag
        # would slip past 128 with the policy missing
        assert c.execute("SELECT r.rel::text FROM kernel.rls_registry r WHERE r.rel::text LIKE 'kg.%' AND r.vetted_read").fetchall() == []
        assert all(t[1] == "r" and not t[2] and t[4] == "org" for t in tables), tables
        keys = c.execute("SELECT i.indrelid::regclass::text, a.attname FROM pg_index i JOIN pg_class c ON c.oid = i.indrelid "
                         "JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = i.indkey[0] "
                         "WHERE c.relnamespace = 'kg'::regnamespace AND (i.indisprimary OR i.indisunique OR i.indexrelid::regclass::text LIKE 'kg.%')").fetchall()
        assert keys and [k for k in keys if k[1] != "org_id"] == [], keys


# kg.w_grant_marks_set, kg.w_grant_parent_set, kg.w_depth_pending and kg.w_depth_ready update rows only (they make none): their org isolation is
# test_grant_marks_are_written_to_the_row_of_the_session_org_and_the_other_columns_stay and test_depth_tokens_are_written_to_the_row_of_the_session_org_only
UPDATE_ONLY = ("kg.w_grant_marks_set", "kg.w_grant_parent_set", "kg.w_depth_pending", "kg.w_depth_ready")


@pytest.mark.parametrize("name", [n for n in CALLS if not n.endswith(("_delete", "_ack", "_done", "_touch", "_release")) and n not in UPDATE_ONLY])
def test_a_set_writes_the_session_org_and_leaves_the_other_orgs_row_as_it_was(pdb, name):
    args, table = CALLS[name]
    with conn(pdb) as c:
        clean(c)
        call(c, name, ORG_B, args)
        before = rows(c, table, ORG_B)
        assert before
        call(c, name, ORG_A, args)
        assert rows(c, table, ORG_B) == before
        assert rows(c, table, ORG_A)
        assert {r[0] for r in c.execute(f"SELECT org_id FROM {table}")} == {ORG_A, ORG_B}
        clean(c)


@pytest.mark.parametrize("name, seed", [("kg.w_records_delete", "kg.w_records_upsert"), ("kg.w_links_delete", "kg.w_links_set"), ("kg.w_grants_delete", "kg.w_grants_set"),
                                        ("kg.w_closure_delete", "kg.w_closure_set"), ("kg.w_scopes_delete", "kg.w_scopes_set"),
                                        ("kg.w_node_keys_delete", "kg.w_nodes_upsert"), ("kg.w_projection_delete", "kg.w_projection_set"),
                                        ("kg.w_classes_delete", "kg.w_classes_set"), ("kg.w_class_literals_delete", "kg.w_class_literals_set")])
def test_a_delete_with_the_keys_of_another_orgs_rows_deletes_nothing_of_theirs(pdb, name, seed):
    args, table = CALLS[name]
    with conn(pdb) as c:
        clean(c)
        call(c, seed, ORG_B, CALLS[seed][0])
        call(c, seed, ORG_A, CALLS[seed][0])
        assert call(c, name, ORG_A, args) == [(1,)]                                                 # its own row
        assert call(c, name, ORG_A, args) == [(0,)]
        assert len(rows(c, table, ORG_B)) >= 1
        assert call(c, name, ORG_B, args) == [(1,)]
        clean(c)


def test_the_change_log_is_acknowledged_by_transaction_and_by_id_and_only_in_the_session_org(pdb):
    with conn(pdb) as c:
        clean(c)
        for org in (ORG_A, ORG_B):
            c.execute("INSERT INTO kg.graph_changes (org_id, txid, ends) VALUES (%s, '100'::xid8, ARRAY['3:needle']), (%s, '101'::xid8, ARRAY['3:other', '4:u'])", (org, org))
        ids = {org: [r[0] for r in c.execute("SELECT id FROM kg.graph_changes WHERE org_id = %s ORDER BY id", (org,))] for org in (ORG_A, ORG_B)}
        assert call(c, "kg.w_changes_delete", ORG_A, ([ids[ORG_A][0], ids[ORG_B][0]],)) == [(1,)]                    # an id of the other org is not theirs to delete
        assert call(c, "kg.w_changes_delete", ORG_A, ([ids[ORG_A][0]],)) == [(0,)]
        assert len(rows(c, "kg.graph_changes", ORG_B)) == 2 and len(rows(c, "kg.graph_changes", ORG_A)) == 1
        assert call(c, "kg.w_changes_ack", ORG_A, ()) == [(0,)]                                       # this transaction wrote none
        c.execute("BEGIN")
        c.execute("INSERT INTO kg.graph_changes (org_id, ends) VALUES (%s, ARRAY['3:mine'])", (ORG_A,))              # as the capture trigger will: this transaction's id by default
        c.execute("SET LOCAL ROLE pipeshub_connectors")
        c.execute("SELECT set_config('app.org_id', %s, true)", (ORG_A,))
        assert c.execute("SELECT kg.w_changes_ack(%s)", (EPOCH,)).fetchone()[0] == 1
        c.execute("COMMIT")
        assert [list(r[4]) for r in rows(c, "kg.graph_changes", ORG_A)] == [["3:other", "4:u"]]
        clean(c)


@pytest.mark.parametrize("name", GUARDED)
def test_a_caller_below_the_current_projection_code_or_of_an_older_release_is_refused_and_writes_nothing(pdb, name):
    """Code of an older release calls these writers without the epoch and finds no function; a caller that passes an epoch below 5 is refused with 22023. Either
    way nothing is written: it would write stamps or fences, or take work off the change log or the restamp queue, without the access lists and r13."""
    args, table = CALLS[name]
    with conn(pdb) as c:
        clean(c)
        c.execute("INSERT INTO kg.graph_changes (org_id, txid, ends) VALUES (%s, '100'::xid8, ARRAY['3:needle'])", (ORG_A,))
        if name == "kg.w_changes_delete":
            args = ([c.execute("SELECT id FROM kg.graph_changes WHERE org_id = %s", (ORG_A,)).fetchone()[0]],)
        before = rows(c, table, ORG_A)
        for epoch in (EPOCH - 1, 0, None):
            with pytest.raises(pg.InvalidParameterValue, match="p_projector_epoch"):
                call(c, name, ORG_A, args, epoch=epoch)
        old = ", ".join(CASTS[name][:-1]) if name in CASTS else ", ".join("%s" for _ in args)      # the signature of kg_0012
        with pytest.raises(pg.UndefinedFunction), unit(c, "pipeshub_connectors", ORG_A):
            c.execute(f"SELECT {name}({old})", args)
        assert rows(c, table, ORG_A) == before
        call(c, name, ORG_A, args, epoch=EPOCH + 1)                                               # a later code epoch passes
        clean(c)


@pytest.mark.parametrize("name", sorted(CALLS))
def test_no_org_context_does_nothing(pdb, name):
    args, table = CALLS[name]
    with conn(pdb) as c:
        clean(c)
        before = c.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        for org in (None, ""):
            got = call(c, name, org, args)
            assert got in ([(0,)], [], [(False,)]), got
        assert c.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == before


BAD = {
    "kg.w_nodes_upsert": [([0], ["x"]), ([3], [""]), ([3, 3], ["x"]), ([None], ["x"]), ([3], [None]), (None, ["x"]), ([3] * 5001, ["x"] * 5001)],
    "kg.w_records_upsert": [([11, 12], *list(R[1:])), ([None], *list(R[1:])), (*list(R[:3]), [9], *list(R[4:])), (*list(R[:2]), [""], *list(R[3:])), (None, *list(R[1:]))],
    "kg.w_records_delete": [([None],), (None,), ([1] * 5001,)],
    "kg.w_links_set": [([1], [4], [2]), ([1, 2], [1], [2]), ([None], [1], [2])],
    "kg.w_links_delete": [([1], [4], [2]), ([1, 2], [1], [2])],
    "kg.w_grants_set": [([1], [2], [""], [None], [None], [False]), ([1], [2], ["x" * 65], [None], [None], [False]), ([1, 2], [2], ["USER"], [None], [None], [False]),
                        ([1], [2], ["USER"], [None], [None], [None])],
    "kg.w_grants_delete": [([1], [2], [""]), ([1], [2, 3], ["USER"])],
    "kg.w_closure_set": [([1], [2], [0], [""]), ([1], [2], [None], ["self"])],
    "kg.w_closure_delete": [([1], [2], [None]), ([1], [2], [0, 1])],
    "kg.w_changes_delete": [([None],), (None,), ([1] * 5001,)],
    "kg.w_node_keys_delete": [([0], ["x"]), ([3], [""]), ([3, 3], ["x"]), ([None], ["x"]), (None, ["x"]), ([3] * 5001, ["x"] * 5001)],
    "kg.w_projection_delete": [(None,), (-1,)],
    "kg.w_classes_delete": [([None],), (None,), ([1] * 5001,)],
    "kg.w_class_literals_delete": [([1, 2], [7]), ([None], [7]), (None, [7])],
    "kg.w_app_cross_set": [([None],), (None,), ([-1],), ([1] * 5001,)],
    "kg.w_classes_set": [([7], [1], [None], [None], [b"x"]), ([7, 8], [1], [None], ['[]'], [b"x"])],
    "kg.w_class_literals_set": [([5], [7, 8]), ([None], [7])],
    "kg.w_app_facts_set": [(-1, True, False), (None, True, False), (5, None, False)],
    "kg.w_fence_rows": [([11, 12], [3], ["s"], [3], [9]), ([11], [4], ["s"], [3], [9]), ([11], [3], [""], [3], [9]), ([None], [3], ["s"], [3], [9])],
    "kg.w_queue_add": [(0, 5, "rows", "r", True), (9, -1, "rows", "r", True), (9, 5, "bogus", "r", True), (9, 5, "rows", "", True), (9, 5, "rows", "r", None), (None, 5, "rows", "r", True)],
    "kg.w_queue_touch": [(0, 0, "w", 1, None), (9, -1, "w", 1, None), (9, 0, "", 1, None), (9, 0, "w", -1, None), (9, 0, "w", 1, "x" * 513)],
    "kg.w_queue_release": [(0, "w"), (9, ""), (9, "x" * 129), (9, None), (None, "w")],
    "kg.w_queue_done": [(0,), (None,)],
    "kg.w_r13_set": [([11, 12], [3], ["s"], [3], [True]), ([11], [4], ["s"], [3], [True]), ([11], [3], [""], [3], [True]), ([11], [3], ["s"], [3], [None]), ([None], [3], ["s"], [3], [True])],
    "kg.w_scopes_set": [([11, 12], [3], [5], [True], [True], [False], [False]), ([11], [1], [5], [True], [True], [False], [False]), ([11], [3], [None], [True], [True], [False], [False]),
                        ([11], [3], [5], [None], [True], [False], [False]), ([11], [3], [5], [True], [True], [False], [None]), ([None], [3], [5], [True], [True], [False], [False])],
    "kg.w_scopes_delete": [(None,), ([None],)],
    "kg.w_listing_set": [([11, 12], [3], ["s"], [3], [True], [False], [False], [None]), ([11], [4], ["s"], [3], [True], [False], [False], [None]), ([11], [3], [""], [3], [True], [False], [False], [None]),
                         ([11], [3], ["s"], [3], [None], [False], [False], [None]), ([11], [3], ["s"], [3], [True], [None], [False], [None]), ([11], [3], ["s"], [3], [True], [False], [None], [None]),
                         ([None], [3], ["s"], [3], [True], [False], [False], [None]), ([11], [3], ["s"], [3], [True], [False], [False], [None, None])],
    "kg.w_trash_set": [([11, 12], [3], ["s"], [3], [1], ["b"]), ([11], [4], ["s"], [3], [1], ["b"]), ([11], [3], [""], [3], [1], ["b"]), ([None], [3], ["s"], [3], [1], ["b"]),
                       ([11], [3], ["s"], [3], [1, 2], ["b"]), ([11], [3], ["s"], [3], [1], ["b", "c"]), (None, [3], ["s"], [3], [1], ["b"])],
    "kg.w_kb_listing_set": [([11, 12], [3], ["s"], [3], [None], [None], [None], [None], [None], [None], [False]),
                            ([11], [4], ["s"], [3], [None], [None], [None], [None], [None], [None], [False]),
                            ([11], [3], [""], [3], [None], [None], [None], [None], [None], [None], [False]),
                            ([11], [3], ["s"], [3], ["x" * 257], [None], [None], [None], [None], [None], [False]),
                            ([11], [3], ["s"], [3], [None], ["x" * 257], [None], [None], [None], [None], [False]),
                            ([11], [3], ["s"], [3], [None], [None], [None], [None], [None], [4], [False]),
                            ([11], [3], ["s"], [3], [None], [None], [None], [None], [None], [None], [None]),
                            ([11], [3], ["s"], [3], [None], [None], [None], [None], [None, None], [None], [False]),
                            (None, [3], ["s"], [3], [None], [None], [None], [None], [None], [None], [False])],
    "kg.w_pc_top_set": [([11, 12], [3], ["s"], [3], [True]), ([11], [4], ["s"], [3], [True]), ([11], [3], [""], [3], [True]), ([11], [3], ["s"], [3], [None]),
                        ([None], [3], ["s"], [3], [True]), ([11], [3], ["s"], [3], [True, False]), (None, [3], ["s"], [3], [True])],
    "kg.w_grant_marks_set": [([1, 2], [11], ["USER"], [True], [None]), ([None], [11], ["USER"], [True], [None]), ([1], [11], [""], [True], [None]), ([1], [11], ["x" * 65], [True], [None]),
                             ([1], [11], ["USER"], [None], [None]), ([1], [11], ["USER"], [True], [None, 5]), (None, [11], ["USER"], [True], [None])],
    "kg.w_grant_parent_set": [([1, 2], [11], ["USER"], [None]), ([None], [11], ["USER"], [None]), ([1], [11], [""], [None]), ([1], [11], ["x" * 65], [None]),
                              ([1], [11], ["USER"], [None, 5]), (None, [11], ["USER"], [None]), ([1], None, ["USER"], [None])],
    "kg.w_stamps_set": [([11, 12], [3], ["rec"], [3], [None], [None], [False], [False], [False], [False], [None], [True]), ([None], [3], ["rec"], [3], [None], [None], [False], [False], [False], [False], [None], [True]),
                        ([11], [4], ["rec"], [3], [None], [None], [False], [False], [False], [False], [None], [True]), ([11], [3], [""], [3], [None], [None], [False], [False], [False], [False], [None], [True]),
                        ([11], [3], ["rec"], [3], [None], [None], [False], [False], [False], [False], [9], [True]), ([11], [3], ["rec"], [3], [None], [None], [None], [False], [False], [False], [None], [True]),
                        (None, [3], ["rec"], [3], [None], [None], [False], [False], [False], [False], [None], [True])],
    "kg.w_stamps_r13_set": [([11, 12], [3], ["rec"], [3], [None], [None], [False], [False], [False], [False], [None], [True], [False]),
                            ([11], [3], ["rec"], [3], [None], [None], [False], [False], [False], [False], [None], [True], [None]),
                            ([11], [3], ["rec"], [3], [None], [None], [False], [False], [False], [False], [None], [True], [False, True]),
                            ([11], [3], ["rec"], [3], [None], [None], [False], [False], [False], [False], [9], [True], [False]),
                            (None, [3], ["rec"], [3], [None], [None], [False], [False], [False], [False], [None], [True], [False])],
    "kg.w_counts_add": [([5, 6], [1], [7], [3], [False], [None], [None], [2]), ([None], [1], [7], [3], [False], [None], [None], [2]), ([5], [3], [7], [3], [False], [None], [None], [2]),
                        ([5], [1], [7], [4], [False], [None], [None], [2]), ([5], [2], [None], [None], [None], ["x" * 65], [None], [2]), ([5], [2], [None], [None], [None], [None], ["bogus"], [2]),
                        ([5], [1], [7], [3], [False], [None], [None], [None]), (None, [1], [7], [3], [False], [None], [None], [2])],
    "kg.w_counts_delete": [([None],), (None,), ([1] * 5001,)],
    "kg.w_depth_set": [([11, 12], [3], ["s"], [3], [1]), ([11], [4], ["s"], [3], [1]), ([11], [3], [""], [3], [1]), ([11], [3], ["s"], [3], [-1]),
                       ([None], [3], ["s"], [3], [1]), ([11], [3], ["s"], [3], [1, 2]), (None, [3], ["s"], [3], [1]), ([11], [3], ["s"], [3], [None])],
    "kg.w_depth_pending": [(0, -7), (5, 7), (5, 0), (None, -7), (5, None)],
    "kg.w_depth_ready": [(0, -7, 7), (5, 7, 7), (5, -7, -7), (5, -7, 0), (None, -7, 7), (5, None, 7), (5, -7, None)],
    "kg.w_analyze_request": [(-1,), (None,)],
    "kg.w_projection_set": [(-1, 1, "shadow", None, None, None), (5, 1, "bogus", None, None, None), (5, -1, "shadow", None, None, None), (5, 1, "shadow", "x" * 129, None, None), (None, 1, "shadow", None, None, None)],
}


@pytest.mark.parametrize("name, bad", [(n, b) for n, bs in sorted(BAD.items()) for b in bs], ids=lambda v: v if isinstance(v, str) else "args")
def test_bad_arguments_are_22023(pdb, name, bad):
    with conn(pdb) as c:
        clean(c)
        with pytest.raises(pg.InvalidParameterValue):
            call(c, name, ORG_A, bad)
        assert all(c.execute(f"SELECT count(*) FROM {t}").fetchone()[0] == 0 for t in sorted({v[1] for v in CALLS.values()}))


@pytest.mark.parametrize("name", sorted(CALLS))
@pytest.mark.parametrize("role", ["pipeshub_node", "pipeshub_indexing", "pipeshub_query", "pipeshub_jobs", "pipeshub_backup", "pipeshub_restore", "pipeshub_ro"])
def test_only_the_connectors_service_executes_a_writer(pdb, name, role):
    args, _ = CALLS[name]
    args = (*args, EPOCH) if name in GUARDED else args
    with conn(pdb) as c, unit(c, role, ORG_A), pytest.raises(pg.InsufficientPrivilege):
        c.execute(f"SELECT {name}({marks(args, name)})", args)


def test_text_in_arguments_is_data(pdb):
    with conn(pdb) as c:
        clean(c)
        evil = "x'); DROP TABLE kg.records; --"
        call(c, "kg.w_nodes_upsert", ORG_A, ([3], [evil]))
        assert c.execute("SELECT id FROM kg.node_keys WHERE org_id = %s", (ORG_A,)).fetchall() == [(evil,)]
        assert c.execute("SELECT to_regclass('kg.records') IS NOT NULL").fetchone()[0]
        clean(c)


# ---- what is stored, not that a row exists --------------------------------------------------------------------------------------------------------------
REC_FIELDS = ("coll", "id", "kind", "app_sk", "group_sk", "parent_sk", "rule", "model", "vrid", "name", "name_key", "updated", "created", "size", "record_type", "origin",
              "external_id", "deleted", "placeholder", "granted")
REC_COLUMNS = "coll, id, kind, app_sk, group_sk, parent_sk, rule, model, vrid, name, name_key, updated_ms, created_ms, size_bytes, record_type, origin, external_id, deleted, placeholder, granted"


def rec_values(**over) -> dict:
    base = {"coll": 3, "id": "rec-1", "kind": 3, "app_sk": 5, "group_sk": 6, "parent_sk": 7, "rule": "RESTRICTED", "model": "RECORD_LEVEL", "vrid": "v1", "name": "Name",
            "name_key": "name", "updated": 20, "created": 10, "size": 100, "record_type": "FILE", "origin": "CONNECTOR", "external_id": "ext-1", "deleted": True,
            "placeholder": False, "granted": True}
    return {**base, **over}


def rec_args(*items: tuple[int, dict]) -> tuple:
    return ([sk for sk, _ in items], *([v[f] for _, v in items] for f in REC_FIELDS))


def stored_record(c, sk: int, org: str = ORG_A) -> tuple:
    return tuple(c.execute(f"SELECT {REC_COLUMNS} FROM kg.records WHERE org_id = %s AND sk = %s", (org, sk)).fetchone())


def test_a_record_is_stored_as_given_updated_in_place_and_a_repeat_changes_nothing(pdb):
    first, second = rec_values(), rec_values(name="Other", updated=30, deleted=False, placeholder=True, granted=False, rule="OPEN", app_sk=None)
    with conn(pdb) as c:
        clean(c)
        assert call(c, "kg.w_records_upsert", ORG_A, rec_args((11, first))) == [(1,)]
        assert stored_record(c, 11) == tuple(first[f] for f in REC_FIELDS)               # deleted and placeholder are not swapped, every column is the one given
        assert call(c, "kg.w_records_upsert", ORG_A, rec_args((11, first))) == [(1,)]
        assert stored_record(c, 11) == tuple(first[f] for f in REC_FIELDS)               # the same batch twice leaves the same row
        call(c, "kg.w_records_upsert", ORG_A, rec_args((11, second)))
        assert stored_record(c, 11) == tuple(second[f] for f in REC_FIELDS)              # a conflict updates the row in place
        assert c.execute("SELECT count(*) FROM kg.records WHERE org_id = %s", (ORG_A,)).fetchone()[0] == 1
        clean(c)


def test_a_key_named_twice_in_a_batch_keeps_its_last_item_in_every_writer(pdb):
    with conn(pdb) as c:
        clean(c)
        call(c, "kg.w_records_upsert", ORG_A, rec_args((11, rec_values(name="first")), (12, rec_values(id="rec-2")), (11, rec_values(name="last"))))
        assert stored_record(c, 11)[9] == "last" and c.execute("SELECT count(*) FROM kg.records WHERE org_id = %s", (ORG_A,)).fetchone()[0] == 2
        call(c, "kg.w_closure_set", ORG_A, ([1, 1], [2, 2], [0, 0], ["self", "org"]))
        assert c.execute("SELECT via FROM kg.principal_closure WHERE org_id = %s", (ORG_A,)).fetchall() == [("org",)]
        call(c, "kg.w_grants_set", ORG_A, ([1, 1], [2, 2], ["USER", "USER"], ["READER", "OWNER"], [5, 6], [False, True]))
        assert c.execute("SELECT role, app_sk, leaf FROM kg.scope_members WHERE org_id = %s", (ORG_A,)).fetchall() == [("OWNER", 6, True)]
        assert call(c, "kg.w_links_set", ORG_A, ([1, 1], [1, 1], [2, 2])) == [(1,)]
        assert call(c, "kg.w_app_cross_set", ORG_A, ([5, 5],)) == [(1,)]
        assert call(c, "kg.w_class_literals_set", ORG_A, ([5, 5], [7, 7])) == [(1,)]
        assert call(c, "kg.w_nodes_upsert", ORG_A, ([3, 3], ["dup", "dup"])) == [(3, "dup", c.execute("SELECT sk FROM kg.node_keys WHERE org_id = %s AND id = 'dup'", (ORG_A,)).fetchone()[0])]
        assert call(c, "kg.w_classes_set", ORG_A, ([7, 7], [1, 1], [None, None], ['[[1]]', '[[1]]'], [b"\x01" * 32, b"\x01" * 32])) == [(1,)]
        clean(c)


def test_each_set_writer_stores_the_values_it_is_given_and_updates_them_in_place(pdb):
    with conn(pdb) as c:
        clean(c)
        for _ in range(2):                                                                  # the same call twice is the same state
            call(c, "kg.w_grants_set", ORG_A, ([1], [2], ["USER"], ["READER"], [5], [True]))
            assert c.execute("SELECT principal_sk, node_sk, gtype, role, app_sk, leaf FROM kg.scope_members WHERE org_id = %s", (ORG_A,)).fetchall() == [(1, 2, "USER", "READER", 5, True)]
        call(c, "kg.w_grants_set", ORG_A, ([1], [2], ["USER"], [None], [6], [False]))
        assert c.execute("SELECT role, app_sk, leaf FROM kg.scope_members WHERE org_id = %s", (ORG_A,)).fetchall() == [(None, 6, False)]
        call(c, "kg.w_closure_set", ORG_A, ([1], [2], [0], ["self"]))
        call(c, "kg.w_closure_set", ORG_A, ([1], [2], [0], ["link"]))
        assert c.execute("SELECT user_sk, principal_sk, app_sk, via FROM kg.principal_closure WHERE org_id = %s", (ORG_A,)).fetchall() == [(1, 2, 0, "link")]
        call(c, "kg.w_links_set", ORG_A, ([1], [2], [3]))
        assert c.execute("SELECT parent_sk, kind, child_sk FROM kg.links WHERE org_id = %s", (ORG_A,)).fetchall() == [(1, 2, 3)]
        call(c, "kg.w_class_literals_set", ORG_A, ([5], [7]))
        assert c.execute("SELECT anchor_sk, class_id FROM kg.class_literals WHERE org_id = %s", (ORG_A,)).fetchall() == [(5, 7)]
        call(c, "kg.w_classes_set", ORG_A, ([7], [1], [2], ['[[1,"@self"]]'], [b"\x01" * 32]))
        assert c.execute("SELECT id, app_sk, group_sk, clauses, hash FROM kg.scope_classes WHERE org_id = %s", (ORG_A,)).fetchall() == [(7, 1, 2, [[1, "@self"]], b"\x01" * 32)]
        assert call(c, "kg.w_classes_set", ORG_A, ([7], [1], [2], ['[[1,"@self"]]'], [b"\x01" * 32])) == [(0,)]       # the same class again: nothing new
        clean(c)


def test_the_facts_of_a_connector_are_written_by_their_own_writer_and_leave_the_others_alone(pdb):
    with conn(pdb) as c:
        clean(c)
        cols = "app_sk, code_epoch, mode, verify_digest, backfill_cursor, opens, has_group_level, facts_set, cross_app"
        call(c, "kg.w_app_facts_set", ORG_A, (5, True, True))
        assert tuple(c.execute(f"SELECT {cols} FROM kg.projection_state WHERE org_id = %s", (ORG_A,)).fetchone()) == (5, 0, "legacy", None, None, True, True, True, False)
        call(c, "kg.w_app_cross_set", ORG_A, ([5],))
        assert tuple(c.execute(f"SELECT {cols} FROM kg.projection_state WHERE org_id = %s", (ORG_A,)).fetchone()) == (5, 0, "legacy", None, None, True, True, True, True)
        call(c, "kg.w_projection_set", ORG_A, (5, 3, "enforce", "digest", "cursor", None))
        assert tuple(c.execute(f"SELECT {cols} FROM kg.projection_state WHERE org_id = %s", (ORG_A,)).fetchone()) == (5, 3, "enforce", "digest", "cursor", True, True, True, True)
        call(c, "kg.w_app_facts_set", ORG_A, (5, False, False))
        assert tuple(c.execute(f"SELECT {cols} FROM kg.projection_state WHERE org_id = %s", (ORG_A,)).fetchone()) == (5, 3, "enforce", "digest", "cursor", False, False, True, True)
        clean(c)


@pytest.mark.parametrize("column, value", [("rule", "ADMIN"), ("model", "everything"), ("origin", "ELSEWHERE")])
def test_a_closed_set_refuses_a_value_outside_it_in_a_record(pdb, column, value):
    with conn(pdb) as c:
        clean(c)
        with pytest.raises(pg.InvalidParameterValue):
            call(c, "kg.w_records_upsert", ORG_A, rec_args((11, rec_values(**{column: value}))))
        clean(c)


@pytest.mark.parametrize("rule", ["OPEN", "STRICT", "RESTRICTED", "PARENT_AND_GRANT", None])
def test_every_access_rule_a_connector_writes_is_stored(pdb, rule):
    """PARENT_AND_GRANT is one of them (kg_0017): a record with it once refused its whole batch."""
    with conn(pdb) as c:
        clean(c)
        assert call(c, "kg.w_records_upsert", ORG_A, rec_args((11, rec_values(rule=rule)))) == [(1,)]
        assert c.execute("SELECT rule FROM kg.records WHERE org_id = %s AND sk = 11", (ORG_A,)).fetchone()[0] == rule
        clean(c)


def test_a_closure_via_outside_the_set_is_refused(pdb):
    with conn(pdb) as c:
        clean(c)
        with pytest.raises(pg.InvalidParameterValue):
            call(c, "kg.w_closure_set", ORG_A, ([1], [2], [0], ["friend"]))
        for via in ("self", "membership", "org", "link", "link_badge"):
            call(c, "kg.w_closure_set", ORG_A, ([1], [2], [0], [via]))
        clean(c)


def test_a_class_id_is_not_reused_for_other_content_and_its_clauses_are_an_array(pdb):
    with conn(pdb) as c:
        clean(c)
        call(c, "kg.w_classes_set", ORG_A, ([21], [1], [None], ["[[1]]"], [b"\x02" * 32]))
        for bad in (([21], [2], [None], ["[[2]]"], [b"\x03" * 32]),                                     # the id is stored with other content
                    ([22, 22], [1, 1], [None, None], ["[[1]]", "[[2]]"], [b"\x04" * 32, b"\x05" * 32]),   # named twice with different content
                    ([23], [1], [None], ["null"], [b"\x06" * 32])):                                    # a JSON null is not a list of clauses
            with pytest.raises(pg.InvalidParameterValue):
                call(c, "kg.w_classes_set", ORG_A, bad)
        assert c.execute("SELECT id, app_sk FROM kg.scope_classes WHERE org_id = %s", (ORG_A,)).fetchall() == [(21, 1)]
        clean(c)


# ---- locks are taken in key order -----------------------------------------------------------------------------------------------------------------------
CLASS_A = ([7], [1], [None], ['[[1,"@self"]]'], [b"\x01" * 32])


def _hammer(pdb, name: str, make, rounds: int) -> list[str]:
    """Two sessions of one org call ``name`` with the same keys, one ascending and one descending; the errors they met."""
    import threading
    errors: list[str] = []

    def run(descending: bool) -> None:
        with conn(pdb) as c:
            for i in range(rounds):
                keys = make(i)
                args = tuple(a[::-1] if descending else a for a in keys)
                try:
                    with unit(c, "pipeshub_connectors", ORG_A):
                        c.execute(f"SELECT * FROM {name}({marks(args, name)})", args).fetchall()
                except Exception as exc:
                    errors.append(type(exc).__name__)

    threads = [threading.Thread(target=run, args=(d,)) for d in (False, True)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return errors


def test_a_class_committed_meanwhile_with_other_content_is_refused_not_taken_for_written(pdb):
    """The check before the insert cannot see a row another transaction has not committed yet; the insert waits for it, skips on the conflict, and the writer must not answer as if its class were stored."""
    import threading
    import time

    with conn(pdb) as c:
        clean(c)
    outcome: list[object] = []
    with conn(pdb) as holder, conn(pdb) as writer, conn(pdb) as watch:
        def run() -> None:
            try:
                outcome.append(call(writer, "kg.w_classes_set", ORG_A, ([7], [1], [None], ['[[1,"@self"]]'], [b"\x02" * 32])))
            except Exception as exc:
                outcome.append(exc)

        thread = threading.Thread(target=run)
        with unit(holder, "pipeshub_connectors", ORG_A):
            holder.execute(f"SELECT {'kg.w_classes_set'}({marks(CLASS_A, 'kg.w_classes_set')})", CLASS_A).fetchall()        # not committed yet
            thread.start()
            deadline = time.monotonic() + 60
            while not watch.execute(
                "SELECT 1 FROM pg_stat_activity WHERE wait_event_type = 'Lock' AND pid NOT IN (pg_backend_pid(), %s) AND query LIKE '%%w_classes_set%%'",
                (holder.info.backend_pid,),
            ).fetchone():
                assert time.monotonic() < deadline, "the writer never reached the conflicting insert"
        thread.join()
        stored = holder.execute("SELECT hash FROM kg.scope_classes WHERE org_id = %s AND id = 7", (ORG_A,)).fetchall()
    assert len(outcome) == 1 and isinstance(outcome[0], pg.InvalidParameterValue), outcome
    assert stored == [(b"\x01" * 32,)]
    with conn(pdb) as c:
        clean(c)


@pytest.mark.parametrize("name, make", [
    ("kg.w_closure_set", lambda i: (list(range(1, 201)), list(range(1001, 1201)), [0] * 200, ["self"] * 200)),
    ("kg.w_grants_set", lambda i: (list(range(1, 201)), list(range(1001, 1201)), ["USER"] * 200, ["READER"] * 200, [5] * 200, [False] * 200)),
    ("kg.w_nodes_upsert", lambda i: ([3] * 200, [f"n{i}-{j:03}" for j in range(200)])),
])
def test_overlapping_batches_in_opposite_orders_do_not_deadlock(pdb, name, make):
    with conn(pdb) as c:
        clean(c)
        if name != "kg.w_nodes_upsert":
            call(c, name, ORG_A, make(0))                                                     # the rows exist, so a conflict locks them
    assert _hammer(pdb, name, make, 100) == []
    with conn(pdb) as c:
        clean(c)


def test_stamps_set_writes_the_stamp_columns_of_a_row_and_leaves_the_rest(pdb):
    with conn(pdb) as c:
        clean(c)
        call(c, "kg.w_records_upsert", ORG_A, rec_args((11, rec_values())))
        before = c.execute("SELECT " + REC_COLUMNS + " FROM kg.records WHERE org_id = %s AND sk = 11", (ORG_A,)).fetchone()
        assert call(c, "kg.w_stamps_set", ORG_A, ([11], [3], ["rec-1"], [3], [b"\x00\x01"], [None], [True], [True], [False], [True], [4], [False])) == [(1,)]
        got = c.execute("SELECT path, class_id, self_lit, seed, own_grant, under_deleted, legacy_reason, leaf, " + REC_COLUMNS + " FROM kg.records WHERE org_id = %s AND sk = 11", (ORG_A,)).fetchone()
        assert tuple(got[:8]) == (b"\x00\x01", None, True, True, False, True, 4, False)
        assert tuple(got[8:]) == tuple(before)                       # the structural columns are what the other writer left
        clean(c)


def test_a_job_is_claimed_by_compare_and_set_on_the_database_clock_and_deleted_only_in_the_session_org(pdb):
    with conn(pdb) as c:
        clean(c)
        for org in (ORG_A, ORG_B):
            assert call(c, "kg.w_queue_add", org, (9, 5, "rows", "reach", True)) == [(True,)]
        assert call(c, "kg.w_queue_add", ORG_A, (9, 5, "app", "other", False)) == [(True,)]                     # an id taken: nothing changes
        assert rows(c, "kg.restamp_queue", ORG_A)[0][3:6] == ("rows", "reach", True)
        db_ms = c.execute("SELECT (extract(epoch FROM clock_timestamp()) * 1000)::bigint").fetchone()[0]
        assert abs(rows(c, "kg.restamp_queue", ORG_A)[0][6] - db_ms) < 60_000                                   # enqueued by the database clock
        assert call(c, "kg.w_queue_touch", ORG_A, (9, 7, "w1", 1, "cur")) == [(None,)]                          # not the heartbeat the caller saw
        [(beat,)] = call(c, "kg.w_queue_touch", ORG_A, (9, 0, "w1", 1, "cur"))
        assert beat is not None and abs(beat - db_ms) < 60_000                                                  # the new heartbeat is the database's now, not the caller's
        assert call(c, "kg.w_queue_touch", ORG_A, (9, 0, "w2", 2, None)) == [(None,)]                           # the second claimant lost
        r = c.execute("SELECT claimed_by, heartbeat_ms, attempts, cursor FROM kg.restamp_queue WHERE org_id = %s", (ORG_A,)).fetchone()
        assert tuple(r) == ("w1", beat, 1, "cur")
        [(again,)] = call(c, "kg.w_queue_touch", ORG_A, (9, beat, "w1", 1, "cur"))
        assert again > beat                                                                                     # each touch moves the heartbeat on, even within one millisecond
        assert c.execute("SELECT claimed_by FROM kg.restamp_queue WHERE org_id = %s", (ORG_B,)).fetchone()[0] is None
        assert call(c, "kg.w_queue_touch", ORG_B, (9, 0, "w3", 1, None))[0][0] is not None                      # each org has its own job 9: A's claim did not reach B's
        assert call(c, "kg.w_queue_done", ORG_A, (9,)) == [(True,)]
        assert call(c, "kg.w_queue_done", ORG_A, (9,)) == [(False,)]
        assert len(rows(c, "kg.restamp_queue", ORG_B)) == 1
        clean(c)


def test_a_worker_gives_back_only_its_own_claim_in_the_session_org(pdb):
    with conn(pdb) as c:
        clean(c)
        for org in (ORG_A, ORG_B):
            assert call(c, "kg.w_queue_add", org, (9, 5, "rows", "reach", True)) == [(True,)]
        [(beat,)] = call(c, "kg.w_queue_touch", ORG_A, (9, 0, "w1", 1, "cur"))
        assert call(c, "kg.w_queue_touch", ORG_B, (9, 0, "w1", 1, None))[0][0] is not None
        assert call(c, "kg.w_queue_release", ORG_A, (9, "w2")) == [(False,)]                                    # not the holder
        assert call(c, "kg.w_queue_release", ORG_A, (8, "w1")) == [(False,)]                                    # not a job
        assert c.execute("SELECT claimed_by FROM kg.restamp_queue WHERE org_id = %s", (ORG_A,)).fetchone()[0] == "w1"
        assert call(c, "kg.w_queue_release", ORG_A, (9, "w1")) == [(True,)]
        r = c.execute("SELECT claimed_by, heartbeat_ms, attempts, cursor FROM kg.restamp_queue WHERE org_id = %s", (ORG_A,)).fetchone()
        assert tuple(r) == (None, beat, 1, "cur")                                                               # only the claim: the cursor and the attempt count stay for the next claimant
        assert call(c, "kg.w_queue_release", ORG_A, (9, "w1")) == [(False,)]                                    # nothing left to give back
        assert c.execute("SELECT claimed_by FROM kg.restamp_queue WHERE org_id = %s", (ORG_B,)).fetchone()[0] == "w1"      # the same worker's claim of the same id in another org is untouched
        assert call(c, "kg.w_queue_touch", ORG_A, (9, beat, "w2", 2, "cur"))[0][0] is not None                  # the next claimant takes it on the heartbeat it read
        clean(c)


def test_a_mark_is_set_and_lifted_on_a_row_of_the_session_org_only(pdb):
    with conn(pdb) as c:
        clean(c)
        call(c, "kg.w_records_upsert", ORG_A, rec_args((11, rec_values())))
        assert call(c, "kg.w_fence_rows", ORG_A, ([11], [3], ["rec-1"], [3], [9])) == [(1,)]
        assert c.execute("SELECT fence_job FROM kg.records WHERE org_id = %s AND sk = 11", (ORG_A,)).fetchone()[0] == 9
        call(c, "kg.w_fence_rows", ORG_B, ([11], [3], ["rec-1"], [3], [None]))                                    # another org's call makes a row of its own, not a change to this one
        assert c.execute("SELECT fence_job FROM kg.records WHERE org_id = %s AND sk = 11", (ORG_A,)).fetchone()[0] == 9
        assert call(c, "kg.w_fence_rows", ORG_A, ([11], [3], ["rec-1"], [3], [None])) == [(1,)]
        assert c.execute("SELECT fence_job FROM kg.records WHERE org_id = %s AND sk = 11", (ORG_A,)).fetchone()[0] is None
        clean(c)


def test_the_listing_columns_are_written_to_the_row_of_the_session_org_and_the_other_columns_stay(pdb):
    with conn(pdb) as c:
        clean(c)
        call(c, "kg.w_records_upsert", ORG_A, rec_args((11, rec_values())))
        before = c.execute("SELECT name, parent_sk, deleted FROM kg.records WHERE org_id = %s AND sk = 11", (ORG_A,)).fetchone()
        assert call(c, "kg.w_listing_set", ORG_A, ([11], [3], ["rec-1"], [3], [True], [True], [True], [b"\x00n"])) == [(1,)]
        got = c.execute("SELECT folder, hide_children, alien, name, parent_sk, deleted FROM kg.records WHERE org_id = %s AND sk = 11", (ORG_A,)).fetchone()
        assert tuple(got) == (True, True, True, *before)
        assert bytes(c.execute("SELECT name_sort FROM kg.records WHERE org_id = %s AND sk = 11", (ORG_A,)).fetchone()[0]) == b"\x00n"
        call(c, "kg.w_listing_set", ORG_B, ([11], [3], ["rec-1"], [3], [False], [False], [False], [None]))                                # another org's call makes a row of its own
        assert tuple(c.execute("SELECT folder, hide_children, alien FROM kg.records WHERE org_id = %s AND sk = 11", (ORG_A,)).fetchone()) == (True, True, True)
        clean(c)


def test_the_trash_columns_are_written_to_the_row_of_the_session_org_and_the_other_columns_stay(pdb):
    with conn(pdb) as c:
        clean(c)
        call(c, "kg.w_records_upsert", ORG_A, rec_args((11, rec_values())))
        before = c.execute("SELECT name, parent_sk, deleted FROM kg.records WHERE org_id = %s AND sk = 11", (ORG_A,)).fetchone()
        assert call(c, "kg.w_trash_set", ORG_A, ([11], [3], ["rec-1"], [3], [1790000000000], ["bt1"])) == [(1,)]
        got = c.execute("SELECT deleted_ms, delete_batch, name, parent_sk, deleted FROM kg.records WHERE org_id = %s AND sk = 11", (ORG_A,)).fetchone()
        assert tuple(got) == (1790000000000, "bt1", *before)
        assert call(c, "kg.w_trash_set", ORG_A, ([11], [3], ["rec-1"], [3], [None], [None])) == [(1,)]                                  # a restore clears them
        assert tuple(c.execute("SELECT deleted_ms, delete_batch FROM kg.records WHERE org_id = %s AND sk = 11", (ORG_A,)).fetchone()) == (None, None)
        call(c, "kg.w_trash_set", ORG_B, ([11], [3], ["rec-1"], [3], [5], ["other"]))                                                    # another org's call makes a row of its own
        assert tuple(c.execute("SELECT deleted_ms, delete_batch FROM kg.records WHERE org_id = %s AND sk = 11", (ORG_A,)).fetchone()) == (None, None)
        clean(c)


def test_grant_marks_are_written_to_the_row_of_the_session_org_and_the_other_columns_stay(pdb):
    with conn(pdb) as c:
        clean(c)
        call(c, "kg.w_grants_set", ORG_A, ([1], [11], ["USER"], ["READER"], [5], [False]))
        before = c.execute("SELECT role, app_sk, leaf, parent_held, node_group FROM kg.scope_members WHERE org_id = %s AND principal_sk = 1 AND node_sk = 11", (ORG_A,)).fetchone()
        assert tuple(before) == ("READER", 5, False, False, None)                                                                     # kg_0025's defaults
        assert call(c, "kg.w_grant_marks_set", ORG_A, ([1], [11], ["USER"], [True], [7])) == [(1,)]
        assert tuple(c.execute("SELECT role, app_sk, leaf, parent_held, node_group FROM kg.scope_members WHERE org_id = %s AND principal_sk = 1 AND node_sk = 11",
                               (ORG_A,)).fetchone()) == ("READER", 5, False, True, 7)
        assert call(c, "kg.w_grant_marks_set", ORG_B, ([1], [11], ["USER"], [False], [None])) == [(0,)]                                # another org's call finds no row of its own
        assert c.execute("SELECT parent_held FROM kg.scope_members WHERE org_id = %s AND principal_sk = 1 AND node_sk = 11", (ORG_A,)).fetchone()[0] is True
        assert c.execute("SELECT count(*) FROM kg.scope_members WHERE org_id = %s", (ORG_B,)).fetchone()[0] == 0
        # a grant the caller read and another unit deleted since: its marks make no row (a grant with no role, connector or leaf of its own)
        assert call(c, "kg.w_grant_marks_set", ORG_A, ([1, 2], [11, 11], ["USER", "USER"], [False, True], [None, 7])) == [(1,)]
        assert c.execute("SELECT count(*) FROM kg.scope_members WHERE org_id = %s", (ORG_A,)).fetchone()[0] == 1
        # node_parent (kg_0027) by its own writer: the other marks and columns stay, another org's call finds no row, a gone grant is not made again
        assert c.execute("SELECT node_parent FROM kg.scope_members WHERE org_id = %s AND principal_sk = 1 AND node_sk = 11", (ORG_A,)).fetchone()[0] is None      # its default
        assert call(c, "kg.w_grant_parent_set", ORG_A, ([1], [11], ["USER"], [9])) == [(1,)]
        assert tuple(c.execute("SELECT role, app_sk, leaf, parent_held, node_group, node_parent FROM kg.scope_members WHERE org_id = %s AND principal_sk = 1 AND node_sk = 11",
                               (ORG_A,)).fetchone()) == ("READER", 5, False, False, None, 9)
        assert call(c, "kg.w_grant_parent_set", ORG_B, ([1], [11], ["USER"], [None])) == [(0,)]
        assert call(c, "kg.w_grant_parent_set", ORG_A, ([1, 3], [11, 11], ["USER", "USER"], [None, 9])) == [(1,)]
        assert tuple(c.execute("SELECT node_parent FROM kg.scope_members WHERE org_id = %s AND principal_sk = 1 AND node_sk = 11", (ORG_A,)).fetchone()) == (None,)
        assert c.execute("SELECT count(*) FROM kg.scope_members WHERE org_id = %s", (ORG_A,)).fetchone()[0] == 1
        clean(c)


def test_pc_top_is_written_to_the_row_of_the_session_org_and_the_other_columns_stay(pdb):
    with conn(pdb) as c:
        clean(c)
        call(c, "kg.w_records_upsert", ORG_A, rec_args((11, rec_values())))
        before = c.execute("SELECT name, parent_sk, deleted, pc_top FROM kg.records WHERE org_id = %s AND sk = 11", (ORG_A,)).fetchone()
        assert before[3] is False                                                                                                      # kg_0024's default
        assert call(c, "kg.w_pc_top_set", ORG_A, ([11], [3], ["rec-1"], [3], [True])) == [(1,)]
        assert tuple(c.execute("SELECT name, parent_sk, deleted, pc_top FROM kg.records WHERE org_id = %s AND sk = 11", (ORG_A,)).fetchone()) == (*before[:3], True)
        call(c, "kg.w_pc_top_set", ORG_B, ([11], [3], ["rec-1"], [3], [False]))                                                       # another org's call makes a row of its own
        assert c.execute("SELECT pc_top FROM kg.records WHERE org_id = %s AND sk = 11", (ORG_A,)).fetchone()[0] is True
        clean(c)


def test_the_knowledge_base_listing_columns_are_written_to_the_row_of_the_session_org_and_the_other_columns_stay(pdb):
    cols = "indexing_status, connector_name, doc_created_ms, doc_updated_ms, file_size, file_kind, kb_odd"
    with conn(pdb) as c:
        clean(c)
        call(c, "kg.w_records_upsert", ORG_A, rec_args((11, rec_values())))
        before = c.execute(f"SELECT name, parent_sk, deleted, {cols} FROM kg.records WHERE org_id = %s AND sk = 11", (ORG_A,)).fetchone()
        assert tuple(before[3:]) == (None, None, None, None, None, None, False)                                                     # kg_0026's defaults
        args = ([11], [3], ["rec-1"], [3], ["COMPLETED"], ["GMAIL"], [10], [20], [30], [1], [True])
        assert call(c, "kg.w_kb_listing_set", ORG_A, args) == [(1,)]
        assert tuple(c.execute(f"SELECT name, parent_sk, deleted, {cols} FROM kg.records WHERE org_id = %s AND sk = 11", (ORG_A,)).fetchone()) == (
            *before[:3], "COMPLETED", "GMAIL", 10, 20, 30, 1, True)
        call(c, "kg.w_kb_listing_set", ORG_B, ([11], [3], ["rec-1"], [3], [None], [None], [None], [None], [None], [None], [False]))    # another org's call makes a row of its own
        assert c.execute("SELECT indexing_status FROM kg.records WHERE org_id = %s AND sk = 11", (ORG_A,)).fetchone()[0] == "COMPLETED"
        clean(c)


def test_a_listed_row_with_a_long_name_that_does_not_compress_is_written(pdb):
    """A name has no bound: the name indexes key on a prefix of it, so a 100 KB key of random bytes (no compression helps) is no index entry too large to write."""
    with conn(pdb) as c:
        clean(c)
        call(c, "kg.w_records_upsert", ORG_A, rec_args((11, rec_values(deleted=False))))
        key = os.urandom(100_000)
        assert call(c, "kg.w_listing_set", ORG_A, ([11], [3], ["rec-1"], [3], [False], [False], [False], [key])) == [(1,)]
        assert bytes(c.execute("SELECT name_sort FROM kg.records WHERE org_id = %s AND sk = 11 AND kind IN (2, 3) AND NOT deleted AND NOT placeholder AND NOT alien",
                               (ORG_A,)).fetchone()[0]) == key
        clean(c)


@pytest.mark.parametrize("length", [4000, 4001, 100_000])
def test_a_record_name_of_any_length_is_stored_whole(pdb, length):
    """The graph stores a name whole and so does the copy (kg_0010): the 4,000 characters the writer once took, one more, and far more, all outside the BMP."""
    name = "".join(chr(0x20000 + i % 0xA6DF) for i in range(length))
    with conn(pdb) as c:
        clean(c)
        assert call(c, "kg.w_records_upsert", ORG_A, rec_args((11, rec_values(name=name, name_key=name.lower())))) == [(1,)]
        assert tuple(c.execute("SELECT name, name_key FROM kg.records WHERE org_id = %s AND sk = 11", (ORG_A,)).fetchone()) == (name, name.lower())
        clean(c)


@pytest.mark.parametrize("length", [64, 65, 100_000])
def test_a_grant_role_of_any_length_is_stored_whole(pdb, length):
    """The role is no key and is stored whole (kg_0012): the 64 characters the writer once took, one more, and far more, all outside the BMP. The type, a key, takes 64 such characters."""
    role, gtype = "".join(chr(0x20000 + i % 0xA6DF) for i in range(length)), "\U00020000" * 64
    with conn(pdb) as c:
        clean(c)
        assert call(c, "kg.w_grants_set", ORG_A, ([1], [2], [gtype], [role], [None], [False])) == [(1,)]
        assert tuple(c.execute("SELECT gtype, role FROM kg.scope_members WHERE org_id = %s AND principal_sk = 1 AND node_sk = 2", (ORG_A,)).fetchone()) == (gtype, role)
        clean(c)


def test_r13_is_written_to_the_row_of_the_session_org_and_the_other_stamps_stay(pdb):
    with conn(pdb) as c:
        clean(c)
        call(c, "kg.w_records_upsert", ORG_A, rec_args((11, rec_values())))
        call(c, "kg.w_stamps_set", ORG_A, ([11], [3], ["rec-1"], [3], [b"\x00\x01"], [None], [True], [True], [False], [True], [4], [False]))
        assert c.execute("SELECT r13 FROM kg.records WHERE org_id = %s AND sk = 11", (ORG_A,)).fetchone()[0] is None           # not stamped is NULL, never false
        assert call(c, "kg.w_r13_set", ORG_A, ([11], [3], ["rec-1"], [3], [True])) == [(1,)]
        got = c.execute("SELECT r13, path, self_lit, legacy_reason FROM kg.records WHERE org_id = %s AND sk = 11", (ORG_A,)).fetchone()
        assert tuple(got) == (True, b"\x00\x01", True, 4)
        call(c, "kg.w_r13_set", ORG_B, ([11], [3], ["rec-1"], [3], [False]))                                                    # another org's call makes a row of its own
        assert c.execute("SELECT r13 FROM kg.records WHERE org_id = %s AND sk = 11", (ORG_A,)).fetchone()[0] is True
        clean(c)


def test_the_stamps_and_r13_are_written_in_one_upsert_to_the_row_of_the_session_org(pdb):
    """kg_0028: one call sets the stamp columns and r13 of a record, leaving its other columns; another org's call makes a row of its own."""
    with conn(pdb) as c:
        clean(c)
        call(c, "kg.w_records_upsert", ORG_A, rec_args((11, rec_values())))
        assert call(c, "kg.w_stamps_r13_set", ORG_A, ([11], [3], ["rec-1"], [3], [b"\x00\x01"], [None], [True], [True], [False], [True], [4], [False], [True])) == [(1,)]
        got = c.execute("SELECT r13, path, self_lit, legacy_reason, leaf, name FROM kg.records WHERE org_id = %s AND sk = 11", (ORG_A,)).fetchone()
        assert tuple(got)[:5] == (True, b"\x00\x01", True, 4, False) and got[5] is not None
        call(c, "kg.w_stamps_r13_set", ORG_B, ([11], [3], ["rec-1"], [3], [None], [None], [False], [False], [False], [False], [None], [True], [False]))
        assert c.execute("SELECT r13, legacy_reason FROM kg.records WHERE org_id = %s AND sk = 11", (ORG_A,)).fetchone() == (True, 4)
        clean(c)


def counters(c, org: str) -> list[tuple]:
    return [tuple(r) for r in c.execute("SELECT facet, record_type, origin, n, folded FROM kg.counts WHERE org_id = %s AND app_sk <> 0 ORDER BY id", (org,))]


def write_marks(c, org: str) -> list[tuple]:
    return [tuple(r) for r in c.execute("SELECT facet, n, folded FROM kg.counts WHERE org_id = %s AND app_sk = 0 ORDER BY id", (org,))]


def test_every_statement_that_writes_the_records_or_the_links_adds_one_write_mark_in_its_org(pdb):
    """kg_0034: each statement of a vetted writer that changes rows of kg.records or kg.links adds one mark (facet 0 under app_sk 0, n 1) in the writer's org and
    transaction, under the per-org policy; a statement that touches no row adds none, and the counts of every connector are what they were."""
    with conn(pdb) as c:
        clean(c)
        c.execute("DELETE FROM kg.counts")
        call(c, "kg.w_records_upsert", ORG_A, rec_args((11, rec_values(deleted=False)), (12, rec_values(id="rec-2", deleted=False))))
        assert write_marks(c, ORG_A) == [(0, 1, False)] and write_marks(c, ORG_B) == []                     # one statement, two rows: one mark
        call(c, "kg.w_links_set", ORG_A, ([11], [1], [12]))
        call(c, "kg.w_links_delete", ORG_A, ([11], [1], [12]))
        call(c, "kg.w_links_delete", ORG_A, ([11], [1], [12]))                                  # nothing left to delete: no mark
        call(c, "kg.w_records_delete", ORG_B, ([11],))                                          # another org's key: nothing of A's is touched
        assert write_marks(c, ORG_A) == [(0, 1, False)] * 3 and write_marks(c, ORG_B) == []
        assert counters(c, ORG_A) == [] and counters(c, ORG_B) == []                            # live, not decided yet: no count, marks or not
        call(c, "kg.w_records_delete", ORG_A, ([11, 12],))
        assert write_marks(c, ORG_A) == [(0, 1, False)] * 4
        clean(c)
        c.execute("DELETE FROM kg.counts")


def test_a_write_of_the_records_adds_its_counter_deltas_in_the_writers_org_and_the_fold_writers_replace_them(pdb):
    """kg_0015: the trigger on kg.records runs as the vetted writer, in its transaction, under the per-org policy; a live record a listing counts by class (stamped and
    decided) adds a facet 1 delta, an unchanged repeat adds none, its delete takes it back. kg_0023: no facet 2 delta (record type and origin) any more. The fold's writers
    delete the deltas by id in the session org only and insert folded rows."""
    with conn(pdb) as c:
        clean(c)
        live = rec_args((11, rec_values(deleted=False)))
        call(c, "kg.w_records_upsert", ORG_A, live)
        call(c, "kg.w_records_upsert", ORG_B, rec_args((11, rec_values(deleted=True))))          # not live: counts nowhere
        assert counters(c, ORG_A) == [] and counters(c, ORG_B) == []                            # live, not decided yet: no facet 1, and no facet 2 at all
        call(c, "kg.w_stamps_set", ORG_A, ([11], [3], ["rec-1"], [3], [b"\x00\x01"], [9], [True], [True], [False], [True], [4], [False]))
        call(c, "kg.w_r13_set", ORG_A, ([11], [3], ["rec-1"], [3], [False]))
        call(c, "kg.w_records_upsert", ORG_A, live)
        assert counters(c, ORG_A) == [(1, None, None, 1, False)]
        call(c, "kg.w_records_delete", ORG_A, ([11],))
        assert counters(c, ORG_A) == [(1, None, None, 1, False), (1, None, None, -1, False)]
        ids = [r[0] for r in c.execute("SELECT id FROM kg.counts WHERE org_id = %s AND app_sk <> 0", (ORG_A,))]
        assert call(c, "kg.w_counts_delete", ORG_B, (ids,)) == [(0,)]                                # another org's ids are not theirs to delete
        assert call(c, "kg.w_counts_delete", ORG_A, (ids,)) == [(2,)]
        assert call(c, "kg.w_counts_add", ORG_A, ([5], [0], [None], [None], [None], [None], [None], [0])) == [(1,)]
        assert counters(c, ORG_A) == [(0, None, None, 0, True)]
        clean(c)


def test_depth_tokens_are_written_to_the_row_of_the_session_org_only(pdb):
    """kg.w_depth_pending and kg.w_depth_ready update the connector's projection_state row of the session's org and make none; ready takes only where its pending token stands."""
    with conn(pdb) as c:
        clean(c)
        assert call(c, "kg.w_depth_pending", ORG_A, (5, -7)) == [(0,)]                       # no projection state: nothing made
        for org in (ORG_A, ORG_B):
            call(c, "kg.w_projection_set", org, CALLS["kg.w_projection_set"][0])
        assert call(c, "kg.w_depth_pending", ORG_A, (5, -7)) == [(1,)]
        assert call(c, "kg.w_depth_ready", ORG_B, (5, -7, 7)) == [(0,)]                      # the other org's row holds no token
        assert call(c, "kg.w_depth_ready", ORG_A, (5, -8, 8)) == [(0,)]                      # another run's token
        assert call(c, "kg.w_depth_ready", ORG_A, (5, -7, 7)) == [(1,)]
        got = dict(c.execute("SELECT org_id, depth_ready FROM kg.projection_state").fetchall())
        assert got == {ORG_A: 7, ORG_B: None}, got
        clean(c)


def _rec(sk: int, app: int, parent: int | None, rid: str) -> tuple:
    return ([sk], [3], [rid], [3], [app], [None], [parent], *R[7:])


def _ready(c, org: str, *apps: int) -> None:
    for a in apps:
        call(c, "kg.w_depth_pending", org, (a, -7))
        call(c, "kg.w_depth_ready", org, (a, -7, 7))


def _depths(c) -> dict:
    return {(r[0], r[1]): r[2] for r in c.execute("SELECT org_id, app_sk, depth_ready FROM kg.projection_state")}


def test_a_hierarchy_change_clears_the_depths_of_both_ends_in_the_writers_transaction(pdb):
    """kg.depth_stale(): a row added, moved or deleted, and a hierarchy link added or removed, clear depth_ready for the connectors at both ends of each edge (the row's own,
    its parent's, its children's) in the session's org; a write of anything else (a depth, a group link) and the other org's connectors keep it."""
    with conn(pdb) as c:
        clean(c)
        for org in (ORG_A, ORG_B):
            for app in (5, 6, 8):
                call(c, "kg.w_projection_set", org, (app, 1, "shadow", None, None, None))
        a, b = ORG_A, ORG_B
        call(c, "kg.w_records_upsert", a, _rec(60, 6, None, "p6"))                 # nothing ready yet: nothing to clear
        _ready(c, a, 5, 6, 8)
        _ready(c, b, 5, 6, 8)
        call(c, "kg.w_records_upsert", a, _rec(50, 5, 60, "c5"))                   # a new row of 5 under a row of 6: none derived, and 6 now reaches a row of another
        assert _depths(c) == {(a, 5): None, (a, 6): None, (a, 8): 7, (b, 5): 7, (b, 6): 7, (b, 8): 7}, _depths(c)
        _ready(c, a, 5, 6)
        call(c, "kg.w_depth_set", a, ([50], [3], ["c5"], [3], [2]))                # a depth is no hierarchy change
        call(c, "kg.w_links_set", a, ([60], [2], [50]))                            # a group link either
        assert _depths(c)[(a, 5)] == 7 and _depths(c)[(a, 6)] == 7
        call(c, "kg.w_records_upsert", a, _rec(80, 8, None, "p8"))
        _ready(c, a, 5, 6, 8)
        call(c, "kg.w_records_upsert", a, _rec(50, 5, 80, "c5"))                   # moved from under 6 to under 8
        assert [_depths(c)[(a, x)] for x in (5, 6, 8)] == [None, None, None], _depths(c)
        _ready(c, a, 5, 6, 8)
        call(c, "kg.w_links_set", a, ([60], [1], [50]))                            # a hierarchy link from 6's row to 5's
        assert [_depths(c)[(a, x)] for x in (5, 6, 8)] == [None, None, 7], _depths(c)
        _ready(c, a, 5, 6)
        call(c, "kg.w_links_delete", a, ([60], [1], [50]))
        assert [_depths(c)[(a, x)] for x in (5, 6, 8)] == [None, None, 7], _depths(c)
        _ready(c, a, 5, 6)
        call(c, "kg.w_records_delete", a, ([80],))                                 # 8's row goes: its child of 5 dangles (8 loses no depth: no other row went through it)
        assert [_depths(c)[(a, x)] for x in (5, 6, 8)] == [None, 7, 7], _depths(c)
        assert all(_depths(c)[(b, x)] == 7 for x in (5, 6, 8))
        clean(c)


def _hd(c, org: str, sk: int):
    return c.execute("SELECT hdepth FROM kg.records WHERE org_id = %s AND sk = %s", (org, sk)).fetchone()[0]


def test_a_sync_keeps_a_ready_connector_ready_with_the_depths_the_walk_would_give(pdb):
    """kg.depth_stale(): a row added under a row of a ready connector gets one more than its parent's depth, under the connector itself 1, with no parent or under a
    parent not there yet 0, and ready stays; a metadata update and a leaf's delete keep it. A parent that arrives after its child (the child at 0, the parent reached)
    and a parent of no stored depth clear it."""
    a = ORG_A
    with conn(pdb) as c:
        clean(c)
        call(c, "kg.w_projection_set", a, (5, 1, "shadow", None, None, None))
        call(c, "kg.w_records_upsert", a, _rec(50, 5, 5, "f1"))                    # a folder under the connector
        call(c, "kg.w_depth_set", a, ([50], [3], ["f1"], [3], [1]))
        _ready(c, a, 5)
        call(c, "kg.w_records_upsert", a, _rec(51, 5, 50, "r1"))
        call(c, "kg.w_records_upsert", a, _rec(52, 5, 5, "r2"))
        call(c, "kg.w_records_upsert", a, _rec(53, 5, None, "r3"))
        call(c, "kg.w_records_upsert", a, _rec(54, 5, 99, "r4"))                   # its parent comes later
        assert [_hd(c, a, s) for s in (51, 52, 53, 54)] == [2, 1, 0, 0] and _depths(c)[(a, 5)] == 7
        call(c, "kg.w_records_upsert", a, _rec(51, 5, 50, "r1-renamed"))          # same parent: no depth changes
        call(c, "kg.w_records_delete", a, ([52],))                                 # a leaf: no row went through it
        assert _depths(c)[(a, 5)] == 7 and _hd(c, a, 51) == 2
        call(c, "kg.w_records_upsert", a, _rec(99, 5, 50, "f2"))                   # 54's parent arrives: 54 is two hops down now
        assert _hd(c, a, 99) == 2 and _depths(c)[(a, 5)] is None
        _ready(c, a, 5)
        call(c, "kg.w_records_upsert", a, _rec(60, 5, 99, "r6"))
        assert _hd(c, a, 60) == 3 and _depths(c)[(a, 5)] == 7
        call(c, "kg.w_depth_set", a, ([99], [3], ["f2"], [3], [0]))               # a parent the walk does not reach: its child is not reached either
        call(c, "kg.w_records_upsert", a, _rec(61, 5, 99, "r7"))
        assert _hd(c, a, 61) == 0 and _depths(c)[(a, 5)] == 7
        c.execute("UPDATE kg.records SET hdepth = NULL WHERE org_id = %s AND sk = 99", (a,))
        call(c, "kg.w_records_upsert", a, _rec(62, 5, 99, "r8"))                   # a parent of no stored depth: none derived
        assert _hd(c, a, 62) is None and _depths(c)[(a, 5)] is None
        call(c, "kg.w_projection_set", a, (6, 1, "shadow", None, None, None))
        call(c, "kg.w_records_upsert", a, _rec(80, 6, 6, "p6"))
        call(c, "kg.w_links_set", a, ([80], [1], [70]))                            # a hierarchy link of 6's row to a row not there yet
        _ready(c, a, 5, 6)
        call(c, "kg.w_records_upsert", a, _rec(70, 5, 50, "r9"))                   # the link's child arrives: its depth may be the link's, and 6 reaches a row of 5
        assert _hd(c, a, 70) is None and _depths(c)[(a, 5)] is None and _depths(c)[(a, 6)] is None
        clean(c)


def test_a_leaf_moved_in_a_ready_connector_keeps_it_ready_and_a_row_added_during_a_recompute_waits_for_its_end(pdb):
    """A leaf moved inside a ready connector takes its depth from its new parent and ready stays; a row with a child moved clears it. While a recompute runs (a
    pending token) a row added under the connector's own row is marked -1 for the recompute's end and the token stays; one under another connector's row clears it."""
    a = ORG_A
    with conn(pdb) as c:
        clean(c)
        for app in (5, 6):
            call(c, "kg.w_projection_set", a, (app, 1, "shadow", None, None, None))
        call(c, "kg.w_records_upsert", a, _rec(50, 5, 5, "f1"))
        call(c, "kg.w_records_upsert", a, _rec(51, 5, 50, "f2"))
        call(c, "kg.w_records_upsert", a, _rec(52, 5, 51, "r1"))
        call(c, "kg.w_records_upsert", a, _rec(60, 6, 6, "g6"))
        call(c, "kg.w_depth_set", a, ([50, 51, 52], [3, 3, 3], ["f1", "f2", "r1"], [3, 3, 3], [1, 2, 3]))
        _ready(c, a, 5)
        call(c, "kg.w_records_upsert", a, _rec(51, 5, 5, "f2"))                    # a row with a child: not derived
        assert _depths(c)[(a, 5)] is None
        call(c, "kg.w_depth_set", a, ([51, 52], [3, 3], ["f2", "r1"], [3, 3], [1, 2]))
        _ready(c, a, 5)
        call(c, "kg.w_records_upsert", a, _rec(52, 5, 50, "r1"))                   # a leaf: under f1 now, still two hops
        call(c, "kg.w_records_upsert", a, _rec(52, 5, 5, "r1"))                    # and under the connector: one hop
        assert _hd(c, a, 52) == 1 and _depths(c)[(a, 5)] == 7
        call(c, "kg.w_depth_pending", a, (5, -7))
        call(c, "kg.w_records_upsert", a, _rec(53, 5, 50, "r2"))
        assert _hd(c, a, 53) == -1 and _depths(c)[(a, 5)] == -7
        call(c, "kg.w_records_upsert", a, _rec(54, 5, 60, "r3"))                   # under connector 6's row
        assert _hd(c, a, 54) is None and _depths(c)[(a, 5)] is None
        clean(c)
