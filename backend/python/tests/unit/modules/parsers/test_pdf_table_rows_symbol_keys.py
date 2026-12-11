"""A band of one-line records whose keys are short value tokens (``0``, ``1``, ``>=2``) is cut into its records."""
from __future__ import annotations

from typing import Any

import pytest

from app.modules.parsers.pdf.table_rows import band_lines, split_band_records

COLUMNS = [(131.0, 166.0), (166.0, 215.0), (215.0, 464.0)]


def _w(text: str, x0: float, top: float) -> dict[str, Any]:
    return {"text": text, "x0": x0, "x1": x0 + 5.0 * len(text), "top": top, "bottom": top + 9.0}


def _band(third_key: str) -> list[dict[str, Any]]:
    words = [
        _w("0", 158, 509), _w("Direct", 179, 509), _w("All", 218, 509), _w("traps", 231, 509), _w("set", 252, 509), _w("pc", 265, 509),
        _w("1", 161, 520), _w("Vectored", 174, 520), _w("Asynchronous", 218, 520), _w("interrupts", 275, 520), _w("set", 316, 520),
        _w(third_key, 154, 533), _w("---", 186, 533), _w("Reserved", 218, 533),
    ]
    return band_lines(words)


def test_keys_with_a_comparison_sign_are_records_like_plain_digits() -> None:
    for key in ("≥2", ">=2", "<=2", "2"):
        assert [len(g) for g in split_band_records(_band(key), COLUMNS, ruled_cell=True)] == [1, 1, 1], key


def test_a_value_list_in_one_cell_is_still_one_record() -> None:
    """The key cell holds the three values; no other column has a line beside each of them."""
    words = [_w("0", 158, 509), _w("1", 161, 520), _w("≥2", 154, 533), _w("Direct", 179, 509), _w("All", 218, 509), _w("traps", 231, 509)]
    assert len(split_band_records(band_lines(words), COLUMNS, ruled_cell=True)) == 1


def _alias_band(keys: list[str], key_w: float) -> list[dict[str, Any]]:
    """Stacked keys in a narrow key cell: the second has no text beside it, the third opens a line of its own."""
    words = []
    for i, (key, desc) in enumerate(zip(keys, ("Shared description", None, "Third thing"))):
        words.append(_w(key, 2, 10.0 * i))
        words += [_w(t, key_w + 4 + 60 * n, 10.0 * i) for n, t in enumerate((desc or "").split())]
    words.append(_w("tail", key_w + 4, 30.0))
    return band_lines(words)


@pytest.mark.parametrize("key_w", [20.0, 26.0, 30.0, 34.0, 50.0, 70.0])
@pytest.mark.parametrize("second", ["A2a", "A2b", "A2¹", "A2²³", "A2*", "A2†", "A2‡", "A2§"])
def test_a_footnoted_key_groups_like_the_plain_key(second: str, key_w: float) -> None:
    """A footnote letter after a digit does not stop the key from being a complete code under a key that left no room
    for it, so the stack of aliases stays one record."""
    cols = [(0.0, key_w), (key_w, 300.0)]
    plain = [len(g) for g in split_band_records(_alias_band(["A1", "A2", "A3"], key_w), cols, ruled_cell=False)]
    marked = [len(g) for g in split_band_records(_alias_band(["A1", second, "A3"], key_w), cols, ruled_cell=False)]
    assert marked == plain == [4]


@pytest.mark.parametrize("key_w", [20.0, 30.0, 50.0, 70.0])
@pytest.mark.parametrize("second", ["POR_XY1a", "POR_XY1¹", "POR_XY1*", "POR_XY1†"])
def test_a_footnoted_underscore_key_groups_like_the_plain_key(key_w: float, second: str) -> None:
    cols = [(0.0, key_w), (key_w, 300.0)]
    plain = split_band_records(_alias_band(["POR_XY0", "POR_XY1", "POR_XY2"], key_w), cols, ruled_cell=False)
    marked = split_band_records(_alias_band(["POR_XY0", second, "POR_XY2"], key_w), cols, ruled_cell=False)
    assert [len(g) for g in marked] == [len(g) for g in plain]



@pytest.mark.parametrize(("raw", "plain"), [
    ("A2a", "A2"), ("A2¹", "A2"), ("A2²³", "A2"), ("A2*", "A2"), ("A2**", "A2"), ("A2†", "A2"), ("A2‡", "A2"),
    ("A2§", "A2"), ("A2a*", "A2"), ("*", "*"), ("†", "†"), ("Ab", "Ab"), ("A2", "A2"),
])
def test_a_footnote_mark_after_a_key_is_not_part_of_it(raw: str, plain: str) -> None:
    from app.modules.parsers.pdf.table_rows import _without_footnote

    assert _without_footnote(raw) == plain
