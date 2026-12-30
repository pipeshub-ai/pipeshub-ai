"""A float32 row packed as float16 refuses a value that overflows, as ``struct.pack`` does, whatever else the row holds."""

from __future__ import annotations

import struct

import numpy as np
import pytest

from app.services.vector_db.redis import utils as redis_utils


@pytest.mark.parametrize("row", [[1e6, 1.0], [np.inf, 1e6], [1.0, -np.inf, -1e6], [np.nan, 7e4]])
def test_a_value_that_overflows_float16_is_refused_even_next_to_an_infinity(row: list[float]) -> None:
    with pytest.raises(OverflowError):
        struct.pack(f"<{len(row)}e", *row)  # what the list path does
    with pytest.raises(OverflowError):
        redis_utils.vector_to_bytes(np.asarray(row, dtype=np.float32), "FLOAT16")


@pytest.mark.parametrize("row", [[np.inf, 1.0], [-np.inf, np.inf, 0.5], [np.nan, 1.0], [6e4, -6e4]])
def test_an_explicit_infinity_or_nan_is_packed_as_the_list_path_packs_it(row: list[float]) -> None:
    expected = struct.pack(f"<{len(row)}e", *row)
    assert redis_utils.vector_to_bytes(np.asarray(row, dtype=np.float32), "FLOAT16") == expected
