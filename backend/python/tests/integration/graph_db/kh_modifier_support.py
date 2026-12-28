"""The Knowledge listing's Last modified by filter (``modifierIds``) on a real store: the twin of ``kh_author_support``.

It reuses that module's world (P1 is LAST_MODIFIED_BY Arjun; org B holds a same-email person and a user) and adds records
whose last editor edge is written on purpose:

- M1: LAST_MODIFIED_BY Priya, readable by every org A user. M3: LAST_MODIFIED_BY Priya and AUTHORED_BY Mei, readable by all.
- M2: LAST_MODIFIED_BY Mei, readable by Mei alone (Arjun cannot read it).
- M4: LAST_MODIFIED_BY the org B person that shares Priya's email (a foreign edge on an org A record).

The answers are the same for every store, and for Last modified by exactly those a person of org A, readable by the caller,
gives; anything else answers as "no match".
"""
from __future__ import annotations

from typing import Any

from app.connectors.sources.localKB.handlers.knowledge_hub_service import (
    KnowledgeHubService,
)
from tests.integration.graph_db import kh_author_support as base
from tests.integration.graph_db.kh_author_support import Kit, Rec
from tests.permissions.kh_layer import _Config

EDITOR = "LAST_MODIFIED_BY"
ALL = base.A_USERS
UNREADABLE_TO_ARJUN = {"M2"}


async def _extra(kit: Kit, without: frozenset[str]) -> None:
    recs = [
        Rec("M1", [(EDITOR, "priya")], ALL),
        Rec("M2", [(EDITOR, "mei")], ("mei",)),
        Rec("M3", [(EDITOR, "priya"), ("AUTHORED_BY", "mei")], ALL),
        Rec("M4", [(EDITOR, "priya_b")], ALL),
    ]
    await base.add_records(kit, [r for r in recs if r.name not in without])


async def load(kit: Kit, *, without: frozenset[str] = frozenset()) -> None:
    await base.load(kit, without=without, extra=_extra)


async def listing(kit: Kit, viewer: str, *, modifier_ids: list[str] | None = None, author_ids: list[str] | None = None,
                  limit: int = 100, **filters: Any) -> list[str]:  # noqa: ANN401
    """Every row the global Knowledge listing gives ``viewer``, by name, paged by cursor; each page echoes the ids as sent."""
    hub = KnowledgeHubService(base.logger, kit.provider, _Config())
    rows: list[str] = []
    cursor: str | None = None
    for _ in range(100):
        with kit.scope(kit.org_a):
            page = await hub.get_nodes(
                user_id=f"tok-{kit.id(viewer)}", org_id=kit.org_a, limit=limit, sort_by="name", sort_order="asc",
                **({"cursor": cursor} if cursor else {"modifier_ids": modifier_ids, "author_ids": author_ids, "flattened": True, **filters}),
            )
        assert page.success, page.error
        assert (page.filters.applied.modifierIds or []) == list(modifier_ids or ())
        assert (page.filters.applied.authorIds or []) == list(author_ids or ())
        rows += [kit.name_of(item.id) for item in page.items]
        cursor = page.pagination.nextCursor
        if not cursor:
            return rows
    raise AssertionError("the listing did not end")


async def refusal(kit: Kit, viewer: str, **ask: Any) -> str | None:  # noqa: ANN401
    """The first page's error ("too many records" for a view past the store's bound), None when it answers."""
    hub = KnowledgeHubService(base.logger, kit.provider, _Config())
    with kit.scope(kit.org_a):
        page = await hub.get_nodes(user_id=f"tok-{kit.id(viewer)}", org_id=kit.org_a, limit=100, sort_by="name", sort_order="asc", flattened=True, **ask)
    return None if page.success else page.error


async def check_modifier_ids_lists_what_the_person_last_edited(kit: Kit) -> None:
    """Only LAST_MODIFIED_BY counts (Priya's authorship adds nothing), several ids OR, and an edge from an org B person is no match."""
    await load(kit)
    assert sorted(await listing(kit, "arjun", modifier_ids=[kit.id("priya")])) == ["M1", "M3"]
    assert await listing(kit, "arjun", modifier_ids=[kit.id("arjun")]) == ["P1"]
    assert sorted(await listing(kit, "arjun", modifier_ids=[kit.id("priya"), kit.id("arjun")])) == ["M1", "M3", "P1"]
    # The Author filter is untouched by the new facet: Priya's authored records, not what she last edited.
    assert sorted(await listing(kit, "arjun", author_ids=[kit.id("priya")])) == sorted(base.PRIYA_AUTHORED)


async def check_both_facets_are_anded(kit: Kit) -> None:
    await load(kit)
    assert await listing(kit, "arjun", author_ids=[kit.id("mei")], modifier_ids=[kit.id("priya")]) == ["M3"]
    assert await listing(kit, "arjun", author_ids=[kit.id("priya")], modifier_ids=[kit.id("arjun")]) == ["P1"]
    assert await listing(kit, "arjun", author_ids=[kit.id("priya")], modifier_ids=[kit.id("mei")]) == []


async def check_unknown_or_foreign_id_lists_nothing(kit: Kit) -> None:
    """Org B's user, org B's same-email person (also the editor edge of M4), a made-up id: all list nothing, alike."""
    await load(kit)
    for foreign in (kit.id("sam"), kit.id("priya_b"), f"made-up-{kit.run}", "0b9a4f1e-2c3d-4e5f-8a9b-0c1d2e3f4a5b"):
        assert await listing(kit, "arjun", modifier_ids=[foreign]) == [], foreign


async def check_unreadable_record_never_decides(kit: Kit) -> None:
    """Mei's private M2 makes Mei match nothing for Arjun; every answer is that of the same world with M2 deleted."""
    await load(kit)
    seen = (await listing(kit, "arjun", modifier_ids=[kit.id("mei")]), await listing(kit, "arjun", modifier_ids=[kit.id("priya")]))
    assert seen[0] == []
    assert await listing(kit, "mei", modifier_ids=[kit.id("mei")]) == ["M2"]
    bare = kit.twin()
    await load(bare, without=frozenset(UNREADABLE_TO_ARJUN))
    assert (await listing(bare, "arjun", modifier_ids=[bare.id("mei")]), await listing(bare, "arjun", modifier_ids=[bare.id("priya")])) == seen


async def check_paging_returns_each_match_once(kit: Kit) -> None:
    await load(kit)
    rows = await listing(kit, "arjun", modifier_ids=[kit.id("priya"), kit.id("arjun")], limit=1)
    assert sorted(rows) == ["M1", "M3", "P1"]


async def _wide_facets(kit: Kit) -> None:
    """Both facets keep M3, Z1, Z2 (Mei authored, Priya last edited). Mei alone authors 5 readable records (Z3 and Z5 are last edited by Arjun), Priya alone last edited 5 (M1, Z4)."""
    async def extra(k: Kit, without: frozenset[str]) -> None:
        await _extra(k, without)
        await base.add_records(k, [Rec("Z1", [(EDITOR, "priya"), ("AUTHORED_BY", "mei")], ALL), Rec("Z2", [(EDITOR, "priya"), ("AUTHORED_BY", "mei")], ALL),
                                   Rec("Z3", [(EDITOR, "arjun"), ("AUTHORED_BY", "mei")], ALL), Rec("Z4", [(EDITOR, "priya")], ALL),
                                   Rec("Z5", [(EDITOR, "arjun"), ("AUTHORED_BY", "mei")], ALL)])
    await base.load(kit, extra=extra)


BOTH = ["M3", "Z1", "Z2"]


async def check_both_facets_past_a_bound_alone_but_not_together(kit: Kit) -> None:
    """LMB-SC-1: each facet alone keeps 5 records, past a view bound of 3, and the two together keep 3: every store lists the intersection (the bound is on what both
    keep). Another org's person in either facet still matches nothing."""
    await _wide_facets(kit)
    me, pr = [kit.id("mei")], [kit.id("priya")]
    assert sorted(await listing(kit, "arjun", author_ids=me)) == ["M3", "Z1", "Z2", "Z3", "Z5"]
    assert sorted(await listing(kit, "arjun", modifier_ids=pr)) == ["M1", "M3", "Z1", "Z2", "Z4"]
    assert sorted(await listing(kit, "arjun", author_ids=me, modifier_ids=pr)) == BOTH
    if kit.scope_cap is None:
        return
    with kit.scope_cap(3):
        assert sorted(await listing(kit, "arjun", author_ids=me, modifier_ids=pr)) == BOTH
        assert sorted(await listing(kit, "arjun", author_ids=me, modifier_ids=pr, limit=1)) == BOTH
        assert sorted(await listing(kit, "arjun", author_ids=pr, modifier_ids=me)) == []
        assert await listing(kit, "arjun", author_ids=me, modifier_ids=[kit.id("priya_b")]) == []
        assert await listing(kit, "arjun", author_ids=[kit.id("sam")], modifier_ids=pr) == []
