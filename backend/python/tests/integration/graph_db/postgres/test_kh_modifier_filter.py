"""PostgreSQL: the Knowledge listing's Last modified by filter gives the same answers as Neo4j and ArangoDB
(``kh_modifier_support``'s oracle). The twin of ``test_kh_author_filter.py``.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import pytest

from tests.integration.graph_db import kh_modifier_support as cases

from .test_kh_author_filter import kit  # noqa: F401  (the fixture)

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]


async def test_modifier_ids_lists_what_the_person_last_edited(kit) -> None:  # noqa: ANN001, F811
    await cases.check_modifier_ids_lists_what_the_person_last_edited(kit)


async def test_both_facets_are_anded(kit) -> None:  # noqa: ANN001, F811
    await cases.check_both_facets_are_anded(kit)


async def test_unknown_or_foreign_id_lists_nothing(kit) -> None:  # noqa: ANN001, F811
    await cases.check_unknown_or_foreign_id_lists_nothing(kit)


async def test_unreadable_record_never_decides(kit) -> None:  # noqa: ANN001, F811
    await cases.check_unreadable_record_never_decides(kit)


async def test_paging_returns_each_match_once(kit) -> None:  # noqa: ANN001, F811
    await cases.check_paging_returns_each_match_once(kit)


async def test_both_facets_past_a_bound_alone_but_not_together(kit) -> None:  # noqa: ANN001, F811
    await cases.check_both_facets_past_a_bound_alone_but_not_together(kit)


async def test_one_facet_or_the_intersection_past_the_bound_is_too_wide(kit) -> None:  # noqa: ANN001, F811
    """The bound still refuses what is too wide: a facet alone past it, and two facets whose intersection is past it."""
    await cases._wide_facets(kit)
    me, pr = [kit.id("mei")], [kit.id("priya")]
    with kit.scope_cap(2):
        for ask in ({"author_ids": me}, {"modifier_ids": pr}, {"author_ids": me, "modifier_ids": pr}):
            assert "too many records" in (await cases.refusal(kit, "arjun", **ask) or ""), ask
    with kit.scope_cap(3):
        for ask in ({"author_ids": me}, {"modifier_ids": pr}):
            assert "too many records" in (await cases.refusal(kit, "arjun", **ask) or ""), ask
        assert await cases.refusal(kit, "arjun", author_ids=me, modifier_ids=pr) is None
