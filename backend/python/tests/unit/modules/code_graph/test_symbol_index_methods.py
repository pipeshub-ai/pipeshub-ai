"""``methods_by_owner`` answers like ``method_index``: one method per (owner, name), the last one added (G-43).

Found on 100k real C++ blocks: overloads share a name, ``method_index`` keeps the last, and a list of every method added
extra OVERRIDES edges (81,587 against 81,567).
"""
from app.modules.code_graph.symbol_index import SymbolIndex
from app.modules.code_graph.symbol_store import ScratchStore


def _fill(index: SymbolIndex) -> None:
    for owner, name, key in (("T", "area", "k1"), ("T", "area", "k2"), ("T", "id", "k3"), ("U", "area", "k4")):
        index.method_index[(owner, name)] = key
        index.methods_by_owner.add(owner, name, key)


def test_overloads_collapse_to_the_method_the_index_keeps() -> None:
    index = SymbolIndex()
    _fill(index)
    assert sorted(index.methods_by_owner.of("T")) == [("area", "k2"), ("id", "k3")]
    assert index.methods_by_owner.of("none") == []


def test_the_spilled_index_answers_the_same(tmp_path) -> None:
    store = ScratchStore(str(tmp_path), 1_000_000)
    try:
        index = SymbolIndex.spilled(store)
        _fill(index)
        assert sorted(index.methods_by_owner.of("T")) == [("area", "k2"), ("id", "k3")]
    finally:
        store.close()
