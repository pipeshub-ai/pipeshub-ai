"""The Knowledge listing's Last modified by filter on a real Neo4j and a real ArangoDB (cases in ``kh_modifier_support``;
PostgreSQL in ``postgres/test_kh_modifier_filter.py``). The twin of ``test_kh_author_filter_real_backends.py``.

Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL, ARANGO_IT_PASSWORD.
"""
from __future__ import annotations

import pytest

from tests.integration.graph_db import kh_modifier_support as cases
from tests.integration.graph_db.test_kh_author_filter_real_backends import (  # noqa: F401  (the fixture)
    kit,
)

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600), pytest.mark.xdist_group("graph_fixed_keys")]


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
