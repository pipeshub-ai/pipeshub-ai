"""``refs_by_position`` (``tests/integration/graph_db/search_e2e_support.py``) numbers citation refs by first sight, so
two answers compare equal however their refs were minted. It has to match the ref shape the product matches."""

from __future__ import annotations

from tests.integration.graph_db.search_e2e_support import refs_by_position


def test_refs_are_numbered_by_first_sight_and_repeats_keep_their_number() -> None:
    assert refs_by_position("a [x](ref7) b [y](ref3) c [z](ref7)") == "a [x](ref#1) b [y](ref#2) c [z](ref#1)"


def test_a_dashed_id_is_one_ref() -> None:
    text = "see [doc](ref444d5fad-0bf9-4daa-8c29-cc133ca4a3a6) and [other](ref2)"
    assert refs_by_position(text) == "see [doc](ref#1) and [other](ref#2)"


def test_answers_with_differently_minted_refs_compare_equal() -> None:
    first = "[a](ref444d5fad-0bf9-4daa-8c29-cc133ca4a3a6) [b](ref9) [a](ref444d5fad-0bf9-4daa-8c29-cc133ca4a3a6)"
    second = "[a](ref0c1d2e3f-1111-4222-8333-444455556666) [b](ref1) [a](ref0c1d2e3f-1111-4222-8333-444455556666)"
    assert refs_by_position(first) == refs_by_position(second)


def test_words_that_only_contain_ref_are_left_alone() -> None:
    text = "pref1 refund-policy reference ref"
    assert refs_by_position(text) == text
