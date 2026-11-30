"""QA-G43-34: the two lines the table rewrite changed that no test pinned: the live-endpoint check of `prune_dangling`, and the
Python module-by-suffix rung (an import resolved only through a source root that is not the repo root)."""
from __future__ import annotations

from app.modules.code_graph.edge_builder import _Builder
from app.modules.code_graph.import_resolution import ImportResolution
from app.modules.code_graph.symbol_store import Table


def test_an_endpoint_is_live_only_when_its_block_or_record_is_indexed() -> None:
    blocks, records = Table(), Table()
    blocks["b1"], records["r1"] = object(), ["b1"]
    live = _Builder._endpoint_live
    assert live("blocks/b1", blocks, records) and live("records/r1", blocks, records)
    assert not live("blocks/gone", blocks, records), "an edge to a deleted block"
    assert not live("records/gone", blocks, records), "an edge to a deleted record"
    assert not live("blocks/r1", blocks, records) and not live("records/b1", blocks, records), "a key of the other kind"
    assert not live("other/b1", blocks, records)


def test_an_import_found_only_through_the_suffix_table_binds() -> None:
    """`import util.helpers` from `app/main.py`: no `util/helpers.py` at the root, one under the source root `src/` (no `__init__.py`
    in `src/`), so the suffix table is the only way to it."""
    files = {"src/util/helpers.py", "src/util/__init__.py", "app/main.py"}
    resolution = ImportResolution(files)
    assert resolution.resolve("util.helpers", "app/main.py", "py") == "src/util/helpers.py"
    # and with the same files and the table empty (the mutant), it would not: a package of the same name at the root would be needed
    assert resolution.resolve("util.missing", "app/main.py", "py") is None
