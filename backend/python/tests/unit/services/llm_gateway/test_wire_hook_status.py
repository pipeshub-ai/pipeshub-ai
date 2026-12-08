"""``hook_status`` is read from a health thread while models are built on other threads."""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING

from app.services.llm_gateway import wire

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator


class _GrowsWhileRead(dict):
    """A table that another thread adds a key to, from inside the first step of any iteration over it."""

    def _racy(self, view: Iterable[object]) -> Iterator[object]:
        it = iter(view)
        yield next(it)
        self.writer = threading.Thread(target=wire.note_unhooked, args=("late", object()))
        self.writer.start()
        self.writer.join(0.5)  # a reader that holds the lock keeps the writer out; one that does not lets it in
        yield from it

    def __iter__(self) -> Iterator[object]:
        return self._racy(dict.keys(self))

    def keys(self) -> Iterator[object]:  # type: ignore[override]
        return self._racy(dict.keys(self))

    def items(self) -> Iterator[object]:  # type: ignore[override]
        return self._racy(dict.items(self))


def test_a_model_noted_during_the_read_neither_breaks_it_nor_tears_it(monkeypatch) -> None:
    table = _GrowsWhileRead({("openai", "A"): 1, ("openai", "B"): 2})
    monkeypatch.setattr(wire, "_unhooked", table)
    status = wire.hook_status()
    assert status["warning"] is True
    assert [(m["provider"], m["model"], m["count"]) for m in status["unhooked"]][:2] == [
        ("openai", "A", 1),
        ("openai", "B", 2),
    ]
    # The write waited for the read and then landed.
    table.writer.join(10)
    assert any(provider == "late" for provider, _ in dict.keys(table))


def test_counts_accumulate_per_provider_and_model(monkeypatch) -> None:
    monkeypatch.setattr(wire, "_unhooked", {})
    for _ in range(3):
        wire.note_unhooked("p", 1)
    wire.note_unhooked("p", "x")
    assert wire.hook_status() == {
        "unhooked": [
            {"provider": "p", "model": "int", "count": 3},
            {"provider": "p", "model": "str", "count": 1},
        ],
        "warning": True,
    }
    monkeypatch.setattr(wire, "_unhooked", {})
    assert wire.hook_status() == {"unhooked": [], "warning": False}
