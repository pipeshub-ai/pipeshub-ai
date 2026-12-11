"""``get_records_people_summary`` on a real store, against a hand-written world (TS-PRV-01, -02, -05, TS-RF-03,
TS-ISO-01, -04, -05, -08, TS-PERF-04 query count).

Each ``check_*`` takes a ``Store`` (``records_matching_support.Store``): ``load(world)`` writes it through the provider,
``org(o)`` is the id the store holds for org ``o`` and ``scope(o)`` binds it.
"""
from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest

from app.modules.retrieval.person_roles import (
    AUTHOR_FACET_ROLES,
    LAST_MODIFIED_FACET_ROLES,
    edge_types_for,
)
from tests.unit.modules.retrieval.people_world import ORG_A, ORG_B, Edge, World, _rec

if TYPE_CHECKING:
    from collections.abc import Iterator

    from tests.integration.graph_db.records_matching_support import Store

AUTHOR = edge_types_for(AUTHOR_FACET_ROLES)
EDITOR = edge_types_for(LAST_MODIFIED_FACET_ROLES)

PRIYA, ARJUN, MEI, NONAME, SAM = "u-ps-priya", "u-ps-arjun", "u-ps-mei", "u-ps-noname", "u-ps-sam"
LENA, PRIYA_B = "p-ps-lena", "p-ps-priya-globex"
MULTI, CREATOR, NAMELESS, FOREIGN, NONE, UNDATED, B_REC = (
    "PS-multi", "PS-creator", "PS-nameless", "PS-foreign", "PS-none", "PS-undated", "PS-globex")
BULK = [f"PS-bulk-{i:02d}" for i in range(50)]


def summary_world() -> World:
    w = World(
        orgs=[ORG_A, ORG_B],
        users={
            PRIYA: {"id": PRIYA, "org": ORG_A, "email": "priya@ps-acme.test", "name": "Priya Rao"},
            ARJUN: {"id": ARJUN, "org": ORG_A, "email": "arjun@ps-acme.test", "name": "Arjun Mehta"},
            MEI: {"id": MEI, "org": ORG_A, "email": "mei@ps-acme.test", "name": "Mei Tan"},
            NONAME: {"id": NONAME, "org": ORG_A, "email": "noname@ps-acme.test"},
            SAM: {"id": SAM, "org": ORG_B, "email": "sam@ps-globex.test", "name": "Sam Lee"},
        },
        person_nodes={
            LENA: {"id": LENA, "org": ORG_A, "email": "lena@outside.test", "name": "Lena Outside"},
            # Priya's email, in the other org: never Priya, never shown in org A.
            PRIYA_B: {"id": PRIYA_B, "org": ORG_B, "email": "priya@ps-acme.test", "name": "Priya Globex"},
        },
        records={r: _rec(r, ORG_A, "FILE", 1000, 2000) for r in (MULTI, CREATOR, NAMELESS, FOREIGN, NONE, UNDATED, *BULK)},
        edges=[
            # Lena and Priya tie at 100; the node id decides ("p-ps-lena" < "u-ps-priya"). Arjun is later.
            Edge("records", MULTI, "users", ARJUN, "AUTHORED_BY", 200),
            Edge("records", MULTI, "users", PRIYA, "AUTHORED_BY", 100),
            Edge("records", MULTI, "person", LENA, "AUTHORED_BY", 100),
            Edge("records", MULTI, "users", MEI, "LAST_MODIFIED_BY", 300),
            Edge("records", MULTI, "users", PRIYA, "CREATED_BY", 1),
            Edge("records", CREATOR, "users", PRIYA, "CREATED_BY", 1),
            Edge("records", CREATOR, "users", ARJUN, "OWNED_BY", 1),
            Edge("records", NAMELESS, "users", NONAME, "AUTHORED_BY", 1),
            Edge("records", NAMELESS, "users", ARJUN, "AUTHORED_BY", 5),
            Edge("records", FOREIGN, "users", SAM, "AUTHORED_BY", 1),
            Edge("records", FOREIGN, "person", PRIYA_B, "AUTHORED_BY", 1),
            Edge("records", FOREIGN, "person", PRIYA_B, "LAST_MODIFIED_BY", 1),
            Edge("records", UNDATED, "users", MEI, "AUTHORED_BY"),
            Edge("records", UNDATED, "users", ARJUN, "AUTHORED_BY", 9),
            Edge("records", B_REC, "users", SAM, "AUTHORED_BY", 1),
            *(Edge("records", r, "users", PRIYA, "AUTHORED_BY", 1) for r in BULK),
        ],
    )
    w.records[B_REC] = _rec(B_REC, ORG_B, "FILE", 1000, 2000)
    return w


def _person(pid: str, coll: str, name: str) -> dict[str, Any]:
    return {"id": pid, "collection": coll, "name": name}


EXPECTED = {
    MULTI: {"author": _person(LENA, "person", "Lena Outside"), "lastModifiedBy": _person(MEI, "users", "Mei Tan")},
    NAMELESS: {"author": _person(ARJUN, "users", "Arjun Mehta"), "lastModifiedBy": None},
    UNDATED: {"author": _person(ARJUN, "users", "Arjun Mehta"), "lastModifiedBy": None},
}


async def _summary(store: Store, ids: list[str], org: str = ORG_A) -> dict[str, Any]:
    with store.scope(org):
        return await store.provider.get_records_people_summary(ids, store.org(org), author_edges=AUTHOR, modifier_edges=EDITOR)


@contextlib.contextmanager
def count_queries(store: Store) -> Iterator[list[int]]:
    """How many statements the store ran inside the block."""
    calls: list[int] = []
    if store.kind == "neo4j":
        target, name = store.provider.client, "execute_query"
    elif store.kind == "arango":
        target, name = store.provider.http_client, "execute_aql"
    else:
        target, name = store.provider, "_q"
    real = getattr(target, name)

    async def counted(*a: Any, **k: Any) -> Any:  # noqa: ANN401
        calls.append(1)
        return await real(*a, **k)

    with patch.object(target, name, counted):
        yield calls


async def check_one_query_for_1_10_50_records(store: Store) -> None:
    await store.load(summary_world())
    for n in (1, 10, 50):
        with count_queries(store) as calls:
            got = await _summary(store, BULK[:n])
        assert len(calls) == 1, f"{store.kind}: {len(calls)} statements for {n} records"
        assert set(got) == set(BULK[:n])
        assert all(v["author"] == _person(PRIYA, "users", "Priya Rao") for v in got.values())


async def check_the_world_matches_the_expected_answer(store: Store) -> None:
    """Earliest then id; the creator is never the author; nameless and other-org people are left out; a record with no
    named person, and another org's record, are absent."""
    await store.load(summary_world())
    got = await _summary(store, [MULTI, CREATOR, NAMELESS, FOREIGN, NONE, UNDATED, B_REC, "PS-missing"])
    assert got == EXPECTED, got


async def check_nameless_members_are_named_by_email_only_when_asked(store: Store) -> None:
    """The opt-in names a nameless member by its email (and lets its earlier edge win); the default is unchanged; another
    org's member and an outsider are never named this way."""
    await store.load(summary_world())
    with store.scope(ORG_A):
        asked = await store.provider.get_records_people_summary(
            [NAMELESS, FOREIGN, MULTI], store.org(ORG_A), author_edges=AUTHOR, modifier_edges=EDITOR, name_from_email=True)
    assert asked[NAMELESS]["author"] == _person(NONAME, "users", "noname@ps-acme.test"), asked
    assert asked[MULTI] == EXPECTED[MULTI] and FOREIGN not in asked, asked
    assert await _summary(store, [NAMELESS]) == {NAMELESS: EXPECTED[NAMELESS]}


async def check_other_org_reads_its_own_only(store: Store) -> None:
    await store.load(summary_world())
    got = await _summary(store, [MULTI, FOREIGN, B_REC], org=ORG_B)
    assert got == {B_REC: {"author": _person(SAM, "users", "Sam Lee"), "lastModifiedBy": None}}, got


async def check_empty_org_and_bad_edges_raise_before_any_query(store: Store) -> None:
    await store.load(summary_world())
    with count_queries(store) as calls:
        with pytest.raises(ValueError):
            await store.provider.get_records_people_summary([MULTI], "", author_edges=AUTHOR, modifier_edges=EDITOR)
        with store.scope(ORG_A), pytest.raises(ValueError):
            await store.provider.get_records_people_summary(
                [MULTI], store.org(ORG_A), author_edges=["AUTHORED_BY' OR 1=1"], modifier_edges=EDITOR)
    assert calls == []


async def check_empty_ids_read_nothing(store: Store) -> None:
    await store.load(summary_world())
    with count_queries(store) as calls:
        assert await _summary(store, []) == {}
    assert calls == []


async def check_outage_raises(store: Store) -> None:
    await store.load(summary_world())

    async def down(*_a: object, **_k: object) -> None:
        raise ConnectionError("store down")

    if store.kind == "neo4j":
        target, name = store.provider.client, "execute_query"
    elif store.kind == "arango":
        target, name = store.provider.http_client, "execute_aql"
    else:
        target, name = store.provider, "_q"
    with patch.object(target, name, down), pytest.raises(ConnectionError):
        await _summary(store, [MULTI])


CASES = (
    "one_query_for_1_10_50_records",
    "the_world_matches_the_expected_answer",
    "nameless_members_are_named_by_email_only_when_asked",
    "other_org_reads_its_own_only",
    "empty_org_and_bad_edges_raise_before_any_query",
    "empty_ids_read_nothing",
    "outage_raises",
)
