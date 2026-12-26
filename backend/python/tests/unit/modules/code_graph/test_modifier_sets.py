"""Rows share one tuple per modifiers combination, and the shared set stays bounded across builds."""
from app.modules.code_graph import symbol_index


def test_rows_share_a_combination_and_the_set_is_emptied_when_full(monkeypatch) -> None:
    monkeypatch.setattr(symbol_index, "_MODIFIER_SETS", {})
    monkeypatch.setattr(symbol_index, "_MODIFIER_SETS_MAX", 3)
    first = symbol_index._modifiers(["static"])
    assert symbol_index._modifiers(["static"]) is first
    for n in range(10):
        assert symbol_index._modifiers(["returns:T%d" % n]) == ("returns:T%d" % n,)
        assert len(symbol_index._MODIFIER_SETS) <= 3
    assert symbol_index._modifiers([]) == ()
