"""The projector's state in the config store: saved with the compare-and-set primitive, and a write the store refuses is an error."""
from __future__ import annotations

from typing import Any

import pytest

from app.modules.record_index.projector_state import ConfigProjectorState
from app.modules.record_index.stores import StoreWriteFailed


class _Config:
    def __init__(self, *, refuses: bool = False) -> None:
        self.data: dict[str, Any] = {}
        self.refuses = refuses

    async def get_config(self, key: str, **_: Any) -> Any:  # noqa: ANN401
        return self.data.get(key)

    async def update_config(self, key: str, mutate: Any, **_: Any) -> bool:  # noqa: ANN401
        if self.refuses:
            raise ConnectionError("refused")
        self.data[key] = mutate(self.data.get(key))
        return True


async def test_the_state_of_a_connector_and_of_the_deletions_is_read_back_as_saved() -> None:
    state = ConfigProjectorState(_Config())  # type: ignore[arg-type]
    await state.save("o1", "c1", "s", {"n": 1})
    await state.save("o1", "c1", "s", {"n": 2})
    await state.save_deletions("o1", "s", {"at": 3})
    assert await state.load("o1", "c1", "s") == {"n": 2}
    assert await state.load("o2", "c1", "s") is None
    assert await state.load_deletions("o1", "s") == {"at": 3}


async def test_a_refused_write_is_raised() -> None:
    with pytest.raises(StoreWriteFailed):
        await ConfigProjectorState(_Config(refuses=True)).save("o1", "c1", "s", {"n": 1})  # type: ignore[arg-type]
