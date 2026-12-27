"""On PostgreSQL: the GitLab deleted-item check's state document is written, read back and compare-and-set.

The Neo4j and ArangoDB cases are ``../test_gitlab_deletion_state_real_backends.py``; both run ``deletion_state_contract.py``.
"""

from __future__ import annotations

import os

import pytest

from tests.integration.graph_db.deletion_state_contract import (
    assert_a_full_sync_keeps_the_state,
    assert_a_missing_document_is_never_created_again,
    assert_an_old_build_document_is_upgraded_in_place,
    assert_one_of_many_writers_from_one_rev_wins,
    assert_the_state_round_trips_and_compare_and_set_holds,
    assert_two_runs_taking_over_one_old_document_keep_both_writes,
    remove_state,
)

from .pg_support import new_org


@pytest.fixture(autouse=True)
def _secret_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SECRET_KEY", os.environ.get("SECRET_KEY") or "9c202e6eab4b7496ecebd9bf06e3bc12ccf5af7ec58935180a7e9aa1fa2c81f0")


async def test_the_state_round_trips_and_compare_and_set_holds(pg_provider, org_ctx) -> None:
    org = new_org()
    with org_ctx(org):
        try:
            await assert_the_state_round_trips_and_compare_and_set_holds(pg_provider, org, "conn-ds1")
        finally:
            await remove_state(pg_provider, org, "conn-ds1")


async def test_an_older_builds_document_is_upgraded_in_place(pg_provider, org_ctx) -> None:
    org = new_org()
    with org_ctx(org):
        try:
            await assert_an_old_build_document_is_upgraded_in_place(pg_provider, org, "conn-ds2")
        finally:
            await remove_state(pg_provider, org, "conn-ds2")


async def test_one_of_many_writers_from_one_rev_wins(pg_provider, org_ctx) -> None:
    org = new_org()
    with org_ctx(org):
        try:
            await assert_one_of_many_writers_from_one_rev_wins(pg_provider, org, "conn-ds3")
        finally:
            await remove_state(pg_provider, org, "conn-ds3")


async def test_a_missing_document_is_never_created_again(pg_provider, org_ctx) -> None:
    org = new_org()
    with org_ctx(org):
        try:
            await assert_a_missing_document_is_never_created_again(pg_provider, org, "conn-ds4")
        finally:
            await remove_state(pg_provider, org, "conn-ds4")


@pytest.mark.xfail(reason="On PostgreSQL, update_sync_point_if can apply for more than one writer from the same rev "
                          "(measured on PostgreSQL 17: several of 8 concurrent writers applied in most of 100 rounds), "
                          "so one run's entries are lost; the fix is not made yet. Only the lost-write assertion is "
                          "expected; not strict: it passes when the race is not hit.",
                   raises=AssertionError, strict=False)
async def test_two_runs_taking_over_one_old_document_keep_both_writes(pg_provider, org_ctx) -> None:
    org = new_org()
    with org_ctx(org):
        await assert_two_runs_taking_over_one_old_document_keep_both_writes(pg_provider, org, "conn-ds5")


async def test_a_full_sync_keeps_the_state(pg_provider, org_ctx) -> None:
    org = new_org()
    connector = f"conn-ds6-{org}"                        # the prep deletes by connector id across orgs
    with org_ctx(org):
        try:
            await assert_a_full_sync_keeps_the_state(pg_provider, org, connector)
        finally:
            await remove_state(pg_provider, org, connector)
