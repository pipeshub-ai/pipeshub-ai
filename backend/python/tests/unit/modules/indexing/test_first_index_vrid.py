"""The handler's decision that a vrid is a first index's own: every doubt keeps the delete."""

from __future__ import annotations

import pytest

from app.modules.indexing.embed_resume import is_first_index_vrid

CLEAN = {
    "minted_here": True, "stored_vrid": None, "marker": {}, "resumed": False, "store_only": False,
    "rebuild_shared": False, "twin_vrid": None, "swap_old_vrid": None, "prev_vrid": None, "abandoned_vrid": None,
}


def test_a_vrid_minted_for_a_record_that_never_had_one_is_a_first_index() -> None:
    assert is_first_index_vrid(**CLEAN) is True


@pytest.mark.parametrize(
    "change",
    [
        {"minted_here": False},  # the event or the record named it
        {"stored_vrid": "vr-old"},  # the record already names one: a retry or a re-index
        {"marker": {"embedVrid": "vr"}},  # an interrupted run left a marker
        {"resumed": True},
        {"store_only": True},
        {"rebuild_shared": True},
        {"twin_vrid": "vr-twin"},  # a duplicate shares the id
        {"swap_old_vrid": "vr-old"},
        {"prev_vrid": "vr-prev"},
        {"abandoned_vrid": "vr-abandoned"},
    ],
    ids=lambda c: next(iter(c)),
)
def test_any_other_case_keeps_the_delete(change: dict) -> None:
    assert is_first_index_vrid(**{**CLEAN, **change}) is False
