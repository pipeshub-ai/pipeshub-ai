"""The exact-search rows at each vector store's cap are deselected, never skipped, unless EXACT_AT_CAP_GATE=1: the vector
store jobs select by store name (``-k qdrant``), which matches the rows' class names, and fail on any skip."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from tests.integration.vector_db import test_exact_search_real_backends as exact
from tests.support.exact_at_cap import GATE_ENV, MARKER, deselect_exact_at_cap


class _Item:
    def __init__(self, name: str, marked: bool) -> None:
        self.name, self._marked = name, marked

    def get_closest_marker(self, name: str) -> Any:  # noqa: ANN401
        return object() if self._marked and name == MARKER else None


def _config(deselected: list[Any]) -> Any:  # noqa: ANN401
    return SimpleNamespace(hook=SimpleNamespace(pytest_deselected=lambda items: deselected.extend(items)))


def test_every_at_cap_class_carries_the_marker() -> None:
    classes = [c for name, c in vars(exact).items() if name.endswith("AtCap") and isinstance(c, type)]
    assert {c.__name__ for c in classes} >= {"TestQdrantAtCap", "TestOpenSearchAtCap", "TestRedisAtCap"}
    for cls in classes:
        assert MARKER in {m.name for m in cls.pytestmark}, cls.__name__
        assert "skipif" not in {m.name for m in cls.pytestmark}, f"{cls.__name__} would be a skip, which fails a store job"


@pytest.mark.parametrize(("gate", "kept"), [(None, ["small"]), ("0", ["small"]), ("1", ["small", "at_cap"])])
def test_the_rows_are_deselected_unless_the_gate_is_on(
    monkeypatch: pytest.MonkeyPatch, gate: str | None, kept: list[str],
) -> None:
    if gate is None:
        monkeypatch.delenv(GATE_ENV, raising=False)
    else:
        monkeypatch.setenv(GATE_ENV, gate)
    items, deselected = [_Item("small", False), _Item("at_cap", True)], []
    deselect_exact_at_cap(_config(deselected), items)  # type: ignore[arg-type]
    assert [i.name for i in items] == kept
    assert [i.name for i in deselected] == ([] if gate == "1" else ["at_cap"])
