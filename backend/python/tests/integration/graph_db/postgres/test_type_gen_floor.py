"""On PostgreSQL: the attribute catalog's type generation floor.

The Neo4j and ArangoDB cases are ``../test_type_gen_floor_real_backends.py``; both run ``type_gen_floor_contract.py``.
"""

from __future__ import annotations

import os

import pytest

from tests.integration.graph_db.type_gen_floor_contract import (
    assert_a_catalog_rebuilt_in_the_same_second_is_above_the_floor,
    assert_a_first_raise_by_many_creates_one_floor_at_the_highest,
    assert_the_floor_only_rises_and_a_full_sync_keeps_it,
    remove_floor,
)

from .pg_support import new_org

pytestmark = pytest.mark.integration

CASES = {
    "only-rises-and-survives-full-sync": assert_the_floor_only_rises_and_a_full_sync_keeps_it,
    "many-first-raisers": assert_a_first_raise_by_many_creates_one_floor_at_the_highest,
    "rebuilt-same-second": assert_a_catalog_rebuilt_in_the_same_second_is_above_the_floor,
}


@pytest.fixture(autouse=True)
def _secret_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SECRET_KEY", os.environ.get("SECRET_KEY") or "9c202e6eab4b7496ecebd9bf06e3bc12ccf5af7ec58935180a7e9aa1fa2c81f0")


@pytest.mark.parametrize("case", sorted(CASES))
async def test_the_type_gen_floor(pg_provider, org_ctx, case) -> None:
    org = new_org()
    connector = f"conn-tf-{org}"                        # the prep deletes by connector id across orgs
    with org_ctx(org):
        try:
            await CASES[case](pg_provider, org, connector)
        finally:
            await remove_floor(pg_provider, org, connector)
