"""The Last modified by (editor) clause answers another org's id, a guessed id and an unknown id as no match, and never crosses orgs."""
from __future__ import annotations

import pytest

from tests.unit.modules.retrieval.people_world import (
    ARJUN,
    G1,
    ORG_A,
    ORG_B,
    P1,
    PRIYA_B_PERSON,
    SAM,
    SAM_B_PERSON,
    Edge,
    build_spec_world,
)
from tests.unit.modules.retrieval.test_people_filter import expect, readable, scope

EDITOR = ["editor"]
pytestmark = pytest.mark.asyncio


async def test_editor_positive_control() -> None:
    await expect(build_spec_world(), [{"roles": EDITOR, "ids": [ARJUN]}], {P1})


@pytest.mark.parametrize("ids", [
    ["u-nobody"], ["0" * 24], ["users/u-arjun"], ["../u-arjun"], ["%"], ["x" * 256], [SAM], [PRIYA_B_PERSON],
    [SAM_B_PERSON], [G1],
])
async def test_editor_foreign_or_guessed_id_is_no_match(ids: list[str]) -> None:
    world = build_spec_world()
    assert await scope(world, [{"roles": EDITOR, "ids": ids}]) == frozenset()


async def test_editor_of_other_org_naming_this_org_record_is_nobody() -> None:
    world = build_spec_world()
    world.edges.append(Edge("records", P1, "users", SAM, "LAST_MODIFIED_BY"))  # an org A record naming another org's Sam
    assert await scope(world, [{"roles": EDITOR, "ids": [SAM]}], accessible=readable(world, ORG_A, ARJUN)) == frozenset()
    # unknown beside known changes nothing
    await expect(build_spec_world(), [{"roles": EDITOR, "ids": [ARJUN, "u-nobody", SAM]}], {P1})


async def test_editor_asked_from_org_b_does_not_see_org_a() -> None:
    world = build_spec_world()
    assert await scope(world, [{"roles": EDITOR, "ids": [ARJUN]}], user=SAM, org=ORG_B) == frozenset()
