"""The literals kept per org and epoch (``kg.read._Literals``): answers of one epoch only, never of an older one than kept, and never past the cap."""
from __future__ import annotations

from app.services.graph_db.postgres.kg import read as kg_read


def test_answers_are_kept_for_their_epoch_and_replaced_only_by_a_newer_one(monkeypatch) -> None:
    kept = kg_read._Literals()
    kept.keep("o1", 5, {1: ("a", False), 2: None})
    assert kept.at("o1", 5) == {1: ("a", False), 2: None} and kept.at("o1", 6) == {} and kept.at("o2", 5) == {}
    kept.keep("o1", 4, {3: ("c", False)})                # read in a unit begun before the last write: not kept
    assert kept.at("o1", 4) == {} and 3 not in kept.at("o1", 5)
    kept.keep("o1", 5, {3: ("c", True)})                 # more of the same epoch: added
    assert kept.at("o1", 5)[3] == ("c", True)
    kept.keep("o1", 7, {1: None})                        # a newer epoch: the org's answers are that epoch's only
    assert kept.at("o1", 7) == {1: None} and kept.at("o1", 5) == {}
    kept.keep("o2", 1, {9: ("z", False)})
    assert kept.size() == 2


def test_nothing_is_kept_past_the_cap(monkeypatch) -> None:
    monkeypatch.setattr(kg_read, "LITERAL_CACHE_MAX", 3)
    kept = kg_read._Literals()
    kept.keep("o1", 1, {1: None, 2: None})
    assert kept.keep("o2", 1, {3: None, 4: None}) is False      # past the cap: not kept (the read still answers), and said so for the metric
    assert kept.at("o2", 1) == {} and kept.size() == 2
    assert kept.keep("o1", 2, {5: None, 6: None, 7: None}) is True     # o1's older answers go with the new epoch, so these fit
    assert kept.at("o1", 2) == {5: None, 6: None, 7: None} and kept.size() == 3
